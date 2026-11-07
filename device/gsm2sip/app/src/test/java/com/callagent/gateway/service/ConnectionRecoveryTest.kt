package com.callagent.gateway.service

import org.junit.Assert.*
import org.junit.Test

class ConnectionRecoveryTest {
    @Test fun auxiliaryColdStartRestoresSavedAutoconnectOnlyWhenIdle() {
        val recovery = ConnectionRecovery()
        assertTrue(recovery.needsSavedConfiguration(false, false, true, true, false, false))
        for (flags in listOf(
            listOf(true, false, true, true, false, false),
            listOf(false, true, true, true, false, false),
            listOf(false, false, false, true, false, false),
            listOf(false, false, true, false, false, false),
            listOf(false, false, true, true, true, false),
            listOf(false, false, true, true, false, true)
        )) assertFalse(recovery.needsSavedConfiguration(flags[0], flags[1], flags[2], flags[3], flags[4], flags[5]))
    }

    @Test fun initialFailureBecomesEligibleWithoutNetworkChange() {
        val recovery = ConnectionRecovery()
        recovery.failed(1000)
        assertFalse(recovery.needsRecovery(false, true, false, false, false, 15999))
        assertTrue(recovery.needsRecovery(false, true, false, false, false, 16000))
    }

    @Test fun failuresRemainLimitedAcrossClientReplacement() {
        val recovery = ConnectionRecovery()
        var now = 0L
        for (delay in listOf(15000L, 30000L, 60000L, 120000L, 240000L, 300000L, 300000L)) {
            recovery.failed(now)
            assertFalse(recovery.allowed(now + delay - 1))
            now += delay
            assertTrue(recovery.allowed(now))
        }
    }

    @Test fun successfulRegistrationOrExplicitRetryResetsDelay() {
        val recovery = ConnectionRecovery()
        recovery.failed(0); recovery.failed(15000)
        recovery.reset()
        assertTrue(recovery.allowed(16000))
        recovery.failed(16000)
        assertFalse(recovery.allowed(30999)); assertTrue(recovery.allowed(31000))
    }

    @Test fun stoppedUnconfiguredInitializingBusyAndLiveClientsAreLeftAlone() {
        val recovery = ConnectionRecovery()
        for (flags in listOf(
            listOf(true, true, false, false, false),
            listOf(false, false, false, false, false),
            listOf(false, true, true, false, false),
            listOf(false, true, false, true, false),
            listOf(false, true, false, false, true)
        )) assertFalse(recovery.needsRecovery(flags[0], flags[1], flags[2], flags[3], flags[4], 100000))
    }
}
