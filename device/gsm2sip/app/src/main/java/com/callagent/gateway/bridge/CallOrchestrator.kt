package com.callagent.gateway.bridge

import android.annotation.SuppressLint
import android.content.Context
import android.os.Build
import android.telecom.Call
import android.telecom.DisconnectCause
import android.telephony.PhoneNumberUtils
import android.telephony.SubscriptionManager
import android.telephony.TelephonyManager
import android.util.Log
import com.callagent.gateway.RootShell
import com.callagent.gateway.BuildConfig
import com.callagent.gateway.gsm.GsmCallManager
import com.callagent.gateway.gsm.SubscriptionApiCompat
import com.callagent.gateway.rtp.RtpPacket
import com.callagent.gateway.rtp.SrtpContext
import com.callagent.gateway.rtp.RtpSession
import com.callagent.gateway.rtp.RtpSocketReservation
import com.callagent.gateway.rtp.DtmfDetector
import com.callagent.gateway.rtp.NativePcmPipe
import com.callagent.gateway.rtp.NativePcmRoute
import com.callagent.gateway.rtp.NativeCallAudio
import com.callagent.gateway.rtp.PreparedResource
import com.callagent.gateway.sip.SipCall
import com.callagent.gateway.sip.SipClient
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.TimeUnit

/**
 * Orchestrates the bidirectional GSM ↔ SIP bridge.
 *
 * Two call flows:
 *
 * INBOUND (someone calls the Israeli SIM):
 *   1. GSM rings → keep ringing, place SIP call to Asterisk
 *   2. Asterisk/agent answers SIP → answer GSM call
 *   3. GSM goes active → RTP starts immediately
 *   4. Audio flows: GSM speaker/mic ↔ RTP/SIP (shared hardware)
 *   5. Either side hangs up → terminate both
 *
 *   Caller hears normal ringing until the agent is ready, then
 *   picks up and hears the agent immediately — no dead air.
 *
 * OUTBOUND (Asterisk wants to call an Israeli number):
 *   1. SIP INVITE arrives with X-GSM-Forward header
 *   2. Dial GSM call to the destination
 *   3. GSM answers → SIP 200 OK
 *   4. Audio flows: SIP RTP ↔ GSM speaker/mic (shared hardware)
 *   5. Either side hangs up → terminate both
 */
