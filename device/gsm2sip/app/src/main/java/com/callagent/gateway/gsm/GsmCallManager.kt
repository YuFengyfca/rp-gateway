package com.callagent.gateway.gsm

import android.annotation.SuppressLint
import android.content.Context
import android.media.AudioManager
import android.media.AudioAttributes
import android.net.Uri
import android.os.Bundle
import android.os.Build
import android.os.SystemClock
import com.callagent.gateway.BuildConfig
import android.os.Handler
import android.os.Looper
import android.telecom.Call
import android.telecom.DisconnectCause
import android.telecom.CallAudioState
import android.telecom.InCallService
import android.telecom.PhoneAccountHandle
import android.telecom.PhoneAccount
import android.telecom.TelecomManager
import android.telephony.SubscriptionManager
import android.telephony.TelephonyManager
import android.util.Log
import com.callagent.gateway.DeviceProfile
import com.callagent.gateway.RootShell

/**
 * GSM call manager: answers/makes/hangs up GSM calls, tracks state.
 *
 * Calls are controlled through the InCallService (GsmCallService).
 * Audio routing uses device-specific mixer controls via [DeviceProfile].
 *
 * SIP→GSM: AudioTrack (USAGE_MEDIA / deep-buffer) → incall_music →
 * HAL injects STREAM_MUSIC digitally into voice TX (uplink).
 *
 * GSM→SIP: VOICE_CALL capture provides digital uplink+downlink audio.
 *
 * ALL tinymix commands are batched into a single su call to minimise
 * JVM spawning on low-end devices.
 */
object GsmCallManager {

    private const val TAG = "GsmCallManager"


    /** Active device profile — initialized on first use. */
    val profile: DeviceProfile by lazy { DeviceProfile.detect() }

    // Current active GSM call
    @Volatile var activeCall: Call? = null; private set
    @Volatile var activeCallState: Int = Call.STATE_NEW; private set

    /**
     * Why the last GSM call ended.
     *
     * Read at STATE_DISCONNECTED and kept, because the bridge tears down
     * afterwards and the Call object may be invalidated by then — and the
     * cause is what decides the SIP status the server is told.
     */
    @Volatile var lastDisconnectCause: DisconnectCause? = null
        private set
    @Volatile var inCallService: InCallService? = null; private set

    @Volatile var listener: Listener? = null
    private val bridgeVolumes = AudioVolumeLease()
    @Volatile private var bridgeAudioManager: AudioManager? = null
    private data class SlotDial(val slot: Int,val account: PhoneAccountHandle,val destination: String,val at: Long)
    @Volatile private var slotDial: SlotDial? = null

    private fun verifyDialSlot(call: Call) {
        val request=slotDial ?: return
        if(SystemClock.elapsedRealtime()-request.at !in 0..10000L)return
        if(call.details?.handle?.schemeSpecificPart!=request.destination)return
        val actual=call.details?.accountHandle ?: return
        Log.i(TAG,"SIM_SLOT_ACTUAL slot=${request.slot} matches=${actual==request.account}")
        slotDial=null
    }

    /** Optional callback for routing important audio diagnostics to the
     *  app log viewer (Settings tab).  Set by GatewayService. */
    @Volatile var logCallback: ((String) -> Unit)? = null

    /** Log to both Android logcat AND the app log viewer. */
    private fun appLog(msg: String) {
        Log.i(TAG, msg)
        logCallback?.invoke(msg)
    }

    /**
     * Key presses from the SIP side, played on the GSM call.
     *
     * Call.playDtmfTone()/stopDtmfTone() go through Telecom to the telephony
     * stack, which signals them the right way for the bearer: RFC 4733 events
     * on VoLTE/VoWiFi, START/STOP DTMF to the modem on a circuit-switched
     * call.  Either way the IVR receives a clean digit, which in-band tones
     * squeezed through AMR do not reliably give it.
     */
    val dtmfRelay = com.callagent.gateway.rtp.DtmfRelay(
        sink = object : com.callagent.gateway.rtp.DtmfSink {
            override fun start(digit: Char) {
                val call = activeCall ?: throw IllegalStateException("no GSM call")
                if (activeCallState != Call.STATE_ACTIVE) {
                    throw IllegalStateException("GSM call not active (state=$activeCallState)")
                }
                call.playDtmfTone(digit)
            }
            override fun stop() {
                activeCall?.stopDtmfTone()
            }
        },
        log = { appLog(it) }
    )

    interface Listener {
        /** Incoming GSM call ringing — caller number provided */
        fun onIncomingGsmCall(call: Call, number: String)
        /** GSM call connected (active) */
        fun onGsmCallActive(call: Call)
        /** GSM call state changed */
        fun onGsmCallStateChanged(call: Call, state: Int)
        /** GSM call ended */
        fun onGsmCallEnded(call: Call)
    }

    // ── InCallService callbacks ─────────────────────────

