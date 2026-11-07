package com.callagent.gateway.sms
import org.junit.Assert.*
import org.junit.Test
import java.io.ByteArrayInputStream

class OwnerHttpResponseTest {
    private fun decode(raw:String)=OwnerHttps.readResponse(ByteArrayInputStream(raw.toByteArray(Charsets.UTF_8)))
    private fun rejects(raw:String){try{decode(raw);fail("Malformed response accepted")}catch(_:IllegalStateException){}}
    @Test fun utf8BodyUsesBytesRatherThanCharacters(){
        val body="\u6d4b\u8bd5";val size=body.toByteArray(Charsets.UTF_8).size
        val reply=decode("HTTP/1.1 200 OK\r\nContent-Length: $size\r\n\r\n$body")
        assertEquals(200,reply.status);assertEquals(body,String(reply.body,Charsets.UTF_8))
    }
    @Test fun authenticationFailureRemainsFailure(){assertEquals(401,decode("HTTP/1.1 401 Unauthorized\r\nContent-Length: 2\r\n\r\n{}").status)}
    @Test fun duplicateLengthRejected(){rejects("HTTP/1.1 200 OK\r\nContent-Length: 2\r\ncontent-length: 2\r\n\r\n{}");}
    @Test fun chunkedEncodingRejected(){rejects("HTTP/1.1 200 OK\r\nContent-Length: 2\r\nTransfer-Encoding: chunked\r\n\r\n{}");}
    @Test fun truncatedBodyRejected(){rejects("HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\n{}");}
    @Test fun oversizedBodyRejected(){rejects("HTTP/1.1 200 OK\r\nContent-Length: 65537\r\n\r\n");}
    @Test fun oversizedHeadersRejected(){rejects("HTTP/1.1 200 OK\r\nX-Long: "+"x".repeat(8192)+"\r\nContent-Length: 0\r\n\r\n");}
    @Test fun nonHttpStatusRejected(){rejects("SIP/2.0 200 OK\r\nContent-Length: 2\r\n\r\n{}");}
    @Test fun absentLengthRejected(){rejects("HTTP/1.1 200 OK\r\n\r\n{}");}
}