class CallOrchestrator(
    private val context: Context,
    private val sipClient: SipClient
) : SipClient.Listener, GsmCallManager.Listener, SipCall.Listener {

    @Volatile private var activeRtpSession: RtpSession? = null
    @Volatile private var lastRtpDiagnostics: Map<String, String> = emptyMap()

    fun diagnosticFields(): Map<String, String> =
        (activeRtpSession?.diagnosticFields() ?: lastRtpDiagnostics) + ("state" to bridgeState.name)
    @Volatile private var activeSipCall: SipCall? = null
    @Volatile private var activeGsmCall: Call? = null
    @Volatile private var activeNativePcmAttempt: String? = null
    /** False while the previous RTP/HAL session is still being released. */
    @Volatile private var audioReady = true

    private data class PendingIncoming(val call: Call, val number: String)
    @Volatile private var pendingIncoming: PendingIncoming? = null

    @Volatile private var diallerInitiated = false
    @Volatile private var lastStateChangeTime = 0L

    // Pending RTP info: saved when SIP answers before GSM is picked up.
    // onGsmCallActive reads these to start RTP immediately after GSM pickup.
    private var pendingRtpAddr: String? = null
    private var pendingRtpPort: Int = 0
    private var pendingPayloadType: Int = 0
    private var pendingLocalRtpPort: Int = 0

    // SIP call retry: if SIP fails while GSM is ringing, retry before giving up.
    // Transient network issues or socket races can kill the first attempt.
    private var sipCallRetries = 0
    private val MAX_SIP_RETRIES = 2

    /** One thread for every deferred bridge action, instead of a fresh Thread
     *  per dial, per INVITE and per retry. */
    private val timers: ScheduledExecutorService =
        Executors.newSingleThreadScheduledExecutor { r ->
            Thread(r, "bridge-timers").apply { isDaemon = true }
        }

    /**
     * Telecom normally delivers a state callback when the remote GSM party
     * hangs up.  On some Android/RadioInterface combinations it updates the
     * Call object first and delivers onCallRemoved later (or skips the state
     * callback altogether).  Polling the tracked Call is a cheap safety net
     * which prevents the SIP leg from being left up after the cellular leg is
     * gone.
     */
    @Volatile private var gsmStateWatchdog: ScheduledFuture<*>? = null

    private fun ensureGsmStateWatchdog() {
        if (gsmStateWatchdog?.isCancelled == false) return
        val gen = generation
        gsmStateWatchdog = timers.scheduleAtFixedRate(watchdog@{
            if (generation != gen || bridgeState == BridgeState.IDLE ||
                bridgeState == BridgeState.TEARING_DOWN) {
                gsmStateWatchdog?.cancel(false)
                gsmStateWatchdog = null
                return@watchdog
            }

            val call = activeGsmCall ?: return@watchdog
            val state = try {
                call.state
            } catch (e: Exception) {
                Log.w(TAG, "Unable to read GSM call state: ${e.message}")
                return@watchdog
            }
            if (state == Call.STATE_DISCONNECTING || state == Call.STATE_DISCONNECTED) {
                Log.i(TAG, "GSM watchdog detected call end (state=$state)")
                tearDown("GSM call disconnected")
            }
        }, 250, 250, TimeUnit.MILLISECONDS)
    }

    /** Bumped every time the bridge returns to IDLE.
     *
     *  Timers used to check nothing but [bridgeState], which is shared by every
     *  call there has ever been.  A dial that failed at t+5s left its 45s
     *  timeout running; a different call answered at t+20s was still setting up
     *  when that timer fired, saw a non-IDLE state and tore the new call down
     *  as "GSM dial timeout".  Each timer now captures the generation it was
     *  scheduled in and does nothing if the bridge has moved on since. */
    @Volatile private var generation = 0L
    @Volatile private var nativeWarmup: PreparedResource<NativeCallAudio>? = null
    @Volatile private var activeGsmBootMs: Long = 0
    // Kept bound from SDP creation until the owning session adopts it. Never
    // probe-close a port and later reopen it with SO_REUSEADDR.
    private var reservedRtpTransport: RtpSocketReservation? = null

    private fun warmNativeAudio() {
        if (!BuildConfig.ORIGINAL_SIM_NATIVE_SESSION || nativeWarmup != null) return
        val gen = generation
        val alive = { generation == gen && bridgeState != BridgeState.IDLE && bridgeState != BridgeState.TEARING_DOWN }
        val warmup = PreparedResource {
            val earlyRoutes = BuildConfig.ORIGINAL_SIM_NATIVE_DIAL_ROUTES &&
                bridgeState == BridgeState.GSM_DIALING && activeSipCall?.gsmForwardNumber != null
            val resource = NativeCallAudio.warm(context, alive, {
                if (alive()) tearDown("Native warm preparation ended unexpectedly")
            }, earlyRoutes)
            try { resource.awaitWarmReady(); resource }
            catch (error: Exception) {
                try { resource.close() } catch (cleanup: Exception) { error.addSuppressed(cleanup) }
                throw error
            }
        }
        nativeWarmup = warmup
        warmup.start()
    }

    private fun stopUnclaimedWarmup() {
        val pending = nativeWarmup; nativeWarmup = null
        if (pending?.cancelUnclaimed() != true) return
        audioReady = false
        Thread({
            if (!pending.awaitCancelledRelease(12000)) {
                Log.w(TAG, "Native warm producer has not released ownership");return@Thread
            }
            val deadline = System.nanoTime() + 12_000_000_000L
            while (System.nanoTime() < deadline) {
                val idle = try { RootShell.execForOutput(
                    "if [ ! -e /data/local/tmp/original-sim-call.lock ] && [ ! -d /sys/module/original_sim_call ];then echo native_idle;fi",
                    timeoutMs = 1500).trim() == "native_idle" } catch (_: Exception) { false }
                if (idle) { if (activeRtpSession == null) audioReady = true; return@Thread }
                try { Thread.sleep(100) } catch (_: InterruptedException) { return@Thread }
            }
            Log.w(TAG, "Unanswered native warmup cleanup unconfirmed; retain audio-not-ready")
        }, "NativeWarmRecovery").apply { isDaemon = true; start() }
    }

    /** Run [action] after [delayMs], unless the bridge has moved on. */
    private fun schedule(delayMs: Long, action: () -> Unit) {
        val gen = generation
        timers.schedule({
            if (generation != gen) return@schedule
            try { action() } catch (e: Exception) {
                Log.w(TAG, "Timer action failed: ${e.message}")
            }
        }, delayMs, TimeUnit.MILLISECONDS)
    }

    /**
     * Keep a cellular caller ringing while the previous Qualcomm audio output
     * finishes shutting down. Starting a new incall_music track before the
     * old one reaches standby caused intermittent SIP->GSM one-way calls on
     * Pixel 4a.
     */
    @Synchronized
    private fun waitForAudioReady(
        call: Call,
        number: String,
        waitingSince: Long = System.currentTimeMillis()
    ) {
        val pending = pendingIncoming
        if (pending?.call !== call || activeGsmCall !== call ||
            bridgeState != BridgeState.GSM_RINGING) {
            return
        }

        val state = try { call.state } catch (e: Exception) {
            Log.w(TAG, "Unable to read waiting GSM call state: ${e.message}")
            return
        }
        if (state == Call.STATE_DISCONNECTING || state == Call.STATE_DISCONNECTED) {
            pendingIncoming = null
            tearDown("Waiting GSM call disconnected")
            return
        }

        if (audioReady) {
            pendingIncoming = null
            Log.i(TAG, "Audio HAL ready — starting SIP flow for waiting GSM call from $number")
            deferInboundFlow(call)
            return
        }

        val waitedMs = System.currentTimeMillis() - waitingSince
        if (waitedMs >= AUDIO_READY_WAIT_TIMEOUT_MS) {
            pendingIncoming = null
            Log.w(TAG, "Audio HAL did not become ready after ${waitedMs}ms — rejecting waiting GSM call")
            tearDown("Audio HAL not ready")
            return
        }

        schedule(AUDIO_READY_POLL_MS) {
            waitForAudioReady(call, number, waitingSince)
        }
    }

    /**
     * Probe the actual AudioFlinger state instead of blindly sleeping for the
     * whole Pixel guard window.  The Qualcomm output is reusable when its
     * TELEPHONY_TX thread is in standby and no longer blocked in a write.
     * If the dump is unavailable (for example, root is temporarily denied),
     * keep waiting and use the configured maximum as the safe fallback.
     */
    private fun waitForAudioHalDrain(
        startedAt: Long = System.currentTimeMillis()
    ) {
        if (activeRtpSession != null) return

        val dump = try {
            RootShell.execForOutput(
                "dumpsys media.audio_flinger 2>/dev/null",
                timeoutMs = AUDIO_HAL_PROBE_TIMEOUT_MS
            )
        } catch (e: Exception) {
            Log.w(TAG, "Audio HAL readiness probe failed: ${e.message}")
            ""
        }

        val ready = if (dump.isNotBlank()) {
            val blocks = dump.split(Regex("(?=\\n\\s*Output devices:)"))
                .filter { it.contains("AUDIO_DEVICE_OUT_TELEPHONY_TX") }
            // No TELEPHONY_TX output means the old output is already gone.
            // If one exists, require it to be fully standby and not blocked.
            blocks.isEmpty() || blocks.all {
                it.contains("Blocked in write: no") &&
                    Regex("Hal stream dump:\\s*Standby: yes").containsMatchIn(it)
            }
        } else {
            false
        }

        val elapsed = System.currentTimeMillis() - startedAt
        val maxWait = GsmCallManager.profile.audioStopSettleDelayMs
        if (ready) {
            audioReady = true
            Log.i(TAG, "Audio HAL ready after ${elapsed}ms (AudioFlinger standby)")
            return
        }
        if (elapsed >= maxWait) {
            // Do not strand a real incoming call forever if dumpsys cannot
            // report readiness. The maximum remains the safety fallback.
            audioReady = true
            Log.w(TAG, "Audio HAL readiness not confirmed after ${elapsed}ms — releasing wait by timeout")
            return
        }

        schedule(AUDIO_READY_POLL_MS) {
            waitForAudioHalDrain(startedAt)
        }
    }

    /** Current bridge state */
    @Volatile var bridgeState: BridgeState = BridgeState.IDLE
        private set

    @Volatile var listener: OrchestratorListener? = null

    interface OrchestratorListener {
        fun onStateChanged(state: BridgeState, info: String)
        fun onError(error: String)
        fun onRtpStats(stats: String) {}
    }

    enum class BridgeState {
        IDLE,
        GSM_RINGING,        // Incoming GSM, waiting to answer
        GSM_ANSWERED,        // GSM answered, placing SIP call
        SIP_CALLING,         // SIP INVITE sent, waiting for answer
        SIP_RINGING,         // SIP ringing at Asterisk
        BRIDGED,             // Both sides active, audio flowing
        GSM_DIALING,         // Outbound: dialing GSM number
        TEARING_DOWN         // Hanging up
    }

    fun start() {
        sipClient.listener = this
        GsmCallManager.listener = this
        Log.i(TAG, "CallOrchestrator started")
    }

    fun stop() {
        tearDown("Orchestrator stopped")
        sipClient.listener = null
        GsmCallManager.listener = null
        timers.shutdownNow()
    }

    /**
     * The number this gateway answers on, sent as the SIP destination.
     *
     * The server maps an incoming number to an assistant the same way it does
     * a Fritz!Box DID, so it needs the MSISDN of our SIM here.  Addressing our
     * own SIP account instead makes the platform see account N calling account
     * N, match it as a local peer and ring us straight back — the INVITE comes
     * back, the orchestrator rejects it as busy, and the GSM leg is never
     * answered.
     *
     * Asks the platform first; many carriers do not publish the number on the
     * SIM, in which case the configured value is used.
     */
    private fun inboundSipDestination(gsmCall: Call? = null): String {
        // This self-hosted PBX routes the gateway by authenticated identity.
        // A routing alias avoids reading or inventing either SIM's own number.
        if (GsmCallManager.profile.shizukuPcmBridge) return "incoming"
        val prefs = context.getSharedPreferences("gateway", Context.MODE_PRIVATE)
        val subscription = gsmCall?.details?.accountHandle?.let { account ->
            try {
                val tm = context.getSystemService(TelephonyManager::class.java)
                val subId = SubscriptionApiCompat.lookup(Build.VERSION.SDK_INT) { tm.getSubscriptionId(account) }
                if (subId != null && subId != SubscriptionManager.INVALID_SUBSCRIPTION_ID) {
                    val info = context.getSystemService(SubscriptionManager::class.java)
                        ?.getActiveSubscriptionInfo(subId)
                    if (info != null && info.simSlotIndex >= 0) {
                        Log.i(TAG, "Incoming call on SIM slot ${info.simSlotIndex} (subscription $subId)")
                        subId to info.simSlotIndex
                    } else null
                } else null
            } catch (e: Exception) {
                Log.w(TAG, "Could not resolve incoming call SIM: ${e.message}")
                null
            }
        }

        if (subscription != null) {
            val (subId, slot) = subscription
            val configured = prefs.getString("own_number_slot_$slot", "")?.trim().orEmpty()
            if (configured.isNotEmpty()) {
                val intl = toInternational(configured, subId)
                Log.i(TAG, "Own number for SIM slot $slot from settings: $configured → $intl")
                return intl
            }
            simNumber(subId)?.let {
                val intl = toInternational(it, subId)
                Log.i(TAG, "Own number for subscription $subId from SIM: $it → $intl")
                return intl
            }
            Log.w(TAG, "No number configured for incoming SIM slot $slot; using legacy fallback")
        } else if (gsmCall != null) {
            Log.w(TAG, "Incoming call SIM unresolved; using legacy fallback")
        }

        val configured = prefs.getString("own_number", DEFAULT_OWN_NUMBER)?.trim().orEmpty()
        if (configured.isNotEmpty()) {
            val intl = toInternational(configured)
            Log.i(TAG, "Own number from settings: $configured → $intl")
            return intl
        }
        simNumber(SubscriptionManager.getDefaultSubscriptionId())?.let {
            val intl = toInternational(it)
            Log.i(TAG, "Own number from default SIM: $it → $intl")
            return intl
        }
        Log.w(TAG, "No own number known — addressing our own extension, which loops back")
        return sipClient.username
    }

    /**
     * The destination always goes out in international form.  What we have to
     * start from varies: the platform may hand back E.164, the settings field
     * may hold a national number ("015112345678"), and either may use a 00
     * prefix.  PhoneNumberUtils resolves the national case against the SIM's
     * country rather than us guessing a dialling code.
     *
     * The caller number in From is deliberately NOT put through this — that one
     * is passed on exactly as the carrier delivered it.
     */
    private fun toInternational(number: String, subId: Int? = null): String {
        val trimmed = number.trim().filterNot { it == ' ' || it == '-' || it == '/' }
        if (trimmed.startsWith("+")) return trimmed
        if (trimmed.startsWith("00")) return "+" + trimmed.substring(2)
        val digits = trimmed.filter { it.isDigit() }
        val iso = try {
            val tm = context.getSystemService(Context.TELEPHONY_SERVICE) as TelephonyManager
            (if (subId != null) tm.createForSubscriptionId(subId) else tm)
                .simCountryIso?.uppercase()?.ifEmpty { null }
        } catch (e: Exception) {
            Log.w(TAG, "SIM country unavailable: ${e.message}")
            null
        }
        if (iso != null) {
            PhoneNumberUtils.formatNumberToE164(trimmed, iso)?.let { return it }
            if (iso == "US" && digits.length == 11 && digits.startsWith("1")) return "+$digits"
            if (iso == "US" && digits.length == 10) return "+1$digits"
        }
        Log.w(TAG, "Cannot make '$trimmed' international (SIM country=$iso) — sending as is")
        return trimmed
    }

    /** The SIM's own number, when the carrier publishes it — many do not. */
    @SuppressLint("MissingPermission")
    private fun simNumber(subId: Int): String? = try {
        val number = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            context.getSystemService(SubscriptionManager::class.java)
                ?.getPhoneNumber(subId)
        } else {
            @Suppress("DEPRECATION")
            (context.getSystemService(Context.TELEPHONY_SERVICE) as TelephonyManager)
                .createForSubscriptionId(subId).line1Number
        }
        number?.trim()?.ifEmpty { null }
    } catch (e: Exception) {
        Log.w(TAG, "SIM number unavailable: ${e.message}")
        null
    }

    /** Cut the agent's audio to the caller, leaving the call itself up. */
    fun setAgentMuted(on: Boolean) {
        val session = activeRtpSession
        if (session == null) {
            listener?.onError("No active call to mute")
            return
        }
        session.setAgentMuted(on)
    }

    /** Listen in on the active call through the phone's speaker.
     *
     *  Plays both sides mixed; the microphone stays muted, so nothing the room
     *  says reaches either the caller or the agent. */
    fun setMonitorEnabled(on: Boolean) {
        val session = activeRtpSession
        if (session == null) {
            Log.w(TAG, "Monitor requested with no active call")
            listener?.onError("No active call to monitor")
            return
        }
        session.setMonitorEnabled(on)
    }

    /** Initiate an outgoing GSM call from the dialler, then bridge to SIP */
    fun initiateDiallerCall(number: String) {
        // MMI/USSD is not a call — it never produces a Telecom Connection, so
        // arming the bridge for it would strand us in GSM_DIALING until the
        // stale-state timeout.
        if (GsmCallManager.isMmiCode(number)) {
            Log.i(TAG, "MMI code $number — sending as USSD, not bridging")
            GsmCallManager.sendMmi(context, number) { result ->
                Log.i(TAG, "MMI result: $result")
                listener?.onStateChanged(bridgeState, "MMI: $result")
            }
            return
        }
        if (bridgeState != BridgeState.IDLE) {
            // Check for stale state: if bridge has been non-IDLE for too long
            // without reaching BRIDGED, force a reset.  This happens on cold boot
            // when InCallService isn't bound yet and call events never arrive.
            val staleMs = System.currentTimeMillis() - lastStateChangeTime
            if (staleMs > STALE_STATE_TIMEOUT_MS) {
                Log.w(TAG, "Bridge stuck in $bridgeState for ${staleMs/1000}s — force resetting")
                forceReset("Stale state: $bridgeState for ${staleMs/1000}s")
            } else {
                Log.w(TAG, "Busy ($bridgeState) — cannot dial from dialler")
                listener?.onError("Busy — cannot dial")
                return
            }
        }
        Log.i(TAG, "Dialler-initiated call to $number")
        diallerInitiated = true
        lastStateChangeTime = System.currentTimeMillis()
        bridgeState = BridgeState.GSM_DIALING
        listener?.onStateChanged(bridgeState, "Dialing $number")
        GsmCallManager.makeCall(context, number)

        // Timeout: if GSM doesn't go active within 45s, tear down.
        // On cold boot, InCallService may not be bound, so call events
        // never arrive and the bridge gets stuck in GSM_DIALING.
        schedule(GSM_DIAL_TIMEOUT_MS) {
            if (bridgeState == BridgeState.GSM_DIALING) {
                Log.w(TAG, "GSM dial timeout — no call events in ${GSM_DIAL_TIMEOUT_MS / 1000}s")
                tearDown("GSM dial timeout")
            }
        }
    }

    // ── SipClient.Listener ──────────────────────────────

    override fun onRegistered() {
        Log.i(TAG, "SIP registered — ready for calls")
        listener?.onStateChanged(BridgeState.IDLE, "SIP registered")
    }

    override fun onRegistrationFailed() {
        Log.e(TAG, "SIP registration failed")
        listener?.onError("SIP registration failed")
    }

    /** Incoming SIP INVITE from Asterisk */
    @Synchronized
    override fun onIncomingCall(call: SipCall) {
        Log.i(TAG, "Incoming SIP call: ${call.callId}, gsm_forward=${call.gsmForwardNumber}, outbound_cid=${call.callerNumber}")

        if (bridgeState != BridgeState.IDLE) {
            Log.w(TAG, "Busy — rejecting SIP call 486")
            call.reject(486, "Busy Here")
            sipClient.removeCall(call.callId)
            return
        }

        val gsmDest = outboundDestination(call)
        if (gsmDest != null) {
            if (BuildConfig.ORIGINAL_SIM_NATIVE_PCM_TRIAL && !BuildConfig.ORIGINAL_SIM_NATIVE_SESSION) {
                try {
                    val attempt = NativePcmRoute.serviceAttempt(call.originalInvite?.header("X-Original-Sim-Test"), gsmDest)
                    NativePcmPipe.verifyProvisionedAttempt(context, attempt)
                    activeNativePcmAttempt = attempt
                } catch (_: Exception) {
                    call.reject(403, "Diagnostic Attempt Mismatch")
                    sipClient.removeCall(call.callId)
                    return
                }
            }
            // OUTBOUND flow: Asterisk wants us to dial a GSM number
            handleOutboundFlow(call, gsmDest)
        } else {
            // Nothing to dial: no X-GSM-Forward, and no number in the
            // Request-URI either.  Answering used to look harmless, but a 200
            // tells the server the call is up and leaves it bridged to
            // silence for as long as it cares to wait.  Say we cannot take it.
            Log.w(TAG, "SIP INVITE names no GSM destination " +
                "(uri=${call.originalInvite?.requestUri}) — rejecting 488")
            listener?.onError("INVITE with no GSM destination — rejected")
            call.reject(488, "Not Acceptable Here")
            sipClient.removeCall(call.callId)
        }
    }

    /**
     * The number an INVITE asks us to dial.
     *
     * X-GSM-Forward first, then the user part of the Request-URI — the same
     * order the SMS path resolves a recipient in, so that
     * Dial(SIP/<peer>/+49...) addresses a call the way it already addresses a
     * message, and a dialplan does not have to know that calls are the
     * exception.
     *
     * The Request-URI carries the account name whenever the server addresses
     * the peer rather than a number, and our own MSISDN when it routes the
     * SIM's DID back to us.  Dialling either would be a loop, so both are
     * ruled out before what is left is treated as a destination.
     */
    private fun outboundDestination(call: SipCall): String? {
        call.gsmForwardNumber?.trim()?.ifEmpty { null }?.let { return it }

        val invite = call.originalInvite ?: return null
        val user = invite.requestUri
            ?.let { invite.extractUser(it) }
            ?.trim()?.ifEmpty { null } ?: return null

        if (user.equals(sipClient.username, ignoreCase = true)) return null
        if (digitsOf(user) == digitsOf(inboundSipDestination())) return null
        if (!looksDialable(user)) return null

        Log.i(TAG, "No X-GSM-Forward — destination taken from the Request-URI")
        return user
    }

    /**
     * Strict on purpose: a Request-URI user is a number only when that is all
     * it is.  An account name made of digits is already ruled out above; one
     * with a letter in it was never a number to begin with.
     */
    private fun looksDialable(user: String): Boolean =
        user.all { it.isDigit() || it in "+-.()" } &&
            digitsOf(user).length >= MIN_DIALABLE_DIGITS

    private fun digitsOf(value: String): String = value.filter { it.isDigit() }

    /** Handles termination from both SipClient.Listener and SipCall.Listener */
    @Synchronized
    override fun onCallTerminated(call: SipCall) {
        Log.i(TAG, "SIP call terminated: ${call.callId} (bridge=$bridgeState, retries=$sipCallRetries)")
        if (call != activeSipCall) return

        // If GSM is still ringing and we haven't exhausted retries, try again —
        // but only after a transient failure.  A deliberate answer from the far
        // side (busy, declined, unavailable) must end the GSM call: retrying it
        // re-rang the softphone after the user had rejected the call.
        val status = call.finalStatus
        val transient = com.callagent.gateway.sip.SipRetryPolicy.mayRetry(status, call.wasAnswered)
        if ((bridgeState == BridgeState.SIP_CALLING || bridgeState == BridgeState.SIP_RINGING)
            && transient && sipCallRetries < MAX_SIP_RETRIES && activeGsmCall != null) {
            sipCallRetries++
            Log.w(TAG, "SIP call failed while GSM ringing — retrying ($sipCallRetries/$MAX_SIP_RETRIES)")
            listener?.onStateChanged(bridgeState, "SIP retry $sipCallRetries/$MAX_SIP_RETRIES")
            activeSipCall = null
            sipClient.removeCall(call.callId)
            // Pin this retry to its original cellular call; never substitute
            // whatever happens to occupy activeGsmCall when the timer runs.
            val retryCall = activeGsmCall ?: return
            val retryGeneration = generation
            schedule(1000) { handleInboundFlow(retryCall, retryGeneration) }
            return
        }

        if (status >= 300) Log.i(TAG, "SIP side answered $status — not retrying, ending the GSM call")
        tearDown("SIP call ended")
    }

    // ── GsmCallManager.Listener ─────────────────────────

    /** Incoming GSM call — this is the INBOUND flow trigger */
    @Synchronized
    override fun onIncomingGsmCall(call: Call, number: String) {
        Log.i(TAG, "Incoming GSM call from $number")

        // onCallAdded() and the first STATE_RINGING callback can describe the
        // same Telecom call. Do not reject the call as a duplicate.
        if (activeGsmCall === call && bridgeState != BridgeState.IDLE &&
            bridgeState != BridgeState.TEARING_DOWN) {
            Log.d(TAG, "Ignoring duplicate ringing callback for the same GSM call (state=$bridgeState)")
            return
        }

        if (bridgeState != BridgeState.IDLE) {
            Log.w(TAG, "Busy — rejecting GSM call")
            GsmCallManager.rejectCall(call)
            return
        }

        if (BuildConfig.ORIGINAL_SIM_NATIVE_PCM_TRIAL && !BuildConfig.ORIGINAL_SIM_NATIVE_SESSION) {
            try {
                activeNativePcmAttempt = NativePcmPipe.verifyProvisionedIncoming(context, number)
            } catch (_: Exception) {
                Log.w(TAG, "Incoming GSM call has no matching native diagnostic permission")
                GsmCallManager.rejectCall(call)
                return
            }
        }

        sipCallRetries = 0
        bridgeState = BridgeState.GSM_RINGING
        activeGsmCall = call
        lastStateChangeTime = System.currentTimeMillis()
        ensureGsmStateWatchdog()
        listener?.onStateChanged(bridgeState, "GSM call from $number")

        if (!audioReady) {
            pendingIncoming = PendingIncoming(call, number)
            listener?.onStateChanged(bridgeState, "Waiting for audio HAL")
            Log.i(TAG, "GSM ringing from $number — audio HAL is not ready, holding SIP flow")
            waitForAudioReady(call, number)
            return
        }

        // Don't answer GSM yet — place SIP call to Asterisk first.
        // When the agent answers on SIP, we'll answer GSM so the caller
        // hears the agent immediately with no dead air.
        // The caller hears normal ringing in the meantime.
        Log.i(TAG, "GSM ringing from $number — placing SIP call first")
        deferInboundFlow(call)
    }

    /** GSM call is now active (answered) */
    @Synchronized
    override fun onGsmCallActive(call: Call) {
        val callbackBootMs = android.os.SystemClock.elapsedRealtime()
        if (GsmCallManager.activeCall !== call) return
        if (activeGsmCall != null && activeGsmCall !== call) {
            Log.d(TAG, "Ignoring ACTIVE from an untracked GSM call")
            return
        }
        if (bridgeState == BridgeState.IDLE || bridgeState == BridgeState.TEARING_DOWN) return
        if (activeGsmBootMs == 0L) activeGsmBootMs = GsmCallManager.activeSinceBootMs(call).takeIf { it > 0 } ?: callbackBootMs
        Log.i(TAG, "GSM call active")
        activeGsmCall = call
        ensureGsmStateWatchdog()

        when (bridgeState) {
            BridgeState.SIP_CALLING, BridgeState.SIP_RINGING -> {
                // INBOUND flow: GSM answered (triggered from onRtpReady).
                // SIP agent is ready — start RTP immediately so caller
                // hears the agent from the first moment.
                val addr = pendingRtpAddr
                val port = pendingRtpPort
                val pt = pendingPayloadType
                val localPort = pendingLocalRtpPort
                pendingRtpAddr = null

                val owner = activeSipCall
                val mediaGeneration = generation
                if (addr != null && port > 0 && owner != null) {
                    Thread({
                        if (!startRtp(localPort, addr, port, pt, owner, mediaGeneration)) return@Thread
                        // Guard: tearDown may have run while startRtp was blocking
                        // (AudioRecord retries take 30+ seconds on cold boot).
                        // Don't overwrite IDLE — that causes "Busy" on next call.
                        if (!markMediaStarted(owner, mediaGeneration, "Bridged (inbound)")) return@Thread
                        Log.i(TAG, "Inbound RTP workers started")
                    }, "RTP-Start").start()
                } else {
                    // Edge case: GSM answered but SIP RTP info not ready yet.
                    // This shouldn't happen in normal flow since we answer GSM
                    // from onRtpReady, but handle gracefully.
                    Log.w(TAG, "GSM active but no pending RTP info — waiting for SIP")
                    bridgeState = BridgeState.GSM_ANSWERED
                }
            }
            BridgeState.GSM_DIALING -> {
                if (diallerInitiated) {
                    // DIALLER flow: GSM active → place SIP call to Asterisk (like inbound)
                    diallerInitiated = false
                    bridgeState = BridgeState.GSM_ANSWERED
                    listener?.onStateChanged(bridgeState, "GSM answered, calling Asterisk")
                    deferInboundFlow(call)
                } else {
                    // A cellular answer precedes usable native duplex. Keep
                    // the SIP caller ringing until its owned forwarding gate.
                    val deferAnswer = BuildConfig.ORIGINAL_SIM_NATIVE_SESSION
                    bridgeState = if (deferAnswer) BridgeState.GSM_ANSWERED else BridgeState.BRIDGED
                    listener?.onStateChanged(bridgeState, if (deferAnswer) "Connecting call" else "Bridged (outbound)")
                    val outboundGeneration = generation
                    val outboundCall = activeSipCall ?: return
                    Thread({
                        try {
                            if (!ownsMediaStart(outboundCall, outboundGeneration)) return@Thread
                            val transport = reserveRtpTransport { ownsMediaStart(outboundCall, outboundGeneration) }
                                ?: return@Thread
                            val rtpPort = transport.port
                            synchronized(this) {
                                if (!ownsMediaStart(outboundCall, outboundGeneration)) {
                                    releaseRtpReservation(transport)
                                    return@Thread
                                }
                                outboundCall.listener = this
                                if (!deferAnswer && !outboundCall.accept(rtpPort)) {
                                    releaseRtpReservation(transport)
                                    if (ownsMediaStart(outboundCall, outboundGeneration)) tearDown("SIP answer failed")
                                    return@Thread
                                }
                            }
                            val addr = outboundCall.remoteRtpAddress ?: sipClient.serverDomain
                            val port = outboundCall.remoteRtpPort
                            val pt = outboundCall.negotiatedPayloadType
                            require(port > 0) { "No negotiated RTP port" }
                            if (!startRtp(rtpPort, addr, port, pt, outboundCall, outboundGeneration)) return@Thread
                            if (deferAnswer) {
                                val media = synchronized(this) {
                                    if (!ownsMediaStart(outboundCall, outboundGeneration)) return@Thread
                                    requireNotNull(activeRtpSession)
                                }
                                // Native playback bootstraps with local zero
                                // samples, so this never waits on remote RTP.
                                val readyAt = media.awaitNativeForwardingReady()
                                synchronized(this) {
                                    if (!ownsMediaStart(outboundCall, outboundGeneration) || activeRtpSession !== media) return@Thread
                                    if (!outboundCall.accept(rtpPort)) {
                                        tearDown("SIP answer failed")
                                        return@Thread
                                    }
                                    markMediaStarted(outboundCall, outboundGeneration, "Bridged (outbound)")
                                    Log.i(TAG, "Native SIP answer after forwarding-ready: readyUptimeMs=$readyAt answerUptimeMs=${android.os.SystemClock.elapsedRealtime()}")
                                }
                            }
                            if (!ownsMediaStart(outboundCall, outboundGeneration) || bridgeState != BridgeState.BRIDGED) return@Thread
                            Log.i(TAG, "Outbound RTP workers started")
                        } catch (error: Exception) {
                            if (error is InterruptedException) Thread.currentThread().interrupt()
                            synchronized(this) {
                                if (ownsMediaStart(outboundCall, outboundGeneration)) {
                                    Log.e(TAG, "Outbound audio readiness failed: ${error.javaClass.simpleName}")
                                    tearDown("Audio preparation failed", 503 to "Audio Preparation Failed")
                                }
                            }
                        }
                    }, "SIP-Bridge").start()
                }
            }
            else -> {}
        }
    }

    override fun onGsmCallStateChanged(call: Call, state: Int) {
        val stateStr = when (state) {
            Call.STATE_DIALING -> "DIALING"
            Call.STATE_RINGING -> "RINGING"
            Call.STATE_ACTIVE -> "ACTIVE"
            Call.STATE_DISCONNECTED -> "DISCONNECTED"
            else -> "OTHER($state)"
        }
        Log.d(TAG, "GSM state: $stateStr")

        // Track the GSM call object as soon as we see it, so teardown works
        // even if the call never reaches ACTIVE (e.g. wrong number, rejected)
        if (activeGsmCall == null && bridgeState != BridgeState.IDLE) {
            activeGsmCall = call
            ensureGsmStateWatchdog()
        }

        if (state == Call.STATE_DIALING && BuildConfig.ORIGINAL_SIM_NATIVE_DIAL_ROUTES &&
            bridgeState == BridgeState.GSM_DIALING && activeGsmCall === call &&
            GsmCallManager.ownsDialRoutePreparation(call)) {
            try {
                if (nativeWarmup?.useIfAvailable { it.authorizeDialRoutes() } == true)
                    Log.i(TAG, "Owned DIALING callback admitted early route preparation")
            } catch (error: Exception) {
                // Retain the ordinary ACTIVE-only preparation if this hint
                // cannot be published. It never grants PCM admission.
                Log.w(TAG, "Early route hint unavailable: ${error.javaClass.simpleName}")
            }
        }

        if (state == Call.STATE_DISCONNECTED && bridgeState != BridgeState.IDLE) {
            tearDown("GSM call disconnected",
                sipStatusFor(GsmCallManager.lastDisconnectCause))
        } else if (state == Call.STATE_DISCONNECTING && bridgeState != BridgeState.IDLE) {
            // Telecom can remain in DISCONNECTING for a while after the radio
            // has already released the call.  End the SIP leg immediately.
            tearDown("GSM call disconnecting")
        }
    }

    /**
     * The SIP status that says why a GSM leg never connected.
     *
     * A provider that cannot complete a call answers the INVITE with a final
     * response the dialplan can branch on — busy, declined, unobtainable.
     * We used to send BYE instead, which is not a valid way to end an INVITE
     * that was never answered: the server replies 481 and then waits out its
     * own timer, so a busy number, a declined call and a dead SIM all looked
     * alike and all looked like a timeout.
     */
    /**
     * Why a GSM call we placed failed, as the SIP final response the server
     * gets.  Android folds unreachable / invalid / out-of-service / switched
     * off / congestion into code ERROR; the public reason string still names
     * the telephony cause ("BUSY", "UNOBTAINABLE_NUMBER", …), so it is used
     * first.  Before, ERROR became 500, which Asterisk treats like an
     * unreachable channel (CHANUNAVAIL) — a wrong or switched-off number
     * looked to the server like the gateway itself had failed.
     */
    private fun sipStatusFor(cause: DisconnectCause?): Pair<Int, String> {
        val r = cause?.reason.orEmpty().uppercase()
        Log.i(TAG, "GSM disconnect: code=${cause?.code} reason=${cause?.reason} label=${cause?.label}")
        fun has(vararg k: String) = k.any { r.contains(it) }
        return when {
            cause?.code == DisconnectCause.BUSY || has("USER_BUSY", "BUSY") -> 486 to "Busy Here"
            cause?.code == DisconnectCause.REJECTED || has("CALL_REJECTED", "INCOMING_REJECTED") -> 603 to "Decline"
            has("UNOBTAINABLE_NUMBER", "UNASSIGNED_NUMBER", "NO_ROUTE_TO_DESTINATION") -> 404 to "Number Not In Service"
            has("INVALID_NUMBER", "INVALID_NUMBER_FORMAT") -> 484 to "Address Incomplete"
            cause?.code == DisconnectCause.RESTRICTED || has("CALL_BARRED", "FDN_BLOCKED", "RESTRICTED") -> 403 to "Call Barred"
            has("NUMBER_UNREACHABLE", "POWER_OFF", "NO_ANSWER", "TIMED_OUT", "NO_USER_RESPONDING") ||
                cause?.code == DisconnectCause.MISSED -> 480 to "Not Reachable"
            has("OUT_OF_SERVICE", "EMERGENCY_ONLY", "RADIO_OFF", "ICC_ERROR", "CONGESTION",
                "OUT_OF_NETWORK", "NOT_VALID") ||
                cause?.code == DisconnectCause.CONNECTION_MANAGER_NOT_SUPPORTED -> 503 to "Service Unavailable"
            cause?.code == DisconnectCause.CANCELED || cause?.code == DisconnectCause.LOCAL -> 487 to "Request Terminated"
            // ERROR without a recognisable reason, REMOTE: not reachable.
            else -> 480 to "Temporarily Unavailable"
        }
    }

    override fun onGsmCallEnded(call: Call) {
        Log.i(TAG, "GSM call ended")
        // Tear down if this is our tracked call, OR if we're in a call state
        // but activeGsmCall was never set (call failed before going ACTIVE)
        if (call == activeGsmCall ||
            (activeGsmCall == null && bridgeState != BridgeState.IDLE)) {
            tearDown("GSM call ended",
                sipStatusFor(GsmCallManager.lastDisconnectCause))
        }
    }

    // ── SipCall.Listener ────────────────────────────────

    override fun onCallAnswered(call: SipCall) {
        Log.i(TAG, "SIP call answered: ${call.callId}")
    }

    // onCallTerminated is already implemented above (shared by SipClient.Listener and SipCall.Listener)

    override fun onDtmf(call: SipCall, digit: Char, durationMs: Int) {
        if (call !== activeSipCall) {
            Log.w(TAG, "INFO DTMF '$digit' for a call that is not bridged — ignored")
            return
        }
        GsmCallManager.dtmfRelay.pulse(digit, durationMs)
    }

    @Synchronized
    override fun onRtpReady(call: SipCall, remoteRtpAddr: String, remoteRtpPort: Int, payloadType: Int) {
        val mediaGeneration = generation
        if (!ownsMediaStart(call, mediaGeneration)) {
            Log.d(TAG, "Ignoring RTP readiness from a replaced SIP call")
            return
        }
        val codecName = when (payloadType) {
            RtpPacket.PT_G722 -> "G.722"
            RtpPacket.PT_PCMA -> "PCMA"
            RtpPacket.PT_PCMU -> "PCMU"
            else -> "PT$payloadType"
        }
        Log.i(TAG, "RTP ready: $remoteRtpAddr:$remoteRtpPort codec=$codecName bridgeState=$bridgeState")

        if (bridgeState == BridgeState.SIP_CALLING || bridgeState == BridgeState.SIP_RINGING) {
            // Check if GSM is already active (dialler-initiated calls).
            // For inbound calls GSM is still ringing — answer it and wait for
            // onGsmCallActive to start RTP.  For dialler calls GSM is already
            // active so onGsmCallActive won't fire again — start RTP now.
            val gsmAlreadyActive = GsmCallManager.isCallActive

            if (gsmAlreadyActive) {
                Log.i(TAG, "SIP answered (codec=$codecName) — GSM already active, starting RTP now")
                val localRtpPort = call.localRtpPort
                Thread({
                    if (!startRtp(localRtpPort, remoteRtpAddr, remoteRtpPort, payloadType, call, mediaGeneration)) return@Thread
                    if (!markMediaStarted(call, mediaGeneration, "Bridged (dialler)")) return@Thread
                    Log.i(TAG, "Dialler RTP workers started (codec=$codecName)")
                }, "RTP-Start").start()
            } else {
                // INBOUND flow: SIP/agent answered — save RTP info and answer GSM.
                // When GSM goes active (onGsmCallActive), RTP starts immediately
                // so the caller hears the agent from the first moment.
                pendingRtpAddr = remoteRtpAddr
                pendingRtpPort = remoteRtpPort
                pendingPayloadType = payloadType
                pendingLocalRtpPort = call.localRtpPort

                Log.i(TAG, "SIP answered (codec=$codecName) — answering GSM call now")
                activeGsmCall?.let { GsmCallManager.answerCall(it) }
                    ?: Log.e(TAG, "SIP answered but no active GSM call to answer!")
            }
        } else if (bridgeState == BridgeState.GSM_ANSWERED) {
            // Edge case: GSM was already answered (e.g. user picked up manually)
            // before SIP was ready.  Start RTP now.
            val localRtpPort = call.localRtpPort
            Thread({
                if (!startRtp(localRtpPort, remoteRtpAddr, remoteRtpPort, payloadType, call, mediaGeneration)) return@Thread
                if (!markMediaStarted(call, mediaGeneration, "Bridged (inbound)")) return@Thread
                Log.i(TAG, "Inbound RTP workers started (codec=$codecName)")
            }, "RTP-Start").start()
        } else {
            Log.w(TAG, "onRtpReady ignored — bridgeState=$bridgeState (expected SIP_CALLING or SIP_RINGING)")
            if (bridgeState != BridgeState.BRIDGED)
                listener?.onError("RTP ready but bridge state wrong: $bridgeState")
        }
    }

    // ── Inbound flow (GSM → SIP) ───────────────────────

    private fun deferInboundFlow(gsmCall: Call) {
        val expectedGeneration = generation
        Thread({ handleInboundFlow(gsmCall, expectedGeneration) }, "SIP-OutCall").start()
    }

    private fun ownsInboundStart(gsmCall: Call, expectedGeneration: Long): Boolean =
        generation == expectedGeneration && activeGsmCall === gsmCall && activeSipCall == null &&
            (bridgeState == BridgeState.GSM_RINGING || bridgeState == BridgeState.GSM_ANSWERED ||
                bridgeState == BridgeState.SIP_CALLING || bridgeState == BridgeState.SIP_RINGING)

    private fun handleInboundFlow(gsmCall: Call, expectedGeneration: Long) {
        // A queued worker must reject its obsolete lease before even warming
        // native resources, looking up the SIM or allocating a local port.
        synchronized(this) { if (!ownsInboundStart(gsmCall, expectedGeneration)) return }
        val sipCall: SipCall
        try {
            val (callerNumber, callerName) = GsmCallManager.callerOf(gsmCall)
            val destination = inboundSipDestination(gsmCall)
            val simSlot = GsmCallManager.simSlotOf(context,gsmCall)
            val transport = reserveRtpTransport { ownsInboundStart(gsmCall, expectedGeneration) }
                ?: return
            val rtpPort = transport.port
            sipCall = synchronized(this) {
                if (!ownsInboundStart(gsmCall, expectedGeneration) || GsmCallManager.activeCall !== gsmCall ||
                    (gsmCall.state != Call.STATE_RINGING && gsmCall.state != Call.STATE_ACTIVE)) {
                    releaseRtpReservation(transport)
                    return
                }
                warmNativeAudio()
                bridgeState = BridgeState.SIP_CALLING
                listener?.onStateChanged(bridgeState, "Calling Asterisk for $callerNumber")
                // Publishing while holding the admission monitor also stops a
                // very fast response callback overtaking listener assignment.
                sipClient.makeCall(
                    targetExtension = destination, localRtpPort = rtpPort,
                    callerIdNumber = callerNumber, callerIdName = callerName, gsmSimSlot = simSlot
                ).also { created -> created.listener = this; activeSipCall = created }
            }
            Log.i(TAG, "Current inbound SIP INVITE sent (rtp=$rtpPort)")
        } catch (error: Exception) {
            synchronized(this) {
                if (!ownsInboundStart(gsmCall, expectedGeneration)) return
                Log.e(TAG, "Inbound SIP setup failed: ${error.javaClass.simpleName}")
                tearDown("Inbound SIP setup failed")
            }
            return
        }

        // Timeout: if the server has not even said "ringing" within 30 s, give
        // up.  Once it rings (180), the server's own dial timeout decides; ours
        // only stops a call that rings for ever.  Cutting at 30 s regardless
        // ended calls the softphone was still ringing for — a push-woken
        // phone got about 20 s to answer.
        val sentAt = System.currentTimeMillis()
        fun check(): Unit = synchronized(this) {
            if (generation != expectedGeneration || activeGsmCall !== gsmCall) return@synchronized
            if (bridgeState != BridgeState.SIP_CALLING && bridgeState != BridgeState.SIP_RINGING) return@synchronized
            if (activeSipCall !== sipCall) return@synchronized
            val elapsed = System.currentTimeMillis() - sentAt
            val ringing = sipCall.state == SipCall.State.RINGING
            if (ringing && elapsed < SIP_RING_MAX_MS) {
                schedule(5_000) { check() }
                return@synchronized
            }
            Log.w(TAG, "SIP call timeout — ${if (ringing) "rang ${elapsed / 1000}s" else "no ringing from the server in ${elapsed / 1000}s"}")
            tearDown(if (ringing) "No answer" else "Asterisk not answering")
        }
        schedule(SIP_CALL_TIMEOUT_MS) { check() }
    }

    // ── Outbound flow (SIP → GSM) ──────────────────────

    private fun handleOutboundFlow(sipCall: SipCall, gsmDestination: String) {
        Log.i(TAG, "Outbound flow: dialing GSM $gsmDestination")

        bridgeState = BridgeState.GSM_DIALING
        activeSipCall = sipCall
        warmNativeAudio()
        listener?.onStateChanged(bridgeState, "Dialing $gsmDestination")

        // Send 180 Ringing to SIP caller while GSM dials
        sipCall.originalInvite?.let { invite ->
            val ringing = com.callagent.gateway.sip.SipBuilder.ringing180(invite, sipCall.localTag)
            sipClient.sendTo(ringing, sipCall.remoteContactAddress ?: sipClient.serverAddress)
        }

        val dialGeneration = generation
        if (BuildConfig.ORIGINAL_SIM_NATIVE_SESSION) {
            // Do not race a fast cellular answer against module validation.
            // The SIP reader must remain free to process CANCEL while waiting.
            val preparation = nativeWarmup
            Thread({
                try {
                    val ready = preparation?.awaitAvailable(10000) == true
                    if (generation != dialGeneration || activeSipCall !== sipCall || bridgeState != BridgeState.GSM_DIALING) return@Thread
                    if (!ready) {
                        tearDown("Native audio preparation unavailable", 503 to "Audio Preparation Failed")
                        return@Thread
                    }
                    Log.i(TAG, "Native audio warm-ready before cellular dial")
                    placeOutboundGsmCall(sipCall, gsmDestination, dialGeneration)
                } catch (error: Exception) {
                    if (generation == dialGeneration && activeSipCall === sipCall && bridgeState == BridgeState.GSM_DIALING)
                        tearDown("Native audio preparation failed", 503 to "Audio Preparation Failed")
                }
            }, "GSM-WarmDial").start()
        } else if (GsmCallManager.profile.shizukuPcmBridge) {
            // Keep SIP CANCEL responsive while validating the privileged helper.
            Thread({
                val owned = { generation == dialGeneration && activeSipCall === sipCall && bridgeState == BridgeState.GSM_DIALING }
                try {
                    com.callagent.gateway.rtp.ShizukuPcmRuntime.ensureReady(context, owned)
                    if (owned()) placeOutboundGsmCall(sipCall, gsmDestination, dialGeneration)
                } catch (_: Exception) {
                    if (owned()) tearDown("Shizuku audio unavailable", 503 to "Audio Preparation Failed")
                }
            }, "GSM-Shizuku-Prepare").start()
        } else placeOutboundGsmCall(sipCall, gsmDestination, dialGeneration)
    }

    private fun placeOutboundGsmCall(sipCall: SipCall, gsmDestination: String, expectedGeneration: Long) {
        if (generation != expectedGeneration || activeSipCall !== sipCall || bridgeState != BridgeState.GSM_DIALING) return
        // A SIP login such as "remote" identifies the client, not a SIM.
        // Numeric CID routing keeps its existing explicit-match requirement;
        // without it, only a single eligible local SIM account is accepted.
        val cid = sipCall.callerNumber?.trim()?.takeIf { it.matches(Regex("[+]?[1-9][0-9]{6,14}")) }
        if (!GsmCallManager.makeCall(context, gsmDestination, cid, BuildConfig.ORIGINAL_SIM_NATIVE_DIAL_ROUTES, sipCall.gsmSimSlot)) {
            Log.e(TAG, "Cannot dial GSM: no unique local SIM account")
            tearDown("No matching SIM account", 503 to "No Matching SIM")
        }
    }

    // ── RTP ─────────────────────────────────────────────

    private fun ownsMediaStart(call: SipCall, expectedGeneration: Long): Boolean =
        generation == expectedGeneration && activeSipCall === call &&
            bridgeState != BridgeState.IDLE && bridgeState != BridgeState.TEARING_DOWN

    @Synchronized
    private fun markMediaStarted(owner: SipCall, gen: Long, detail: String): Boolean {
        if (!ownsMediaStart(owner, gen) || activeRtpSession == null) return false
        bridgeState = BridgeState.BRIDGED
        listener?.onStateChanged(bridgeState, detail)
        return true
    }

    private fun startRtp(localPort: Int, remoteAddr: String, remotePort: Int,
                         payloadType: Int, owner: SipCall, gen: Long): Boolean {
        // Capture the call generation at callback admission, not when this
        // deferred thread eventually runs. Never hold the Telecom monitor
        // while root commands or native/audio constructors can block.
        val preparation = synchronized(this) {
            if (!ownsMediaStart(owner, gen) || activeRtpSession != null) return false
            Triple(nativeWarmup, activeNativePcmAttempt,
                activeGsmBootMs.takeIf { it > 0 } ?: android.os.SystemClock.elapsedRealtime())
        }
        forceAllowRecordAudio()
        if (!ownsMediaStart(owner, gen)) return false

        val session = RtpSession(context, localPort, remoteAddr, remotePort, payloadType)
        session.nativeWarmup = preparation.first
        session.nativePcmAttempt = preparation.second
        session.nativeCellularActiveBootMs = preparation.third
        session.sipMediaConfirmed = { owner.mediaConfirmed }

        fun withCurrentSession(action: () -> Unit) = synchronized(this) {
            if (ownsMediaStart(owner, gen) && activeRtpSession === session) action()
        }

        // Only the negotiated event mapping may control the GSM keypad.
        session.telephoneEventPts = setOfNotNull(owner.telephoneEventPt)
        session.dtmfDetector = DtmfDetector(
            // Detector callbacks hold its monitor; stop() flushes it during
            // teardown. Do not acquire the orchestrator monitor in this path.
            onBegin = { digit -> if (ownsMediaStart(owner, gen) && activeRtpSession === session) GsmCallManager.dtmfRelay.begin(digit) },
            onEnd = { digit, _ -> if (ownsMediaStart(owner, gen) && activeRtpSession === session) GsmCallManager.dtmfRelay.end(digit) }
        )

        // Attach the negotiated SRTP keys, if this call has any.  Done before
        // start() so no packet is ever sent or accepted unprotected on a call
        // that agreed to be protected.
        owner.let { call ->
            val local = call.localSrtpKeys
            val remote = call.remoteSrtpKeys
            if (local != null && remote != null) {
                session.srtpSend = SrtpContext(local)
                session.srtpRecv = SrtpContext(remote)
                Log.i(TAG, "SRTP enabled for this call (${local.suite.sdpName})")
            }
        }
        session.listener = object : RtpSession.Listener {
            override fun onRtpStarted() {
                Log.i(TAG, "RTP session started")
            }
            override fun onRtpStopped() {
                synchronized(this@CallOrchestrator) {
                    if (activeRtpSession != null && activeRtpSession !== session) return
                    if (activeRtpSession === session) activeRtpSession = null
                }
                Log.i(TAG, "RTP session stopped")

                // Java/native stream release is not the same as Qualcomm HAL
                // readiness on Pixel 4a. The old deep-buffer output has been
                // observed blocked in AudioFlinger for ~10 seconds after this
                // callback. Keep the next GSM call ringing until that drain
                // window has elapsed, otherwise it can reuse stale TELEPHONY_TX.
                val settleMs = GsmCallManager.profile.audioStopSettleDelayMs
                if (settleMs <= 0) {
                    audioReady = true
                    return
                }
                audioReady = false
                Log.i(TAG, "Checking Qualcomm audio HAL readiness (max wait ${settleMs}ms)")
                waitForAudioHalDrain()
            }
            override fun onRtpError(error: String) = withCurrentSession {
                Log.e(TAG, "RTP error: $error")
                listener?.onError("RTP: $error")
                if (BuildConfig.ORIGINAL_SIM_NATIVE_PCM_TRIAL || GsmCallManager.profile.shizukuPcmBridge)
                    tearDown("PCM transport failed")
            }
            override fun onRtpTimeout() = withCurrentSession {
                Log.w(TAG, "RTP timeout — no audio from Asterisk, tearing down")
                tearDown("RTP timeout")
            }
            override fun onNativePcmTrialEnded(localPassed: Boolean) = withCurrentSession {
                if (BuildConfig.ORIGINAL_SIM_NATIVE_DUPLEX_TRIAL && !BuildConfig.ORIGINAL_SIM_NATIVE_SESSION && localPassed) {
                    Log.i(TAG, "Finite native uplink drained; keep downlink until call owner ends")
                } else {
                    tearDown(if (localPassed) "Native PCM diagnostic completed" else "Native PCM diagnostic failed")
                }
            }
            override fun onRtpStats(stats: String) = withCurrentSession {
                listener?.onRtpStats(stats)
            }
        }
        // Published before start() so a teardown arriving mid-setup can find
        // and stop it rather than leaving an orphaned session holding the
        // audio devices and the RTP socket.
        synchronized(this) {
            if (!ownsMediaStart(owner, gen) || activeRtpSession != null) return false
            val transport = reservedRtpTransport
            if (transport == null || transport.port != localPort) {
                Log.e(TAG, "Missing owned RTP port reservation")
                tearDown("RTP transport unavailable")
                return false
            }
            try { session.adoptTransport(transport) }
            catch (error: Exception) {
                Log.e(TAG, "RTP transport adoption failed: ${error.javaClass.simpleName}")
                transport.close()
                reservedRtpTransport = null
                tearDown("RTP transport unavailable")
                return false
            }
            reservedRtpTransport = null
            activeRtpSession = session
        }
        // SessionStartup also rejects start after stop: teardown can run in
        // the gap after publication without allowing this object to restart.
        session.start()
        if (!ownsMediaStart(owner, gen) || activeRtpSession !== session) {
            Log.d(TAG, "RTP startup superseded; releasing its owned session")
            session.stop()
            synchronized(this) { if (activeRtpSession === session) activeRtpSession = null }
            return false
        }
        return true
    }

    // ── Teardown ────────────────────────────────────────

    @Synchronized
    private fun tearDown(reason: String, sipStatus: Pair<Int, String>? = null) {
        if (bridgeState == BridgeState.IDLE || bridgeState == BridgeState.TEARING_DOWN) return
        bridgeState = BridgeState.TEARING_DOWN
        gsmStateWatchdog?.cancel(false)
        gsmStateWatchdog = null
        diallerInitiated = false
        Log.i(TAG, "Tearing down bridge: $reason")
        reservedRtpTransport?.close()
        reservedRtpTransport = null
        stopUnclaimedWarmup()
        GsmCallManager.cancelPendingDialRoutes()
        GsmCallManager.dtmfRelay.cancel()

        try {
            activeRtpSession?.let {
                audioReady = false
                it.stop()
                // stop() captures final progress before releasing the track.
                // Keep numbers, never a reference to the session/audio buffers.
                lastRtpDiagnostics = it.diagnosticFields()
            }
            activeRtpSession = null

            activeSipCall?.let {
                try {
                    if (it.state != SipCall.State.TERMINATED) {
                        // An INVITE we accepted is ended with BYE; one we never
                        // answered has to be turned down with a final response
                        // instead, which is also the only place the server ever
                        // learns why the GSM leg did not come up.
                        if (it.direction == SipCall.Direction.INBOUND &&
                            it.state != SipCall.State.ANSWERED) {
                            val (code, phrase) = sipStatus ?: (480 to "Temporarily Unavailable")
                            it.reject(code, phrase)
                        } else {
                            it.hangup()
                        }
                    }
                } catch (e: Exception) {
                    Log.e(TAG, "Error ending SIP call: ${e.message}")
                }
                sipClient.removeCall(it.callId)
            }
            activeSipCall = null
            activeNativePcmAttempt = null

            // In the outbound flow Telecom can create the Call object and
            // publish it to GsmCallManager just before the InCallService
            // state callback reaches this class.  Prefer our tracked object,
            // but fall back to the manager's object so a SIP CANCEL during GSM
            // ringing cannot leave the cellular leg ringing indefinitely.
            val gsmCallToDisconnect = activeGsmCall ?: GsmCallManager.activeCall
            gsmCallToDisconnect?.let { call ->
                try {
                    // Always disconnect — not just when ACTIVE.  If the SIP
                    // call fails before GSM is answered, the ringing GSM call
                    // was left dangling (S4 Mini: "second call never answered").
                    // Call.disconnect() works for RINGING, DIALING, and ACTIVE.
                    call.disconnect()
                } catch (e: Exception) {
                    Log.e(TAG, "Error disconnecting GSM: ${e.message}")
                }
            }
            activeGsmCall = null
            activeGsmBootMs = 0
            pendingIncoming = null
            pendingRtpAddr = null
        } finally {
            bridgeState = BridgeState.IDLE
            generation++
            lastStateChangeTime = System.currentTimeMillis()
            listener?.onStateChanged(BridgeState.IDLE, reason)
            Log.i(TAG, "Bridge torn down: $reason")
        }
    }

    // ── Utility ─────────────────────────────────────────

    /** Keep the advertised even port bound until its media session takes ownership. */
    private fun reserveRtpTransport(owned: () -> Boolean): RtpSocketReservation? {
        val created = RtpSocketReservation.reserve(RTP_PORT_MIN, RTP_PORT_MAX)
        return synchronized(this) {
            if (!owned() || reservedRtpTransport != null) {
                created.close()
                null
            } else {
                reservedRtpTransport = created
                created
            }
        }
    }

    /** Release only this producer's unclaimed lease, never a newer call's port. */
    @Synchronized
    private fun releaseRtpReservation(transport: RtpSocketReservation) {
        if (reservedRtpTransport === transport) {
            reservedRtpTransport = null
            transport.close()
        }
    }

    /**
     * Force-allow RECORD_AUDIO via appops using root (Magisk).
     *
     * Android's AppOpsService revokes RECORD_AUDIO (app op 27) for
     * foreground services when the screen is off.  This must be
     * re-asserted before EVERY call, not just at startup.
     *
     * CRITICAL: Must use --uid flag to set the UID-level mode.
     * `appops set <pkg>` sets the package mode, but AudioFlinger checks
     * the UID mode (set by PermissionController).  UID mode overrides
     * package mode, so without --uid the allow is ineffective on cold boot.
     */
    private fun forceAllowRecordAudio() {
        if (GsmCallManager.profile.shizukuPcmBridge) return
        try {
            val pkg = context.packageName
            val uidProbe = if (Build.VERSION.SDK_INT >= 29) "--uid " else ""
            // This sits directly between the call being answered and the first
            // frame of audio, so ask before acting: one `appops get` costs a
            // single root round-trip, where the grant sequence below is eight
            // commands and forks an app_process for each of pm/appops/cmd.
            // In the steady state the permission is already allowed and this
            // returns immediately.
            val probe = RootShell.execForOutput(
                "appops get ${uidProbe}$pkg RECORD_AUDIO 2>&1"
            )
            if (probe.contains("allow", ignoreCase = true)) {
                Log.i(TAG, "appops RECORD_AUDIO already allow — skipping grant")
                return
            }
            Log.w(TAG, "appops RECORD_AUDIO not allowed [$probe] — granting")
            val t0 = System.currentTimeMillis()
            // Capture all output (2>&1) for diagnosis.  appops get is LAST
            // so exit code reflects verification, not a stray killall.
            val autoRevoke = if (Build.VERSION.SDK_INT >= 30)
                "appops set $pkg AUTO_REVOKE_PERMISSIONS_IF_UNUSED ignore 2>&1; " else ""
            val uidFlag = if (Build.VERSION.SDK_INT >= 29) "--uid " else ""
            val result = RootShell.execForOutput(
                "killall com.google.android.permissioncontroller 2>/dev/null; " +
                "killall com.android.permissioncontroller 2>/dev/null; " +
                "pm grant $pkg android.permission.RECORD_AUDIO 2>&1; " +
                autoRevoke +
                "appops set ${uidFlag}$pkg RECORD_AUDIO allow 2>&1; " +
                "appops set $pkg RECORD_AUDIO allow 2>&1; " +
                "killall com.google.android.permissioncontroller 2>/dev/null; " +
                "killall com.android.permissioncontroller 2>/dev/null; " +
                "appops get ${uidFlag}$pkg RECORD_AUDIO 2>&1"
            )
            val elapsed = System.currentTimeMillis() - t0
            val allowed = result.contains("allow", ignoreCase = true)
            Log.i(TAG, "appops RECORD_AUDIO: [$result] ok=$allowed (${elapsed}ms)")

            if (!allowed) {
                val fb = RootShell.execForOutput(
                    "cmd appops set ${uidFlag}$pkg RECORD_AUDIO allow 2>&1; " +
                    "cmd appops set $pkg RECORD_AUDIO allow 2>&1; " +
                    "cmd appops get ${uidFlag}$pkg RECORD_AUDIO 2>&1"
                )
                Log.w(TAG, "appops fallback cmd: [$fb]")
            } else {
                Log.d(TAG, "appops RECORD_AUDIO verified: allow")
            }
        } catch (e: Exception) {
            Log.w(TAG, "appops force-allow failed: ${e.message}")
        }
    }

    /** Force-reset bridge to IDLE, clearing all state.  Used to recover from
     *  stale states where the normal tearDown path was never triggered. */
    @Synchronized
    private fun forceReset(reason: String) {
        Log.w(TAG, "Force-resetting bridge: $reason")
        reservedRtpTransport?.close()
        reservedRtpTransport = null
        stopUnclaimedWarmup()
        gsmStateWatchdog?.cancel(false)
        gsmStateWatchdog = null
        try {
            activeRtpSession?.let {
                audioReady = false
                it.stop()
            }
        } catch (_: Exception) {}
        activeRtpSession = null
        try {
            activeSipCall?.let {
                if (it.state != SipCall.State.TERMINATED) it.hangup()
                sipClient.removeCall(it.callId)
            }
        } catch (_: Exception) {}
        activeSipCall = null
        try {
            activeGsmCall?.disconnect()
        } catch (_: Exception) {}
        activeGsmCall = null
        activeGsmBootMs = 0
        pendingIncoming = null
        pendingRtpAddr = null
        diallerInitiated = false
        bridgeState = BridgeState.IDLE
        generation++
        lastStateChangeTime = System.currentTimeMillis()
        listener?.onStateChanged(BridgeState.IDLE, reason)
        Log.i(TAG, "Bridge force-reset complete: $reason")
    }

    companion object {
        private const val TAG = "CallOrchestrator"
        private const val SIP_CALL_TIMEOUT_MS = 30_000L
        /** Safety net once the server reports ringing (its own dial timeout normally ends it first). */
        private const val SIP_RING_MAX_MS = 70_000L
        private const val GSM_DIAL_TIMEOUT_MS = 45_000L
        /** If bridge is non-IDLE for this long, consider it stale */
        private const val STALE_STATE_TIMEOUT_MS = 60_000L
        private const val AUDIO_READY_POLL_MS = 100L
        private const val AUDIO_READY_WAIT_TIMEOUT_MS = 30_000L
        private const val RTP_STOP_WAIT_TIMEOUT_MS = 10_000L
        private const val AUDIO_HAL_PROBE_TIMEOUT_MS = 1_500L

        private const val RTP_PORT_MIN = 30000
        private const val RTP_PORT_MAX = 40000

        /** Placeholder shown in settings until a real MSISDN is entered. */
        private const val DEFAULT_OWN_NUMBER = "+49123123123123"

        /** Shortest Request-URI user we will believe is a number to dial. */
        private const val MIN_DIALABLE_DIGITS = 3
    }
}
