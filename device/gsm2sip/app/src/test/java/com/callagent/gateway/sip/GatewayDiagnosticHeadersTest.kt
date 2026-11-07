package com.callagent.gateway.sip

import org.junit.Assert.*
import org.junit.Test

class GatewayDiagnosticHeadersTest {
    @Test fun capturePolicyMustRemainAnExplicitThreeStateValue() {
        for (value in listOf("true", "false", "unknown"))
            assertEquals("v=1;captureSilenced=$value",
                GatewayDiagnosticHeaders.encode(mapOf("captureSilenced" to value)))
        for (value in listOf("0", "1", "True", "unavailable", "caller"))
            assertNull(GatewayDiagnosticHeaders.encode(mapOf("captureSilenced" to value)))
    }

    private fun request(user: String = "asterisk", method: String = "OPTIONS") = SipMessage.parse(
        "$method sip:gateway@example SIP/2.0\r\nVia: SIP/2.0/TLS example;branch=z9hG4bKprobe\r\n" +
        "From: <sip:$user@example>;tag=probe\r\nTo: <sip:gateway@example>\r\n" +
        "Call-ID: probe\r\nCSeq: 1 $method\r\nContent-Length: 0\r\n\r\n"
    )!!

    @Test fun untrustedTransportOrRegistrationNeverReadsDiagnostics() {
        for ((tls, registered) in listOf(false to true, true to false, false to false)) {
            var read = false
            assertTrue(GatewayDiagnosticHeaders.forOptions(tls, registered, request()) {
                read = true; mapOf("state" to "IDLE")
            }.isEmpty())
            assertFalse(read)
        }
    }

    @Test fun clientIdentityOrDifferentMethodNeverReadsDiagnostics() {
        for (req in listOf(request("remote"), request(method = "INVITE"))) {
            assertTrue(GatewayDiagnosticHeaders.forOptions(true, true, req) {
                fail("Untrusted request reached provider"); emptyMap()
            }.isEmpty())
        }
    }

    @Test fun providerFailurePreservesKeepalive() {
        assertTrue(GatewayDiagnosticHeaders.forOptions(true, true, request()) {
            throw IllegalStateException("simulated snapshot failure")
        }.isEmpty())
    }

    @Test fun projectPbxEndpointIdentityIsAcceptedOnlyOnRegisteredTls() {
        assertEquals("IDLE", GatewayDiagnosticHeaders.forOptions(true, true, request("xiaomi-gateway")) {
            mapOf("state" to "IDLE")
        }["state"])
        assertEquals("IDLE", GatewayDiagnosticHeaders.forOptions(true, true, request("gsmgateway")) {
            mapOf("state" to "IDLE")
        }["state"])
        assertTrue(GatewayDiagnosticHeaders.forOptions(false, true, request("gsmgateway")) {
            fail("Plaintext must not read diagnostics"); emptyMap()
        }.isEmpty())
    }

    @Test fun receiveStageCountersRemainNumericMetadataWithoutAudio() {
        val fields=mapOf("rxDatagrams" to "10", "rxAuthFailures" to "2", "rxMalformed" to "1",
            "rxUnexpectedPt" to "3", "rxAudioPackets" to "4")
        val req=request("xiaomi-gateway")
        val baseline=SipMessage.parse(SipBuilder.optionsResponse(req, "xiaomi-gateway", "127.0.0.1", 5061))!!
        val response=SipMessage.parse(SipBuilder.optionsResponse(req, "xiaomi-gateway", "127.0.0.1", 5061, fields))!!
        assertNotNull(response.header("x-original-sim-status"))
        assertEquals(baseline.header("content-length"), response.header("content-length"))
        assertEquals(baseline.body, response.body)
        for (value in listOf("remote", "xiaomi-gateway-other")) {
            assertTrue(GatewayDiagnosticHeaders.forOptions(true,true,request(value)) {
                fail("Untrusted identity must not read counters");fields
            }.isEmpty())
        }
    }

    @Test fun callerNumbersCredentialsAndUnknownFieldsCannotLeak() {
        for (key in listOf("password", "caller", "number", "command"))
            assertNull(GatewayDiagnosticHeaders.encode(mapOf("state" to "IDLE", key to "secret")))
    }

    @Test fun headerInjectionAndOversizeValueAreRejected() {
        for (value in listOf("IDLE\r\nAuthorization: secret", "x".repeat(65), "with spaces", ""))
            assertNull(GatewayDiagnosticHeaders.encode(mapOf("state" to value)))
    }

    @Test fun unsignedPlaybackCounterAndSourceAreBoundedTokens() {
        assertEquals("v=1;captureSource=VOICE_DOWNLINK@16k;head32=4294967295",
            GatewayDiagnosticHeaders.encode(mapOf("head32" to "4294967295", "captureSource" to "VOICE_DOWNLINK@16k")))
    }

    @Test fun authorizedSnapshotRoundTripsWithoutChangingOptionsBody() {
        val req = request()
        val fields = GatewayDiagnosticHeaders.forOptions(true, true, req) { mapOf("state" to "IDLE", "sdk" to "29") }
        val baseline = SipMessage.parse(SipBuilder.optionsResponse(req, "gateway", "127.0.0.1", 5061))!!
        val response = SipMessage.parse(SipBuilder.optionsResponse(req, "gateway", "127.0.0.1", 5061, fields))!!
        assertEquals(200, response.statusCode)
        assertEquals("v=1;sdk=29;state=IDLE", response.header("x-original-sim-status"))
        assertEquals(baseline.body, response.body)
        assertEquals(baseline.header("content-length"), response.header("content-length"))
    }

    @Test fun builderRejectsUnsafeDiagnosticsEvenIfPolicyIsBypassed() {
        val response = SipMessage.parse(SipBuilder.optionsResponse(request(), "gateway", "127.0.0.1", 5061,
            mapOf("password" to "secret")))!!
        assertNull(response.header("x-original-sim-status"))
        assertEquals(200, response.statusCode)
    }
}
