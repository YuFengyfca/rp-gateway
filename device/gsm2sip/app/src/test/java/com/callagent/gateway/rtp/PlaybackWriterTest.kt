package com.callagent.gateway.rtp

import org.junit.Assert.*
import org.junit.Test

class PlaybackWriterTest {
    @Test fun preservesPartialFramesAcrossAnEightyMillisecondHardwarePeriod() {
        fun attempt(timeout: Int): Pair<PlaybackWriter.Result, List<Int>> {
            var time = 0L
            val delivered = mutableListOf<Int>()
            val result = PlaybackWriter.write(640, timeout, { true },
                { offset, remaining ->
                    val count = if (offset == 0) 128 else if (time < 80_000_000L) 0 else remaining
                    delivered.addAll(offset until offset + count)
                    count
                }, {}, now = { time }, pause = { time += 1_000_000L })
            return result to delivered
        }
        val (old, partial) = attempt(30)
        assertEquals(PlaybackWriter.Status.TIMED_OUT, old.status)
        assertEquals(128, partial.size)
        val (fixed, delivered) = attempt(160)
        assertEquals(PlaybackWriter.Status.COMPLETE, fixed.status)
        assertEquals((0 until 640).toList(), delivered) // no duplicate or missing bytes
    }

    @Test fun retainsPartialAcceptanceOnErrorWithoutRetryingAFailedTrack() {
        var writes = 0; var accepted = 0
        val result = PlaybackWriter.write(640, 160, { true },
            { _, _ -> if (++writes == 1) 128 else -6 }, { accepted += it })
        assertEquals(PlaybackWriter.Status.WRITE_ERROR, result.status)
        assertEquals(-6, result.errorCode)
        assertEquals(128, result.acceptedBytes); assertEquals(128, accepted)
        assertEquals(2, writes)
    }

    @Test fun hangupStopsBackpressureRetryWithoutWaitingForTheBudget() {
        var running = true; var writes = 0; var time = 0L
        val result = PlaybackWriter.write(640, 160, { running },
            { _, _ -> writes++; 0 }, {}, now = { time },
            pause = { time += 1_000_000L; running = false })
        assertEquals(PlaybackWriter.Status.CANCELLED, result.status)
        assertEquals(1, writes); assertEquals(1_000_000L, time)
    }

    @Test fun budgetBoundsSlowPartialProgressAndRejectsImpossibleTransferCounts() {
        var time = 0L
        val result = PlaybackWriter.write(640, 30, { true },
            { _, _ -> time += 10_000_000L; 2 }, {}, now = { time })
        assertEquals(PlaybackWriter.Status.TIMED_OUT, result.status)
        assertEquals(6, result.acceptedBytes)
        val invalid = PlaybackWriter.write(640, 30, { true }, { _, _ -> 641 },
            { fail("invalid acceptance must not be counted") })
        assertEquals(PlaybackWriter.Status.INVALID_RESULT, invalid.status)
        assertEquals(0, invalid.acceptedBytes)
    }

    @Test fun interruptionIsPreservedAndDoesNotLeaveTheWriterRunning() {
        try {
            val result = PlaybackWriter.write(640, 160, { true }, { _, _ -> 0 }, {},
                pause = { throw InterruptedException() })
            assertEquals(PlaybackWriter.Status.INTERRUPTED, result.status)
            assertTrue(Thread.currentThread().isInterrupted)
        } finally { Thread.interrupted() }
    }
}
