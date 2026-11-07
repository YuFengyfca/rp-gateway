package com.callagent.gateway.sip

import org.junit.Assert.*
import org.junit.Test

class SipRetryPolicyTest {
    @Test fun completedDialogNeverRetriesEvenWhenByeHasNoErrorStatus() {
        for (status in listOf(0, 200, 408, 486, 500, 503, 504, 603)) {
            assertFalse("answered dialog status=$status", SipRetryPolicy.mayRetry(status, true))
        }
    }

    @Test fun onlyTransientPreAnswerFailuresCanRetry() {
        for (status in listOf(0, 408, 500, 503, 504)) {
            assertTrue("transient status=$status", SipRetryPolicy.mayRetry(status, false))
        }
        for (status in listOf(-1, 100, 180, 200, 400, 401, 403, 404, 480, 486, 488, 603)) {
            assertFalse("non-transient status=$status", SipRetryPolicy.mayRetry(status, false))
        }
    }
}