    fun onCallAdded(call: Call, service: InCallService) {
        inCallService = service
        val current = activeCall
        if (current != null && current !== call) {
            if (current.state != Call.STATE_DISCONNECTED) {
                // One bridge owns the audio path. A waiting call must not
                // replace that owner before the orchestrator rejects it.
                Log.i(TAG, "Secondary GSM call leaves current bridge ownership unchanged")
                if (call.state == Call.STATE_RINGING) {
                    val number = call.details?.handle?.schemeSpecificPart ?: "unknown"
                    listener?.onIncomingGsmCall(call, number)
                }
                return
            }
            // Telecom may expose a terminal Call before its final callback.
            activeCall = null
            activeCallState = Call.STATE_DISCONNECTED
            awaitingRemoval = current
            notifyCallEnded(current)
        }
        if (activeCall == null && awaitingRemoval != null) {
            // Complete the previous call's restoration before a new call can
            // capture its starting volumes. Its late removal is then inert.
            if (!restoreAudio()) {
                appLog("Previous call audio restoration unconfirmed; new call not admitted")
                try {
                    if (call.state == Call.STATE_RINGING) call.reject(false, "") else call.disconnect()
                } catch (error: Exception) { Log.w(TAG, "Cannot end unadmitted call: ${error.javaClass.simpleName}") }
                return
            }
            awaitingRemoval?.let(dialRoutes::release)
            awaitingRemoval = null
        }
        activeCall = call
        activeCallState = call.state
        lastDisconnectCause = null
        // Release the previous call's object; the dedupe only needs to span
        // one call's own disconnect.
        endedCall = null

        val number = call.details?.handle?.schemeSpecificPart ?: "unknown"

        when (call.state) {
            Call.STATE_RINGING -> {
                Log.i(TAG, "Incoming GSM call from $number")
                // Silence the ringtone immediately — this is a gateway device,
                // not a user-facing phone.  The call will be auto-answered
                // once the SIP leg is established.
                try {
                    val am = service.getSystemService(Context.AUDIO_SERVICE) as AudioManager
                    am.setStreamVolume(AudioManager.STREAM_RING, 0, 0)
                } catch (e: Exception) {
                    Log.w(TAG, "Ringer silence failed: ${e.message}")
                }
                listener?.onIncomingGsmCall(call, number)
            }
            Call.STATE_DIALING, Call.STATE_CONNECTING -> {
                verifyDialSlot(call)
                Log.i(TAG, "Outgoing GSM call to $number")
                prepareDialRoutes(call)
            }
            Call.STATE_ACTIVE -> {
                activeClock.note(call, SystemClock.elapsedRealtime())
                Log.i(TAG, "GSM call active: $number")
                configureAudioBridge()
                listener?.onGsmCallActive(call)
            }
        }
    }

    /** The call already reported as ended, so it is reported exactly once.
     *
     *  A disconnect arrives twice: once as a STATE_DISCONNECTED callback and
     *  again as onCallRemoved.  Both used to fire onGsmCallEnded, so the
     *  orchestrator tore the bridge down twice for one call — harmless only
     *  because tearDown happens to be state-guarded, which is not a property
     *  worth depending on. */
    @Volatile private var endedCall: Call? = null
    private var awaitingRemoval: Call? = null
    private val dialRoutes = DialRoutePreparation(SystemClock::elapsedRealtime)
    private val activeClock = CallActiveClock<Call>()

    fun activeSinceBootMs(call: Call): Long = if (activeCall === call) activeClock.get(call) else 0


    /**
     * The caller as the SIP side should see it: (number, display name).  A
     * withheld / unknown / payphone caller has no usable number; it is sent
     * as "anonymous" with a name instead of the literal word "unknown", which
     * softphones showed and offered to call back.
     */
    fun callerOf(call: Call?): Pair<String, String> {
        val d = call?.details
        val number = d?.handle?.schemeSpecificPart.orEmpty()
        return when {
            d?.handlePresentation == android.telecom.TelecomManager.PRESENTATION_RESTRICTED -> "anonymous" to "Withheld"
            d?.handlePresentation == android.telecom.TelecomManager.PRESENTATION_PAYPHONE -> "anonymous" to "Payphone"
            number.isBlank() || d?.handlePresentation == android.telecom.TelecomManager.PRESENTATION_UNKNOWN ->
                "anonymous" to "Unknown"
            else -> number to number
        }
    }



    private fun notifyCallEnded(call: Call) {
        activeClock.clear(call)
        if (endedCall === call) return
        endedCall = call
        listener?.onGsmCallEnded(call)
    }

    /**
     * Telecom has unbound the InCallService.
     *
     * [inCallService] is a static reference to a Service — a full Context —
     * and nothing ever cleared it, so every unbind/rebind cycle (dialer role
     * change, service restart) left the previous instance pinned for the life
     * of the process.
     */
    fun onServiceUnbound(service: InCallService) {
        if (inCallService === service) {
            inCallService = null
            Log.i(TAG, "InCallService unbound")
            if (activeCall == null && bridgeAudioManager != null) restoreAudio()
        }
    }

