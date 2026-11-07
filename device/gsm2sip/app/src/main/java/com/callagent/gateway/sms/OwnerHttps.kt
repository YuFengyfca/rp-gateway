package com.callagent.gateway.sms

import com.callagent.gateway.sip.TlsServerIdentity
import java.net.Socket
import java.net.InetSocketAddress
import java.net.SocketException
import javax.net.ssl.SNIHostName
import java.security.cert.X509Certificate
import java.security.cert.CertificateException
import javax.net.ssl.SSLSocket
import javax.net.ssl.SSLSocketFactory
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference

/** Fixed owner TLS/HTTP endpoint. Platform chain verification plus the existing
 * exact-SAN verifier run before HTTP or authentication bytes are sent. */
object OwnerHttps {
    data class Response(val status:Int,val body:ByteArray)
    private const val OWNER_HOST="caufo.me"
    private const val OWNER_PORT=443
    private val deadlines=Executors.newSingleThreadScheduledExecutor {task->Thread(task,"owner-https-deadline").apply {isDaemon=true}}
    internal fun readResponse(input:java.io.InputStream):Response {
        val headers=java.io.ByteArrayOutputStream();var matched=0
        val delimiter=byteArrayOf(13,10,13,10)
        while(matched<4) {
            val b=input.read();check(b>=0&&headers.size()<8192){"Invalid owner HTTP framing"};headers.write(b)
            matched=if(b==delimiter[matched].toInt())matched+1 else if(b==13)1 else 0
        }
        val lines=String(headers.toByteArray(),Charsets.US_ASCII).split("\r\n")
        val status=Regex("HTTP/1\\.[01] ([0-9]{3})(?: .*)?").matchEntire(lines[0])?.groupValues?.get(1)?.toInt()?:error("Invalid owner HTTP status")
        val fields=HashMap<String,String>()
        for(line in lines.drop(1).filter {it.isNotEmpty()}) {
            val colon=line.indexOf(':');check(colon>0)
            val key=line.substring(0,colon).lowercase();val value=line.substring(colon+1).trim()
            check(!fields.containsKey(key)){"Duplicate owner HTTP header"};fields[key]=value
        }
        check(!fields.containsKey("transfer-encoding"))
        val size=fields["content-length"]?.takeIf {Regex("[0-9]{1,6}").matches(it)}?.toInt()?:error("Owner HTTP length required")
        check(size in 0..65536)
        val body=ByteArray(size);var offset=0
        while(offset<size){val count=input.read(body,offset,size-offset);check(count>0);offset+=count}
        return Response(status,body)
    }
    class Exchange(private val path:String,private val raw:ByteArray,private val authorization:String):java.io.Closeable {
        private val closed=AtomicBoolean(false)
        private val socket=AtomicReference<Socket?>(null)
        init {
            require(path in setOf("gateway-sync","gateway-incoming"));require(raw.size in 1..65536)
            require(Regex("GatewaySMS xiaomi-gateway:[0-9]{10}:[0-9a-f]{64}").matches(authorization))
        }
        private fun bind(value:Socket) {socket.set(value);if(closed.get()){value.close();error("Owner request cancelled")}}
        override fun close() {closed.set(true);socket.getAndSet(null)?.close()}
        fun execute(phase:(String)->Unit={}):Response {
            check(!closed.get())
            val timeout=deadlines.schedule({runCatching {close()}},20,TimeUnit.SECONDS)
            try {
                fun handshake(sendServerName:Boolean):SSLSocket {
                    phase("connect-tcp")
                    val tcp=Socket();bind(tcp);tcp.connect(InetSocketAddress(OWNER_HOST,OWNER_PORT),8000)
                    val peer=if(sendServerName)OWNER_HOST else tcp.inetAddress.hostAddress
                    val value=(SSLSocketFactory.getDefault() as SSLSocketFactory).createSocket(tcp,peer,OWNER_PORT,true) as SSLSocket
                    bind(value);value.soTimeout=8000
                    value.sslParameters=value.sslParameters.apply {
                        endpointIdentificationAlgorithm=if(sendServerName)"HTTPS" else null
                        serverNames=if(sendServerName)listOf(SNIHostName(OWNER_HOST)) else emptyList()
                    }
                    phase(if(sendServerName)"tls-handshake" else "tls-handshake-no-sni")
                    value.startHandshake();return value
                }
                // A reset during ClientHello happens on the deployed phone's
                // network. Retry once before any HTTP/authentication bytes,
                // preserving platform chain validation and exact expected SAN.
                val tls=try {handshake(true)} catch(error:SocketException) {
                    if(closed.get())throw error
                    runCatching {socket.getAndSet(null)?.close()}
                    handshake(false)
                }
                val certificate=tls.session.peerCertificates.firstOrNull() as? X509Certificate
                if(certificate==null||!TlsServerIdentity.matches(OWNER_HOST,certificate.subjectAlternativeNames))
                    throw CertificateException("Owner TLS certificate identity mismatch")
                check(!closed.get());phase("write-request")
                val header="POST /rp/sms/api/$path HTTP/1.1\r\nHost: $OWNER_HOST\r\nContent-Type: application/json\r\nAuthorization: $authorization\r\nContent-Length: ${raw.size}\r\nConnection: close\r\n\r\n"
                tls.outputStream.write(header.toByteArray(Charsets.US_ASCII));tls.outputStream.write(raw);tls.outputStream.flush()
                phase("read-response")
                return readResponse(java.io.BufferedInputStream(tls.inputStream))
            } finally {timeout.cancel(false);close()}
        }
    }
}
