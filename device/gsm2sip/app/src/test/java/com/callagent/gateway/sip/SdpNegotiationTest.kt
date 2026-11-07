package com.callagent.gateway.sip

import org.junit.Assert.*
import org.junit.Test

/** Exercise actual SDP parse + SIP answer serialization, no sockets/calls.
 * RFC3264 sections 6/7: answer and sender must use mutually offered formats.
 */
class SdpNegotiationTest {
    private fun offer(media: String): SipMessage = requireNotNull(SipMessage.parse(
        "INVITE sip:gateway@example.test SIP/2.0\r\n" +
            "Via: SIP/2.0/TLS 192.0.2.1:5061;branch=z9hG4bKtest\r\n" +
            "From: <sip:remote@example.test>;tag=peer\r\nTo: <sip:gateway@example.test>\r\n" +
            "Call-ID: fixture\r\nCSeq: 1 INVITE\r\nContent-Type: application/sdp\r\n" +
            "Content-Length: ${media.toByteArray().size}\r\n\r\n$media"
    ))

    private fun answer(message: SipMessage, selected: Int? = message.preferredAudioPayloadType()): SipMessage =
        requireNotNull(SipMessage.parse(SipBuilder.ok200(message, "gateway", "192.0.2.2", 5061,
            localRtpPort = 16000, toTag = "ours", audioPayloadType = selected)))

    private fun mode(value: String, body: () -> Unit) {
        val saved = SipBuilder.codecMode
        try { SipBuilder.codecMode = value; body() } finally { SipBuilder.codecMode = saved }
    }

    @Test fun singleOfferedCodecWinsOverEveryGlobalPreference() {
        for (setting in listOf("g722", "g711", "both")) mode(setting) {
            for ((pt, name) in mapOf(0 to "PCMU", 8 to "PCMA", 9 to "G722")) {
                val incoming = offer("v=0\r\nm=audio 17000 RTP/AVP $pt\r\na=rtpmap:$pt $name/8000\r\n")
                assertEquals(pt, incoming.sdpPreferredPayloadType)
                val accepted = answer(incoming)
                assertEquals(setOf(pt), accepted.sdpAudioPayloadTypes)
                assertTrue(accepted.body.contains("a=rtpmap:$pt $name/8000\r\n"))
                assertEquals(accepted.body.toByteArray().size.toString(), accepted.header("content-length"))
            }
        }
    }

    @Test fun multipleOfferAnswersExactlySelectedCodec() {
        val incoming = offer("m=audio 17000 RTP/AVP 0 8 9 101\r\na=rtpmap:101 telephone-event/8000\r\n")
        for ((setting, expected) in mapOf("g722" to 9, "g711" to 8, "both" to 9)) mode(setting) {
            val accepted = answer(incoming)
            assertEquals(setOf(expected, 101), accepted.sdpAudioPayloadTypes)
            assertEquals(setOf(expected), accepted.sdpSupportedAudioPayloadTypes)
        }
    }

    @Test fun pinnedCallSelectionSurvivesChangedGlobalPreference() = mode("g722") {
        val incoming = offer("m=audio 17000 RTP/AVP 0 9\r\n")
        assertEquals(setOf(0), answer(incoming, 0).sdpAudioPayloadTypes)
    }

    @Test fun unsupportedOrAbsentOfferCannotInventACodec() {
        for (media in listOf("", "m=audio 17000 RTP/AVP 111\r\na=rtpmap:111 opus/48000/2\r\n")) {
            val incoming = offer(media)
            assertNull(incoming.preferredAudioPayloadType())
            assertEquals(-1, incoming.sdpPreferredPayloadType)
            try { answer(incoming); fail("Unsupported codec answered") } catch (_: IllegalArgumentException) {}
        }
    }

    @Test fun answerCannotOverrideToUnOfferedCodec() {
        val incoming = offer("m=audio 17000 RTP/AVP 0\r\n")
        try { answer(incoming, 9); fail("Unoffered codec answered") } catch (_: IllegalArgumentException) {}
    }

    @Test fun outboundAnswerIsIntersectedWithActualOriginalOffer() = mode("g711") {
        val remote = offer("m=audio 17000 RTP/AVP 0 9\r\n")
        assertEquals(9, remote.preferredAudioPayloadType(setOf(9)))
        assertNull(remote.preferredAudioPayloadType(setOf(8)))
        assertNull(remote.preferredAudioPayloadType(emptySet()))
    }

