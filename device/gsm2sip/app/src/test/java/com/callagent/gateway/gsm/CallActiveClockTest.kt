package com.callagent.gateway.gsm
import org.junit.Assert.*
import org.junit.Test

class CallActiveClockTest {
    @Test fun preservesFirstActiveTimeAndIgnoresOldOwnerCleanup() {
        val clock=CallActiveClock<Any>();val first=Any();val second=Any()
        assertEquals(0L,clock.get(first))
        clock.note(first,100);clock.note(first,200)
        assertEquals(100L,clock.get(first));assertEquals(0L,clock.get(second))
        clock.note(second,300);clock.clear(first)
        assertEquals(0L,clock.get(first));assertEquals(300L,clock.get(second))
        clock.clear(second);assertEquals(0L,clock.get(second))
        clock.note(second,400);assertEquals(400L,clock.get(second))
    }
    @Test(expected=IllegalArgumentException::class) fun rejectsUnknownTime() {
        CallActiveClock<Any>().note(Any(),0)
    }
}
