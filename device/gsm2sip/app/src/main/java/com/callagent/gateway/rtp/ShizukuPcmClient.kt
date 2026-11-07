package com.callagent.gateway.rtp

import java.io.EOFException
import java.io.IOException
import java.net.InetSocketAddress
import java.net.Socket
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/** Client of the authenticated, package-owned loopback PCM service.
 * Wire: AIRSIMPCM2 capability / AIRSIMREADY, then 8 kHz mono signed PCM16LE.
 * One reader and one writer own a socket. Closing cancels both directions.
 * No audio content is stored or logged. */
internal class ShizukuPcmClient(private val token: String, private val port: Int = 7581) : AutoCloseable {
    private val socket = Socket()
    private val closed = AtomicBoolean(false)
    @Volatile private var writingSince = 0L
    private val watchdog = Executors.newSingleThreadScheduledExecutor { task ->
        Thread(task, "PCM-write-watchdog").apply { isDaemon = true }
    }

    init {
        require(port in 1..65535)
        require(token.matches(Regex("[a-f0-9]{64}")))
        watchdog.scheduleAtFixedRate({
            val since = writingSince
            if (since != 0L && System.nanoTime() - since > 2_500_000_000L) close()
        }, 250, 250, TimeUnit.MILLISECONDS)
    }

    fun connect() {
        check(!closed.get())
        try {
            socket.tcpNoDelay = true
            socket.soTimeout = 2500
            socket.connect(InetSocketAddress("127.0.0.1", port), 2000)
            socket.getOutputStream().write(("AIRSIMPCM2 " + token + "\n").toByteArray(Charsets.US_ASCII))
            val ready = readExactly(11)
            if (!ready.contentEquals("AIRSIMREADY".toByteArray(Charsets.US_ASCII)))
                throw IOException("Invalid local PCM bridge handshake")
            check(!closed.get())
        } catch (error: Exception) {
            close()
            throw error
        }
    }

    fun readFrame(): ByteArray = readExactly(320)

    private fun readExactly(size: Int): ByteArray {
        val bytes = ByteArray(size)
        var offset = 0
        val deadline = System.nanoTime() + 2_500_000_000L
        while (offset < size && !closed.get()) {
            val left = deadline - System.nanoTime()
            if (left <= 0) throw java.net.SocketTimeoutException("Local PCM frame timed out")
            socket.soTimeout = ((left + 999_999L) / 1_000_000L).toInt().coerceAtLeast(1)
            val count = socket.getInputStream().read(bytes, offset, size - offset)
            if (count < 0) throw EOFException("Local PCM bridge ended")
            if (count > 0) offset += count
        }
        if (offset != size) throw IOException("Local PCM bridge cancelled")
        return bytes
    }

    fun writeFrame(pcm: ByteArray) {
        require(pcm.size == 320)
        check(!closed.get())
        writingSince = System.nanoTime()
        try { socket.getOutputStream().write(pcm) }
        finally { writingSince = 0L }
    }

    override fun close() {
        if (closed.compareAndSet(false, true)) {
            try { socket.close() } finally { watchdog.shutdownNow() }
        }
    }

    companion object {
        fun downsample16k(pcm: ByteArray): ByteArray {
            require(pcm.size <= 65536 && pcm.size % 4 == 0)
            return ByteArray(pcm.size / 2).also { output ->
                for (i in 0 until pcm.size / 4) {
                    val a = (pcm[i * 4].toInt() and 255) or (pcm[i * 4 + 1].toInt() shl 8)
                    val b = (pcm[i * 4 + 2].toInt() and 255) or (pcm[i * 4 + 3].toInt() shl 8)
                    val average = (a + b) / 2
                    output[i * 2] = average.toByte()
                    output[i * 2 + 1] = (average shr 8).toByte()
                }
            }
        }
    }
}

/** RTP payloads may end in a short packet or carry several audio periods.
 * Preserve decoded samples across packet boundaries; the hardware wire stays
 * exactly 160 samples per 20 ms. Only a real underflow is padded with silence. */
internal class Pcm8kFrameQueue {
    private val bytes = ByteArray(16384)
    private var head = 0
    private var count = 0
    fun offer(pcm: ByteArray) {
        require(pcm.size % 2 == 0)
        if (pcm.size > bytes.size - count) throw IOException("Local PCM queue exceeds bounded capacity")
        for (i in pcm.indices) bytes[(head + count + i) % bytes.size] = pcm[i]
        count += pcm.size
    }
    fun nextFrame(): ByteArray {
        val output = ByteArray(320)
        val take = minOf(count, output.size)
        for (i in 0 until take) output[i] = bytes[(head + i) % bytes.size]
        head = (head + take) % bytes.size
        count -= take
        return output
    }
}
