package com.callagent.gateway.rtp

import android.content.Context
import android.net.LocalServerSocket
import android.net.LocalSocket
import android.os.Process as AndroidProcess
import android.system.ErrnoException
import android.system.Os
import android.system.OsConstants
import android.system.StructPollfd
import android.util.Log
import com.callagent.gateway.BuildConfig
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.FileDescriptor
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.IOException
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

/** Experimental root transport. No module loading, dialling, capture, mixer
 * changes, forced process kill, or fallback to an Android playback device.
 * All samples remain in memory/local sockets; only bounded result metadata is saved.
 */
internal class NativePcmPipe private constructor(
    private val context: Context,
    val route: NativePcmRoute,
    private val socket: LocalSocket,
    private val process: java.lang.Process,
    writer: FileDescriptor,
    running: () -> Boolean,
) : AutoCloseable {
    private var descriptor: FileDescriptor? = writer
    private var closeError = false
    private var finished = false
    private val sendBufferBytes = socket.sendBufferSize
    private var localPassed = false
    private val finishLock = Any()
    private val decodedPackets = AtomicInteger()
    private val underrunPeriods = AtomicInteger()
    @Volatile private var output: String? = null
    @Volatile private var outputInvalid = false
    private val framer = NativePcmFramer(route.frames, { data, offset, count ->
        val fd = descriptor
        if (fd == null) -OsConstants.EBADF else try {
            // Per-send nonblocking flags work on Android 10; public fcntlInt
            // only exists from API 30 and must not be called on this phone.
            Os.sendto(fd, data, offset, count, MSG_DONTWAIT or MSG_NOSIGNAL, null, 0)
        } catch (error: ErrnoException) {
            if (error.errno == OsConstants.EAGAIN || error.errno == OsConstants.EINTR) 0 else -error.errno
        }
    }, running, callSession = route.callSession)
    private val reader = Thread({
        try {
            val data = ByteArrayOutputStream()
            val buffer = ByteArray(1024)
            process.inputStream.use { input ->
                while (true) {
                    val count = input.read(buffer)
                    if (count < 0) break
                    if (data.size() + count <= 8192) data.write(buffer, 0, count) else outputInvalid = true
                }
            }
            output = data.toString("US-ASCII")
        } catch (_: Exception) { outputInvalid = true }
    }, "NativePcmResult").apply { isDaemon = true; start() }

    /** Serialization with closeInput prevents descriptor reuse during write. */
    @Synchronized fun write(pcm: ByteArray): Boolean {
        if (descriptor == null) throw IOException("Native PCM input closed")
        return framer.offer(pcm)
    }

    fun requestStop() { framer.cancel() }

    fun recordReceivePacket(decoded: Boolean) {
        if (decoded) decodedPackets.incrementAndGet() else underrunPeriods.incrementAndGet()
    }

    @Synchronized private fun closeInput() {
        val fd = descriptor
        descriptor = null
        if (fd != null) try { socket.close() } catch (_: IOException) { closeError = true }
    }

    /** Local acceptance/drain/cleanup only; never a remote audibility claim.
     * A timeout leaves the root helper alone. Recovery must inspect ownership
     * rather than force-kill/unload a potentially active DMA owner.
     */
    fun finish(): Boolean = synchronized(finishLock) {
        if (finished) return@synchronized localPassed
        closeInput()
        var result: NativePcmResult? = null
        var terminal = false
        try {
            terminal = process.waitFor(2000, TimeUnit.MILLISECONDS)
            if (terminal) {
                reader.join(500)
                if (!reader.isAlive && !outputInvalid)
                    result = output?.let(NativePcmResult::parse)
            }
        } catch (_: InterruptedException) {
            Thread.currentThread().interrupt()
        } catch (_: Exception) { /* Malformed/failed helper result stays failed. */ }
        localPassed = terminal && process.exitValue() == 0 && framer.complete && !closeError && result?.passed(route.frames) == true
        finished = true
        framer.clear()
        val properties = "attempt=${route.attempt}\nlocal_passed=$localPassed\nvoice_proven=false\n" +
            "pipe_accepted_frames=${framer.acceptedBytes / 2}\nhelper_terminal=$terminal\n" +
            "pipe_failure=${framer.failure?.name ?: "none"}\nhelper_exit=${if (terminal) process.exitValue() else -1}\n" +
            "native_error=${result?.error ?: -1}\nnative_accepted_frames=${result?.acceptedFrames ?: -1}\n" +
            "native_drained=${result?.drained ?: false}\ncleanup_error=${result?.cleanupError ?: -1}\n"
        val evidence = properties + "rtp_decoded_packets=${decodedPackets.get()}\nrtp_underrun_periods=${underrunPeriods.get()}\npipe_socket_buffer_bytes=$sendBufferBytes\n"
        try {
            val temporary = File(context.filesDir, "native-pcm-result.${route.attempt}.tmp")
            temporary.writeText(evidence, Charsets.US_ASCII)
            Os.chmod(temporary.absolutePath, 0x180) // 0600
            Os.rename(temporary.absolutePath, File(context.filesDir, RESULT_FILE).absolutePath)
        } catch (_: Exception) {
            localPassed = false
            Log.e(TAG, "Native PCM result metadata unavailable")
        }
        localPassed
    }

    override fun close() { requestStop(); finish() }

    companion object {
        private const val TAG = "NativePcmPipe"
        // Pinned Linux 4.14 include/linux/socket.h UAPI; absent from SDK OsConstants.
        private const val MSG_DONTWAIT = 0x40
        private const val MSG_NOSIGNAL = 0x4000
        const val CONFIG_FILE = "native-pcm-route.properties"
        const val CLAIM_FILE = "native-pcm-route.claimed"
        const val RESULT_FILE = "native-pcm-result.properties"

        /** Read-only gate before GSM dialling. The later claim must match too. */
        fun verifyProvisionedAttempt(context: Context, expectedAttempt: String) {
            val route = readProvisionedRoute(context)
            require(route.attempt == expectedAttempt && route.incomingCaller == null)
        }

        fun verifyProvisionedIncoming(context: Context, caller: String): String =
            readProvisionedRoute(context).incomingAttempt(caller)

        private fun readProvisionedRoute(context: Context): NativePcmRoute {
            val claim = File(context.filesDir, CLAIM_FILE)
            try {
                Os.lstat(claim.absolutePath)
                throw IOException("Native PCM diagnostic already claimed")
            } catch (error: ErrnoException) {
                if (error.errno != OsConstants.ENOENT) throw error
            }
            val source = File(context.filesDir, CONFIG_FILE)
            val fd = Os.open(source.absolutePath, OsConstants.O_RDONLY or OsConstants.O_CLOEXEC or OsConstants.O_NOFOLLOW, 0)
            return FileInputStream(fd).use { input ->
                val stat = Os.fstat(fd)
                require(OsConstants.S_ISREG(stat.st_mode) && stat.st_uid == AndroidProcess.myUid() && (stat.st_mode and 63) == 0)
                val data = ByteArrayOutputStream()
                val buffer = ByteArray(256)
                while (true) {
                    val count = input.read(buffer)
                    if (count < 0) break
                    require(data.size() + count <= 1024)
                    data.write(buffer, 0, count)
                }
                NativePcmRoute.parse(data.toString("US-ASCII"), BuildConfig.ORIGINAL_SIM_NATIVE_SESSION)
            }
        }

        /** O_EXCL reservation refuses an existing claim, including an empty
         * marker left by a crash. No hard links (denied by this phone's policy).
         * Only explicit provisioning can arm a fresh attempt again.
         */
        @Synchronized fun claimRoute(context: Context, expectedAttempt: String): NativePcmRoute {
            require(expectedAttempt.matches(Regex("[a-f0-9]{32}")))
            val source = File(context.filesDir, CONFIG_FILE)
            val claim = File(context.filesDir, CLAIM_FILE)
            fun validate(path: File) = Os.lstat(path.absolutePath).also {
                require(OsConstants.S_ISREG(it.st_mode) && it.st_uid == AndroidProcess.myUid() && (it.st_mode and 63) == 0)
            }
            val before = validate(source)
            val descriptor = Os.open(source.absolutePath, OsConstants.O_RDONLY or OsConstants.O_CLOEXEC or OsConstants.O_NOFOLLOW, 0)
            return FileInputStream(descriptor).use { input ->
                val opened = Os.fstat(descriptor)
                require(opened.st_ino == before.st_ino && opened.st_dev == before.st_dev &&
                    OsConstants.S_ISREG(opened.st_mode) && opened.st_uid == AndroidProcess.myUid() &&
                    (opened.st_mode and 63) == 0)
                // Reserve before parsing. Even a malformed attempt is never
                // retried automatically; an interrupted claim stays consumed.
                val reservation = Os.open(claim.absolutePath, OsConstants.O_WRONLY or OsConstants.O_CREAT or
                    OsConstants.O_EXCL or OsConstants.O_CLOEXEC or OsConstants.O_NOFOLLOW, 0x180)
                FileOutputStream(reservation).use { marker ->
                    val data = ByteArrayOutputStream()
                    val buffer = ByteArray(256)
                    while (true) {
                        val count = input.read(buffer)
                        if (count < 0) break
                        require(data.size() + count <= 1024)
                        data.write(buffer, 0, count)
                    }
                    val route = NativePcmRoute.parse(data.toString("US-ASCII"), BuildConfig.ORIGINAL_SIM_NATIVE_SESSION)
                    require(route.attempt == expectedAttempt)
                    marker.write(data.toByteArray())
                    marker.fd.sync()
                    val current = validate(source)
                    require(current.st_ino == opened.st_ino && current.st_dev == opened.st_dev)
                    check(source.delete()) { "Claimed route could not be removed" }
                    route
                }
            }
        }

        fun open(context: Context, route: NativePcmRoute, running: () -> Boolean): NativePcmPipe {
            val server = LocalServerSocket(route.socketName)
            var process: java.lang.Process? = null
            var accepted: LocalSocket? = null
            var handedOff = false
            try {
                if (!running()) throw IOException("Native PCM cancelled before root startup")
                process = ProcessBuilder("su", "--mount-master", "-c", route.command(AndroidProcess.myUid()))
                    .redirectErrorStream(true).start()
                process.outputStream.close()
                val started = System.nanoTime()
                val poll = StructPollfd().apply { fd = server.fileDescriptor; events = OsConstants.POLLIN.toShort() }
                while (running() && process.isAlive && System.nanoTime() - started < 4_000_000_000L) {
                    try { Os.poll(arrayOf(poll), 20) } catch (error: ErrnoException) {
                        if (error.errno == OsConstants.EINTR) continue else throw error
                    }
                    if (poll.revents.toInt() and (OsConstants.POLLERR or OsConstants.POLLHUP or OsConstants.POLLNVAL) != 0)
                        throw IOException("Native PCM listener failed")
                    if (poll.revents.toInt() and OsConstants.POLLIN == 0) continue
                    val socket = server.accept()
                    accepted = socket
                    require(socket.peerCredentials.uid == 0) { "Native PCM peer is not root" }
                    // Backpressure must follow the physical PCM clock. A large
                    // default socket queue lets synthetic underruns race ahead
                    // of real RTP and adds seconds of stale audio.
                    socket.sendBufferSize = 2560
                    require(socket.sendBufferSize in 2560..16384) { "Native PCM send queue is not bounded" }
                    val fd = socket.fileDescriptor
                    server.close()
                    val pipe = NativePcmPipe(context, route, socket, process, fd, running)
                    handedOff = true
                    return pipe
                }
                throw IOException("Native PCM helper unavailable or cancelled")
            } finally {
                try { server.close() } catch (_: IOException) {}
                if (!handedOff) {
                    // No samples were handed off: the native first-period gate
                    // prevents a queued/late root connection opening audio.
                    try { accepted?.close() } catch (_: Exception) {}
                    try { process?.inputStream?.close() } catch (_: Exception) {}
                }
            }
        }
    }
}
