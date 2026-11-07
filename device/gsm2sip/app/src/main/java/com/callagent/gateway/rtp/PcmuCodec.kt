package com.callagent.gateway.rtp

/** G.711 mu-law: 8 kHz mono RTP, signed 16-bit little-endian PCM.
 * The 14-bit quantizer is checked against CPython audioop's Sun/SoX reference
 * for every PCM16 input and every mu-law byte; no predictor state is retained.
 */
internal object PcmuCodec {
    fun encodeSample(sample: Short): Byte {
        val scaled = sample.toInt() shr 2
        val negative = scaled < 0
        val magnitude = (if (negative) -scaled else scaled) + 33
        var segment = 0
        var edge = 63
        while (segment < 8 && magnitude > edge) {
            segment++
            edge = (edge shl 1) or 1
        }
        val packed = if (segment == 8) 127
                     else (segment shl 4) or ((magnitude shr (segment + 1)) and 15)
        return (packed xor if (negative) 127 else 255).toByte()
    }

    fun decodeSample(value: Byte): Short {
        val code = (value.toInt() and 255) xor 255
        val magnitude = (((code and 15) * 8 + 132) shl ((code shr 4) and 7)) - 132
        return (if ((code and 128) != 0) -magnitude else magnitude).toShort()
    }

    private fun sample(pcm: ByteArray, offset: Int): Int =
        ((pcm[offset].toInt() and 255) or (pcm[offset + 1].toInt() shl 8)).toShort().toInt()

    fun encode8k(pcm: ByteArray): ByteArray {
        require(pcm.size % 2 == 0) { "Incomplete PCM16 sample" }
        return ByteArray(pcm.size / 2) { encodeSample(sample(pcm, it * 2).toShort()) }
    }

    /** Same pair-average rate conversion as the gateway's PCMA path. */
    fun encode16k(pcm: ByteArray): ByteArray {
        require(pcm.size % 4 == 0) { "Incomplete 16k sample pair" }
        return ByteArray(pcm.size / 4) {
            encodeSample(((sample(pcm, it * 4) + sample(pcm, it * 4 + 2)) / 2).toShort())
        }
    }

    fun decode8k(encoded: ByteArray): ByteArray {
        val pcm = ByteArray(encoded.size * 2)
        encoded.forEachIndexed { i, value ->
            val decoded = decodeSample(value).toInt()
            pcm[i * 2] = decoded.toByte()
            pcm[i * 2 + 1] = (decoded shr 8).toByte()
        }
        return pcm
    }

    fun silence(frames: Int = 160): ByteArray {
        require(frames in 0..8000)
        return ByteArray(frames) { 0xff.toByte() }
    }
}
