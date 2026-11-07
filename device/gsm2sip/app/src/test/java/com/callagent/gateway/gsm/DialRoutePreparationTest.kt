package com.callagent.gateway.gsm

import org.junit.Assert.*
import org.junit.Test

class DialRoutePreparationTest {
    @Test fun foreignNumberDoesNotConsumePendingRequest() {
        val gate=DialRoutePreparation { 0L };val call=Any();assertTrue(gate.arm("10010"))
        assertFalse(gate.claim(Any(),"10086"));assertTrue(gate.claim(call,"10010"))
        assertTrue(gate.owns(call));assertFalse(gate.claim(Any(),"10010"))
    }
    @Test fun elapsedRequestCannotClaimAndCanBeRearmed() {
        var clock=1L;val gate=DialRoutePreparation { clock };assertTrue(gate.arm("10010"))
        clock=10001;assertFalse(gate.claim(Any(),"10010"));assertTrue(gate.arm("10010"))
    }
    @Test fun pendingCancellationDoesNotReleaseAnOwnedCall() {
        val gate=DialRoutePreparation { 0L };val call=Any();assertTrue(gate.arm("10010"));assertTrue(gate.claim(call,"10010"))
        gate.cancelPending();gate.release(Any());assertTrue(gate.owns(call));assertFalse(gate.arm("10010"))
        gate.release(call);assertTrue(gate.arm("10010"));gate.cancelPending();assertFalse(gate.claim(Any(),"10010"))
    }
    @Test fun onlyUnambiguousDialStringsAreAccepted() {
        val gate=DialRoutePreparation { 0L }
        for(value in listOf("","10010#","*10010","10010 extra","+","000","tel:10010"))assertFalse(gate.arm(value))
        val call=Any();assertTrue(gate.arm("+8619057485769"));assertTrue(gate.claim(call,"19057485769"))
    }
}
