package com.callagent.gateway.sms

import org.junit.Assert.*
import org.junit.Test

class GatewaySmsUploadTest {
    @Test fun signatureMatchesIndependentPythonFixture() {
        assertEquals("cae7b64d01563c827a9d861439ae7ee94445cb32664a5f9807b1e0af721775d6",
            GatewaySmsUpload.signature("A".repeat(43), 1792919000L, "{\"fixture\":\"hello\"}".toByteArray()))
    }
    @Test fun bodyAndTimestampChangesInvalidateMac() {
        val key = "A".repeat(43)
        val mac = GatewaySmsUpload.signature(key, 1792919000L, byteArrayOf(1))
        assertNotEquals(mac, GatewaySmsUpload.signature(key, 1792919001L, byteArrayOf(1)))
        assertNotEquals(mac, GatewaySmsUpload.signature(key, 1792919000L, byteArrayOf(2)))
    }
    @Test fun malformedKeyCannotUpload() {
        for (key in listOf("short", "A".repeat(42), "A".repeat(42)+"\n")) {
            try { GatewaySmsUpload.signature(key, 1792919000L, byteArrayOf()); fail("Malformed key accepted") }
            catch (expected: IllegalArgumentException) { }
        }
    }
}