    fun onCallRemoved(call: Call) {
        Log.i(TAG, "GSM call removed")
        if (activeCall !== call && !(activeCall == null && awaitingRemoval === call)) {
            Log.d(TAG, "Non-owner GSM removal leaves bridge audio unchanged")
            return
        }
        activeCall = null
        activeCallState = Call.STATE_DISCONNECTED
        awaitingRemoval = call
        if (restoreAudio()) { dialRoutes.release(call); awaitingRemoval = null }
        notifyCallEnded(call)
    }

    fun onCallStateChanged(call: Call, state: Int) {
        if (activeCall !== call) {
            if (state == Call.STATE_RINGING && call.state == Call.STATE_RINGING) {
                val service = inCallService
                if (activeCall == null && service != null) onCallAdded(call, service)
                else {
                    val number = call.details?.handle?.schemeSpecificPart ?: "unknown"
                    listener?.onIncomingGsmCall(call, number)
                }
            }
            return
        }
        activeCallState = state

        when (state) {
            Call.STATE_DIALING -> { verifyDialSlot(call);prepareDialRoutes(call) }
            Call.STATE_RINGING -> {
                // Handle calls that arrive as STATE_NEW in onCallAdded and
                // transition to RINGING via the callback.  Without this,
                // the orchestrator never learns about the incoming call.
                val number = call.details?.handle?.schemeSpecificPart ?: "unknown"
                Log.i(TAG, "GSM call ringing: $number (via state change)")
                listener?.onIncomingGsmCall(call, number)
            }
            Call.STATE_ACTIVE -> {
                activeClock.note(call, SystemClock.elapsedRealtime())
                Log.i(TAG, "GSM call active")
                configureAudioBridge()
                listener?.onGsmCallActive(call)
            }
            Call.STATE_DISCONNECTED -> {
                lastDisconnectCause = try {
                    call.details?.disconnectCause
                } catch (e: Exception) {
                    Log.w(TAG, "Disconnect cause unavailable: ${e.message}")
                    null
                }
                Log.i(TAG, "GSM call disconnected (cause=${lastDisconnectCause?.code})")
                awaitingRemoval = call
                activeCall = null
                notifyCallEnded(call)
            }
        }
        listener?.onGsmCallStateChanged(call, state)
    }

    // ── Call control ────────────────────────────────────

    /** Answer a ringing GSM call */
    fun answerCall(call: Call? = activeCall) {
        call?.let {
            Log.i(TAG, "Answering GSM call")
            it.answer(it.details.videoState)
        }
    }

    /** Reject a ringing GSM call */
    fun rejectCall(call: Call? = activeCall) {
        call?.let {
            Log.i(TAG, "Rejecting GSM call")
            it.reject(false, "")
        }
    }

    /** Hang up active GSM call */
    fun hangupCall(call: Call? = activeCall) {
        call?.let {
            // Identify the local caller without retaining numbers or intent data.
            // A SIP BYE alone does not establish who first requested teardown.
            val origin = Throwable().stackTrace.take(16).joinToString(" <- ") {
                "${it.className}.${it.methodName}:${it.lineNumber}"
            }
            Log.i(TAG, "Hanging up GSM call; state=${it.state}; origin=$origin")
            it.disconnect()
        }
    }

    /** Place outgoing GSM call via the SIM */
    /**
     * Place an outgoing GSM call.
     *
     * Uses TelecomManager.placeCall rather than startActivity(ACTION_CALL).
     * The gateway dials from a foreground service with no visible Activity,
     * and Android 15+ blocks background activity launches, so the intent form
     * never reaches Telecom at all — it is dropped with BAL_BLOCK and the call
     * simply never happens.  placeCall is a binder call into Telecom, needs no
     * Activity, and we hold CALL_PHONE (plus CALL_PRIVILEGED as a priv-app);
     * as the default dialer, Telecom hands the call back to our InCallService.
     *
     * Always provide a uniquely selected SIM account. If Telecom refuses,
     * stop instead of opening a background activity on an unspecified SIM.
     */
    /**
     * True for dial strings that are MMI/USSD codes rather than phone numbers
     * — anything containing '*' or '#', e.g. *132# (balance) or *#06# (IMEI).
     *
     * These must never reach placeCall: Telecom rejects them with
     * "Connection is null, DIALED_MMI", and on this build that took
     * TelephonyConnectionService down with it.
     */
    fun isMmiCode(dialString: String): Boolean {
        val s = dialString.trim()
        return s.isNotEmpty() && (s.contains('*') || s.contains('#'))
    }

