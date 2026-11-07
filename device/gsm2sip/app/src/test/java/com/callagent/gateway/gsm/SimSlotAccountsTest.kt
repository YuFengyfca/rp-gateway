package com.callagent.gateway.gsm

import org.junit.Assert.*
import org.junit.Test

class SimSlotAccountsTest {
    private val first="a".repeat(64)
    private val second="b".repeat(64)
    @Test fun slotsStayDistinctWithoutPhoneNumbers() {
        assertEquals(mapOf(1 to first,2 to second),SimSlotAccounts.parse("SIM-SLOTS-1 1000\n2:$second\n1:$first\n",1100))
    }
    @Test fun partialCardSetDoesNotInventSecondSlot() {
        assertNull(SimSlotAccounts.parse("SIM-SLOTS-1 1000\n1:$first",1000)[2])
    }
    @Test fun corruptDuplicateStaleAndFutureSnapshotsRefuse() {
        val invalid=listOf("SIM-SLOTS-1 1000\n1:$first\n1:$second","SIM-SLOTS-1 1000\n1:$first\n2:$first","SIM-SLOTS-1 1000\n0:$first","SIM-SLOTS-1 1000\n2:not-an-account","SIM-SLOTS-1 1000\n1:$first\nnoise","SIM-SLOTS-1 0\n1:$first","SIM-SLOTS-1 3000\n1:$first")
        for(text in invalid)try {SimSlotAccounts.parse(text,2501);fail("Invalid snapshot accepted")}catch(_:IllegalArgumentException){}catch(_:IllegalStateException){}
    }
}
