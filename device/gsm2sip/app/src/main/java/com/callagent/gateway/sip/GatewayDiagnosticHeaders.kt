package com.callagent.gateway.sip

/** Small, read-only status on the already authenticated PBX TLS connection.
 * Never accepts commands, arbitrary field names, identifiers or audio data. */
object GatewayDiagnosticHeaders {
    private val keys = setOf(
        "sdk", "healthAtMs", "elapsedMs", "defaultDialer", "captureGranted",
        "phoneStateGranted", "simAccounts", "state", "audioAtMs", "txPackets",
        "rxPackets", "rxDatagrams", "rxAuthFailures", "rxMalformed", "rxUnexpectedPt", "rxAudioPackets",
        "acceptedFrames", "writeFailures", "head32", "trackUnder",
        "peakRawCapRMS", "peakPlayRMS", "captureSource", "audioState", "routedTo",
        "signalAcceptedFrames", "signalWriteFailures", "playRate", "audioMode",
        "micMuted", "musicMuted", "musicVol", "musicMax", "musicDb100", "voiceVol",
        "telecomMuted", "telecomRoute", "routeAtMs", "captureRate", "routedFrom", "captureSilenced"
    )
    private val token = Regex("[A-Za-z0-9_@.-]{1,64}")

    fun forOptions(
        tls: Boolean, registered: Boolean, request: SipMessage,
        provider: (() -> Map<String, String>)?
    ): Map<String, String> {
        // The project PBX qualifies its gsmgateway endpoint using that
        // endpoint identity, while other Asterisk setups use "asterisk".
        val fromUser = request.from?.let(request::extractUser)
        if (!tls || !registered || !request.isRequest || request.method != "OPTIONS" ||
            fromUser !in setOf("asterisk", "gsmgateway", "xiaomi-gateway") || provider == null) {
            return emptyMap()
        }
        return try {
            provider().toMap().takeIf { encode(it) != null } ?: emptyMap()
        } catch (_: Exception) {
            // A diagnostic failure must never break SIP keepalive or calls.
            emptyMap()
        }
    }

    fun encode(fields: Map<String, String>): String? {
        if (fields.isEmpty() || fields.any { (key, value) -> key !in keys || !token.matches(value) })
            return null
        if (fields["captureSilenced"]?.let { it !in setOf("true", "false", "unknown") } == true)
            return null
        val value = "v=1;" + fields.toSortedMap().entries.joinToString(";") { "${it.key}=${it.value}" }
        return value.takeIf { it.length <= 1024 }
    }
}