    /**
     * Run an MMI/USSD code and report the network's answer via [onResult].
     *
     * USSD codes (those ending in '#') go through sendUssdRequest, which hands
     * the reply back to us so it can be logged — useful on a headless gateway
     * where nobody is watching for a system dialog.  Anything else (IMEI
     * lookups, call-forwarding shortcuts) goes to Telecom's own MMI handling.
     */
    @SuppressLint("MissingPermission")
    fun sendMmi(context: Context, dialString: String, onResult: (String) -> Unit) {
        val code = dialString.trim()
        if (code.endsWith("#")) {
            try {
                val telephony =
                    context.getSystemService(Context.TELEPHONY_SERVICE) as TelephonyManager
                telephony.sendUssdRequest(
                    code,
                    object : TelephonyManager.UssdResponseCallback() {
                        override fun onReceiveUssdResponse(
                            tm: TelephonyManager, request: String, response: CharSequence
                        ) {
                            Log.i(TAG, "USSD $request → $response")
                            onResult(response.toString())
                        }

                        override fun onReceiveUssdResponseFailed(
                            tm: TelephonyManager, request: String, failureCode: Int
                        ) {
                            Log.w(TAG, "USSD $request failed (code $failureCode)")
                            onResult("USSD $request failed (code $failureCode)")
                        }
                    },
                    Handler(Looper.getMainLooper())
                )
                return
            } catch (e: Exception) {
                Log.w(TAG, "sendUssdRequest failed (${e.message}) — falling back to Telecom")
            }
        }
        try {
            val telecom = context.getSystemService(Context.TELECOM_SERVICE) as TelecomManager
            val handled = telecom.handleMmi(code)
            onResult(if (handled) "MMI $code sent" else "MMI $code not recognised")
        } catch (e: Exception) {
            onResult("MMI $code failed: ${e.message}")
        }
    }

    @SuppressLint("MissingPermission")
    fun makeCall(context: Context, destination: String, outboundCid: String? = null, prepareRoutesOnDial: Boolean = false, requestedSimSlot: Int? = null): Boolean {
        Log.i(TAG, "Making GSM call to $destination (outbound CID=${outboundCid ?: "none"})")
        val uri = Uri.fromParts("tel", destination, null)
        val telecom = context.getSystemService(Context.TELECOM_SERVICE) as TelecomManager
        val account = try {
            if (requestedSimSlot != null) findPhoneAccountForSlot(context, telecom, requestedSimSlot)
            else if (outboundCid != null) findPhoneAccountForCid(context, telecom, outboundCid)
            else simAccounts(telecom).singleOrNull()
        } catch (e: Exception) {
            Log.e(TAG, "SIM account selection failed: ${e.message}")
            null
        }
        if (account == null) {
            Log.e(TAG, "No unique SIM account; refusing to dial")
            return false
        }
        try {
            val extras = Bundle()
            extras.putParcelable(TelecomManager.EXTRA_PHONE_ACCOUNT_HANDLE, account)
            Log.i(TAG, "Unique SIM phone account selected")
            if (prepareRoutesOnDial && !dialRoutes.arm(destination)) return false
            slotDial=requestedSimSlot?.let { SlotDial(it,account,destination,SystemClock.elapsedRealtime()) }
            telecom.placeCall(uri, extras)
            return true
        } catch (e: Exception) {
            slotDial=null
            if (prepareRoutesOnDial) dialRoutes.cancelPending()
            Log.w(TAG, "placeCall failed (${e.message}) — call was not repeated")
        }
        // An ACTION_CALL intent cannot reliably carry the selected account
        // from a background service.  Refuse rather than dial on the wrong SIM.
        return false
    }

    @SuppressLint("MissingPermission", "NewApi")
    private fun findPhoneAccountForSlot(context: Context,telecom: TelecomManager,slot: Int): PhoneAccountHandle? {
        if(slot !in 1..2)return null
        val accounts=simAccounts(telecom)
        if(Build.VERSION.SDK_INT>=30) {
            val phone=context.getSystemService(TelephonyManager::class.java)
            val subscriptions=context.getSystemService(SubscriptionManager::class.java)
            return accounts.filter { account ->
                val sub=SubscriptionApiCompat.lookup(Build.VERSION.SDK_INT){phone.getSubscriptionId(account)}
                sub!=null&&subscriptions.getActiveSubscriptionInfo(sub)?.simSlotIndex==slot-1
            }.singleOrNull()
        }
        if(Build.VERSION.SDK_INT!=29 || Build.MODEL!="TYH211U")return null
        val fingerprint=readRootSimSlots(context)[slot] ?: return null
        // Re-enumerate after the slow helper, so a removed/replaced account is not reused.
        return simAccounts(telecom).filter { SimSlotAccountProbe.fingerprint(it)==fingerprint }.singleOrNull()
    }

    /** Read the incoming Call's actual account. Missing metadata never means SIM 1. */
    @SuppressLint("MissingPermission", "NewApi")
    fun simSlotOf(context: Context, call: Call): Int? = try {
        val account=call.details?.accountHandle
        val telecom=context.getSystemService(TelecomManager::class.java)
        if(account==null || account !in simAccounts(telecom)) null else {
            val slot=if(Build.VERSION.SDK_INT>=30) {
                val phone=context.getSystemService(TelephonyManager::class.java)
                val subscriptions=context.getSystemService(SubscriptionManager::class.java)
                val sub=SubscriptionApiCompat.lookup(Build.VERSION.SDK_INT){phone.getSubscriptionId(account)}
                sub?.let { subscriptions.getActiveSubscriptionInfo(it)?.simSlotIndex?.plus(1) }
            } else if(Build.VERSION.SDK_INT==29 && Build.MODEL=="TYH211U") {
                readRootSimSlots(context).entries.singleOrNull { it.value==SimSlotAccountProbe.fingerprint(account) }?.key
            } else null
            if(call.details?.accountHandle==account && account in simAccounts(telecom))slot?.takeIf { it in 1..2 } else null
        }
    } catch(error: Exception) { Log.w(TAG,"Incoming SIM metadata unavailable: ${error.javaClass.simpleName}");null }

