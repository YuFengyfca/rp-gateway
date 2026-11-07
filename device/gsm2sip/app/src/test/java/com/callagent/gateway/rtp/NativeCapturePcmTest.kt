package com.callagent.gateway.rtp

import org.junit.Assert.*
import org.junit.Test

class NativeCapturePcmTest {
    @Test fun fixedNonceRejectsExtraCommandsAndReusedConfigurationText() {
        val nonce = "ab".repeat(16)
        assertEquals(nonce, NativeCapturePcm.parseAttempt("attempt=$nonce\n"))
        for (bad in listOf(nonce, "attempt=$nonce", "attempt=$nonce\nextra\n", "attempt=${nonce.uppercase()}\n")) {
            try { NativeCapturePcm.parseAttempt(bad);fail("accepted malformed config") } catch (_: IllegalArgumentException) {}
        }
    }
    @Test fun signedStereoConvertsTwentyMillisecondsWithoutCancellationOrGain() {
        val input = ByteArray(3840)
        for (i in 0 until 960) {
            val value = if (i < 480) -24000 else 24000
            input[i * 4] = value.toByte();input[i * 4 + 1] = (value shr 8).toByte()
            input[i * 4 + 2] = (-value).toByte();input[i * 4 + 3] = ((-value) shr 8).toByte()
        }
        val output = NativeCapturePcm.convert(input)
        assertEquals(640, output.size)
        for (i in 0 until 320) {
            val value = ((output[i * 2 + 1].toInt() shl 8) or (output[i * 2].toInt() and 255)).toShort().toInt()
            assertEquals(if (i < 160) -24000 else 24000, value)
        }
        try { NativeCapturePcm.convert(input.copyOf(3839));fail("accepted partial frame") } catch (_: IllegalArgumentException) {}
    }
}