    @Test fun outboundAnswerUsesPeerOrderInsteadOfApplyingGlobalOfferPreferenceAgain() = mode("g722") {
        val remote = offer("m=audio 17000 RTP/AVP 8 9 0\r\n")
        assertEquals(8, remote.answerAudioPayloadType(setOf(0, 8, 9)))
        assertEquals(9, remote.answerAudioPayloadType(setOf(9)))
        assertNull(remote.answerAudioPayloadType(emptySet()))
        assertNull(offer("m=audio 0 RTP/AVP 9\r\n").answerAudioPayloadType(setOf(9)))
    }

    @Test fun staticTypesCannotBeRemappedOrDeclaredStereo() {
        for (mapping in listOf("PCMU/8000", "G722/16000", "G722/8000/2")) {
            val incoming = offer("m=audio 17000 RTP/AVP 9\r\na=rtpmap:9 $mapping\r\n")
            assertNull(incoming.preferredAudioPayloadType())
        }
        assertEquals(9, offer("m=audio 17000 RTP/AVP 9\r\na=rtpmap:9 g722/8000/1\r\n").sdpPreferredPayloadType)
    }

    @Test fun conflictingDuplicateMappingsAreRejected() {
        val incoming = offer("m=audio 17000 RTP/AVP 8\r\na=rtpmap:8 PCMA/8000\r\na=rtpmap:8 PCMU/8000\r\n")
        assertNull(incoming.preferredAudioPayloadType())
    }

    @Test fun mappingsAndEventsCannotLeakFromAnotherMediaSection() {
        val incoming = offer("m=audio 17000 RTP/AVP 8\r\nm=video 18000 RTP/AVP 101 9\r\n" +
            "a=rtpmap:101 telephone-event/8000\r\na=rtpmap:8 PCMU/8000\r\n")
        assertEquals(8, incoming.sdpPreferredPayloadType)
        assertNull(incoming.sdpTelephoneEventPt)
        assertEquals(setOf(8), answer(incoming).sdpAudioPayloadTypes)
    }

    @Test fun eventPayloadNumberIsAnsweredAsOffered() {
        val incoming = offer("m=audio 17000 RTP/AVP 0 120\r\na=rtpmap:120 telephone-event/8000\r\n")
        val accepted = answer(incoming)
        assertEquals(120, accepted.sdpTelephoneEventPt)
        assertEquals(setOf(0, 120), accepted.sdpAudioPayloadTypes)
        assertFalse(accepted.body.contains("101"))
    }

    @Test fun absentUnofferedOrWrongClockEventIsNotAdvertised() {
        for (media in listOf(
            "m=audio 17000 RTP/AVP 0\r\na=rtpmap:101 telephone-event/8000\r\n",
            "m=audio 17000 RTP/AVP 0 101\r\na=rtpmap:101 telephone-event/16000\r\n"
        )) assertEquals(setOf(0), answer(offer(media)).sdpAudioPayloadTypes)
    }

    @Test fun whitespaceAndMediaLevelAddressAreRespected() {
        val incoming = offer("v=0\r\nc=IN IP4 192.0.2.1\r\nm=audio\t17000\tRTP/AVP\t0\r\n" +
            "c=IN IP4 192.0.2.3\r\n")
        assertEquals(0, incoming.sdpPreferredPayloadType)
        assertEquals(17000, incoming.sdpRtpPort)
        assertEquals("192.0.2.3", incoming.sdpAddress)
    }

    @Test fun rejectedOrInvalidMediaCannotStartActiveAudio() {
        for (port in listOf("0", "-1", "65536", "unknown"))
            assertNull(offer("m=audio $port RTP/AVP 9\r\n").activeAudioPayloadType())
        assertEquals(9, offer("m=audio 65535 RTP/AVP 9\r\n").activeAudioPayloadType())
    }

    @Test fun inDialogRefreshCannotSilentlyReplaceExistingWorkerMappings() {
        val incoming = offer("m=audio 17000 RTP/AVP 0 120\r\na=rtpmap:120 telephone-event/8000\r\n")
        assertTrue(incoming.keepsAudioMapping(0, 120))
        assertFalse(incoming.keepsAudioMapping(9, 120))
        assertFalse(incoming.keepsAudioMapping(0, 101))
        assertFalse(incoming.keepsAudioMapping(0, null))
        val noEvent = offer("m=audio 17000 RTP/AVP 0\r\n")
        assertTrue(noEvent.keepsAudioMapping(0, null))
        assertFalse(noEvent.keepsAudioMapping(0, 120))
    }
}