    private fun readRootSimSlots(context: Context): Map<Int,String> {
        val apk=context.applicationInfo.sourceDir
        require(Regex("/[A-Za-z0-9_./=+-]+\\.apk").matches(apk))
        val result=RootShell.execForOutput("CLASSPATH='$apk' timeout 4 app_process / com.callagent.gateway.gsm.SimSlotAccountProbe --read-only 2>/dev/null",5000)
        return SimSlotAccounts.parse(result,SystemClock.elapsedRealtime())
    }

    @SuppressLint("MissingPermission")
    private fun simAccounts(telecom: TelecomManager): List<PhoneAccountHandle> =
        telecom.callCapablePhoneAccounts.filter { handle ->
            telecom.getPhoneAccount(handle)?.hasCapabilities(PhoneAccount.CAPABILITY_SIM_SUBSCRIPTION) == true
        }

    /** Read-only preflight; never places a call or exposes account identities. */
    fun eligibleSimAccountCount(context: Context): Int =
        simAccounts(context.getSystemService(Context.TELECOM_SERVICE) as TelecomManager).size

    /**
     * Resolve an outbound caller ID to the PhoneAccount belonging to that SIM.
     * The configured own_number_slot_N values are deliberately used instead
     * of the number reported by the SIM: carriers often leave line1Number
     * blank or expose it in a different format.
     */
    @SuppressLint("MissingPermission", "NewApi") // API 30 lookup is gated by SubscriptionApiCompat.
    private fun findPhoneAccountForCid(
        context: Context,
        telecom: TelecomManager,
        outboundCid: String
    ): PhoneAccountHandle? {
        val prefs = context.getSharedPreferences("gateway", Context.MODE_PRIVATE)
        val configuredFallback = prefs.getString("own_number", "")?.trim().orEmpty()
        val accounts = try {
            simAccounts(telecom)
        } catch (e: Exception) {
            Log.w(TAG, "Could not enumerate phone accounts: ${e.message}")
            return null
        }

        val tm = context.getSystemService(TelephonyManager::class.java)
        val sm = context.getSystemService(SubscriptionManager::class.java)
        // The legacy own_number value was assigned to the lowest active slot
        // when the per-SIM fields were introduced.  Do not apply it to every
        // account on a dual-SIM phone, or an unset slot could steal the match.
        val lowestActiveSlot = try {
            sm.activeSubscriptionInfoList
                ?.map { it.simSlotIndex }
                ?.filter { it >= 0 }
                ?.minOrNull()
        } catch (_: Exception) {
            null
        }
        val matches = mutableListOf<PhoneAccountHandle>()
        for (account in accounts) {
            val subId = try {
                SubscriptionApiCompat.lookup(Build.VERSION.SDK_INT) { tm.getSubscriptionId(account) }
            } catch (e: Exception) {
                Log.w(TAG, "Could not resolve subscription for phone account: ${e.message}")
                SubscriptionManager.INVALID_SUBSCRIPTION_ID
            }
            if (subId == null || subId == SubscriptionManager.INVALID_SUBSCRIPTION_ID) continue

            val slot = try {
                sm.getActiveSubscriptionInfo(subId)?.simSlotIndex ?: -1
            } catch (e: Exception) {
                Log.w(TAG, "Could not resolve SIM slot for subscription $subId: ${e.message}")
                -1
            }
            if (slot < 0) continue

            val slotNumber = prefs.getString("own_number_slot_$slot", "")
                ?.trim()
                ?.ifEmpty { null }
            val configured = slotNumber ?: if (accounts.size == 1 || slot == lowestActiveSlot) {
                configuredFallback
            } else {
                ""
            }
            if (configured.isNotEmpty() && samePhoneNumber(outboundCid, configured)) {
                Log.i(TAG, "Outbound CID $outboundCid matched SIM slot $slot (subscription $subId)")
                matches += account
            } else {
                Log.d(TAG, "SIM slot $slot candidate number=${configured.ifEmpty { "unset" }} did not match CID $outboundCid")
            }
        }
        if (matches.size != 1) {
            Log.w(TAG, "Outbound CID $outboundCid matched ${matches.size} SIM accounts; cannot select a unique SIM")
            return null
        }
        return matches.single()
    }

    private fun samePhoneNumber(first: String, second: String): Boolean {
        val a = first.filter(Char::isDigit)
        val b = second.filter(Char::isDigit)
        if (a.length < 10 || b.length < 10) return false
        if (a == b) return true
        // US national numbers may be configured with or without +1.  Do not
        // match arbitrary last-seven/last-ten digits across other countries.
        return (a.length == 11 && a.startsWith('1') && a.drop(1) == b) ||
            (b.length == 11 && b.startsWith('1') && b.drop(1) == a)
    }

