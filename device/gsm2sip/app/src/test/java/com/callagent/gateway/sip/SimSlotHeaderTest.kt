package com.callagent.gateway.sip

import org.junit.Assert.*
import org.junit.Test

class SimSlotHeaderTest {
    @Test fun explicitSlotIsPreserved() {
        for(slot in listOf("1","2"))assertEquals(slot,SipMessage.parse("INVITE sip:10010@example SIP/2.0\r\nX-GSM-SIM: $slot\r\n\r\n")!!.header("x-gsm-sim"))
    }
    @Test fun duplicateHeaderCannotBecomeAValidChoice() {
        val message=SipMessage.parse("INVITE sip:10010@example SIP/2.0\r\nX-GSM-SIM: 1\r\nx-gsm-sim: 2\r\n\r\n")!!
        assertFalse(message.header("x-gsm-sim") in listOf("1","2"))
    }
    @Test fun outgoingAndAuthenticatedInvitesKeepOneSlotHeader() {
        for(slot in listOf(1,2))for(auth in listOf<String?>(null,"Authorization: Digest fixture\r\n")) {
            val text=SipBuilder.invite("sip:remote@example","gateway","example","127.0.0.1",5060,"fixture",1,4000,auth=auth,gsmSimSlot=slot)
            assertEquals(slot.toString(),SipMessage.parse(text)!!.header("x-gsm-sim"))
            assertEquals(1,Regex("X-GSM-SIM:").findAll(text).count())
        }
    }
    @Test(expected=IllegalArgumentException::class) fun builderRejectsInvalidSlot() {
        SipBuilder.invite("sip:remote@example","gateway","example","127.0.0.1",5060,"fixture",1,4000,gsmSimSlot=3)
    }
    @Test fun absenceDoesNotInventChoice() {
        assertNull(SipMessage.parse("INVITE sip:10010@example SIP/2.0\r\n\r\n")!!.header("x-gsm-sim"))
    }
}
