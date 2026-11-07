package com.callagent.gateway.rtp

/** Preserve short writes across a bounded hardware backpressure interval.
 * The caller supplies a nonblocking write; cancellation is checked on every
 * retry. No Android objects, audio samples, or worker threads are retained. */
internal object PlaybackWriter {
    enum class Status { COMPLETE, TIMED_OUT, CANCELLED, WRITE_ERROR, INVALID_RESULT, INTERRUPTED }
    data class Result(val acceptedBytes: Int, val status: Status, val errorCode: Int? = null)

    fun write(
        size: Int,
        timeoutMs: Int,
        running: () -> Boolean,
        output: (offset: Int, remaining: Int) -> Int,
        accepted: (Int) -> Unit,
        now: () -> Long = System::nanoTime,
        pause: () -> Unit = { Thread.sleep(1) },
    ): Result {
        require(size >= 0 && timeoutMs in 1..250)
        var offset = 0
        val started = now()
        val budget = timeoutMs * 1_000_000L
        while (offset < size) {
            if (!running()) return Result(offset, Status.CANCELLED)
            if (now() - started >= budget) return Result(offset, Status.TIMED_OUT)
            val count = output(offset, size - offset)
            if (count < 0) return Result(offset, Status.WRITE_ERROR, count)
            if (count > size - offset) return Result(offset, Status.INVALID_RESULT, count)
            if (count > 0) {
                offset += count
                accepted(count)
            } else {
                try { pause() } catch (_: InterruptedException) {
                    Thread.currentThread().interrupt()
                    return Result(offset, Status.INTERRUPTED)
                }
            }
        }
        return Result(offset, Status.COMPLETE)
    }
}