    /** Music volume percent — from device profile. */
    /**
     * Manual trim on the agent's level into the GSM uplink, -3..+3, 0 being
     * the device profile's own value.
     *
     * It multiplies [DeviceProfile.playbackGain] rather than the music stream
     * volume, because the stream is not where the loudness lives: it clips
     * above about 14% on the devices that inject through incall_music, so
     * raising it buys distortion rather than level.  The digital gain applied
     * before the AudioTrack write is the one that carries.
     *
     * Steps are geometric so a step means the same thing on a profile that
     * starts at gain 1 and one that starts at 2.
     */
    @Volatile var agentVolumeStep: Int = 0

    private val AGENT_GAIN_FACTORS =
        doubleArrayOf(0.40, 0.55, 0.75, 1.0, 1.4, 2.0, 2.8)

    /** Multiplier the step asks for, 1.0 at step 0. */
    val agentGainFactor: Double
        get() = AGENT_GAIN_FACTORS[agentVolumeStep.coerceIn(-3, 3) + 3]

    val MUSIC_VOL_PERCENT: Int get() = profile.musicVolPercent

    /** Run mixer discovery once on first audio bridge setup. */
    @Volatile private var discoveryDone = false

    private fun runMixerDiscovery() {
        if (discoveryDone) return
        discoveryDone = true
        Thread({
            try {
                val discovery = DeviceProfile.discoverMixerControls(profile)
                for (line in discovery.lines()) {
                    if (line.isNotBlank()) Log.i(TAG, "MixerDiscovery: $line")
                }
                // Send summary to app log viewer (not the full dump)
                val cards = discovery.lines()
                    .filter { it.contains("[") && it.contains("]") && it.contains(":") }
                    .joinToString(", ") { it.trim() }
                val tinymix = if (DeviceProfile.tinymixBin.isNotEmpty())
                    DeviceProfile.tinymixBin else "NOT FOUND"
                appLog("ALSA: tinymix=$tinymix cards=[$cards]")
            } catch (e: Exception) {
                appLog("Mixer discovery failed: ${e.message}")
            }
        }, "MixerDiscovery").start()
    }

    /** Configure audio for GSM↔SIP bridge using the active device profile. */
    fun cancelPendingDialRoutes() = dialRoutes.cancelPending()
    fun ownsDialRoutePreparation(call: Call): Boolean = activeCall === call && dialRoutes.owns(call)

    private fun prepareDialRoutes(call: Call) {
        if (!BuildConfig.ORIGINAL_SIM_NATIVE_DIAL_ROUTES || activeCall !== call ||
            activeCallState != Call.STATE_DIALING || dialRoutes.owns(call)) return
        val number = call.details?.handle?.schemeSpecificPart ?: return
        if (dialRoutes.claim(call, number)) {
            Log.i(TAG, "Preparing owned outbound route while DIALING")
            configureAudioBridge(prepareDialing = true)
            listener?.onGsmCallStateChanged(call, Call.STATE_DIALING)
        }
    }

    private fun configureAudioBridge(prepareDialing: Boolean = false) {
        // The shell bridge owns audio objects; do not apply legacy mixer or volume hacks.
        if (profile.shizukuPcmBridge) return
        try {
            // Run ALSA mixer discovery on first call for diagnostics
            runMixerDiscovery()

            inCallService?.let { service ->
                val audioManager = service.getSystemService(Context.AUDIO_SERVICE) as? AudioManager
                val bridgeCall = activeCall ?: return@let
                fun ownsAudio(): Boolean = activeCall === bridgeCall &&
                    (activeCallState == Call.STATE_ACTIVE ||
                        prepareDialing && activeCallState == Call.STATE_DIALING && dialRoutes.owns(bridgeCall))
                if (!ownsAudio() || audioManager == null) return@let
                if (!bridgeVolumes.capture(bridgeCall) {
                    AudioVolumeLease.Levels(audioManager.getStreamVolume(AudioManager.STREAM_MUSIC),
                        audioManager.getStreamVolume(AudioManager.STREAM_VOICE_CALL))
                }) return@let
                bridgeAudioManager = audioManager

                // Samsung HAL params (incall_music_enabled, g_call_path, etc.)
                // are NOT set here — they fire in RtpSession.enableIncallMusic()
                // AFTER the AudioRecord is running.  Setting them before capture
                // kills VOICE_CALL capture (confirmed v2.8.33).

                if (profile.requireSpeakerMode) {
                    service.setAudioRoute(CallAudioState.ROUTE_SPEAKER)
                }

                run {
                    // Mute through Telecom as well as AudioManager.  Telecom
                    // owns the call's mute state and re-applies it whenever the
                    // audio route changes, so an AudioManager-only mute can be
                    // quietly undone underneath us.
                    try {
                        service.setMuted(profile.silenceLocalAudio)
                        appLog("Telecom mute requested=${profile.silenceLocalAudio}")
                    } catch (e: Exception) {
                        Log.w(TAG, "Telecom setMuted failed: ${e.message}")
                    }
                }

                audioManager?.let { am ->
                    // Do NOT set isMicrophoneMute = true here!
                    // v2.8.50: Samsung Exynos HAL interprets mic mute as "mute
                    // entire voice uplink to modem", which blocks NSRC-injected
                    // AudioTrack audio from reaching the caller.
                    // MSM8930: mic muting is handled at ALSA level (DEC MUX=ZERO,
                    // MICBIAS=0) in mixerSetupCmd — no need for API-level mute.
                    // Profiles that silence the handset re-mute in
                    // enforceVolumes() immediately below.
                    if (!profile.silenceLocalAudio) {
                        am.isMicrophoneMute = false
                    }
                    bridgeVolumes.apply(bridgeCall, ::ownsAudio) {
                        enforceVolumes(am)
                    }

                    // Delay mixer/volume setup until speaker route change settles.
                    Thread({
                        try {
                            Thread.sleep(profile.routeChangeDelayMs)
                            if (bridgeVolumes.apply(bridgeCall, ::ownsAudio) {
                                enforceVolumes(am)
                            }) batchMixerSetup()
                        } catch (_: Exception) {}
                    }, "VolEnforce").start()

                    // Samsung Exynos re-route dance REMOVED (v2.8.39):
                    // v2.8.38 tried earpiece→speaker re-route at t=3s to force HAL
                    // voice path recreation with incall_music ausage.  Results:
                    //   - Audio moved from speaker to earpiece and STAYED there
                    //   - 300ms delay was insufficient for route to settle
                    //   - No incall_music mixer controls exist on Exynos 9820 anyway
                    //     (confirmed: 1267 tinymix controls, zero match incall/inject)
                    //   - No ausage config files on this firmware
                    // The re-route served no purpose and broke speaker mode.

                    // Tool availability is already reported by background discovery.
                    val route = if (profile.requireSpeakerMode) "speaker" else "earpiece"
                    appLog("Audio bridge: $route, profile=${profile.name}")
                }
            }
        } catch (e: Exception) {
            Log.e(TAG, "Failed to configure audio: ${e.message}")
        }
    }

