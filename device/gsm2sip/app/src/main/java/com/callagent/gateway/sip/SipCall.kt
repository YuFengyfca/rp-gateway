package com.callagent.gateway.sip

import com.callagent.gateway.rtp.SrtpCryptoSuite
import com.callagent.gateway.rtp.SrtpKeys

import android.util.Log

/**
 * Represents one SIP call dialog.
 * Tracks dialog state (tags, CSeq, contact) and provides methods to
 * send in-dialog requests (ACK, BYE).
 */
class SipCall(
    val callId: String,
    val direction: Direction,
    private val sipClient: SipClient
) {
    enum class Direction { INBOUND, OUTBOUND }
    enum class State { TRYING, RINGING, ANSWERED, TERMINATED }
    private val finalResponseLock = Any()

    @Volatile var state: State = State.TRYING
        private set

    @Volatile private var initialDialogConfirmed = false
    val mediaConfirmed: Boolean get() = initialDialogConfirmed && state == State.ANSWERED

    /** Sticky dialog history: TERMINATED must not erase an earlier answer. */
    @Volatile var wasAnswered: Boolean = false
        private set

    /** Set when any SIP response is received — stops INVITE retransmission (Timer A) */
    @Volatile var responseReceived = false

    /** Final error status (>= 300) that ended this call, or 0 if none was received
     *  (timeout, transport failure).  Lets the orchestrator tell a deliberate
     *  rejection (486/603...) from a transient failure worth retrying. */
    @Volatile var finalStatus: Int = 0
        private set

    // Dialog identifiers
    var localTag: String = "gw${(100000000..999999999).random()}"
    var remoteTag: String? = null
    var fromHeader: String? = null
    var toHeader: String? = null

    // Remote endpoint
    var remoteContactUri: String? = null
    var remoteContactAddress: Pair<String, Int>? = null

    // CSeq tracking
    var localCseq: Int = 1
    var remoteCseq: Int = 0

    // Auth: prevent re-sending credentials on duplicate/retransmitted 401s.
    // UDP can retransmit the server's 401, causing us to send a SECOND
    // authenticated INVITE (CSeq N+1) which gets 491 (Request Pending)
    // because the server is already processing the first one (CSeq N).
    @Volatile var authHandled = false

    // RTP endpoints
    var localRtpPort: Int = 0
    var remoteRtpPort: Int = 0
    var remoteRtpAddress: String? = null
    var negotiatedPayloadType: Int = 9 // default G.722, updated from SDP
    /** The accepted peer's 8 kHz RFC4733 type; absent when not negotiated. */
    var telephoneEventPt: Int? = null

    // ── SRTP (RFC 3711 / RFC 4568) ──────────────────────
    // Two independent keys, one per direction: ours protects what we send,
    // theirs authenticates what we receive.  Both null means plain RTP.

    /** Our keying material, offered or answered in our own SDP. */
    var localSrtpKeys: SrtpKeys? = null

    /** The peer's, taken from their SDP. */
    var remoteSrtpKeys: SrtpKeys? = null

    /** Crypto tag to answer with -- an answer must echo the accepted tag. */
    var srtpTag: Int = 1

    /** True only when both directions are keyed and the profile is SAVP. */
    val srtpActive: Boolean get() = localSrtpKeys != null && remoteSrtpKeys != null

    /**
     * Take the peer's key out of their SDP, if they offered a suite we can do.
     *
     * A crypto line on a non-SAVP stream is ignored deliberately: the profile
     * decides, and answering plain RTP with encrypted audio produces a call
     * where neither side hears anything and nothing looks wrong.
     */
    fun absorbRemoteSrtp(msg: SipMessage): Boolean {
        if (!msg.sdpIsSavp) return false
        for ((tag, suiteName, inlineValue) in msg.sdpCryptoLines) {
            val suite = SrtpCryptoSuite.byName(suiteName) ?: continue
            val keys = SrtpKeys.fromInline(suite, inlineValue) ?: continue
            remoteSrtpKeys = keys
            srtpTag = tag
            return true
        }
        return false
    }

    // Caller info (for inbound and outbound caller-ID)
    var callerNumber: String? = null
    var callerDisplayName: String? = null
    // Outbound caller-ID (preserved for auth re-INVITE)
    var outboundCallerIdNumber: String? = null
    var outboundCallerIdName: String? = null

    // GSM forward target (for outbound from server)
    var gsmForwardNumber: String? = null
    var gsmSimSlot: Int? = null

    // Original INVITE (for building responses)
    var originalInvite: SipMessage? = null

    var listener: Listener? = null

    interface Listener {
        fun onCallAnswered(call: SipCall)
        fun onCallTerminated(call: SipCall)
        fun onRtpReady(call: SipCall, remoteRtpAddr: String, remoteRtpPort: Int, payloadType: Int)
        /** A key press that arrived as SIP INFO rather than RTP. */
        fun onDtmf(call: SipCall, digit: Char, durationMs: Int) {}
    }

    /** Process incoming SIP message for this dialog */
    fun handleMessage(msg: SipMessage): Boolean {
        // Stop INVITE retransmission as soon as any response arrives
        if (msg.isResponse) responseReceived = true

        when {
            // 200 OK to our INVITE
            msg.isResponse && msg.statusCode == 200 && msg.cseq?.contains("INVITE") == true -> {
                remoteTag = msg.toTag
                toHeader = msg.to
                msg.contactUri?.let { remoteContactUri = it }
                msg.contactAddress?.let { remoteContactAddress = it }
                msg.sdpRtpPort?.let { remoteRtpPort = it }
                msg.sdpAddress?.let { remoteRtpAddress = it }
                val selectedCodec = msg.answerAudioPayloadType(originalInvite?.sdpSupportedAudioPayloadTypes.orEmpty())
                telephoneEventPt = msg.sdpTelephoneEventPt

                // We offered SRTP; this is where we find out whether they took
                // it.  If they did not, our key is dropped so the media path
                // does not try to protect a stream the far end will read as
                // plain RTP -- but it is a downgrade, so it is said out loud
                // rather than logged at debug and forgotten.
                if (localSrtpKeys != null) {
                    if (absorbRemoteSrtp(msg)) {
                        Log.i(TAG, "SRTP negotiated: ${remoteSrtpKeys?.suite?.sdpName}")
                        sipClient.logListener?.invoke("SRTP active (${remoteSrtpKeys?.suite?.sdpName})")
                    } else {
                        localSrtpKeys = null
                        Log.w(TAG, "Peer declined SRTP — media will be unencrypted")
                        sipClient.logListener?.invoke("SRTP declined by server — audio NOT encrypted")
                    }
                }

                // ACK must use the same CSeq as the INVITE being acknowledged
                val ackCseq = msg.cseq?.split(" ")?.firstOrNull()?.toIntOrNull() ?: localCseq
                sendAck(ackCseq)

                // Guard against duplicate 200 OK (Asterisk retransmits until ACK)
                if (state == State.ANSWERED) {
                    Log.i(TAG, "Duplicate 200 OK for call $callId (already answered), ACKed")
                    return true
                }

                if (selectedCodec == null) {
                    // A 2xx INVITE response needs ACK then BYE, never CANCEL.
                    finalStatus = 488
                    state = State.ANSWERED
                    wasAnswered = true
                    Log.w(TAG, "Answer has no audio format from our actual offer")
                    hangup()
                    return true
                }
                negotiatedPayloadType = selectedCodec

                Log.i(TAG, "SDP codec: pt=$negotiatedPayloadType codecs=${msg.sdpCodecs}")
                state = State.ANSWERED
                wasAnswered = true

                // UAC: the final SDP was received and its ACK sent above.
                initialDialogConfirmed = true

                val addr = remoteRtpAddress ?: remoteContactAddress?.first
                Log.i(TAG, "200 OK RTP: addr=$addr port=$remoteRtpPort listener=${listener != null}")
                if (addr != null && remoteRtpPort > 0) {
                    listener?.onRtpReady(this, addr, remoteRtpPort, negotiatedPayloadType)
                } else {
                    Log.w(TAG, "200 OK missing RTP info — addr=$addr port=$remoteRtpPort, cannot bridge")
                    sipClient.logListener?.invoke("200 OK missing RTP: addr=$addr port=$remoteRtpPort")
                }
                listener?.onCallAnswered(this)
                return true
            }

            // 100 Trying
            msg.isResponse && msg.statusCode == 100 -> {
                state = State.TRYING
                return true
            }

            // 180 Ringing
            msg.isResponse && msg.statusCode == 180 -> {
                state = State.RINGING
                remoteTag = msg.toTag
                return true
            }

            // 401/407 Auth required for INVITE
            msg.isResponse && (msg.statusCode == 401 || msg.statusCode == 407) -> {
                if (authHandled) {
                    // UDP retransmission of the original 401 — ignore it.
                    // We already sent an authenticated re-INVITE; sending another
                    // would create a duplicate CSeq that gets 491 (Request Pending).
                    Log.i(TAG, "Ignoring duplicate ${msg.statusCode} — already re-sent with credentials")
                    return true
                }
                val authParams = SipAuth.parseChallenge(msg)
                if (authParams != null) {
                    authHandled = true
                    Log.i(TAG, "INVITE auth challenge, re-sending with credentials")
                    sipClient.resendInviteWithAuth(this, authParams)
                }
                return true
            }

            // Incoming BYE
            msg.isRequest && msg.method == "BYE" -> {
                Log.i(TAG, "Received BYE for call $callId")
                // Send 200 OK to BYE
                sipClient.sendResponse(
                    SipBuilder.ok200(msg, sipClient.username, sipClient.publicIp, sipClient.localPort),
                    remoteContactAddress ?: sipClient.serverAddress
                )
                synchronized(finalResponseLock) { state = State.TERMINATED }
                listener?.onCallTerminated(this)
                return true
            }

            // CANCEL is how Asterisk ends an INVITE that is still ringing.
            // It is different from BYE: acknowledge the CANCEL transaction,
            // then reject the original INVITE with 487 so the UAC can finish
            // its call state machine.  Without this branch the GSM leg kept
            // ringing because the gateway ignored the caller's cancellation.
            msg.isRequest && msg.method == "CANCEL" -> {
                Log.i(TAG, "Received CANCEL for call $callId")
                sipClient.sendResponse(
                    SipBuilder.ok200(msg, sipClient.username, sipClient.publicIp, sipClient.localPort),
                    remoteContactAddress ?: sipClient.serverAddress
                )
                if (state != State.ANSWERED && state != State.TERMINATED) {
                    reject(487, "Request Terminated", localTag)
                }
                return true
            }

            // 183 Session Progress (early media)
            msg.isResponse && msg.statusCode == 183 -> {
                state = State.RINGING
                remoteTag = msg.toTag
                Log.i(TAG, "183 Session Progress for call $callId")
                return true
            }

            // 4xx/5xx/6xx error responses — log and terminate
            msg.isResponse && msg.statusCode != null && msg.statusCode!! >= 300 -> {
                Log.e(TAG, "SIP error ${msg.statusCode} for call $callId (CSeq: ${msg.cseq})")
                // ACK the error response (required by RFC 3261 for INVITE transactions)
                if (msg.cseq?.contains("INVITE") == true) {
                    val ackCseq = msg.cseq?.split(" ")?.firstOrNull()?.toIntOrNull() ?: localCseq
                    val uri = remoteContactUri ?: "sip:${sipClient.serverDomain}:${sipClient.serverPort}"
                    val ack = SipBuilder.ack(
                        uri, null, msg.to, fromHeader,
                        callId, ackCseq,
                        sipClient.username, sipClient.publicIp, sipClient.localPort
                    )
                    sipClient.sendResponse(ack, remoteContactAddress ?: sipClient.serverAddress)
                }
                // Ignore error responses once the dialog is established (200 OK
                // received).  This handles the case where a duplicate INVITE
                // (CSeq N+1, sent because a retransmitted 401 was treated as a
                // new challenge) gets a 491 (Request Pending) AFTER the original
                // INVITE's 200 OK already established the dialog.  Without this
                // guard, the 491 tears down an active call.
                if (state == State.ANSWERED) {
                    Log.i(TAG, "Ignoring ${msg.statusCode} — call already answered (CSeq: ${msg.cseq})")
                    return true
                }
                sipClient.logListener?.invoke("INVITE rejected: ${msg.statusCode} (call $callId)")
                finalStatus = msg.statusCode ?: 0
                synchronized(finalResponseLock) { state = State.TERMINATED }
                listener?.onCallTerminated(this)
                return true
            }

            // ── In-dialog requests from the server ──────────────────
            // None of these used to get an answer.  An unanswered INFO is
            // retransmitted for 32s; an unanswered re-INVITE or UPDATE — a
            // session-timer refresh, typically ~15 minutes in — makes the
            // server tear the call down.  So long calls dropped.

            // DTMF as SIP INFO (application/dtmf-relay or application/dtmf).
            msg.isRequest && msg.method == "INFO" -> {
                sipClient.sendResponse(
                    SipBuilder.ok200(msg, sipClient.username, sipClient.publicIp, sipClient.localPort),
                    remoteContactAddress ?: sipClient.serverAddress
                )
                val digit = com.callagent.gateway.rtp.SipInfoDtmf.parse(msg.contentType, msg.body)
                if (digit != null) {
                    Log.i(TAG, "INFO DTMF '${digit.char}' (${digit.durationMs}ms) for call $callId")
                    listener?.onDtmf(this, digit.char, digit.durationMs)
                } else {
                    Log.d(TAG, "INFO without DTMF for call $callId (${msg.contentType})")
                }
                return true
            }

            // Re-INVITE (session refresh, hold, codec change) on an answered
            // dialog.  A To-tag is what tells it apart from a retransmission of
            // the initial INVITE, which must not be answered from here.
            msg.isRequest && msg.method == "INVITE" && state == State.ANSWERED &&
                msg.to?.contains(";tag=") == true -> {
                answerInDialogOffer(msg, "re-INVITE")
                return true
            }

            // UPDATE (RFC 3311) — session timers again, sometimes with SDP.
            msg.isRequest && msg.method == "UPDATE" -> {
                answerInDialogOffer(msg, "UPDATE")
                return true
            }

            // In-dialog OPTIONS (some servers probe established calls).
            msg.isRequest && msg.method == "OPTIONS" -> {
                sipClient.sendResponse(
                    SipBuilder.ok200(msg, sipClient.username, sipClient.publicIp, sipClient.localPort),
                    remoteContactAddress ?: sipClient.serverAddress
                )
                return true
            }

            // ACK (for our 200 OK)
            msg.isRequest && msg.method == "ACK" -> {
                Log.d(TAG, "Received ACK for call $callId")
                if (direction == Direction.INBOUND && state == State.ANSWERED &&
                    SipMediaConfirmation.matchesInitialAck(msg, callId, localTag, remoteTag,
                        originalInvite?.cseq)) initialDialogConfirmed = true
                return true
            }

            else -> {
                Log.w(TAG, "Unhandled SIP message for call $callId: ${msg.startLine}")
                return false
            }
        }
    }

    /**
     * Answer an in-dialog offer (re-INVITE or UPDATE) with 200 OK.
     *
     * The media session is not renegotiated: the answer repeats our existing
     * port, codec offer and SRTP key, which is what a refresh expects.  If the
     * peer moved its media, that is logged — symmetric RTP keeps sending to
     * the address the first packets came from, so configure the server not to
     * re-route media mid-call (Asterisk: direct_media=no).
     */
    private fun answerInDialogOffer(msg: SipMessage, what: String) {
        val hasSdp = msg.body.contains("m=audio")
        if (hasSdp) {
            if (!msg.keepsAudioMapping(negotiatedPayloadType, telephoneEventPt)) {
                sipClient.sendResponse(SipBuilder.reject(msg, 488, "Not Acceptable Here", localTag),
                    remoteContactAddress ?: sipClient.serverAddress)
                Log.w(TAG, "Rejected $what: active audio/event mapping would change")
                return
            }
            val newAddr = msg.sdpAddress
            val newPort = msg.sdpRtpPort
            if ((newAddr != null && newAddr != remoteRtpAddress) ||
                (newPort != null && newPort != remoteRtpPort)) {
                Log.w(TAG, "$what moves media to $newAddr:$newPort (was " +
                        "$remoteRtpAddress:$remoteRtpPort) — not followed; set direct_media=no")
                sipClient.logListener?.invoke("$what tried to move media — set direct_media=no on the server")
            }
        }
        val ok = SipBuilder.ok200(
            msg, sipClient.username, sipClient.publicIp, sipClient.localPort,
            // A re-INVITE without SDP is a delayed offer: the 200 OK must
            // carry one.  An UPDATE without SDP is answered without.
            localRtpPort = if ((hasSdp || msg.method == "INVITE") && localRtpPort > 0) localRtpPort else null,
            toTag = localTag,
            srtp = if (srtpActive) localSrtpKeys else null,
            srtpTag = srtpTag,
            audioPayloadType = negotiatedPayloadType,
            telephoneEventPayloadType = if (hasSdp) msg.sdpTelephoneEventPt else telephoneEventPt
        )
        sipClient.sendResponse(ok, remoteContactAddress ?: sipClient.serverAddress)
        Log.i(TAG, "Answered $what for call $callId (sdp=$hasSdp)")
    }

    /** Accept an inbound INVITE: send 200 OK with SDP */
    fun accept(localRtpPort: Int): Boolean = synchronized(finalResponseLock) {
        if (state == State.TERMINATED) return@synchronized false
        if (state == State.ANSWERED) return@synchronized true
        this.localRtpPort = localRtpPort
        val invite = originalInvite ?: return@synchronized false
        val toTag = localTag

        // The INVITE's To header has no local tag.  The tag we put into the
        // 200 OK becomes part of the dialog identifier and must also be used
        // on a later BYE.  Keeping the untagged INVITE header here makes
        // Asterisk answer the BYE with 481, leaving the SIP caller up until
        // its own timeout even though the GSM leg already ended.
        toHeader = invite.to?.let { to ->
            if (to.contains(";tag=")) to else "$to;tag=$toTag"
        }

        val ok = SipBuilder.ok200(
            invite, sipClient.username, sipClient.publicIp, sipClient.localPort,
            localRtpPort = localRtpPort, toTag = toTag,
            srtp = localSrtpKeys, srtpTag = srtpTag,
            audioPayloadType = negotiatedPayloadType
        )

        val address = invite.contactAddress ?: sipClient.serverAddress
        sipClient.sendResponse(ok, address)

        state = State.ANSWERED
        wasAnswered = true
        Log.i(TAG, "Sent 200 OK for inbound call $callId (RTP port: $localRtpPort)")
        true
    }

    /** Turn down an inbound INVITE we cannot bridge. */
    fun reject(code: Int, reason: String, toTag: String = localTag) {
        val ended = synchronized(finalResponseLock) {
            // CANCEL may race the deferred 200. Exactly one final INVITE
            // response wins; do not notify while holding the dialog lock.
            if (state == State.TERMINATED || state == State.ANSWERED) return@synchronized false
            val invite = originalInvite ?: return@synchronized false
            val response = SipBuilder.reject(invite, code, reason, toTag)
            sipClient.sendResponse(response, invite.contactAddress ?: sipClient.serverAddress)
            state = State.TERMINATED
            Log.i(TAG, "Rejected inbound call $callId with $code $reason")
            true
        }
        if (ended) listener?.onCallTerminated(this)
    }

    /** Send ACK for a received 200 OK */
    private fun sendAck(cseq: Int) {
        val uri = remoteContactUri ?: return
        val ack = SipBuilder.ack(
            uri, null, toHeader, fromHeader,
            callId, cseq,
            sipClient.username, sipClient.publicIp, sipClient.localPort
        )
        sipClient.sendResponse(ack, remoteContactAddress ?: sipClient.serverAddress)
        Log.d(TAG, "Sent ACK for call $callId (CSeq: $cseq)")
    }

    /**
     * Terminate the call using the SIP method appropriate to its state.
     *
     * Before 200 OK there is no established dialog, so BYE is invalid and
     * Asterisk ignores it while continuing to ring the Ring Group.  CANCEL
     * must reuse the exact INVITE Via branch and CSeq instead.
     */
    fun hangup() {
        val ended = synchronized(finalResponseLock) {
            if (state == State.TERMINATED) return@synchronized false

            if (state != State.ANSWERED) {
                val invite = originalInvite
                val inviteCseq = invite?.cseq
                    ?.split(" ")?.firstOrNull()?.toIntOrNull()
                if (invite != null && invite.via != null && inviteCseq != null) {
                    val cancel = SipBuilder.cancel(
                        invite.requestUri ?: "sip:${sipClient.serverDomain}:${sipClient.serverPort}",
                        invite.via,
                        invite.from ?: fromHeader,
                        invite.to ?: toHeader,
                        callId,
                        inviteCseq,
                        sipClient.username,
                        sipClient.publicIp,
                        sipClient.localPort
                    )
                    sipClient.sendResponse(cancel, remoteContactAddress ?: sipClient.serverAddress)
                    state = State.TERMINATED
                    Log.i(TAG, "Sent CANCEL for early call $callId (CSeq=$inviteCseq)")
                    return@synchronized true
                }
                Log.w(TAG, "Cannot build CANCEL for early call $callId; INVITE headers unavailable")
                state = State.TERMINATED
                return@synchronized true
            }

            val uri = remoteContactUri ?: "sip:${sipClient.serverDomain}:${sipClient.serverPort}"

            // For an INVITE received by the gateway, the gateway is the UAS and
            // must send the in-dialog BYE with the original To header as From and
            // the original From header as To.  Outbound calls use the headers in
            // their stored order.  Using one order for both directions produces
            // a syntactically valid BYE that Asterisk rejects with 481.
            val byeFrom = if (direction == Direction.INBOUND) toHeader else fromHeader
            val byeTo = if (direction == Direction.INBOUND) fromHeader else toHeader

            val bye = SipBuilder.bye(
                uri, byeFrom, byeTo,
                callId, localCseq++,
                sipClient.username, sipClient.publicIp, sipClient.localPort
            )
            sipClient.sendResponse(bye, remoteContactAddress ?: sipClient.serverAddress)
            state = State.TERMINATED
            Log.i(TAG, "Sent BYE for call $callId")
            true
        }
        if (ended) listener?.onCallTerminated(this)
    }

    companion object {
        private const val TAG = "SipCall"
    }
}

/** A post-answer BYE is a completed dialog, even before cellular ACTIVE.
 * Only a transient pre-answer failure may ring the remote client again. */
internal object SipRetryPolicy {
    fun mayRetry(finalStatus: Int, wasAnswered: Boolean): Boolean =
        !wasAnswered && finalStatus in setOf(0, 408, 500, 503, 504)
}
