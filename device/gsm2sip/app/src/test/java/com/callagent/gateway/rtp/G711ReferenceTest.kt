package com.callagent.gateway.rtp

import java.security.MessageDigest
import org.junit.Assert.*
import org.junit.Test

/** Independent fixed oracle: CPython 3.12 audioop's Sun/SoX G.711 conversion.
 * All 65536 PCM16 samples in signed ascending order, and all 256 code bytes.
 * https://github.com/python/cpython/blob/v3.12.7/Modules/audioop.c
 * Golden hashes generated using the bundled Python 3.12 runtime and matched
 * separately to the compiled pinned C reference, not this implementation.
 * These synthetic inputs use no phone/audio/network devices.
 */
class G711ReferenceTest {
    private fun sha(data: ByteArray) = MessageDigest.getInstance("SHA-256")
        .digest(data).joinToString("") { "%02x".format(it.toInt() and 255) }

    private fun linear() = ByteArray(65536 * 2).also { data ->
        for (i in 0 until 65536) {
            val sample = i - 32768
            data[i * 2] = sample.toByte()
            data[i * 2 + 1] = (sample shr 8).toByte()
        }
    }

    @Test fun muLawEncoderMatchesEveryPcm16Input() {
        assertEquals("81d633c9e6972a18c74a58720b96cb8ca0bdd096d4060b646dd708c3b846019a", sha(PcmuCodec.encode8k(linear())))
    }

    @Test fun muLawDecoderMatchesEveryCode() {
        assertEquals("3dab54339e520bb2c924826e3b72a917a2b612e9fd12fc867500f1d983a75827", sha(PcmuCodec.decode8k(ByteArray(256) { it.toByte() })))
    }

    @Test fun aLawEncoderMatchesEveryPcm16Input() {
        assertEquals("38488f6fd710f4686360edc4d38639f96c491595ef93f8eb8d62d5e07ca6ce7b", sha(PcmaCodec.encode8k(linear())))
    }

    @Test fun aLawDecoderMatchesEveryCode() {
        assertEquals("e04788d110e58ff8c70c93b8480190d973e3b67876b6119abbaec766cc75c174", sha(PcmaCodec.decode8k(ByteArray(256) { it.toByte() })))
    }

    @Test fun quietFramesHaveCorrectCodecAndPcmLevel() {
        val mu = PcmuCodec.silence()
        assertEquals(160, mu.size)
        assertTrue(mu.all { it == 0xff.toByte() })
        assertArrayEquals(ByteArray(320), PcmuCodec.decode8k(mu))
        assertArrayEquals(PcmuCodec.encode8k(ByteArray(320)), mu)
        assertEquals(0xd5, PcmaCodec.encodeSample(0).toInt() and 255)
        assertEquals(8, PcmaCodec.decodeSample(0xd5.toByte()).toInt())
        // This small input previously jumped into a much higher segment.
        assertEquals(0xd4, PcmaCodec.encodeSample(16).toInt() and 255)
    }

    @Test fun rateConversionUsesPairAverageAndHasNoPartialSamples() {
        val input = byteArrayOf(0, 0, 16, 0, 0xff.toByte(), 0x7f, 0, 0x80.toByte())
        val average = byteArrayOf(8, 0, 0, 0)
        assertArrayEquals(PcmuCodec.encode8k(average), PcmuCodec.encode16k(input))
        assertArrayEquals(PcmaCodec.encode8k(average), PcmaCodec.encode(input))
        assertEquals(0, PcmuCodec.encode8k(byteArrayOf()).size)
        assertEquals(0, PcmuCodec.encode16k(byteArrayOf()).size)
        assertEquals(0, PcmaCodec.encode(byteArrayOf()).size)
        listOf<() -> Unit>(
            { PcmuCodec.encode8k(byteArrayOf(0)) },
            { PcmuCodec.encode16k(byteArrayOf(0, 0)) },
            { PcmaCodec.encode8k(byteArrayOf(0)) },
            { PcmaCodec.encode(byteArrayOf(0, 0)) }
        ).forEach { action ->
            try { action(); fail("Incomplete frame accepted") } catch (_: IllegalArgumentException) {}
        }
    }

    @Test fun onlyNegotiatedAudioCanEnterSingleCodecJitterBuffer() {
        for (negotiated in listOf(0, 8, 9)) for (actual in 0..127)
            assertEquals("negotiated=$negotiated actual=$actual", actual == negotiated, RtpPacket.acceptsAudio(actual, negotiated))
        assertFalse(RtpPacket.acceptsAudio(101, 101))
        assertFalse(RtpPacket.acceptsAudio(120, 120))
    }

    @Test fun invalidDatagramLengthIsRejectedWithoutException() {
        val packet = RtpPacket(9, 1, 1, 1, byteArrayOf(1)).encode()
        assertNull(RtpPacket.decode(packet, -1))
        assertNull(RtpPacket.decode(packet, packet.size + 1))
        assertNotNull(RtpPacket.decode(packet))
    }

    @Test fun startupAndKeepaliveUseCodecCorrectQuietPayload() {
        val codec = G722Codec()
        val bytes = java.io.ByteArrayOutputStream()
        repeat(50) { bytes.write(RtpPacket.silencePayload(9) { codec.encodeSilence() }) }
        // Same independent one-second silence reference as G722ReferenceTest.
        assertEquals("9c0b9b2330c2fa6b38a5799a186bfcec138aa6445a5c4dd2d5e44b70897271c7", sha(bytes.toByteArray()))
        assertArrayEquals(ByteArray(160) { 0xff.toByte() }, RtpPacket.silencePayload(0) { error("wrong encoder") })
        assertArrayEquals(ByteArray(160) { 0xd5.toByte() }, RtpPacket.silencePayload(8) { error("wrong encoder") })
        try { RtpPacket.silencePayload(111) { error("wrong encoder") }; fail("Unsupported codec") }
        catch (_: IllegalArgumentException) {}
    }
}
