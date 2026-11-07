package com.callagent.gateway.rtp

import java.io.IOException
import java.util.concurrent.atomic.AtomicBoolean

/** One nonce-owned native endpoint. Diagnostics are file-provisioned; live
 * call routes are constructed by the phone-local NativeCallAudio owner. */
internal data class NativePcmRoute(val card: Int, val attempt: String, val helperSha256: String, val frames: Int,
    val incomingCaller: String? = null, val callSession: Boolean = false) {
    init {
        require(card in 1..31)
        require(attempt.matches(Regex("[a-f0-9]{32}")))
        require(helperSha256.matches(Regex("[a-f0-9]{64}")))
        require(frames in 320..(if (callSession) MAX_SESSION_FRAMES else 80000) && frames % 320 == 0)
        require(incomingCaller == null || incomingCaller == "19057485769")
    }

    val helperPath: String get() = "/data/local/tmp/original-sim-native-pcm/$attempt/voice_pcm_play"
    val socketName: String get() = "original-sim-pcm-$attempt"

    fun incomingAttempt(caller: String?): String {
        val expected = requireNotNull(incomingCaller)
        require(caller == expected || caller == "+86$expected" || caller == "86$expected")
        return attempt
    }

    fun command(uid: Int): String {
        require(uid >= 10000)
        return "set -eu; [ \"\$(sha256sum ${quote(helperPath)} | cut -d ' ' -f 1)\" = ${quote(helperSha256)} ]; " +
            "exec ${quote(helperPath)} --socket $card $attempt $frames $uid"
    }

    companion object {
        const val MAX_SESSION_FRAMES = 16000 * 7200
        /** This diagnostic is only for the server's single-use 10010 route. */
        fun serviceAttempt(header: String?, destination: String?): String {
            require(destination == "10010")
            require(header != null && header.matches(Regex("[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}")))
            return header.replace("-", "")
        }

        fun quote(value: String): String = "'" + value.replace("'", "'\\''") + "'"

        fun parse(text: String, allowCallSession: Boolean = false): NativePcmRoute {
            require(text.length <= 1024 && text.all { it.code in 9..126 })
            val fields = linkedMapOf<String, String>()
            text.lineSequence().filter { it.isNotBlank() }.forEach { line ->
                val parts = line.trim().split('=', limit = 2)
                require(parts.size == 2 && parts[0] !in fields)
                fields[parts[0]] = parts[1]
            }
            val required = setOf("card", "attempt", "helper_sha256", "frames")
            val callSession = fields["profile"] == "call-session"
            require(fields["profile"] == null || (allowCallSession && callSession))
            val selected = if (callSession) required + "profile" else required
            require(fields.keys == selected || fields.keys == selected + "incoming_caller")
            return NativePcmRoute(requireNotNull(fields["card"]?.toIntOrNull()), fields.getValue("attempt"),
                fields.getValue("helper_sha256"), requireNotNull(fields["frames"]?.toIntOrNull()), fields["incoming_caller"], callSession)
        }
    }
}

/** Finite diagnostics require actual RTP before producing underflow.
 * Live calls may bootstrap with local silence after cellular ACTIVE and owned
 * capture. This keeps both directions ready while browser ICE/DTLS settles.
 * No unverified network input is accepted; the existing RTP inactivity limit
 * still ends an abandoned live call.
 * After the first packet, one missing period represents 20 ms at 16 kHz,
 * so waiting the generic 30 ms would steadily starve the native DMA buffer.
 * The first-packet budget ends before the helper's two-second input timeout.
 */
internal class NativePcmPacketSource(
    private val poll: (Long) -> ByteArray?,
    private val running: () -> Boolean,
    private val now: () -> Long = System::nanoTime,
    private val liveBootstrap: Boolean = false,
) {
    private val startedAt = now()
    private var received = false

    fun next(): ByteArray? {
        while (running()) {
            // The live native sink supplies hardware backpressure. Waiting
            // another 20 ms on an empty network queue can starve its DMA.
            val waitMs = if (liveBootstrap) 0L else if (received) 20L else {
                val left = 1_500_000_000L - (now() - startedAt)
                if (left <= 0) throw IOException("Native PCM received no RTP input")
                minOf(20L, (left + 999_999L) / 1_000_000L)
            }
            val packet = poll(waitMs)
            if (!running()) throw InterruptedException("Native PCM stopped")
            if (packet != null) {
                received = true
                return packet
            }
            if (received || liveBootstrap) return null
        }
        throw InterruptedException("Native PCM stopped")
    }
}