    /** Set audio stream volumes for the GSM↔SIP bridge.
     *  Called multiple times: immediately, after delayed route change,
     *  and from RtpSession as a secondary safeguard. */
    fun enforceVolumes(am: AudioManager) {
        if (profile.shizukuPcmBridge) return
        // Clear any stale ADJUST_MUTE flag from a previous call.
        // CRITICAL: Do NOT use ADJUST_MUTE on STREAM_VOICE_CALL — on
        // MSM8930 it kills the incall_music injection path, preventing
        // the agent's audio from reaching the GSM caller.  Speaker
        // silencing is handled by muteVoiceRx() at the ALSA mixer level.
        try {
            am.adjustStreamVolume(AudioManager.STREAM_VOICE_CALL, AudioManager.ADJUST_UNMUTE, 0)
        } catch (_: SecurityException) {}

        if (profile.silenceLocalAudio) {
            // Digital bridge: silence the handset itself.  Done through
            // AudioManager because it goes via the HAL, unlike the ALSA voice
            // mutes which the HAL overwrites when it programs the call path.
            try {
                am.adjustStreamVolume(AudioManager.STREAM_VOICE_CALL, AudioManager.ADJUST_MUTE, 0)
            } catch (_: SecurityException) {}
            try {
                am.isMicrophoneMute = true
            } catch (e: Exception) {
                Log.w(TAG, "Mic mute failed: ${e.message}")
            }
            appLog("Local audio silenced: speaker muted, mic muted (digital only)")
            return
        }

        // Voice call volume: controls caller's voice on speaker.
        // MSM8930: minimum (1) — speaker silenced by muteVoiceRx via tinymix.
        // Exynos 9820: 80% — no muteVoiceRx, need loud speaker for mic capture.
        // Volume=0 can confuse audio policy into treating call as inactive.
        try {
            val vcVol = if (profile.voiceCallVolPercent > 0) {
                val maxVc = am.getStreamMaxVolume(AudioManager.STREAM_VOICE_CALL)
                (maxVc * profile.voiceCallVolPercent / 100).coerceAtLeast(1)
            } else {
                1
            }
            am.setStreamVolume(AudioManager.STREAM_VOICE_CALL, vcVol, 0)
        } catch (_: SecurityException) {}
        // Music stream controls incall_music injection level into
        // the modem uplink.  Lower value = quieter speaker + quieter
        // agent voice for the GSM caller.
        val maxMusic = am.getStreamMaxVolume(AudioManager.STREAM_MUSIC)
        val musicVol = if (profile.playbackUsage == AudioAttributes.USAGE_VOICE_COMMUNICATION) {
            am.getStreamVolume(AudioManager.STREAM_MUSIC)
        } else {
            (maxMusic * MUSIC_VOL_PERCENT / 100).coerceAtLeast(1).also {
                am.setStreamVolume(AudioManager.STREAM_MUSIC, it, 0)
            }
        }
        // Read back actual values to confirm they stuck
        val actualVoice = am.getStreamVolume(AudioManager.STREAM_VOICE_CALL)
        val actualMusic = am.getStreamVolume(AudioManager.STREAM_MUSIC)
        val muted = am.isStreamMute(AudioManager.STREAM_VOICE_CALL)
        appLog("Vol: voice=$actualVoice(m=$muted), music=$actualMusic/$maxMusic(target=$musicVol)")
    }

