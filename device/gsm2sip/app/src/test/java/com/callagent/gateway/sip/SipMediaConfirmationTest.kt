package com.callagent.gateway.sip

import org.junit.Assert.*
import org.junit.Test

class SipMediaConfirmationTest {
    private fun request(method: String = "ACK", cseq: String = "42 ACK", id: String = "owned",
                        local: String = "local", remote: String = "remote") = SipMessage.parse(
        "$method sip:gateway@example SIP/2.0\r\nVia: SIP/2.0/TLS example;branch=z9hG4bKack\r\n" +
        "From: <sip:asterisk@example>;tag=$remote\r\nTo: <sip:gateway@example>;tag=$local\r\n" +
        "Call-ID: $id\r\nCSeq: $cseq\r\nContent-Length: 0\r\n\r\n")!!

    private fun accepts(message: SipMessage, invite: String? = "42 INVITE") =
        SipMediaConfirmation.matchesInitialAck(message, "owned", "local", "remote", invite)

    @Test fun onlyMatchingInitialDialogAckConfirmsMedia() {
        assertTrue(accepts(request()))
        for (bad in listOf(request(id="other"), request(local="other"), request(remote="other"),
                           request(method="BYE"), request(cseq="43 ACK"), request(cseq="42 INVITE"),
                           request(cseq="42 ack"), request(cseq="-1 ACK"), request(cseq="2147483648 ACK"),
                           request(cseq="42 ACK extra"))) assertFalse(accepts(bad))
    }

    @Test fun missingAndInvalidInitialTransactionNeverConfirms() {
        for (invite in listOf(null, "", "42", "42 UPDATE", "-1 INVITE", "2147483648 INVITE", "42 INVITE extra"))
            assertFalse(accepts(request(), invite))
    }

    @Test fun spacingAndUpperSequenceBoundaryFollowCseqRules() {
        assertTrue(accepts(request(cseq="42\tACK"), "42\tINVITE"))
        assertTrue(accepts(request(cseq="2147483647 ACK"), "2147483647 INVITE"))
    }
}
