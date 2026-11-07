package com.callagent.gateway.gsm

import org.junit.Assert.*
import org.junit.Test

class SubscriptionApiCompatTest {
    @Test fun android10NeverInvokesAbsentMethod() {
        assertNull(SubscriptionApiCompat.lookup(29) { throw AssertionError("API 30 method invoked") })
    }
    @Test fun android11UsesPlatformMapping() {
        assertEquals(7, SubscriptionApiCompat.lookup(30) { 7 })
    }
    @Test fun incompleteVendorApiRefusesMapping() {
        assertNull(SubscriptionApiCompat.lookup(30) { throw NoSuchMethodError("vendor implementation") })
    }
    @Test fun permissionFailureRemainsVisibleToCaller() {
        try {
            SubscriptionApiCompat.lookup(30) { throw SecurityException("denied") }
            fail("permission failure swallowed")
        } catch (_: SecurityException) { }
    }
}
