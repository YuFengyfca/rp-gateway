package com.callagent.gateway.rtp

/** Fixed PCM16 transport: 20ms, 48kHz S16LE stereo -> 16kHz mono.
 * Average consecutive left-channel samples rather than summing both channels
 * (which could cancel phase-inverted audio). No gain or silence suppression.
 */
internal object NativeCapturePcm {
    const val INPUT_BYTES = 3840
    fun parseAttempt(text: String): String {
        require(text.matches(Regex("attempt=[a-f0-9]{32}\n")))
        return text.removePrefix("attempt=").trim()
    }
    fun convert(input: ByteArray): ByteArray {
        require(input.size == INPUT_BYTES)
        val output = ByteArray(640)
        for (i in 0 until 320) {
            var sum = 0
            for (j in 0..2) {
                val offset = (i * 3 + j) * 4
                sum += ((input[offset + 1].toInt() shl 8) or (input[offset].toInt() and 255)).toShort().toInt()
            }
            val sample = sum / 3
            output[i * 2] = sample.toByte()
            output[i * 2 + 1] = (sample shr 8).toByte()
        }
        return output
    }
}
