package com.callagent.gateway.rtp

import java.io.ByteArrayOutputStream
import java.io.IOException
import org.junit.Assert.*
import org.junit.Test

/** Actual route/framer/result logic with nonblocking fake transport only.
 * No su, Android file descriptors, native helper, phone or audio device.
 */
class NativePcmRouteTest {
    private val attempt = "0123456789abcdef0123456789abcdef"
    private val hash = "a".repeat(64)
    private fun config(card: String = "1", nonce: String = attempt, sha: String = hash, frames: String = "1600") =
        "card=$card\nattempt=$nonce\nhelper_sha256=$sha\nframes=$frames\n"

    private fun rejects(body: () -> Unit) {
        try { body(); fail("Invalid input accepted") } catch (_: IllegalArgumentException) {}
    }

    @Test fun callProfileIsExplicitAndStreamsBeyondTheDiagnosticLimit() {
        val text=config(frames="480000")+"profile=call-session\n"
        rejects { NativePcmRoute.parse(text) }
        val route=NativePcmRoute.parse(text,allowCallSession=true)
        assertTrue(route.callSession);assertEquals(480000,route.frames)
        rejects { NativePcmRoute.parse(text.replace("call-session","other"),allowCallSession=true) }
        rejects { NativePcmFramer(480000,{_,_,n->n},{true}) }
        var bytes=0
        val framer=NativePcmFramer(480000,{_,_,n->bytes+=n;n},{true},callSession=true)
        repeat(1500){framer.offer(ByteArray(640))}
        assertTrue(framer.complete);assertEquals(960000,bytes)
        val stopped=NativePcmFramer(480000,{_,_,n->n},{true},callSession=true)
        stopped.offer(ByteArray(640));stopped.cancel()
        try {stopped.offer(ByteArray(640));fail("Cancelled session accepted PCM")} catch (_: IOException) {}
        assertEquals(640,stopped.acceptedBytes)
    }

    @Test fun incomingNativeRouteRequiresItsExplicitCallerAndCannotUseServiceConfig() {
        val route = NativePcmRoute.parse(config() + "incoming_caller=19057485769\n")
        for (caller in listOf("19057485769", "+8619057485769", "8619057485769"))
            assertEquals(attempt, route.incomingAttempt(caller))
        for (caller in listOf(null, "", "10010", "19057485768", "19057485769 ", "19057485769;id"))
            rejects { route.incomingAttempt(caller) }
        rejects { NativePcmRoute.parse(config()).incomingAttempt("19057485769") }
        for (caller in listOf("10010", "", "+8619057485769", "19057485768"))
            rejects { NativePcmRoute.parse(config() + "incoming_caller=$caller\n") }
    }

    @Test fun nativeStartupWaitsForAnActualPacketWithoutProducingPlc() {
        var clock = 0L
        var polls = 0
        val packet = byteArrayOf(1, 2)
        val input = NativePcmPacketSource({ ms ->
            assertEquals(20L, ms)
            clock += ms * 1_000_000L
            if (++polls == 21) packet else null
        }, { true }, { clock })
        assertSame(packet, input.next())
        assertEquals(21, polls)
        assertEquals(420_000_000L, clock)
    }

    @Test fun missingNativePacketsKeepTwentyMillisecondAudioCadence() {
        var clock = 0L
        var first = true
        val input = NativePcmPacketSource({ ms ->
            if (first) { first = false; byteArrayOf(1) }
            else { clock += ms * 1_000_000L; null }
        }, { true }, { clock })
        assertNotNull(input.next())
        repeat(50) { assertNull(input.next()) }
        // Fifty 320-frame PLC periods are one second, not 1.5 seconds.
        assertEquals(1_000_000_000L, clock)
    }

    @Test fun noRtpCannotStartHardwareWithSilentFallback() {
        var clock = 0L
        var polls = 0
        val input = NativePcmPacketSource({ ms -> polls++; clock += ms * 1_000_000L; null }, { true }, { clock })
        try { input.next(); fail("Missing RTP accepted") } catch (_: IOException) {}
        assertEquals(75, polls)
        assertEquals(1_500_000_000L, clock)
    }

    @Test fun liveBootstrapKeepsBothDirectionsReadyBeforeRtpAndThenUsesRealPackets() {
        var clock = 0L
        var packet: ByteArray? = null
        var running = true
        val input = NativePcmPacketSource({ ms -> clock += ms * 1_000_000L; packet }, { running }, { clock }, liveBootstrap = true)
        repeat(500) { assertNull(input.next()) }
        assertEquals(0L, clock) // The bounded native pipe, not network polling, paces live silence.
        packet = byteArrayOf(7, 8)
        assertSame(packet, input.next())
        packet = null
        assertNull(input.next())
        running = false
        try { input.next(); fail("Cancelled bootstrap continued") } catch (_: InterruptedException) {}
    }

