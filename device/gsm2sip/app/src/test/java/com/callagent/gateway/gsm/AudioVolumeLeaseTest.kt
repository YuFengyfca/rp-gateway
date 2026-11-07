package com.callagent.gateway.gsm

import org.junit.Assert.*
import org.junit.Test
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

class AudioVolumeLeaseTest {
    @Test fun originalLevelsSurviveRepeatedEnforcement() {
        val lease = AudioVolumeLease(); val call = Any()
        var levels = AudioVolumeLease.Levels(5, 4)
        assertTrue(lease.capture(call) { levels })
        assertTrue(lease.apply(call, { true }) { levels = AudioVolumeLease.Levels(20, 7) })
        assertTrue(lease.capture(call) { error("must not save altered levels") })
        assertTrue(lease.restore { levels = it })
        assertEquals(AudioVolumeLease.Levels(5, 4), levels)
        assertFalse(lease.restore { error("duplicate restore") })
    }

    @Test fun endedAndPreviousCallsCannotChangeLevels() {
        val lease = AudioVolumeLease(); val first = Any(); val next = Any()
        assertTrue(lease.capture(first) { AudioVolumeLease.Levels(5, 4) })
        assertFalse(lease.apply(first, { false }) { error("ended call") })
        assertTrue(lease.restore {})
        assertFalse(lease.apply(first, { true }) { error("late callback") })
        assertTrue(lease.capture(next) { AudioVolumeLease.Levels(3, 2) })
        assertFalse(lease.capture(first) { error("cross-call capture") })
        assertFalse(lease.apply(first, { true }) { error("old callback") })
        assertTrue(lease.restore { assertEquals(AudioVolumeLease.Levels(3, 2), it) })
    }

    @Test fun failedReadOrRestoreDoesNotLoseOriginalValues() {
        val lease = AudioVolumeLease(); val call = Any()
        try { lease.capture(call) { error("read failed") }; fail() } catch (_: IllegalStateException) {}
        assertTrue(lease.capture(call) { AudioVolumeLease.Levels(5, 4) })
        try { lease.restore { error("write failed") }; fail() } catch (_: IllegalStateException) {}
        assertTrue(lease.restore { assertEquals(AudioVolumeLease.Levels(5, 4), it) })
    }

    @Test fun restoreRunsAfterConcurrentEnforcement() {
        val lease = AudioVolumeLease(); val call = Any()
        var level = 5
        lease.capture(call) { AudioVolumeLease.Levels(level, 4) }
        val entered = CountDownLatch(1); val release = CountDownLatch(1); val ended = CountDownLatch(1)
        val apply = Thread { lease.apply(call, { true }) {
            entered.countDown(); check(release.await(3, TimeUnit.SECONDS)); level = 20
        } }
        apply.start(); assertTrue(entered.await(3, TimeUnit.SECONDS))
        val restore = Thread { lease.restore { level = it.music }; ended.countDown() }
        restore.start(); release.countDown()
        assertTrue(ended.await(3, TimeUnit.SECONDS)); apply.join(1000); restore.join(1000)
        assertEquals(5, level)
        assertFalse(lease.apply(call, { true }) { error("late enforcement") })
    }
}
