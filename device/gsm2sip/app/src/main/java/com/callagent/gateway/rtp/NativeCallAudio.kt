package com.callagent.gateway.rtp

import android.content.Context
import android.os.Process
import android.system.Os
import android.system.OsConstants
import android.util.Log
import com.callagent.gateway.BuildConfig
import org.json.JSONObject
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.IOException
import java.security.MessageDigest
import java.util.UUID
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/** Owns one phone-local controller. The root controller retains recovery
 * ownership if release cannot be established; the next call must not take it.
 * Audio stays in local sockets. Only bounded lifecycle metadata is persisted.
 */
internal class NativeCallAudio private constructor(
    private val context: Context,
    val attempt: String,
    private val assets: File,
    val capture: NativeCapturePipe,
    private val controller: java.lang.Process,
    private val running: () -> Boolean,
    private val onFailure: () -> Unit,
) : AutoCloseable {
    private val closing = AtomicBoolean(false)
    private val closeStarted = AtomicBoolean(false)
    private val mediaMarkerLock = Any()
    private val prepared = CountDownLatch(1)
    private val warmed = CountDownLatch(1)
    private val forwarding = ForwardingReadyGate()
    @Volatile private var warmReady = false
    private val ended = CountDownLatch(1)
    @Volatile private var preparedCard: Int? = null
    @Volatile private var restored = false
    @Volatile private var terminalExit = -1
    @Volatile private var readerFailed = false
    private val journal = StringBuilder()
    private val reader = Thread({
        try {
            // readLine has no bound; consume one byte at a time into a bounded
            // line so a broken root executable cannot exhaust the App heap.
            controller.inputStream.use { input ->
                val line = StringBuilder()
                while (true) {
                    val byte = input.read()
                    if (byte < 0) break
                    if (byte == 10) { acceptLine(line.toString()); line.setLength(0) }
                    else { require(line.length < 2048); line.append(byte.toChar()) }
                }
                require(line.isEmpty())
            }
            require(controller.waitFor(8, TimeUnit.SECONDS))
            terminalExit = controller.exitValue()
        } catch (error: Exception) {
            readerFailed = true
            Log.e(TAG, "Controller result unavailable: ${error.javaClass.simpleName}")
        } finally {
            forwarding.cancel()
            prepared.countDown()
            warmed.countDown()
            ended.countDown()
            if (!closing.get() && running()) onFailure()
        }
    }, "NativeCallController").apply { isDaemon = true; start() }

    val playback: NativePcmRoute get() = NativePcmRoute(
        requireNotNull(preparedCard), attempt, PLAY_SHA, NativePcmRoute.MAX_SESSION_FRAMES, callSession = true,
    )

    private fun acceptLine(line: String) {
        synchronized(journal) {
            if (journal.length + line.length + 1 <= 8192) journal.append(line).append('\n')
        }
        if (!line.startsWith('{')) return
        val event = JSONObject(line)
        require(event.optString("attempt") == attempt)
        when (event.optString("phase")) {
            "native-call-warm-ready" -> { warmReady = true; warmed.countDown() }
            "native-call-prepared" -> {
                val card = event.getInt("card")
                require(card in 1..31 && preparedCard == null)
                preparedCard = card
                prepared.countDown()
            }
            "native-call-forwarding-ready" -> {
                require(preparedCard != null)
                if (!closing.get()) forwarding.confirm(event.getLong("uptimeMs"))
            }
            "native-call-restored" -> restored = true
            "native-call-stopping" -> if (!closing.get() && running()) onFailure()
        }
    }

    internal fun awaitWarmReady() {
        val deadline = System.nanoTime() + 10_000_000_000L
        while (running() && !warmReady && ended.count != 0L && System.nanoTime() < deadline)
            warmed.await(50, TimeUnit.MILLISECONDS)
        if (!running() || !warmReady || ended.count == 0L) throw IOException("Native warm preparation failed")
    }

    internal fun awaitPrepared() {
        val deadline = System.nanoTime() + 10_000_000_000L
        while (running() && preparedCard == null && ended.count != 0L && System.nanoTime() < deadline)
            prepared.await(50, TimeUnit.MILLISECONDS)
        if (!running() || preparedCard == null || ended.count == 0L) throw IOException("Native call preparation failed")
    }

    internal fun awaitForwardingReady(): Long = forwarding.awaitReady(10000) {
        running() && !closing.get() && !readerFailed && ended.count != 0L
    }

    /** Hints only. Native capture still independently checks ACTIVE/config.
     * File I/O runs on media setup/release workers, never the SIP reader. */
    internal fun noteCellularActive(bootMs: Long): Boolean {
        require(bootMs > 0 && bootMs <= android.os.SystemClock.elapsedRealtime())
        return publishMediaMarker("cellular-active", "$attempt\nactiveBootMs=$bootMs\n")
    }

    internal fun releaseStartupMedia(): Boolean = publishMediaMarker("media-release", "$attempt\n")

    private fun publishMediaMarker(name: String, contents: String): Boolean {
        check(BuildConfig.ORIGINAL_SIM_STARTUP_BUFFER)
        if (closing.get() || !running()) return false
        val temporary = File(assets, "$name.tmp")
        try {
            val descriptor = Os.open(temporary.absolutePath, OsConstants.O_WRONLY or OsConstants.O_CREAT or
                OsConstants.O_EXCL or OsConstants.O_NOFOLLOW or OsConstants.O_CLOEXEC, 0x180)
            FileOutputStream(descriptor).use { out ->
                out.write(contents.toByteArray(Charsets.US_ASCII)); out.fd.sync()
            }
            synchronized(mediaMarkerLock) {
                if (closing.get() || !running()) return false
                check(!File(assets, name).exists())
                Os.rename(temporary.absolutePath, File(assets, name).absolutePath)
            }
            return true
        } finally { temporary.delete() }
    }

    /** Called only for the matching primary Call's DIALING callback. */
    @Synchronized internal fun authorizeDialRoutes(): Boolean {
        if (!BuildConfig.ORIGINAL_SIM_NATIVE_DIAL_ROUTES || closing.get() || !running()) return false
        val permit = File(assets, "dial-route-permit")
        check(permit.readText(Charsets.US_ASCII) == attempt + "\n")
        val target = File(assets, "dial-route-requested")
        if (target.exists()) return target.readText(Charsets.US_ASCII) == attempt + "\n"
        val temporary = File(assets, "dial-route-requested.tmp")
        try {
            val fd = Os.open(temporary.absolutePath, OsConstants.O_WRONLY or OsConstants.O_CREAT or
                OsConstants.O_EXCL or OsConstants.O_NOFOLLOW or OsConstants.O_CLOEXEC, 0x180)
            FileOutputStream(fd).use { out ->
                out.write((attempt + "\n").toByteArray(Charsets.US_ASCII)); out.fd.sync()
            }
            if (closing.get() || !running()) return false
            Os.rename(temporary.absolutePath, target.absolutePath)
            return true
        } finally { temporary.delete() }
    }

    /** Fast cancellation before closing PCM sockets; no process waits here. */
    fun requestStop() {
        synchronized(mediaMarkerLock) {
            if (!closing.compareAndSet(false, true)) return
        }
        forwarding.cancel()
        try {
            val stop = Os.open(File(assets, "stop").absolutePath,
                OsConstants.O_WRONLY or OsConstants.O_CREAT or OsConstants.O_EXCL or OsConstants.O_NOFOLLOW or OsConstants.O_CLOEXEC, 0x180)
            FileOutputStream(stop).use { it.write(attempt.toByteArray(Charsets.US_ASCII)); it.fd.sync() }
        } catch (error: Exception) {
            Log.e(TAG, "Controller stop marker unavailable: ${error.javaClass.simpleName}")
        }
    }

    /** Called after both audio sockets closed, off the Telecom/main thread. */
    override fun close() {
        if (!closeStarted.compareAndSet(false, true)) return
        requestStop()
        capture.close()
        val terminal = ended.await(8000, TimeUnit.MILLISECONDS)
        // A failed startup may still restore every resource successfully.
        // Preserve its nonzero exit separately from restoration evidence.
        val clean = terminal && restored && !readerFailed
        val result = "attempt=$attempt\ncontroller_terminal=$terminal\ncontroller_exit=$terminalExit\n" +
            "restored=$restored\ncleanup_verified=$clean\nvoice_proven=false\n"
        val evidence = File(context.filesDir, "native-call-result.properties")
        val temporary = File(context.filesDir, "native-call-result.$attempt.tmp")
        FileOutputStream(temporary).use { output ->
            Os.chmod(temporary.absolutePath, 0x180)
            output.write(result.toByteArray(Charsets.US_ASCII));output.fd.sync()
        }
        Os.rename(temporary.absolutePath, evidence.absolutePath)
        FileOutputStream(File(context.filesDir, "native-call-controller.$attempt.jsonl")).use { output ->
            Os.chmod(File(context.filesDir, "native-call-controller.$attempt.jsonl").absolutePath, 0x180)
            val transcript = synchronized(journal) { journal.toString() }
            output.write(transcript.toByteArray(Charsets.US_ASCII));output.fd.sync()
        }
        if (!clean) throw IOException("Native call cleanup unconfirmed; retain ownership and refuse reuse")
        Log.i(TAG, "Native call controller restored original controls and unloaded its module")
    }

    companion object {
        private const val TAG = "NativeCallAudio"
        const val PLAY_SHA = "f8078948cca779bda02e1a1b67067558b98617c4a57c5a6c7633c15189edc181"

        fun prepare(context: Context, running: () -> Boolean, onFailure: () -> Unit): NativeCallAudio {
            val session = launch(context, running, onFailure, false)
            try { session.awaitPrepared(); return session }
            catch (error: Exception) {
                try { session.close() } catch (cleanup: Exception) { error.addSuppressed(cleanup) }
                throw error
            }
        }

        fun warm(context: Context, running: () -> Boolean, onFailure: () -> Unit,
                 prepareOutgoingRoutes: Boolean = false): NativeCallAudio =
            launch(context, running, onFailure, true, prepareOutgoingRoutes)

        private fun launch(context: Context, running: () -> Boolean, onFailure: () -> Unit, warm: Boolean, prepareOutgoingRoutes: Boolean = false): NativeCallAudio {
            check(BuildConfig.ORIGINAL_SIM_NATIVE_SESSION && Process.myUid() == 10145)
            check(running())
            val attempt = UUID.randomUUID().toString().replace("-", "")
            val directory = extractAssets(context, attempt)
            if (prepareOutgoingRoutes) {
                check(warm && BuildConfig.ORIGINAL_SIM_NATIVE_DIAL_ROUTES)
                val temporary = File(directory, "dial-route-permit.tmp")
                FileOutputStream(temporary).use { out ->
                    Os.chmod(temporary.absolutePath, 0x180)
                    out.write((attempt + "\n").toByteArray(Charsets.US_ASCII)); out.fd.sync()
                }
                Os.rename(temporary.absolutePath, File(directory, "dial-route-permit").absolutePath)
            }
            val capture = NativeCapturePipe.live(attempt)
            var session: NativeCallAudio? = null
            try {
                val appStart = File("/proc/self/stat").readText().substringAfterLast(") ").split(' ')[19]
                require(appStart.matches(Regex("[0-9]+")))
                val script = File(directory, "native_call_audio.sh").absolutePath
                val mode = if (warm) "--warm" else "--run"
                val command = "exec /system/bin/sh ${NativePcmRoute.quote(script)} $mode $attempt " +
                    "${Process.myPid()} $appStart ${NativePcmRoute.quote(directory.absolutePath)}"
                val process = ProcessBuilder("su", "--mount-master", "-c", command).redirectErrorStream(true).start()
                process.outputStream.close()
                session = NativeCallAudio(context, attempt, directory, capture, process, running, onFailure)
                return session
            } catch (error: Exception) {
                capture.close()
                try { session?.close() } catch (cleanup: Exception) {
                    Log.e(TAG, "Failed startup recovery unconfirmed", cleanup)
                }
                throw error
            }
        }

        private fun extractAssets(context: Context, attempt: String): File {
            val parent = File(context.filesDir, "native-call-assets")
            if (!parent.exists()) check(parent.mkdir())
            val st = Os.lstat(parent.absolutePath)
            require(OsConstants.S_ISDIR(st.st_mode) && st.st_uid == Process.myUid())
            Os.chmod(parent.absolutePath, 0x1c0)
            val directory = File(parent, attempt)
            check(directory.mkdir())
            Os.chmod(directory.absolutePath, 0x1c0)
            val manifest = context.assets.open("native-call/sha256.txt").bufferedReader().use { it.readText() }
            val expected = setOf("native_call_audio.sh", "original_sim_call.ko", "voice_call_play", "voice_call_capture", "vendor-voip-probe.jar", "voice_route_control", "preparing-call-probe.jar")
            val entries = manifest.lineSequence().filter { it.isNotBlank() }.map { line ->
                val parts = line.split("  ", limit = 2)
                require(parts.size == 2 && parts[0].matches(Regex("[0-9a-f]{64}")) && parts[1] in expected)
                parts[1] to parts[0]
            }.toList()
            require(entries.size == expected.size && entries.map { it.first }.toSet() == expected)
            for ((name, digest) in entries) {
                val target = File(directory, name)
                val descriptor = Os.open(target.absolutePath, OsConstants.O_WRONLY or OsConstants.O_CREAT or
                    OsConstants.O_EXCL or OsConstants.O_NOFOLLOW or OsConstants.O_CLOEXEC, 0x180)
                FileOutputStream(descriptor).use { output ->
                    context.assets.open("native-call/$name").use { it.copyTo(output) };output.fd.sync()
                }
                val hasher = MessageDigest.getInstance("SHA-256")
                FileInputStream(target).use { input ->
                    val buffer = ByteArray(16384)
                    while (true) { val n = input.read(buffer);if (n < 0) break;hasher.update(buffer, 0, n) }
                }
                require(hasher.digest().joinToString("") { "%02x".format(it.toInt() and 255) } == digest)
            }
            return directory
        }
    }
}