    @Test fun nativePacketWaitStopsOnCancellationEvenIfPacketArrives() {
        var running = true
        var polls = 0
        val input = NativePcmPacketSource({ _ -> polls++; running = false; byteArrayOf(1) }, { running }, { 0L })
        try { input.next(); fail("Cancelled packet delivered") } catch (_: InterruptedException) {}
        try { input.next(); fail("Cancelled input restarted") } catch (_: InterruptedException) {}
        assertEquals(1, polls)
    }

    @Test fun serviceAttemptRequiresOneCanonicalUuidAndTheFixedServiceNumber() {
        val token = "a1b2c3d4-1111-4222-8333-0123456789ab"
        assertEquals("a1b2c3d41111422283330123456789ab", NativePcmRoute.serviceAttempt(token, "10010"))
        listOf(null, "", token.uppercase(), "$token,$token", "$token\n", token.replace("4222", "2222"))
            .forEach { bad -> rejects { NativePcmRoute.serviceAttempt(bad, "10010") } }
    }

    @Test fun otherCallsCannotUseTheNativeServiceAttempt() {
        val token = "a1b2c3d4-1111-4222-8333-0123456789ab"
        listOf(null, "", "+8610010", "10010 ", "19057485769", "remote")
            .forEach { bad -> rejects { NativePcmRoute.serviceAttempt(token, bad) } }
    }

    @Test fun routeFieldsAreBoundedAndNoShellCodeCanEnter() {
        val route = NativePcmRoute.parse(config())
        assertEquals(1, route.card)
        assertEquals(1600, route.frames)
        assertEquals("/data/local/tmp/original-sim-native-pcm/$attempt/voice_pcm_play", route.helperPath)
        listOf("0", "32", "-1", "word", "999999999999").forEach { card -> rejects { NativePcmRoute.parse(config(card = card)) } }
        listOf("0", "319", "321", "80001", "-320", "999999999999").forEach { frames -> rejects { NativePcmRoute.parse(config(frames = frames)) } }
        listOf("", "A".repeat(32), "$attempt;id", "../$attempt").forEach { nonce -> rejects { NativePcmRoute.parse(config(nonce = nonce)) } }
        listOf("", "a".repeat(63), "g".repeat(64)).forEach { sha -> rejects { NativePcmRoute.parse(config(sha = sha)) } }
        assertEquals(80000, NativePcmRoute.parse(config(frames = "80000")).frames)
    }

    @Test fun routeRequiresExactUniqueSchemaAndBoundedAscii() {
        listOf(config() + "frames=1600\n", config() + "extra=yes\n", config().replace("card=1\n", ""),
            config() + "x".repeat(1025), config() + "\u00e9", config() + "\u0000")
            .forEach { text -> rejects { NativePcmRoute.parse(text) } }
        assertEquals(1, NativePcmRoute.parse(config().replace("\n", "\r\n")).card)
    }

    @Test fun shellQuotingIsLiteralAndCommandHasOnlyOneSocketInvocation() {
        val value = "/tmp/space ' quoted \$(echo unsafe) `echo unsafe`"
        val process = ProcessBuilder("/bin/sh", "-c", "printf '%s' ${NativePcmRoute.quote(value)}").start()
        assertEquals(value, process.inputStream.bufferedReader().readText())
        assertEquals(0, process.waitFor())
        val command = NativePcmRoute.parse(config()).command(10145)
        val syntax = ProcessBuilder("/bin/sh", "-n").start()
        syntax.outputStream.bufferedWriter().use { it.write(command) }
        assertEquals(0, syntax.waitFor())
        assertEquals(1, Regex(" --socket ").findAll(command).count())
        assertEquals("original-sim-pcm-$attempt", NativePcmRoute.parse(config()).socketName)
        rejects { NativePcmRoute.parse(config()).command(0) }
        assertFalse(command.contains("insmod"))
        assertFalse(command.contains("rmmod"))
    }

    @Test fun packetBoundariesAndReusedCallerBuffersPreserveAllPcm() {
        val out = ByteArrayOutputStream()
        val framer = NativePcmFramer(640, { b, off, count -> out.write(b, off, count); count }, { true })
        val first = ByteArray(320) { (it * 7).toByte() }
        val saved = first.copyOf()
        assertTrue(framer.offer(first))
        first.fill(0)
        assertEquals(0, out.size())
        val next = ByteArray(960) { (it * 11).toByte() }
        assertFalse(framer.offer(next))
        assertArrayEquals(saved + next, out.toByteArray())
        assertTrue(framer.complete)
    }

    @Test fun partialPipeWritesAndBackpressureDoNotReplayBytes() {
        val out = ByteArrayOutputStream()
        var clock = 0L
        var calls = 0
        val input = ByteArray(640) { it.toByte() }
        val framer = NativePcmFramer(320, { b, off, count ->
            calls++
            if (calls % 3 == 1) 0 else minOf(count, 17).also { out.write(b, off, it) }
        }, { true }, { clock }, { clock += 1_000_000 })
        assertFalse(framer.offer(input))
        assertArrayEquals(input, out.toByteArray())
        assertEquals(640, framer.acceptedBytes)
    }

