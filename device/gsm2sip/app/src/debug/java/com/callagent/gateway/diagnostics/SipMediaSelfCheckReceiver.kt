package com.callagent.gateway.diagnostics

import android.app.ActivityManager
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.SystemClock
import android.os.Handler
import android.os.Looper
import android.telecom.Call
import android.telecom.TelecomManager
import com.callagent.gateway.BuildConfig
import com.callagent.gateway.gsm.GsmCallManager
import com.callagent.gateway.service.GatewayService
import com.callagent.gateway.sip.SipCall
import com.callagent.gateway.sip.SipClient
import com.callagent.gateway.rtp.G722Codec
import com.callagent.gateway.rtp.RtpPacket
import com.callagent.gateway.rtp.SrtpContext
import org.json.JSONObject
import java.io.File
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.util.UUID
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.sin
import kotlin.math.sqrt

/** Installed only in debug builds, protected by the system DUMP permission.
 * Synthetic mode uses a server-restricted account without physical audio.
 * Explicit liveCellular10010 mode invokes only the existing fixed10010 dialler
 * flow, retains Call-object ownership and has a50-second deadline. The host
 * must install its isolated no-push PBX route before dispatching that mode.
 * The existing foreground gateway must be alive to own this worker lifetime. */
class SipMediaSelfCheckReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (!BuildConfig.DEBUG || intent.action != ACTION) return
        val app = context.applicationContext
        val activity = app.getSystemService(ActivityManager::class.java)
        android.util.Log.i("SipMediaCheck", "diagnostic broadcast received")
        if (app.getSystemService(TelecomManager::class.java).isInCall) {
            android.util.Log.w("SipMediaCheck", "skipping while cellular call active")
            return
        }
        if (!busy.compareAndSet(false, true)) {
            android.util.Log.w("SipMediaCheck", "already running")
            return
        }
        Thread({
            try { check(app) } catch (error: Throwable) { android.util.Log.e("SipMediaCheck", "diagnostic failed", error) } finally { busy.set(false) }
        }, "isolated-sip-media-check").start()
        // No goAsync timeout: the already running foreground gateway owns
        // this process, and the worker itself is bounded and cancel-aware.
    }

    private fun check(context: Context) {
        val config = File(context.filesDir, "sip-media-check.json")
        val output = File(context.filesDir, "sip-media-check-result.json")
        val result = JSONObject().put("version", 1).put("build", BuildConfig.VERSION_CODE)
            .put("cellularCallsPlaced", 0).put("physicalAudioOpened", false)
            .put("recordingSaved", false).put("startedBootMs", SystemClock.elapsedRealtime())
        var client: SipClient? = null
        var owned: SipCall? = null
        var socket: DatagramSocket? = null
        var timer: Thread? = null
        val finished = AtomicBoolean(false)
        try {
            require(config.isFile && config.length() <= 4096) { "Private check configuration missing" }
            val value = JSONObject(config.readText())
            val attempt = value.getString("attempt")
            require(UUID.fromString(attempt).toString() == attempt)
            result.put("attempt", attempt)
            val username = value.getString("username")
            require(username.matches(Regex("xiaomi-media-[0-9a-f]{8}")))
            val password = value.getString("password")
            require(password.length in 32..128)
            val browserBridge = value.optBoolean("browserBridge", false)
            val rtpDelayMs = value.optInt("rtpStartDelayMs", 0)
            require(rtpDelayMs in 0..6000)
            result.put("browserBridge", browserBridge).put("rtpStartDelayMs",rtpDelayMs)
            val deadline = value.getLong("expiresAt")
            require(deadline > System.currentTimeMillis() && deadline - System.currentTimeMillis() <= 180000)
            require(config.delete()) { "Check configuration already consumed" }
            val telecom = context.getSystemService(TelecomManager::class.java)
            require(!telecom.isInCall) { "Cellular call in progress" }
            if (value.optBoolean("liveCellular10010", false)) {
                result.put("liveCellular10010", true).put("physicalAudioOpened", JSONObject.NULL)
                    .put("productionBackendRequested", true)
                require(GsmCallManager.activeCall == null) { "Existing cellular owner" }
                val main = Handler(Looper.getMainLooper())
                val dispatched = CountDownLatch(1)
                val dispatchFailure = AtomicReference<Throwable>()
                main.post {
                    try {
                        require(GsmCallManager.activeCall == null && !telecom.isInCall)
                        context.startService(Intent(context, GatewayService::class.java).apply {
                            action = GatewayService.ACTION_DIAL
                            putExtra(GatewayService.EXTRA_NUMBER, "10010")
                        })
                    } catch (error: Throwable) { dispatchFailure.set(error) }
                    finally { dispatched.countDown() }
                }
                require(dispatched.await(3, TimeUnit.SECONDS) && dispatchFailure.get() == null) {
                    "Internal dial dispatch failed"
                }
                val until = SystemClock.elapsedRealtime() + 50000
                var gsmOwner: Call? = null
                var active = false
                try {
                    while (SystemClock.elapsedRealtime() < until) {
                        val current = GsmCallManager.activeCall
                        if (gsmOwner == null && current != null) {
                            require(current.details?.handle?.schemeSpecificPart == "10010" &&
                                current.details?.callDirection == Call.Details.DIRECTION_OUTGOING) {
                                "A different cellular call appeared"
                            }
                            gsmOwner = current
                            result.put("cellularCallsPlaced", 1).put("ownedGsmObserved", true)
                        }
                        if (gsmOwner != null) {
                            if (current !== gsmOwner || gsmOwner.state == Call.STATE_DISCONNECTED) break
                            if (gsmOwner.state == Call.STATE_ACTIVE) active = true
                        }
                        SystemClock.sleep(100)
                    }
                    result.put("cellularActiveObserved", active)
                    require(gsmOwner != null && active) { "Owned 10010 call did not become active" }
                    result.put("success", true)
                } finally {
                    val owner = gsmOwner
                    if (owner != null && GsmCallManager.activeCall === owner &&
                        owner.state != Call.STATE_DISCONNECTED) {
                        main.post {
                            if (GsmCallManager.activeCall === owner && owner.state != Call.STATE_DISCONNECTED)
                                GsmCallManager.hangupCall(owner)
                        }
                        result.put("deadlineCleanupRequested", true)
                    }
                }
                return
            }
            val udp = DatagramSocket(0).apply { soTimeout = 300 }
            socket = udp
            val ready = CountDownLatch(1)
            val media = CountDownLatch(1)
            val mediaOffer = AtomicReference<Triple<String, Int, Int>>()
            val failure = AtomicReference<String>()
            val terminated = AtomicBoolean(false)
            val local = DatagramSocket().use { route ->
                route.connect(InetAddress.getByName("8.138.218.226"), 5061)
                route.localAddress.hostAddress ?: error("No local route")
            }
            require(local != "0.0.0.0")
            val sip = SipClient(username, password, "works.caufo.me", 5061,
                local, 0, null, local, true, "8.138.218.226", false, true)
            client = sip
            sip.listener = object : SipClient.Listener {
                override fun onRegistered() { ready.countDown() }
                override fun onRegistrationFailed() { failure.set("registration failed"); ready.countDown() }
                override fun onIncomingCall(call: SipCall) { call.reject(486, "Busy Here") }
                override fun onCallTerminated(call: SipCall) { terminated.set(true); media.countDown() }
            }
            timer = Thread({
                val until = SystemClock.elapsedRealtime() + 35000
                while (!finished.get() && SystemClock.elapsedRealtime() < until) SystemClock.sleep(100)
                if (!finished.get()) { udp.close(); sip.stop() }
            }, "isolated-sip-deadline").apply { isDaemon = true; start() }
            sip.start()
            require(ready.await(8, TimeUnit.SECONDS) && sip.registered && failure.get() == null) { "Registration not ready" }
            require(!telecom.isInCall) { "Cellular call started during registration" }
            val call = sip.makeCall("echo", udp.localPort, if (browserBridge) "check-"+attempt.take(8) else "10010", gsmSimSlot = 1)
            owned = call
            call.listener = object : SipCall.Listener {
                override fun onCallAnswered(call: SipCall) { }
                override fun onCallTerminated(call: SipCall) { terminated.set(true); media.countDown() }
                override fun onRtpReady(call: SipCall, remoteRtpAddr: String, remoteRtpPort: Int, payloadType: Int) {
                    mediaOffer.set(Triple(remoteRtpAddr, remoteRtpPort, payloadType)); media.countDown()
                }
            }
            require(media.await(8, TimeUnit.SECONDS) && !terminated.get()) { "Media offer unavailable" }
            val remote = requireNotNull(mediaOffer.get())
            require(remote.first == "8.138.218.226" && remote.second in 10000..20000 && remote.third == 9) { "Unexpected internal media offer" }
            require(call.srtpActive) { "SRTP negotiation required" }
            val sender = SrtpContext(requireNotNull(call.localSrtpKeys))
            val receiver = SrtpContext(requireNotNull(call.remoteSrtpKeys))
            result.put("registered", true).put("sipAnswered", true).put("srtpNegotiated", true)
                .put("payloadType", remote.third).put("sipCallId", call.callId)
            val encode = G722Codec(); val decode = G722Codec()
            val address = InetAddress.getByName(remote.first)
            val ssrc = java.security.SecureRandom().nextInt().toLong() and 0xffffffffL
            var sequence = 1000
            var timestamp = 0L
            var tx = 0; var datagrams = 0; var authenticated = 0; var authRejected = 0; var toneFrames = 0
            var peak = 0.0
            val waitUntil = SystemClock.elapsedRealtime()+rtpDelayMs
            while (SystemClock.elapsedRealtime()<waitUntil && !terminated.get() && !telecom.isInCall) SystemClock.sleep(20)
            require(!terminated.get() && !telecom.isInCall) { "Call ended before media startup" }
            val txHz = if (browserBridge) 880 else 440
            val began = SystemClock.elapsedRealtime()
            var nextSend = began
            val buffer = ByteArray(4096)
            while (SystemClock.elapsedRealtime() - began < 8000 && !terminated.get() && !telecom.isInCall) {
                val now = SystemClock.elapsedRealtime()
                if (now >= nextSend) {
                    val pcm = ShortArray(320) { i -> (6000 * sin(2 * PI * txHz * (tx * 320L + i) / 16000.0)).toInt().toShort() }
                    val payload = encode.encode(pcm)
                    val wire = requireNotNull(sender.protect(RtpPacket(9, sequence++ and 65535, timestamp, ssrc, payload).encode()))
                    udp.send(DatagramPacket(wire, wire.size, address, remote.second))
                    tx++; timestamp = (timestamp + 160) and 0xffffffffL; nextSend += 20
                }
                val wait = (nextSend - SystemClock.elapsedRealtime()).coerceIn(1, 20).toInt()
                udp.soTimeout = wait
                val packet = DatagramPacket(buffer, buffer.size)
                try { udp.receive(packet) } catch (_: java.net.SocketTimeoutException) { continue }
                if (packet.address != address || packet.port != remote.second) continue
                datagrams++
                val plain = receiver.unprotect(buffer, packet.length)
                if (plain == null) { authRejected++; continue }
                val rtp = RtpPacket.decode(plain) ?: continue
                if (rtp.payloadType != 9) continue
                authenticated++
                val pcm = decode.decode(rtp.payload)
                var energy = 0.0; var real = 0.0; var imag = 0.0
                for (i in pcm.indices) { val x = pcm[i].toDouble(); energy += x*x; real += x*cos(2*PI*440*i/16000); imag += x*sin(2*PI*440*i/16000) }
                val rms = sqrt(energy/pcm.size); peak = maxOf(peak,rms)
                if (rms > 500 && 2*(real*real+imag*imag)/(pcm.size*energy) > .5) toneFrames++
            }
            result.put("txPackets",tx).put("rxDatagrams",datagrams).put("authenticatedAudio",authenticated)
                .put("authRejected",authRejected).put("known440HzFrames",toneFrames).put("peakPcmRms",peak)
                .put("observedMs",SystemClock.elapsedRealtime()-began)
            require(!telecom.isInCall) { "Check cancelled by real cellular call" }
            require(authenticated >= 100 && toneFrames >= 80 && authRejected == 0) { "Authenticated known-signal Echo incomplete" }
            result.put("success",true)
        } catch (error: Exception) {
            result.put("success",false).put("errorType",error.javaClass.simpleName)
                .put("error",error.message?.take(160))
        } finally {
            finished.set(true)
            try { owned?.hangup(); Thread.sleep(200) } catch (_: Exception) { }
            socket?.close()
            try { client?.stop() } catch (_: Exception) { }
            timer?.interrupt()
            result.put("finishedBootMs",SystemClock.elapsedRealtime())
            // Publish complete output atomically; no credentials or audio.
            val next = File(output.path+".next")
            next.writeText(result.toString()); check(next.renameTo(output))
        }
    }

    companion object {
        private const val ACTION = "com.callagent.gateway.INTERNAL_SIP_MEDIA_CHECK"
        private val busy = AtomicBoolean(false)
    }
}