/** Feed arbitrary complete PCM16 packet lengths to fixed 320-frame periods.
 * Only the pipe acceptance is counted here; it is not hardware progress.
 * One writer thread owns framing. Cancellation can come from any thread.
 */
internal class NativePcmFramer(
    frames: Int,
    private val output: (ByteArray, Int, Int) -> Int,
    private val running: () -> Boolean,
    private val now: () -> Long = System::nanoTime,
    private val pause: () -> Unit = { Thread.sleep(1) },
    callSession: Boolean = false,
) {
    private val limit = frames * 2
    private val period = ByteArray(640)
    private var used = 0
    private val cancelled = AtomicBoolean(false)
    var acceptedBytes: Int = 0; private set
    var failure: PlaybackWriter.Status? = null; private set
    val complete: Boolean get() = acceptedBytes == limit && failure == null

    init { require(frames in 320..(if (callSession) NativePcmRoute.MAX_SESSION_FRAMES else 80000) && frames % 320 == 0) }

    /** False means the explicit diagnostic limit was reached. No padding or
     * extra packet tail is written beyond that limit. A partial failed period
     * poisons this writer, because replay could duplicate already accepted PCM.
     */
    fun offer(pcm: ByteArray): Boolean {
        check(failure == null) { "Native PCM writer failed; do not replay" }
        require(pcm.size <= 16384 && pcm.size % 2 == 0)
        var offset = 0
        while (offset < pcm.size && !complete) {
            if (cancelled.get() || !running()) {
                failure = PlaybackWriter.Status.CANCELLED
                throw IOException("Native PCM cancelled")
            }
            val count = minOf(period.size - used, pcm.size - offset)
            pcm.copyInto(period, used, offset, offset + count)
            used += count
            offset += count
            if (used == period.size) {
                val result = try {
                    PlaybackWriter.write(period.size, 120,
                        running = { !cancelled.get() && running() },
                        output = { start, size -> output(period, start, size) },
                        accepted = { acceptedBytes += it }, now = now, pause = pause)
                } catch (error: Exception) {
                    failure = PlaybackWriter.Status.WRITE_ERROR
                    throw IOException("Native PCM pipe exception", error)
                }
                if (result.status != PlaybackWriter.Status.COMPLETE) {
                    failure = result.status
                    throw IOException("Native PCM pipe ${result.status}")
                }
                period.fill(0)
                used = 0
            }
        }
        return !complete
    }

    fun cancel() { cancelled.set(true) }
    /** Call only after the writer stopped; do not race clearing with offer. */
    fun clear() { period.fill(0); used = 0 }
}

internal data class NativePcmResult(
    val error: Int, val executed: Boolean, val acceptedFrames: Int,
    val drained: Boolean, val elapsedMs: Long, val cleanupError: Int,
) {
    fun passed(expected: Int): Boolean = error == 0 && executed && acceptedFrames == expected && drained && cleanupError == 0

    companion object {
        private val pattern = Regex("""\{"error":(-?\d+),"executed":(true|false),"accepted_frames":(\d+),"drained":(true|false),"elapsed_ms":(\d+),"cleanup_error":(-?\d+)\}""")
        fun parse(text: String): NativePcmResult {
            require(text.length <= 8192)
            val lines = text.lineSequence().filter { it.isNotBlank() }.toList()
            require(lines.size == 1)
            val fields = requireNotNull(pattern.matchEntire(lines.single())).groupValues
            return NativePcmResult(fields[1].toInt(), fields[2].toBooleanStrict(), fields[3].toInt(),
                fields[4].toBooleanStrict(), fields[5].toLong(), fields[6].toInt())
        }
    }
}