    @Test fun finiteBudgetDoesNotForwardTailOrRestart() {
        val out = ByteArrayOutputStream()
        val framer = NativePcmFramer(320, { b, off, count -> out.write(b, off, count); count }, { true })
        val input = ByteArray(1280) { it.toByte() }
        assertFalse(framer.offer(input))
        assertArrayEquals(input.copyOfRange(0, 640), out.toByteArray())
        assertFalse(framer.offer(input))
        assertEquals(640, out.size())
    }

    @Test fun timeoutPoisonsWriterAndDoesNotPadBufferedTail() {
        var clock = 0L
        var writes = 0
        val framer = NativePcmFramer(640, { _, _, _ -> writes++; 0 }, { true }, { clock }, { clock += 1_000_000 })
        assertTrue(framer.offer(ByteArray(320)))
        assertEquals(0, writes)
        try { framer.offer(ByteArray(320)); fail("Timeout ignored") } catch (_: IOException) {}
        assertEquals(PlaybackWriter.Status.TIMED_OUT, framer.failure)
        assertEquals(0, framer.acceptedBytes)
        val old = writes
        try { framer.offer(ByteArray(640)); fail("Failed writer replayed") } catch (_: IllegalStateException) {}
        assertEquals(old, writes)
    }

    @Test fun partialFailureKeepsAcceptanceSeparateFromSuccessfulFrames() {
        var calls = 0
        val framer = NativePcmFramer(320, { _, _, _ -> if (++calls == 1) 17 else -32 }, { true })
        try { framer.offer(ByteArray(640)); fail("Write error ignored") } catch (_: IOException) {}
        assertEquals(17, framer.acceptedBytes)
        assertEquals(PlaybackWriter.Status.WRITE_ERROR, framer.failure)
        assertFalse(framer.complete)
    }

    @Test fun callbackExceptionAndOversizedResultAreNotRetryable() {
        val throwing = NativePcmFramer(320, { _, _, _ -> throw IOException("fixture") }, { true })
        try { throwing.offer(ByteArray(640)); fail("Exception ignored") } catch (_: IOException) {}
        assertEquals(PlaybackWriter.Status.WRITE_ERROR, throwing.failure)
        val invalid = NativePcmFramer(320, { _, _, count -> count + 1 }, { true })
        try { invalid.offer(ByteArray(640)); fail("Invalid result ignored") } catch (_: IOException) {}
        assertEquals(0, invalid.acceptedBytes)
        assertEquals(PlaybackWriter.Status.INVALID_RESULT, invalid.failure)
    }

    @Test fun cancellationStopsBeforeAnyWrite() {
        var writes = 0
        val framer = NativePcmFramer(320, { _, _, count -> writes++; count }, { true })
        framer.cancel()
        try { framer.offer(ByteArray(640)); fail("Cancellation ignored") } catch (_: IOException) {}
        assertEquals(0, writes)
        assertEquals(PlaybackWriter.Status.CANCELLED, framer.failure)
    }

    @Test fun incompleteSamplesAndUnboundedPacketAreRejected() {
        val framer = NativePcmFramer(320, { _, _, count -> count }, { true })
        rejects { framer.offer(ByteArray(1)) }
        rejects { framer.offer(ByteArray(16386)) }
        assertEquals(0, framer.acceptedBytes)
    }

    @Test fun successfulNativeResultNeedsEveryProofField() {
        val text = """{"error":0,"executed":true,"accepted_frames":1600,"drained":true,"elapsed_ms":100,"cleanup_error":0}"""
        assertTrue(NativePcmResult.parse(text).passed(1600))
        assertFalse(NativePcmResult.parse(text).passed(320))
        listOf(text.replace("\"error\":0", "\"error\":-5"), text.replace("\"executed\":true", "\"executed\":false"),
            text.replace("\"drained\":true", "\"drained\":false"), text.replace("\"cleanup_error\":0", "\"cleanup_error\":-5"))
            .forEach { result -> assertFalse(NativePcmResult.parse(result).passed(1600)) }
    }

    @Test fun ambiguousMalformedOrUnboundedHelperOutputCannotPass() {
        val text = """{"error":0,"executed":true,"accepted_frames":1600,"drained":true,"elapsed_ms":100,"cleanup_error":0}"""
        listOf("", "$text\n$text", "prefix\n$text", "x".repeat(8193), text.replace("1600", "9999999999999999"),
            text.replace("\"drained\":true", "\"drained\":1"), text.replace("\"cleanup_error\":0", "\"extra\":0"))
            .forEach { result -> rejects { NativePcmResult.parse(result) } }
    }
}
