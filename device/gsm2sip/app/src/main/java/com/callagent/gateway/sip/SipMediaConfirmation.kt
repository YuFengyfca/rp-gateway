package com.callagent.gateway.sip

/** RFC3261 initial 2xx ACK identity, independent of later re-INVITEs. */
internal object SipMediaConfirmation {
    fun matchesInitialAck(message: SipMessage, callId: String, localTag: String,
                          remoteTag: String?, inviteCseq: String?): Boolean {
        val invite = inviteCseq?.trim()?.split(Regex("\\s+")) ?: return false
        val ack = message.cseq?.trim()?.split(Regex("\\s+")) ?: return false
        if (invite.size != 2 || invite[1] != "INVITE" || ack.size != 2 || ack[1] != "ACK") return false
        val sequence = invite[0].toLongOrNull() ?: return false
        if (sequence !in 0..2147483647L || ack[0].toLongOrNull() != sequence) return false
        return message.isRequest && message.method == "ACK" && message.callId == callId &&
            message.toTag == localTag && message.fromTag == remoteTag
    }
}