    /** Restore audio state when call ends */
    private fun restoreAudio(): Boolean {
        // No legacy volume/mute lease is acquired by the loopback backend.
        if (profile.shizukuPcmBridge) return !bridgeVolumes.hasPendingRestore()
        // The mixer restore is a root shell round trip, and this runs on the
        // main thread: onCallRemoved is an InCallService callback.  Setup
        // already does its su work on a thread of its own; teardown did not,
        // so the end of every call blocked the main thread until the shell
        // answered -- up to the full RootShell timeout when it was slow, and
        // for the whole timeout when root had been denied.  That stalls the
        // UI and the service's own callbacks together, since both live in
        // this one process.
        Thread({ batchMixerRestore() }, "MixerRestore").start()
        try {
            val service = inCallService
            service?.setAudioRoute(CallAudioState.ROUTE_EARPIECE)
            service?.setMuted(false)
            val audioManager = service?.getSystemService(Context.AUDIO_SERVICE) as? AudioManager
                ?: bridgeAudioManager
            audioManager?.let { am ->
                    am.isMicrophoneMute = false
                    // Clear incall_music HAL parameter for clean state on next call
                    if (profile.incallMusicParam.isNotEmpty()) {
                        am.setParameters("${profile.incallMusicParam}=false")
                    }

                    // Unmute voice call stream and restore volume for normal phone use
                    try {
                        try { am.isMicrophoneMute = false } catch (_: Exception) {}
                        am.adjustStreamVolume(AudioManager.STREAM_VOICE_CALL, AudioManager.ADJUST_UNMUTE, 0)
                    } catch (_: SecurityException) {}
                    if (bridgeVolumes.restore {
                        am.setStreamVolume(AudioManager.STREAM_MUSIC, it.music, 0)
                        am.setStreamVolume(AudioManager.STREAM_VOICE_CALL, it.voice, 0)
                    }) bridgeAudioManager = null
                    Log.i(TAG, "Audio restored: original stream levels, earpiece, microphone unmuted")
            }
        } catch (e: Exception) {
            Log.e(TAG, "Failed to restore audio: ${e.message}")
            return false
        }
        // Missing AudioManager cannot erase a saved volume lease. Preserve
        // its call owner so a later callback can retry rather than silently
        // allowing a new call to inherit unknown stream levels.
        return !bridgeVolumes.hasPendingRestore()
    }

    /**
     * Set up mixer controls for audio bridge using the device profile.
     * All commands batched into a single su call for efficiency.
     *
     * Commands reference bare 'tinymix' — [DeviceProfile.resolveCmd] replaces
     * it with the discovered full path at runtime.
     */
    fun batchMixerSetup() {
        if (profile.mixerSetupCmd.isEmpty()) {
            appLog("Mixer: no commands for ${profile.name}")
            return
        }
        val resolvedSetup = DeviceProfile.resolveCmd(profile.mixerSetupCmd)
        if (resolvedSetup.isEmpty()) {
            appLog("Mixer: tinymix NOT FOUND — cannot set controls for ${profile.name}")
            return
        }
        try {
            // Readback before/after so a setup that silently did nothing is
            // visible in the call log.  Which controls matter is SoC-specific,
            // so the profile supplies the command — the ABOX names this used
            // to hardcode exist only on Samsung's DSP and answered "control
            // not found" on every other device.
            val verify = DeviceProfile.resolveCmd(profile.mixerVerifyCmd)
            if (verify.isNotEmpty()) {
                appLog("Mixer BEFORE: ${RootShell.execForOutput(verify, timeoutMs = 8000)}")
            }

            val setupOutput = RootShell.execForOutput(resolvedSetup, timeoutMs = 8000)
            if (setupOutput.isNotBlank()) appLog("Mixer setup: $setupOutput")

            if (verify.isNotEmpty()) {
                appLog("Mixer AFTER: ${RootShell.execForOutput(verify, timeoutMs = 10000)}")
            }
        } catch (e: Exception) {
            appLog("Mixer setup FAILED: ${e.message}")
        }
    }

    /** Restore mixer state when call ends using the device profile. */
    fun batchMixerRestore() {
        if (profile.mixerRestoreCmd.isEmpty()) {
            Log.i(TAG, "batchMixerRestore: no mixer commands for ${profile.name}")
            return
        }
        val resolvedRestore = DeviceProfile.resolveCmd(profile.mixerRestoreCmd)
        if (resolvedRestore.isEmpty()) {
            Log.i(TAG, "batchMixerRestore: tinymix not found, skipping")
            return
        }
        try {
            RootShell.exec(resolvedRestore)
            appLog("Mixer restored")
        } catch (e: Exception) {
            appLog("Mixer restore FAILED: ${e.message}")
        }
    }

    /** Check if a GSM call is currently active */
    val isCallActive: Boolean
        get() = activeCall != null && activeCallState == Call.STATE_ACTIVE

    /** Get current call number */
    val currentNumber: String?
        get() = activeCall?.details?.handle?.schemeSpecificPart
}
