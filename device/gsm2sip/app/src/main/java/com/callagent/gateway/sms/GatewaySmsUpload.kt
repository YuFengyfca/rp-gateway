package com.callagent.gateway.sms

import org.json.JSONObject
import java.net.URL
import java.security.MessageDigest
import javax.crypto.Mac
import javax.crypto.spec.SecretKeySpec
import javax.net.ssl.HttpsURLConnection

/** Owner deployment only. HTTPS + per-handset MAC, then an exact durable
 * receipt. A SIP 202 or a generic HTTP success cannot remove the local SMS. */
object GatewaySmsUpload {
    private const val GATEWAY = "xiaomi-gateway"

    internal fun signature(key: String, timestamp: Long, raw: ByteArray): String {
        require(Regex("[A-Za-z0-9_-]{43,128}").matches(key))
        val digest = MessageDigest.getInstance("SHA-256").digest(raw).joinToString("") { "%02x".format(it.toInt() and 255) }
        val message = "original-card-sms/v1\n$timestamp\n$digest".toByteArray(Charsets.US_ASCII)
        val mac = Mac.getInstance("HmacSHA256")
        mac.init(SecretKeySpec(key.toByteArray(Charsets.US_ASCII), "HmacSHA256"))
        return mac.doFinal(message).joinToString("") { "%02x".format(it.toInt() and 255) }
    }

    internal fun confirmed(raw: String, id: String): Boolean = runCatching {
        val receipt = JSONObject(raw)
        receipt.opt("version") == 1 && receipt.opt("stored") == true &&
            receipt.optString("gateway") == GATEWAY && receipt.optString("id") == id
    }.getOrDefault(false)

    fun upload(sms: PendingSms, key: String): Boolean {
        val raw = JSONObject().apply {
            put("version", 1); put("gateway", GATEWAY); put("id", sms.id)
            put("sender", sms.from); put("text", sms.text); put("receivedAtMs", sms.receivedAt)
            put("parts", if(sms.parts>0)sms.parts else JSONObject.NULL)
            put("simNumber", if (sms.slot in 0..1) sms.slot + 1 else JSONObject.NULL)
        }.toString().toByteArray(Charsets.UTF_8)
        require(raw.size in 1..65536)
        val timestamp = System.currentTimeMillis() / 1000
        val authorization = "GatewaySMS $GATEWAY:$timestamp:${signature(key, timestamp, raw)}"
        return OwnerHttps.Exchange("gateway-incoming",raw,authorization).use { request ->
            val reply=request.execute()
            reply.status==200&&reply.body.size<=4096&&confirmed(String(reply.body,Charsets.UTF_8),sms.id)
        }
    }
}
