package com.callagent.gateway.rtp

import android.content.Context
import android.net.LocalServerSocket
import android.net.LocalSocket
import android.os.Process
import android.system.Os
import android.system.OsConstants
import android.system.StructPollfd
import com.callagent.gateway.BuildConfig
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.IOException

/** Only receives one nonce-bound root stream. No audio objects, mixer changes,
 * module loading, dialling or native process launch happen in this class. */
internal class NativeCapturePipe private constructor(val attempt: String) : AutoCloseable {
    private val maximumFrames = if (BuildConfig.ORIGINAL_SIM_NATIVE_SESSION) 48000L * 7200 else 960000L
    private val server = LocalServerSocket("original-sim-capture-$attempt")
    @Volatile private var peer: LocalSocket? = null
    @Volatile private var closed = false
    @Volatile var connected = false
        private set
    private val buffer = ByteArray(NativeCapturePcm.INPUT_BYTES)
    private var bytes = 0
    val terminated: Boolean get() = closed
    var frames = 0L
        private set

    /** Null before connection or after the owned stream ends. */
    fun next(): ByteArray? {
        if (closed) return null
        var socket = peer
        if (socket == null) {
            val poll = StructPollfd().apply { fd = server.fileDescriptor; events = OsConstants.POLLIN.toShort() }
            // The caller sends one20ms keepalive on null. Waiting here too
            // would halve RTP cadence before capture connects.
            Os.poll(arrayOf(poll), 0)
            if (poll.revents.toInt() and OsConstants.POLLIN == 0) return null
            socket = server.accept()
            peer = socket
            require(socket.peerCredentials.uid == 0) { "Capture peer must be root" }
            connected = true
            socket.soTimeout = 1000
        }
        val input = requireNotNull(socket).inputStream
        while (bytes < buffer.size && !closed) {
            val n = input.read(buffer, bytes, buffer.size - bytes)
            if (n < 0) {
                if (bytes != 0) {
                    if (bytes % 4 != 0) throw IOException("Truncated native PCM sample")
                    // The finite capture can finish between RTP packet edges.
                    // Pad only its final fraction; never drop fresh samples.
                    frames += bytes / 4
                    require(frames <= maximumFrames)
                    buffer.fill(0, bytes)
                    bytes = 0
                    val pcm = NativeCapturePcm.convert(buffer)
                    close()
                    return pcm
                }
                close()
                return null
            }
            if (n == 0) throw IOException("Empty native capture read")
            bytes += n
        }
        if (closed) return null
        frames += 960
        require(frames <= maximumFrames) { "Native capture exceeds session limit" }
        bytes = 0
        return NativeCapturePcm.convert(buffer)
    }

    @Synchronized override fun close() {
        if (closed) return
        closed = true
        try { peer?.close() } finally { server.close() }
    }

    companion object {
        fun live(attempt: String): NativeCapturePipe {
            check(BuildConfig.ORIGINAL_SIM_NATIVE_SESSION)
            require(attempt.matches(Regex("[a-f0-9]{32}")))
            return NativeCapturePipe(attempt)
        }
        const val CONFIG = "native-capture-route.properties"
        const val CLAIM = "native-capture-route.claimed"
        fun provisioned(context: Context): NativeCapturePipe? {
            val file = File(context.filesDir, CONFIG)
            try { Os.lstat(file.absolutePath) } catch (e: android.system.ErrnoException) {
                if (e.errno == OsConstants.ENOENT) return null else throw e
            }
            val fd = Os.open(file.absolutePath, OsConstants.O_RDONLY or OsConstants.O_NOFOLLOW or OsConstants.O_CLOEXEC, 0)
            val attempt = FileInputStream(fd).use { input ->
                val stat = Os.fstat(fd)
                require(OsConstants.S_ISREG(stat.st_mode) && stat.st_uid == Process.myUid() && (stat.st_mode and 63) == 0)
                val data = ByteArray(42)
                val length = input.read(data)
                require(length == 41 && input.read() == -1)
                NativeCapturePcm.parseAttempt(String(data, 0, length, Charsets.US_ASCII))
            }
            val claim = Os.open(File(context.filesDir, CLAIM).absolutePath,
                OsConstants.O_WRONLY or OsConstants.O_CREAT or OsConstants.O_EXCL or OsConstants.O_NOFOLLOW or OsConstants.O_CLOEXEC, 0x180)
            FileOutputStream(claim).use { it.write(("attempt=$attempt\n").toByteArray(Charsets.US_ASCII));it.fd.sync() }
            return NativeCapturePipe(attempt)
        }
    }
}
