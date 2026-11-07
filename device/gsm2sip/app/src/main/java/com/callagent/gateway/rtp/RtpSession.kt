package com.callagent.gateway.rtp

import android.content.Context
import android.content.pm.PackageManager
import android.media.AudioAttributes
import android.os.Build
import android.media.AudioDeviceInfo
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaRecorder
import android.util.Log
import com.callagent.gateway.DeviceProfile
import com.callagent.gateway.BuildConfig
import com.callagent.gateway.RootShell
import com.callagent.gateway.gsm.GsmCallManager
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.SocketTimeoutException
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/**
 * RTP session: handles bidirectional audio between speaker/mic and remote RTP endpoint.
 *
 * On S4 Mini (MSM8930), VOICE_DOWNLINK routes through the physical mic
 * (HAL usecase incall-rec-downlink → voice-handset-mic).  Speaker mode
 * plays GSM caller audio through the speaker; the mic picks it up.
 *
 * Audio path:
 * - Capture: VOICE_DOWNLINK via mic → gain boost → encode → RTP → SIP agent.
 * - Playback: RTP → decode → AudioTrack (usage from profile).
 *   MSM8930: USAGE_MEDIA → STREAM_MUSIC.  incall_music_enabled=true
 *   injects STREAM_MUSIC into voice TX, bypassing modem AEC.
 *   Exynos 9820: USAGE_VOICE_COMMUNICATION → STREAM_VOICE_CALL.
 *   Samsung HAL may route this into the modem uplink directly.
 *
 * The Magisk module disables Android's audio concurrency restrictions.
 * Uses G.722 codec for wideband (16 kHz), falls back to PCMA (G.711 A-law).
 */
class RtpSession(
    private val context: Context,
    private val localPort: Int,
    private val remoteAddr: String,
    private val remotePort: Int,
    private val payloadType: Int = RtpPacket.PT_PCMA
) {
    private val running = AtomicBoolean(false)
    private val startup = SessionStartup()
    /** Ensures the stop callback is delivered once, including a session that
     * failed during startup and never reached the running state. */
    private val stopNotified = AtomicBoolean(false)
    /** The four loop threads, so [stop] can wait for them to leave the
     *  AudioRecord/AudioTrack before those get released. */
    @Volatile private var workers: List<Thread> = emptyList()
    @Volatile private var socket: DatagramSocket? = null
    private var reservedTransportUsed = false

    /** Adopt without closing/rebinding the SDP-advertised port. stop() owns it
     * even if cancellation wins before start() opens any audio resource. */
    internal fun adoptTransport(reservation: RtpSocketReservation) {
        require(reservation.port == localPort) { "RTP reservation port mismatch" }
        check(startup.prepare {
            check(socket == null) { "RTP transport already attached" }
            socket = reservation.claim()
            reservedTransportUsed = true
        }) { "RTP session already started or cancelled" }
    }
    @Volatile private var audioRecord: AudioRecord? = null
    private var audioTrack: AudioTrack? = null
    @Volatile private var nativePcmPipe: NativePcmPipe? = null
    @Volatile private var nativeCapturePipe: NativeCapturePipe? = null
    @Volatile private var shizukuPcm: ShizukuPcmClient? = null
    @Volatile private var nativeCallAudio: NativeCallAudio? = null
    internal var nativeWarmup: PreparedResource<NativeCallAudio>? = null
    internal var nativeCellularActiveBootMs: Long = 0
    internal var sipMediaConfirmed: () -> Boolean = { false }
    private val startupReleaseRequested = AtomicBoolean(false)
    private var pendingNativePlayback: NativePcmRoute? = null
    var nativePcmAttempt: String? = null
    /** 1 or 2, per [DeviceProfile.playbackStereo]. */
    private var playbackChannels = 1

    // ── Monitor ("snoop") ────────────────────────────────────────────
    // A second track on the phone's speaker carrying both sides of the call
    // mixed together, for listening in without touching the bridge.  It cannot
    // work by unmuting the call: the caller arrives on the modem downlink and
    // the agent goes out to Telephony Tx, so neither passes through the
    // speaker any more.  Both sides are therefore mixed here in software.
    //
    // The microphone stays muted throughout — this only ever plays audio out.
    @Volatile private var monitorTrack: AudioTrack? = null
    /** Most recent caller frame, 16-bit mono at [captureRate], for mixing. */
    @Volatile private var lastCallerFrame: ByteArray? = null

    /** Silence the agent towards the caller without disturbing the bridge.
     *  RTP keeps flowing in both directions and the SIP call stays up; only the
     *  audio written towards the modem is zeroed.  Intended for cutting the
     *  agent off mid-sentence when it is saying something it should not. */
    @Volatile private var agentMuted = false

    // Codec
    private val g722Encoder = G722Codec()
    private val g722Decoder = G722Codec()

    // RTP state
    private var txSequence = 0
    private var txTimestamp = 0L
    private val txSsrc = (Math.random() * 0xFFFFFFFFL).toLong()

    // ── SRTP ────────────────────────────────────────────
    // Set before start() when the call negotiated SDES, left null for plain
    // RTP.  One context per direction: they hold independent keys and their
    // own rollover counters, and each is touched by exactly one thread --
    // send by the capture loop, receive by the receive loop.

    @Volatile var srtpSend: SrtpContext? = null
    @Volatile var srtpRecv: SrtpContext? = null

    /** Packets dropped because they failed authentication. */
    @Volatile var srtpAuthFailures = 0L
        private set

    // ── DTMF (RFC 4733) ──
    // Payload types carrying telephone-event, set from this call's answer.
    @Volatile var telephoneEventPts: Set<Int> = emptySet()
    /** Receives key presses from the SIP side; null drops them as before. */
    @Volatile var dtmfDetector: DtmfDetector? = null
    @Volatile var rxDtmfPackets = 0L
        private set

    /**
     * Encrypt if this call is protected, then send.
     *
     * If protect() cannot produce a packet the packet is dropped, never sent
     * in the clear: falling back would silently downgrade a call the user was
     * told is encrypted, which is worse than losing 20ms of audio.
     */
    private fun sendRtp(data: ByteArray, addr: InetAddress, port: Int) {
        val ctx = srtpSend
        val out = if (ctx == null) data else (ctx.protect(data) ?: return)
        socket?.send(DatagramPacket(out, out.size, addr, port))
    }

    // Symmetric RTP: latch onto the actual source address of received packets
    @Volatile private var latchedAddr: InetAddress? = null
    @Volatile private var latchedPort: Int = 0

    // Jitter buffer for received packets.  Capacity 8 (160ms) absorbs
    // network jitter without audible gaps.  The playback loop drains
    // excess above 5 (100ms) to bound latency — acceptable for a GSM
    // bridge that already has 100-200ms of inherent GSM latency.
    // Previous capacity=3 was too aggressive: any slight jitter caused
    // packet drops and choppy audio.
    /** Jitter buffer, in 20ms frames.
     *
     *  Four frames was too tight to be workable.  Measured over a 33s call it
     *  sat at 3-4 — pinned at capacity — and logged 87 dropped frames *and* 90
     *  underruns out of ~1650: about three audible glitches a second, because
     *  at that depth every burst overflows and every gap empties it.  There is
     *  no depth that both absorbs real network jitter and holds 80ms.
     *
     *  So: room to absorb a burst, and a high-water mark to shed the excess a
     *  frame at a time so the burst does not park permanent latency in the
     *  queue.  Shedding one frame occasionally is the same kind of loss as the
     *  overflow drop, but it happens at a chosen depth instead of at the
     *  ceiling, and it is two orders of magnitude rarer. */
    private val jitterBuffer = ArrayBlockingQueue<ByteArray>(JITTER_CAPACITY)

    // RTP inactivity tracking
    @Volatile private var lastRtpReceivedTime = 0L
    private val RTP_TIMEOUT_MS = 30_000L  // 30 seconds with no RTP = dead call

    // Packet counters and audio diagnostics
    @Volatile var txPacketCount = 0L; private set
    @Volatile var rxPacketCount = 0L; private set
    // Per-session receive stages separate a network loss from rejected media.
    // These counters never retain packet bytes or peer identities.
    @Volatile private var rxDatagramCount = 0L
    @Volatile private var rxMalformedCount = 0L
    @Volatile private var rxUnexpectedPayloadCount = 0L
    @Volatile private var rxAudioPacketCount = 0L
    @Volatile var playbackFrames = 0L; private set
    @Volatile var captureRms = 0; private set
    @Volatile var playbackRms = 0; private set
    @Volatile var rawCaptureRms = 0; private set  // Before echo gate — 0 means source is silent
    @Volatile private var peakRawCaptureRms = 0
    @Volatile private var peakPlaybackRms = 0
    @Volatile private var playbackBytesAccepted = 0L
    @Volatile private var playbackWriteFailures = 0L
    @Volatile private var signalBytesAccepted = 0L
    @Volatile private var signalWriteFailures = 0L
    @Volatile private var diagnosticSnapshot: Map<String, String> = emptyMap()
    @Volatile private var lastActiveRouteSnapshot: Map<String, String> = emptyMap()
    /** Frames discarded because the jitter buffer was already full — the far
     *  end is arriving faster than playback drains it, or in bursts. */
    @Volatile private var rxDropped = 0L
    /** Frames of silence written because the jitter buffer was empty — the
     *  audible gaps, i.e. late or lost packets from the far end. */
    @Volatile private var underruns = 0L
    /** Frames shed at the high-water mark to keep the queue from parking
     *  latency after a burst. */
    @Volatile private var trimmedFrames = 0L
    @Volatile var audioSourceName = "none"; private set
    @Volatile private var playbackUsageName = "MEDIA"

    // Capture and playback rates may differ.  VOICE_CALL on MSM8930
    // only initializes at 8 kHz; G.722 decoding outputs 16 kHz PCM.
    private var captureRate = 8000
    private var playbackRate = 8000

    // Audio session ID from AudioRecord (for logging/diagnostics)
    private var audioSessionId: Int = AudioManager.AUDIO_SESSION_ID_GENERATE

    // Silence detection: track audio source IDs that produce no audio so we
    // can fall back to alternatives.  E.g., VOICE_CALL initializes on
    // Exynos 9820 but delivers silence — the HAL doesn't route voice data
    // to the capture path.  Falling back to MIC captures the caller's voice
    // acoustically from the speaker.
    private val silentSourceIds = mutableSetOf<Int>()
    @Volatile private var currentSourceId: Int = -1
    private data class SourceConfig(val source: Int, val name: String, val rate: Int)
    // Silence detection thresholds — only counted during non-echo periods
    // (when decayingPlaybackRms <= echoGateThreshold) to avoid false resets
    // from incall_music echo leaking back through VOICE_CALL capture.
    private val SILENCE_RMS_THRESHOLD = 10   // Below this = truly dead source (ADC noise floor)

    /** How long to let a source settle before judging its frame rate. */
    private val RATE_CHECK_AFTER_MS = 4000L

    /** Below this share of the expected 50 frames/s, the source is failing.
     *  Generous on purpose: a healthy source sits at ~100%, and the case this
     *  catches measured 70%, so anything near the threshold is unambiguous. */
    private val RATE_MIN_PERCENT = 85L
    private val SILENCE_FRAME_LIMIT get() = profile.captureSilenceFrames

    var listener: Listener? = null

    interface Listener {
        fun onRtpStarted()
        fun onRtpStopped()
        fun onRtpError(error: String)
        fun onRtpTimeout() {}  // No RTP received for RTP_TIMEOUT_MS
        fun onRtpStats(stats: String) {}  // Periodic detailed stats
        /** Explicit five-second native diagnostic only, never a normal limit. */
        fun onNativePcmTrialEnded(localPassed: Boolean) {}
    }

    fun start() = startup.initialize(onStart = {
        running.set(true)
        stopNotified.set(false)
    }) {
      try {
        if (!running.get()) return@initialize
        Log.i(TAG, "Starting RTP session: local=$localPort remote=$remoteAddr:$remotePort pt=$payloadType")

        try {
            if (socket == null) socket = RtpSocketReservation.bind(localPort).claim()
            require(!requireNotNull(socket).isClosed && requireNotNull(socket).localPort == localPort) {
                "RTP transport was closed or replaced"
            }
            val exclusive = !requireNotNull(socket).reuseAddress
            require(exclusive) { "RTP transport must be exclusively bound" }
            Log.i(TAG, "RTP_TRANSPORT port=$localPort exclusive=$exclusive reserved=$reservedTransportUsed")
        } catch (e: Exception) {
            Log.e(TAG, "Failed to bind RTP socket on port $localPort: ${e.message}")
            listener?.onRtpError("Socket bind failed: ${e.message}")
            stop()
            return@initialize
        }

        val audioInitialized = try {
            initAudio()
        } catch (error: Exception) {
            listener?.onRtpError("Audio initialization failed: ${error.javaClass.simpleName}")
            false
        } catch (error: LinkageError) {
            listener?.onRtpError("Audio API unavailable: ${error.javaClass.simpleName}")
            false
        }
        if (!audioInitialized) {
            stop()
            return@initialize
        }
        if (!running.get()) return@initialize

        // Send initial RTP keepalive to punch NAT pinhole before audio starts
        try {
            val remoteInet = InetAddress.getByName(remoteAddr)
            val silencePayload = RtpPacket.silencePayload(payloadType) { g722Encoder.encodeSilence() }
            val silence = RtpPacket(payloadType, txSequence, txTimestamp, txSsrc, silencePayload).encode()
            sendRtp(silence, remoteInet, remotePort)
            txSequence = (txSequence + 1) and 0xffff
            txTimestamp += 160
            txPacketCount++
            Log.i(TAG, "Sent NAT punch-through packet to $remoteAddr:$remotePort")
        } catch (e: Exception) {
            Log.w(TAG, "NAT punch-through failed: ${e.message}")
        }

        lastRtpReceivedTime = System.currentTimeMillis()
        startup.publishWorkers {
            workers = listOf(
                loopThread("RTP-Recv-$localPort") { receiveLoop() },
                loopThread("RTP-Play-$localPort") { playbackLoop() },
                loopThread("RTP-Capt-$localPort") { captureInitAndLoop() },
                loopThread("RTP-Timeout-$localPort") { timeoutLoop() }
            )
            workers.forEach { it.start() }
            listener?.onRtpStarted()
        }
      } catch (error: Exception) {
        val report = running.get()
        stop()
        if (report) listener?.onRtpError("Audio startup failed: ${error.javaClass.simpleName}")
      }
    }

    /**
     * A loop thread that cannot take the process down with it.
     *
     * [stop] interrupts these threads, and several of them sleep outside a
     * try/catch — an InterruptedException escaping a thread body reaches the
     * default uncaught handler, which on Android kills the process.  Anything
     * thrown after the session has been stopped is expected and just noted.
     */
    private fun loopThread(name: String, body: () -> Unit): Thread =
        Thread({
            try {
                body()
            } catch (e: InterruptedException) {
                Log.d(TAG, "$name interrupted")
            } catch (e: Throwable) {
                if (running.get()) Log.e(TAG, "$name died: ${e.javaClass.simpleName}: ${e.message}", e)
                else Log.d(TAG, "$name ended during shutdown: ${e.message}")
            }
        }, name)

    /**
     * Initialize AudioRecord and AudioTrack.
     *
     * AudioRecord: Tries VOICE_DOWNLINK first (on S4 Mini this routes through
     * the physical mic via incall-rec-downlink HAL usecase).
     * AudioTrack: USAGE_MEDIA (STREAM_MUSIC) so that Qualcomm's
     * incall_music_enabled=true parameter injects it into voice TX (uplink).
     * USAGE_VOICE_COMMUNICATION maps to STREAM_VOICE_CALL which the HAL
     * does NOT inject via incall_music — that's why SIP→GSM was silent.
     */
    private fun initAudio(): Boolean {
        if (!running.get()) return false
        if (profile.shizukuPcmBridge) {
            check(GsmCallManager.isCallActive) { "Cellular call must be ACTIVE before PCM" }
            val endpoint = ShizukuPcmRuntime.ensureReady(context, running::get)
            val bridge = ShizukuPcmClient(endpoint.token, endpoint.port)
            shizukuPcm = bridge
            if (!running.get()) { bridge.close(); return false }
            bridge.connect()
            if (!running.get()) { bridge.close(); return false }
            audioSourceName = "SHIZUKU_VOICE_DOWNLINK_8K"
            playbackUsageName = "SHIZUKU_TELEPHONY_TX"
            captureRate = 8000
            playbackRate = 8000
            return true
        }
        if (BuildConfig.ORIGINAL_SIM_NATIVE_SESSION) {
            val callAudio = nativeWarmup?.acquire() ?: NativeCallAudio.prepare(context, running::get) {
                if (running.get()) listener?.onRtpError("Native call controller ended unexpectedly")
            }
            nativeCallAudio = callAudio
            require(payloadType == RtpPacket.PT_G722 && GsmCallManager.isCallActive)
            if (BuildConfig.ORIGINAL_SIM_STARTUP_BUFFER) {
                check(nativeCellularActiveBootMs > 0)
                check(callAudio.noteCellularActive(nativeCellularActiveBootMs))
            }
            callAudio.awaitPrepared()
            nativePcmAttempt = callAudio.attempt
            nativeCapturePipe = callAudio.capture
            pendingNativePlayback = callAudio.playback
            playbackUsageName = "NATIVE_CALL_PCM"
            audioSourceName = "NATIVE_CALL_DUMP16"
            return running.get()
        }
        if (profile.androidAudioDisabled) {
            nativeCapturePipe = NativeCapturePipe.provisioned(context)
            if (nativeCapturePipe != null) require(payloadType == RtpPacket.PT_G722 && GsmCallManager.isCallActive)
            if (BuildConfig.ORIGINAL_SIM_NATIVE_DUPLEX_TRIAL) {
                val expected = requireNotNull(nativePcmAttempt)
                require(nativeCapturePipe?.attempt == expected)
                pendingNativePlayback = NativePcmPipe.claimRoute(context, expected)
            }
            playbackUsageName = "DISABLED_NATIVE_DUMP"
            audioSourceName = "DISABLED_NATIVE_DUMP"
            Log.i(TAG, "Native dump diagnostic: no Android audio objects or HAL call-state overrides")
            return running.get()
        }
        val nativeRoute = if (BuildConfig.ORIGINAL_SIM_NATIVE_PCM_TRIAL) {
            require(payloadType == RtpPacket.PT_G722 && GsmCallManager.isCallActive) {
                "Native PCM diagnostic requires G.722 and cellular ACTIVE"
            }
            val expected = requireNotNull(nativePcmAttempt)
            NativePcmPipe.claimRoute(context, expected).also { route ->
                if (route.incomingCaller != null)
                    require(route.incomingAttempt(GsmCallManager.currentNumber) == expected)
            }
        } else null
        // Before anything is opened: in-call recording and the per-session
        // voice mutes are gated on the HAL's is_call_active flag, and the HAL
        // chooses the input usecase when the record stream is created.  Telling
        // it after AudioRecord exists is too late — VOICE_CALL is already bound
        // to a plain capture path and returns silence.
        setHalCallState(2)

        // Telecom may still be completing the earpiece -> speaker transition
        // when the GSM call first becomes ACTIVE.  On the Pixel 4a, opening an
        // AudioTrack during that window can produce a dead IAudioTrack which
        // AudioFlinger recreates as a normal output instead of the
        // incall_music_uplink output.  The framework can then report
        // routedDevice=TELEPHONY even though the modem injection usecase was
        // never opened.  Let the route settle before creating either stream.
        val settleDelay = profile.audioRouteSettleDelayMs
        if (settleDelay > 0) {
            Log.i(TAG, "Waiting ${settleDelay}ms for audio route to settle")
            try {
                Thread.sleep(settleDelay)
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
                return false
            }
        }
        if (!running.get()) return false

        // Playback rate matches codec output rate.  G.722 decodes to 16 kHz.
        playbackRate = when (payloadType) {
            RtpPacket.PT_PCMA, RtpPacket.PT_PCMU -> 8000
            else -> 16000  // G.722
        }

        // Try telephony capture sources, then mic sources.
        // When using G.722 (wideband), prefer 16kHz capture to avoid upsampling
        // artifacts.  HD Voice (AMR-WB/EVS) provides native 16kHz audio.
        val configs = mutableListOf<SourceConfig>()

        val wideband = payloadType != RtpPacket.PT_PCMA && payloadType != RtpPacket.PT_PCMU

        // VOICE_CALL (source 4): captures uplink+downlink mixed digitally.
        // Best option on MSM8930 — if it initializes, it provides clean
        // digital capture of the caller's voice.  Requires CAPTURE_AUDIO_OUTPUT.
        if (wideband) {
            // G.722: prefer 16kHz native capture — avoids upsampling artifacts
            // in the 4-8kHz upper band that cause AI agent false interruptions.
            configs.add(SourceConfig(MediaRecorder.AudioSource.VOICE_CALL, "VOICE_CALL@16k", 16000))
            configs.add(SourceConfig(MediaRecorder.AudioSource.VOICE_CALL, "VOICE_CALL", 8000))
        } else {
            configs.add(SourceConfig(MediaRecorder.AudioSource.VOICE_CALL, "VOICE_CALL", 8000))
        }
        // Mic-based sources: in speaker mode, the physical mic picks up the
        // caller's voice from the speaker.  This is acoustic coupling — not
        // ideal but functional when digital capture sources fail.
        // VOICE_RECOGNITION bypasses noise suppression that can mute call audio.
        // VOICE_DOWNLINK ahead of the acoustic sources when the profile says
        // it works here.  It captures the caller's voice digitally, off the
        // modem downlink, which is what lets the physical mic stay muted — on
        // the acoustic path the mic is the capture source, so the caller hears
        // the room and the agent hears itself through the speaker.
        if (profile.voiceDownlinkWorks) {
            if (wideband) {
                configs.add(SourceConfig(MediaRecorder.AudioSource.VOICE_DOWNLINK, "VOICE_DOWNLINK@16k", 16000))
            }
            configs.add(SourceConfig(MediaRecorder.AudioSource.VOICE_DOWNLINK, "VOICE_DOWNLINK", 8000))
        }
        if (profile.preferUnprocessedMic) {
            // Raw mic, ahead of the voice-tuned sources: no AEC, no noise
            // suppression, no AGC.  When the caller reaches us as sound out of
            // the phone's own speaker, those are all working against us.
            configs.add(SourceConfig(MediaRecorder.AudioSource.UNPROCESSED, "UNPROCESSED", 8000))
            configs.add(SourceConfig(MediaRecorder.AudioSource.CAMCORDER, "CAMCORDER", 8000))
        }
        configs.add(SourceConfig(MediaRecorder.AudioSource.VOICE_RECOGNITION, "VOICE_RECOGNITION", 8000))
        configs.add(SourceConfig(MediaRecorder.AudioSource.MIC, "MIC", 8000))
        configs.add(SourceConfig(MediaRecorder.AudioSource.VOICE_COMMUNICATION, "VOICE_COMMUNICATION", 8000))

        if (profile.voiceDownlinkWorks) {
            // Where the modem downlink is capturable, it is the only source we
            // want: VOICE_CALL mixes uplink AND downlink, and the uplink now
            // carries the agent's own injected voice, so the agent hears itself
            // folded into the caller — which is what the far end perceives as
            // noise.  The downlink alone is the caller.  Acoustic sources stay
            // behind it purely as a last resort.
            configs.removeAll { it.source == MediaRecorder.AudioSource.VOICE_CALL }
            val downlink = configs.filter {
                it.source == MediaRecorder.AudioSource.VOICE_DOWNLINK
            }
            configs.removeAll(downlink)
            configs.addAll(0, downlink)
        }
        // VOICE_DOWNLINK (source 3): DEAD LAST — on MSM8930 it initializes
        // successfully (STATE_INITIALIZED) but captures SILENCE because the
        // Incall_Rec mixer controls don't exist on this SoC.  If it were
        // earlier in the list, it would "win" over mic-based sources that
        // actually work.  Kept only for devices where it genuinely works.
        if (!profile.voiceDownlinkWorks) {
            if (wideband) {
                configs.add(SourceConfig(MediaRecorder.AudioSource.VOICE_DOWNLINK, "VOICE_DOWNLINK@16k", 16000))
            }
            configs.add(SourceConfig(MediaRecorder.AudioSource.VOICE_DOWNLINK, "VOICE_DOWNLINK", 8000))
        }

        // On the explicit acoustic profile the handset speaker is the
        // downlink and the physical microphone is the uplink.  Android may
        // report VOICE_CALL/VOICE_DOWNLINK as INITIALIZED even when those
        // sources contain no modem frames, so opening them first would hide
        // the working room path behind a silent digital source.  Move the
        // raw microphone candidates to the front while retaining every other
        // source as a fallback for devices where UNPROCESSED is unavailable.
        if (profile.preferUnprocessedMic && !profile.voiceDownlinkWorks) {
            val acoustic = configs.filter {
                it.source == MediaRecorder.AudioSource.UNPROCESSED ||
                    it.source == MediaRecorder.AudioSource.CAMCORDER
            }
            configs.removeAll(acoustic)
            configs.addAll(0, acoustic)
        }

        // Same preference as the fallback list, applied here too -- this is
        // the list that picks the source a call actually opens on, and
        // reordering only the fallback list left every call still starting on
        // VOICE_CALL@16k and discovering it was dead ~11s later.  The agent
        // heard silence for those 11 seconds of every call.
        if (profile.preferVoiceRecognition) {
            val vr = configs.filter { it.source == MediaRecorder.AudioSource.VOICE_RECOGNITION }
            configs.removeAll(vr)
            configs.addAll(0, vr)
        }
        preferNativeInCallMic(configs)
        configs.removeAll { !profile.allowsCaptureSource(it.source) }

        var record: AudioRecord? = null
        var usedRate = 8000

        // No appops assertion and no propagation sleep here.  CallOrchestrator
        // .startRtp() runs the very same grant sequence synchronously
        // immediately before this, so doing it again was a second round of
        // eight root commands — each of pm/appops/cmd forks an app_process —
        // followed by a blind 500ms wait, on the path between answering the
        // call and the first frame of audio.  The wait was there for a retry
        // loop that no longer exists: this only ever made one attempt.
        // captureInitAndLoop() still re-asserts and retries if nothing here
        // initialises, which is the case the retry logic was really for.
        for (cfg in configs) {
            if (!running.get()) return false
            try {
                val minBuf = AudioRecord.getMinBufferSize(
                    cfg.rate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT
                )
                if (minBuf <= 0) {
                    Log.w(TAG, "AudioRecord ${cfg.name}@${cfg.rate}: invalid minBuf=$minBuf")
                    continue
                }
                val bufSize = minBuf.coerceAtLeast(cfg.rate / 50 * 2 * 2) // 40ms (two RTP frames)
                val rec = AudioRecord(
                    cfg.source, cfg.rate,
                    AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT,
                    bufSize
                )
                if (profile.captureFromTelephonyRx) {
                    routeCaptureToTelephonyRx(rec)
                }
                if (rec.state == AudioRecord.STATE_INITIALIZED) {
                    record = rec
                    usedRate = cfg.rate
                    audioSourceName = cfg.name
                    currentSourceId = cfg.source
                    Log.i(TAG, "AudioRecord OK: ${cfg.name} @ ${cfg.rate}Hz (buf=$bufSize)")
                    break
                } else {
                    Log.w(TAG, "AudioRecord ${cfg.name}@${cfg.rate}: state=${rec.state}")
                    rec.release()
                }
            } catch (e: Exception) {
                Log.w(TAG, "AudioRecord ${cfg.name}@${cfg.rate} failed: ${e.message}")
            }
        }

        if (record != null) {
            audioRecord = record
            audioSessionId = record.audioSessionId
            captureRate = usedRate

            // Prime the Qualcomm in-call capture path before creating the
            // playback track.  On Pixel 4a the order matters: creating the
            // incall_music track first can leave the modem TX output waiting
            // on a voice path that has not been opened yet, producing random
            // SIP->GSM one-way calls after the first call.
            try {
                record.startRecording()
                Log.i(TAG, "AudioRecord primed before AudioTrack: state=${record.recordingState}")
            } catch (e: Exception) {
                Log.w(TAG, "AudioRecord prime failed: ${e.message}")
            }

            // Diagnostic sweep — off unless explicitly enabled, see
            // audioDiagnosticsEnabled().
            if (audioDiagnosticsEnabled()) logCaptureDiagnostics(record)
        }

        // This passive downlink experiment has no upstream audio to play.
        // Even a silent MEDIA track opens the shared primary output and can
        // restart it when the speaker route is temporarily disabled.
        if (profile.recognitionCaptureOnly) {
            playbackUsageName = "DISABLED_CAPTURE_TRIAL"
            Log.i(TAG, "Recognition capture diagnostic prepared; no AudioTrack output")
            return running.get()
        }

        if (nativeRoute != null) {
            if (!running.get()) return false
            nativePcmPipe = NativePcmPipe.open(context, nativeRoute, running::get)
            playbackRate = 16000
            playbackChannels = 1
            playbackUsageName = "NATIVE_PCM"
            Log.i(TAG, "Native PCM diagnostic prepared; no AudioTrack output")
            return true
        }

        // Minimum buffer for lowest latency.  incall_music injects
        // AudioTrack output digitally into the modem uplink — there is no
        // acoustic speaker→mic path, so deep-buffer headroom is unnecessary.
        // Writing silence when the jitter buffer is empty prevents underruns.
        val playChannelMask = if (profile.playbackStereo)
            AudioFormat.CHANNEL_OUT_STEREO else AudioFormat.CHANNEL_OUT_MONO
        playbackChannels = if (profile.playbackStereo) 2 else 1
        val minPlayBuf = AudioTrack.getMinBufferSize(
            playbackRate, playChannelMask, AudioFormat.ENCODING_PCM_16BIT
        )
        // A minimum-sized buffer qualifies for the fast path, which the
        // Qualcomm HAL serves on MultiMedia5 — a front-end whose audio goes to
        // the speaker, not into the voice uplink.  Asking for a larger buffer
        // pushes the HAL to deep-buffer-playback on MultiMedia1, which is the
        // front-end the Incall_Music mixer injects from.
        val playBufSize = if (profile.playbackBufferMs > 0) {
            maxOf(minPlayBuf, playbackRate * 2 * playbackChannels * profile.playbackBufferMs / 1000)
        } else {
            minPlayBuf
        }

        // Profile-controlled playback usage:
        // USAGE_MEDIA (default / MSM8930): Maps to STREAM_MUSIC.  Qualcomm's
        // incall_music_enabled=true injects STREAM_MUSIC into voice TX.
        // USAGE_VOICE_COMMUNICATION (Exynos 9820): Maps to STREAM_VOICE_CALL.
        // Samsung's HAL may route this into the modem uplink when a voice
        // call is active.  On Exynos, no incall_music mixer exists, so
        // USAGE_MEDIA only plays on the speaker without reaching the modem.
        //
        // IMPORTANT: Do NOT use PERFORMANCE_MODE_LOW_LATENCY here.
        // Low-latency forces the HAL to use "low-latency-playback" usecase
        // which maps to MultiMedia5.  On MSM8930 (Galaxy S4 Mini), only
        // MultiMedia1 and MultiMedia2 have Incall_Music mixer controls.
        // MultiMedia5 has no incall_music mixer, so audio plays on the
        // earpiece but is NEVER injected into the modem uplink.
        // Using default (deep-buffer-playback → MultiMedia1) ensures the
        // Incall_Music Audio Mixer MultiMedia1 routes audio to the caller.
        val usage = if (profile.playbackUsage >= 0) profile.playbackUsage
                    else AudioAttributes.USAGE_MEDIA
        val contentType = if (usage == AudioAttributes.USAGE_VOICE_COMMUNICATION)
            AudioAttributes.CONTENT_TYPE_SPEECH else AudioAttributes.CONTENT_TYPE_MUSIC
        playbackUsageName = when (usage) {
            AudioAttributes.USAGE_MEDIA -> "MEDIA"
            AudioAttributes.USAGE_VOICE_COMMUNICATION -> "VOICE_COMMUNICATION"
            else -> "usage=$usage"
        }
        // Must happen before the track exists on HALs that pick the output
        // usecase at creation time — see DeviceProfile.incallMusicBeforeTrack.
        if (profile.incallMusicBeforeTrack) {
            enableIncallMusic()
        }

        if (!running.get()) return false
        val track = AudioTrack.Builder()
            .setAudioAttributes(
                AudioAttributes.Builder()
                    .setUsage(usage)
                    .setContentType(contentType)
                    .build()
            )
            .setAudioFormat(
                AudioFormat.Builder()
                    .setSampleRate(playbackRate)
                    .setChannelMask(playChannelMask)
                    .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                    .build()
            )
            .setTransferMode(AudioTrack.MODE_STREAM)
            .apply {
                if (profile.playbackLowLatency) {
                    // Deliberately no setBufferSizeInBytes here: asking for
                    // low latency and then handing the framework a large
                    // buffer is contradictory, and the request is silently
                    // ignored.  Let it size the buffer itself.
                    setPerformanceMode(AudioTrack.PERFORMANCE_MODE_LOW_LATENCY)
                } else {
                    setBufferSizeInBytes(playBufSize)
                }
            }
            .build()
        audioTrack = track

        if (profile.playbackToTelephonyTx) {
            routeToTelephonyTx(track)
        }

        // No platform AEC — AudioTrack is on USAGE_MEDIA (different stream
        // from AudioRecord), so platform AEC can't reference it anyway.
        // For VOICE_DOWNLINK, AEC was over-canceling (capRMS dropped from 252 to ~5).
        // Echo cancellation is handled by Asterisk on the server side.

        // Log what was actually granted, not what was asked for: the
        // low-latency request can be refused silently.
        val grantedFrames = try { track.bufferSizeInFrames } catch (_: Exception) { -1 }
        val grantedMs = if (grantedFrames > 0) grantedFrames * 1000 / playbackRate else -1
        Log.i(TAG, "Audio init: playRate=$playbackRate playUsage=$playbackUsageName " +
            "playBuf=${grantedFrames}f/${grantedMs}ms (asked=$playBufSize min=$minPlayBuf " +
            "lowLatency=${profile.playbackLowLatency}) ch=$playbackChannels " +
            "capture=${if (audioRecord != null) audioSourceName else "deferred"} profile=${profile.name}")
        return true
    }

    /**
     * Initialize AudioRecord with retries, then run the capture loop.
     *
     * On cold boot, AudioFlinger refuses to create record tracks for
     * 10-30+ seconds after the voice call starts ("could not create record
     * track, status: -1").  The audio HAL needs time to fully initialize
     * the recording infrastructure after the modem voice path starts.
     *
     * Playback (SIP→GSM via incall_music) runs in a separate thread and
     * starts immediately.  This method retries capture init for up to 30s
     * so the caller hears the agent right away, even if the reverse
     * direction (GSM→SIP) takes longer to come up.
     */
    private fun captureInitAndLoop() {
        shizukuPcm?.let { bridge ->
            val destination = InetAddress.getByName(remoteAddr)
            try {
                while (running.get()) {
                    val pcm = bridge.readFrame()
                    if (!running.get()) break
                    captureRms = pcmRms(pcm)
                    rawCaptureRms = captureRms
                    peakRawCaptureRms = maxOf(peakRawCaptureRms, rawCaptureRms)
                    val encoded = when (payloadType) {
                        RtpPacket.PT_PCMA -> PcmaCodec.encode8k(pcm)
                        RtpPacket.PT_PCMU -> PcmuCodec.encode8k(pcm)
                        else -> g722Encoder.encode(upsample8kTo16k(pcm))
                    }
                    sendRtp(RtpPacket(payloadType, txSequence, txTimestamp, txSsrc, encoded).encode(),
                        latchedAddr ?: destination, if (latchedAddr != null) latchedPort else remotePort)
                    txSequence = (txSequence + 1) and 0xffff
                    txTimestamp += 160
                    txPacketCount++
                }
            } catch (error: Exception) {
                if (running.get()) listener?.onRtpError("Shizuku capture failed: ${error.javaClass.simpleName}")
            } finally { bridge.close() }
            return
        }
        if (profile.androidAudioDisabled) {
            val destination = InetAddress.getByName(remoteAddr)
            val capture = nativeCapturePipe
            if (capture != null) {
                try {
                    while (running.get()) {
                        val pcm = capture.next()
                        if (pcm == null && capture.terminated && BuildConfig.ORIGINAL_SIM_NATIVE_SESSION && running.get()) {
                            listener?.onRtpError("Native call capture ended before session stop")
                            listener?.onNativePcmTrialEnded(false)
                            return
                        }
                        if (pcm == null) { sendSilencePackets(20, destination); continue }
                        captureRms = pcmRms(pcm)
                        val encoded = g722Encoder.encode(pcm)
                        val packet = RtpPacket(payloadType, txSequence, txTimestamp, txSsrc, encoded)
                        sendRtp(packet.encode(), latchedAddr ?: destination, if (latchedAddr != null) latchedPort else remotePort)
                        txSequence = (txSequence + 1) and 0xffff
                        txTimestamp += 160
                        txPacketCount++
                    }
                } catch (error: Exception) {
                    if (running.get()) {
                        listener?.onRtpError("Native capture transport failed: ${error.javaClass.simpleName}")
                        if (BuildConfig.ORIGINAL_SIM_NATIVE_SESSION) listener?.onNativePcmTrialEnded(false)
                    }
                } finally {
                    try { capture.close() } catch (_: Exception) {}
                }
                return
            }
            while (running.get()) sendSilencePackets(1000, destination)
            return
        }
        // Fast path: AudioRecord was already initialized in initAudio (warm boot)
        if (audioRecord != null) {
            if (captureLoop() || !running.get()) return
            // Source produced silence for 3s — fall through to try alternatives
            Log.w(TAG, "Primary source $audioSourceName silent, searching for working source (skip: $silentSourceIds)")
        }

        // Deferred/fallback source finding + capture loop.
        // Rebuilds the source list each iteration, excluding sources detected
        // as silent.  This handles both cold-boot AudioRecord unavailability
        // AND sources that initialize but deliver no audio (e.g., VOICE_CALL
        // on Exynos 9820 where the HAL doesn't route voice data to capture).
        val wideband = payloadType != RtpPacket.PT_PCMA && payloadType != RtpPacket.PT_PCMU
        val defaultRemoteInet = InetAddress.getByName(remoteAddr)
        val maxFallbacks = 5  // Maximum silent-source fallback cycles

        for (fallback in 0 until maxFallbacks) {
            if (!running.get()) return

            // Build source list, filtering out sources that produced silence
            val configs = buildCaptureConfigs(wideband)
            if (configs.isEmpty()) {
                Log.e(TAG, "All capture sources produced silence — no working source found")
                break
            }

            if (fallback > 0 || audioRecord == null) {
                Log.w(TAG, "Trying capture sources (fallback=$fallback): ${configs.joinToString { it.name }} (silent: $silentSourceIds)")
            }

            // Try to initialize AudioRecord with one of the remaining sources
            val maxAttempts = if (fallback == 0 && audioRecord == null) 15 else 3
            var sourceFound = false

            for (attempt in 1..maxAttempts) {
                if (!running.get()) return

                reAssertAppOps()
                sendSilencePackets(500, defaultRemoteInet)

                for (cfg in configs) {
                    if (cfg.source in silentSourceIds) continue
                    try {
                        val minBuf = AudioRecord.getMinBufferSize(
                            cfg.rate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT
                        )
                        if (minBuf <= 0) continue
                        val bufSize = minBuf.coerceAtLeast(cfg.rate / 50 * 2 * 2)
                        val rec = AudioRecord(
                            cfg.source, cfg.rate,
                            AudioFormat.CHANNEL_IN_MONO,
                            AudioFormat.ENCODING_PCM_16BIT,
                            bufSize
                        )
                        if (profile.captureFromTelephonyRx) {
                        routeCaptureToTelephonyRx(rec)
                    }
                    if (rec.state == AudioRecord.STATE_INITIALIZED) {
                            if (!running.get()) { rec.release(); return }
                            audioRecord = rec
                            audioSessionId = rec.audioSessionId
                            captureRate = cfg.rate
                            audioSourceName = cfg.name
                            currentSourceId = cfg.source
                            Log.i(TAG, "AudioRecord OK: ${cfg.name} @ ${cfg.rate}Hz (buf=$bufSize, fallback=$fallback attempt=$attempt)")
                            sourceFound = true
                            break
                        } else {
                            Log.w(TAG, "AudioRecord ${cfg.name}@${cfg.rate}: state=${rec.state}")
                            rec.release()
                        }
                    } catch (e: Exception) {
                        Log.w(TAG, "AudioRecord ${cfg.name}@${cfg.rate} failed: ${e.message}")
                    }
                }

                if (sourceFound) break

                if (attempt < maxAttempts && running.get()) {
                    Log.w(TAG, "All remaining sources failed (fallback=$fallback attempt=$attempt/$maxAttempts), retrying in 2s")
                    sendSilencePackets(2000, defaultRemoteInet)
                }
            }

            if (!sourceFound) {
                Log.e(TAG, "Could not initialize any remaining capture source")
                break
            }

            // Run capture loop — returns false if silence detected
            Log.i(TAG, "Capture ready (fallback=$fallback), starting capture loop with $audioSourceName")
            if (captureLoop() || !running.get()) return
            // Silence detected — silentSourceIds updated, loop again with remaining sources
            Log.w(TAG, "Source $audioSourceName silent after 3s (skip: $silentSourceIds), trying next fallback")
        }

        // All sources exhausted — DON'T tear down the call.  Playback
        // (SIP→GSM via incall_music) still works if we keep NAT alive.
        // Continue sending silence RTP so the caller at least hears the agent.
        Log.e(TAG, "All capture sources exhausted — capture disabled, keeping NAT alive for playback")
        while (running.get()) {
            sendSilencePackets(5000, defaultRemoteInet)
        }
    }

    private fun preferNativeInCallMic(configs: MutableList<SourceConfig>) {
        if (!profile.preferNativeInCallMic || !GsmCallManager.isCallActive) return
        // Stock TYH211U PhoneRecorderHelper requests MIC. Although open_input
        // can initially select type11, in_read promotes capture to type12
        // when vendor call_status == 2; this field is distinct from the
        // Android audio mode. The device actually opens PCM9, not PCM6.
        // Keep both requested rates and the prior sources as fallback,
        // and let the existing silence filter reject a failed MIC candidate.
        // Neither this selection nor an initialized stream proves call audio.
        configs.removeAll { it.source == MediaRecorder.AudioSource.MIC }
        configs.add(0, SourceConfig(MediaRecorder.AudioSource.MIC, "MIC", 8000))
        configs.add(0, SourceConfig(MediaRecorder.AudioSource.MIC, "MIC@16k", 16000))
    }

    /** Build the prioritized list of capture source configs, excluding
     *  sources already detected as silent. */
    private fun buildCaptureConfigs(wideband: Boolean): List<SourceConfig> {
        val configs = mutableListOf<SourceConfig>()
        if (wideband) {
            configs.add(SourceConfig(MediaRecorder.AudioSource.VOICE_CALL, "VOICE_CALL@16k", 16000))
            configs.add(SourceConfig(MediaRecorder.AudioSource.VOICE_CALL, "VOICE_CALL", 8000))
        } else {
            configs.add(SourceConfig(MediaRecorder.AudioSource.VOICE_CALL, "VOICE_CALL", 8000))
        }
        // VOICE_DOWNLINK ahead of the acoustic sources when the profile says
        // it works here.  It captures the caller's voice digitally, off the
        // modem downlink, which is what lets the physical mic stay muted — on
        // the acoustic path the mic is the capture source, so the caller hears
        // the room and the agent hears itself through the speaker.
        if (profile.voiceDownlinkWorks) {
            if (wideband) {
                configs.add(SourceConfig(MediaRecorder.AudioSource.VOICE_DOWNLINK, "VOICE_DOWNLINK@16k", 16000))
            }
            configs.add(SourceConfig(MediaRecorder.AudioSource.VOICE_DOWNLINK, "VOICE_DOWNLINK", 8000))
        }
        if (profile.preferUnprocessedMic) {
            // Raw mic, ahead of the voice-tuned sources: no AEC, no noise
            // suppression, no AGC.  When the caller reaches us as sound out of
            // the phone's own speaker, those are all working against us.
            configs.add(SourceConfig(MediaRecorder.AudioSource.UNPROCESSED, "UNPROCESSED", 8000))
            configs.add(SourceConfig(MediaRecorder.AudioSource.CAMCORDER, "CAMCORDER", 8000))
        }
        configs.add(SourceConfig(MediaRecorder.AudioSource.VOICE_RECOGNITION, "VOICE_RECOGNITION", 8000))
        configs.add(SourceConfig(MediaRecorder.AudioSource.MIC, "MIC", 8000))
        configs.add(SourceConfig(MediaRecorder.AudioSource.VOICE_COMMUNICATION, "VOICE_COMMUNICATION", 8000))

        if (profile.voiceDownlinkWorks) {
            // Where the modem downlink is capturable, it is the only source we
            // want: VOICE_CALL mixes uplink AND downlink, and the uplink now
            // carries the agent's own injected voice, so the agent hears itself
            // folded into the caller — which is what the far end perceives as
            // noise.  The downlink alone is the caller.  Acoustic sources stay
            // behind it purely as a last resort.
            configs.removeAll { it.source == MediaRecorder.AudioSource.VOICE_CALL }
            val downlink = configs.filter {
                it.source == MediaRecorder.AudioSource.VOICE_DOWNLINK
            }
            configs.removeAll(downlink)
            configs.addAll(0, downlink)
        }
        if (!profile.voiceDownlinkWorks) {
            if (wideband) {
                configs.add(SourceConfig(MediaRecorder.AudioSource.VOICE_DOWNLINK, "VOICE_DOWNLINK@16k", 16000))
            }
            configs.add(SourceConfig(MediaRecorder.AudioSource.VOICE_DOWNLINK, "VOICE_DOWNLINK", 8000))
        }
        if (profile.preferVoiceRecognition) {
            // Ahead of everything, including VOICE_DOWNLINK: on these handsets
            // it is the source that actually delivers a steady frame rate, and
            // arriving steadily matters more than arriving digitally.
            val vr = configs.filter { it.source == MediaRecorder.AudioSource.VOICE_RECOGNITION }
            configs.removeAll(vr)
            configs.addAll(0, vr)
        }
        preferNativeInCallMic(configs)
        return configs.filter { profile.allowsCaptureSource(it.source) && it.source !in silentSourceIds }
    }

    /**
     * Send silence RTP packets for the specified duration (ms).
     *
     * Keeps the NAT pinhole alive and prevents Asterisk's RTP timeout
     * while AudioRecord is unavailable on cold boot.  Uses proper RTP
     * sequencing (txSequence/txTimestamp) so captureLoop() can take
     * over seamlessly when AudioRecord finally initializes.
     */
    private fun sendSilencePackets(durationMs: Long, defaultRemoteInet: InetAddress) {
        val intervalMs = 20L  // one RTP frame = 20ms
        val end = System.currentTimeMillis() + durationMs

        while (System.currentTimeMillis() < end && running.get()) {
            try {
                val destAddr = latchedAddr ?: defaultRemoteInet
                val destPort = if (latchedAddr != null) latchedPort else remotePort

                // Advance the speech encoder for every G.722 quiet frame.
                // Literal zero bytes decode as a loud signal, not silence.
                val silencePayload = RtpPacket.silencePayload(payloadType) { g722Encoder.encodeSilence() }
                val packet = RtpPacket(payloadType, txSequence, txTimestamp, txSsrc, silencePayload)
                val data = packet.encode()
                sendRtp(data, destAddr, destPort)

                txSequence = (txSequence + 1) and 0xFFFF
                txPacketCount++
                txTimestamp += 160  // 20ms at 8000Hz RTP clock
            } catch (e: Exception) {
                if (running.get()) Log.w(TAG, "Silence RTP send error: ${e.message}")
            }
            Thread.sleep(intervalMs)
        }
    }

    /**
     * Stop the session and release the audio devices.
     *
     * The release has to happen *after* the loops have left `record.read()`
     * and `track.write()` — releasing an AudioRecord while another thread is
     * inside a read is a use-after-free in the native layer, which the broad
     * catch in the loops was quietly papering over.
     *
     * The waiting is done on its own thread because stop() is reached from
     * tearDown(), which runs on the main thread via the Telecom callback;
     * blocking there for up to four joins is how ANRs happen.
     */
    fun stop() {
        var wasRunning = false
        if (!startup.cancel { wasRunning = running.getAndSet(false) }) return
        nativeCallAudio?.requestStop()
        nativePcmPipe?.requestStop()
        try { shizukuPcm?.close() } catch (_: Exception) {}
        if (wasRunning) diagnosticSnapshot = readDiagnosticFields()
        // A key held at hang-up must not leave a tone queued on the GSM leg.
        try { dtmfDetector?.flush() } catch (_: Exception) {}

        // Do this before waiting for AudioFlinger/AudioRecord threads.  On the
        // Pixel 4a an AudioTrack write can remain blocked while the old
        // incall_music_uplink output is still alive; waiting first lets the
        // next call open a second output on top of that stale one.
        stopHalAudioImmediately()

        Log.i(TAG, "Stopping RTP session on port $localPort")
        Log.i(TAG, "Final audio progress: ${audioProgress(audioTrack)}")

        setMonitorEnabled(false)

        // Closing the socket unblocks receiveLoop's blocking receive at once
        // rather than leaving it to time out.
        try { socket?.close() } catch (_: Exception) {}
        try { nativeCapturePipe?.close() } catch (_: Exception) {}

        jitterBuffer.clear()

        Thread({
          startup.afterInitialization {
            val ws = workers
            workers = emptyList()
            // stop() can unblock a read; releasing its native storage must
            // still wait until the worker has left the call entirely.
            try { audioRecord?.stop() } catch (_: Exception) {}
            try { audioTrack?.pause() } catch (_: Exception) {}
            try { nativePcmPipe?.close() } catch (_: Exception) {}
            val me = Thread.currentThread()
            ws.forEach { if (it !== me) it.interrupt() }
            ws.forEach {
                if (it === me) return@forEach
                try { it.join(JOIN_TIMEOUT_MS) } catch (_: InterruptedException) {}
                if (it.isAlive) Log.w(TAG, "${it.name} still running after ${JOIN_TIMEOUT_MS}ms")
            }
            // A join timeout is not proof that native audio access ended.
            // Keep this background cleanup pending instead of releasing
            // storage while a worker could still be using it.
            ws.forEach {
                if (it !== me) while (it.isAlive) {
                    try { it.join(500) } catch (_: InterruptedException) {}
                }
            }
            // Read resources after both startup and workers have left: a
            // constructor/fallback already in flight may have published late.
            val rec = audioRecord
            val trk = audioTrack
            audioRecord = null
            audioTrack = null
            nativePcmPipe = null
            nativeCapturePipe = null
            var nativeCleanupVerified = true
            try { nativeCallAudio?.close() } catch (error: Exception) {
                nativeCleanupVerified = false
                Log.e(TAG, "Native call cleanup remains owned; next call must wait", error)
                listener?.onRtpError("Native call recovery unconfirmed")
            }
            nativeCallAudio = null
            try { socket?.close() } catch (_: Exception) {}
            socket = null
            rec?.let {
                try { it.stop() } catch (_: Exception) {}
                try { it.release() } catch (_: Exception) {}
            }
            trk?.let {
                try { it.stop() } catch (_: Exception) {}
                try { it.release() } catch (_: Exception) {}
            }
            // Repeat the inactive state after the native streams are released
            // in case AudioFlinger recreated the output while they drained.
            stopHalAudioImmediately()
            Log.i(TAG, "RTP session on port $localPort fully released")
            if (nativeCleanupVerified) notifyRtpStopped()
          }
        }, "RTP-Stop-$localPort").start()
    }

    /** Shut down the Qualcomm voice/in-call output without waiting for worker
     * threads that may be blocked inside AudioFlinger. */
    private fun stopHalAudioImmediately() {
        try {
            val am = context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager
            val param = profile.incallMusicParam
            if (am != null && param.isNotEmpty()) {
                am.setParameters("${param}=false")
                Log.i(TAG, "${param}=false (immediate RTP stop)")
            }
        } catch (e: Exception) {
            Log.w(TAG, "Immediate incall_music shutdown failed: ${e.message}")
        }
        setHalCallState(1)
    }

    private fun notifyRtpStopped() {
        if (stopNotified.compareAndSet(false, true)) {
            listener?.onRtpStopped()
        }
    }

    // ── Capture: VOICE_CALL → echo gate → gain → encode → RTP send ──

    // Audio parameters from device profile
    private val profile get() = GsmCallManager.profile
    private val captureGain get() = profile.captureGain
    /** The profile's digital gain with the manual trim from settings applied. */
    private val playbackGain: Double
        get() = profile.playbackGain * GsmCallManager.agentGainFactor

    // Double-talk detection: VOICE_CALL captures uplink+downlink from
    // the modem DSP.  The uplink contains the SIP agent's voice (injected
    // via incall_music).  Instead of a hard echo gate (which made the
    // bridge half-duplex — caller COMPLETELY silenced during agent speech),
    // we adaptively estimate the echo level and detect when the caller is
    // speaking simultaneously (double-talk / barge-in).
    //
    // How it works: incall_music injects AudioTrack digitally into the
    // modem uplink with a consistent gain ratio.  We track that ratio
    // (echoGainRatio = captureRMS / playbackRMS) during echo-only frames.
    // When captureRMS significantly exceeds the expected echo level,
    // the caller must be speaking — forward the audio (some echo leaks
    // but the caller is audible).  This enables full-duplex barge-in.
    private val echoGateThreshold get() = profile.echoGateThreshold
    @Volatile private var currentPlaybackActive = false

    // Decaying echo reference: instead of a hard on/off echo gate, we
    // track a decaying playback RMS that persists through brief inter-word
    // gaps.  When the agent pauses between words (50-100ms), the echo
    // tail in the capture pipeline still has energy.  Without decay, the
    // gate flips off and the echo tail passes the noise gate, reaching
    // the agent as "caller speech" = false interruption.
    //
    // Decay factor 0.80 per 20ms frame:
    //   50ms (2-3 frames): ~64% of peak → echo tail suppressed
    //   100ms (5 frames):  ~33% → still suppressed
    //   200ms (10 frames): ~11% → fading, real speech passes easily
    //   300ms (15 frames): ~3%  → effectively zero
    // This allows barge-in after ~200ms while suppressing echo tails.
    private var decayingPlaybackRms = 0

    // Adaptive echo gain: ratio of capture RMS to playback RMS during
    // confirmed echo-only frames.  Updated via exponential moving average.
    // Initial 1.0 = assume 1:1 coupling; adapts to actual modem DSP gain.
    @Volatile private var echoGainRatio = 1.0f
    private var echoGainSamples = 0
    private val DOUBLE_TALK_RATIO get() = profile.doubleTalkRatio

    // Noise gate: below this RMS, send silence instead of captured audio.
    // Threshold is device-specific (modem DSP noise floor varies).
    private val noiseGateThreshold get() = profile.noiseGateThreshold

    // Diagnostic counters: track how frames are classified for stats logging
    @Volatile private var echoGatedFrames = 0L
    @Volatile private var noiseGatedFrames = 0L
    @Volatile private var forwardedFrames = 0L
    @Volatile private var doubleTalkFrames = 0L  // caller spoke during agent playback

    // CPU tracking: process CPU ticks at last sample for delta calculation
    private var lastCpuTicks = 0L
    private var lastCpuSampleMs = 0L

    /**
     * Capture loop: read from AudioRecord, gate, encode, send via RTP.
     * Returns true on normal exit (call ended), false if the source was
     * detected as silent (rawCapRMS near zero for 3 seconds) and should
     * be replaced with a fallback source.
     */
    private fun captureLoop(): Boolean {
        val record = audioRecord ?: return false

        if (record.recordingState != AudioRecord.RECORDSTATE_RECORDING) {
            record.startRecording()
        }

        // Re-assert in-call capture routing now that the stream exists — see
        // DeviceProfile.mixerCaptureCmd.  Off the capture thread, because the
        // su round-trip takes ~100ms and would stall the first RTP frames.
        val capCmd = DeviceProfile.resolveCmd(profile.mixerCaptureCmd)
        if (capCmd.isNotEmpty()) {
            Thread({
                val out = RootShell.execForOutput(capCmd, timeoutMs = 8000)
                Log.i(TAG, "Mixer capture routing: $out")
            }, "mixer-capture").start()
        }

        Log.i(TAG, "Capture routedFrom=${record.routedDevice?.type}")
        Log.i(TAG, "Capture started: source=$audioSourceName capRate=$captureRate session=$audioSessionId gain=${captureGain}x profile=${profile.name} state=${record.recordingState}")
        // Also report via RTP stats so it appears in the app log viewer
        listener?.onRtpStats("Capture: source=$audioSourceName rate=$captureRate gain=${captureGain}x profile=${profile.name}")

        // Buffer: 20ms of PCM at the actual capture sample rate
        val samplesPerFrame = captureRate / 50  // 160 @ 8kHz, 320 @ 16kHz
        val pcmBuf = ByteArray(samplesPerFrame * 2)
        val defaultRemoteInet = InetAddress.getByName(remoteAddr)
        var silenceFrameCount = 0
        // Whether this source has ever delivered audio.  The silence detector
        // answers "does this source work at all", which is only an open
        // question until the first frame arrives; after that, quiet means the
        // line is quiet.
        var sourceProven = false
        var lastDeadAirLog = 0L

        // Frame-rate watchdog.  The silence detector asks "is this source
        // delivering audio"; this asks "is it delivering it on time".  A
        // source can pass the first and fail the second, which is what a
        // bursty VOICE_CALL does, and only the second failure produces the
        // gappy uplink that makes an agent talk over itself.
        val captureStartMs = System.currentTimeMillis()
        var framesCaptured = 0L
        var rateChecked = false

        while (running.get()) {
            try {
                val read = record.read(pcmBuf, 0, pcmBuf.size)
                if (read <= 0) continue
                framesCaptured++

                // Checked once, on a window early in the call: switching
                // sources mid-call is disruptive, and a source that is going
                // to stall does so from the start.  A proven source is still
                // eligible -- "proven" only means it produced sound, which is
                // exactly the state this failure hides behind.
                if (!rateChecked) {
                    val elapsed = System.currentTimeMillis() - captureStartMs
                    if (elapsed >= RATE_CHECK_AFTER_MS) {
                        rateChecked = true
                        val expected = elapsed / 20                 // 50 frames/s
                        if (expected > 0 && framesCaptured * 100 / expected < RATE_MIN_PERCENT) {
                            val pct = framesCaptured * 100 / expected
                            val msg = "Source $audioSourceName too slow: $framesCaptured/$expected " +
                                "frames ($pct%) in ${elapsed}ms — trying fallback"
                            Log.w(TAG, msg)
                            listener?.onRtpStats(msg)
                            silentSourceIds.add(currentSourceId)
                            try { record.stop() } catch (_: Exception) {}
                            record.release()
                            audioRecord = null
                            return false
                        }
                    }
                }

                // Measure raw capture level BEFORE echo gate for diagnostics.
                // If rawCaptureRms=0, the audio source itself is silent
                // (HAL/modem not providing audio).  If rawCaptureRms>0 but
                // captureRms=0, the echo gate is suppressing.
                rawCaptureRms = pcmRms(pcmBuf)
                peakRawCaptureRms = maxOf(peakRawCaptureRms, rawCaptureRms)
                if (monitorTrack != null) lastCallerFrame = pcmBuf.copyOf()

                // Silence detection: only count during non-echo periods (when
                // decayingPlaybackRms <= echoGateThreshold).  incall_music echo
                // leaks back through VOICE_CALL capture, spiking rawCapRMS
                // above the threshold during agent speech — this would reset a
                // naive counter even though the source delivers NO caller audio.
                // By only counting non-echo frames, we accurately detect dead
                // sources regardless of whether the agent is speaking.
                val noEchoPeriod = decayingPlaybackRms <= echoGateThreshold
                if (noEchoPeriod) {
                    if (rawCaptureRms < SILENCE_RMS_THRESHOLD) {
                        silenceFrameCount++
                        if (silenceFrameCount == 10 || silenceFrameCount == 20) {
                            Log.w(TAG, "Source $audioSourceName low audio (no-echo): rawCapRMS=$rawCaptureRms silence=${silenceFrameCount}/${SILENCE_FRAME_LIMIT} frames")
                        }
                        if (silenceFrameCount >= SILENCE_FRAME_LIMIT) {
                            if (sourceProven) {
                                // Dead air, not a dead source.  Tearing the
                                // AudioRecord down here and blacklisting the
                                // source was catastrophic mid-call: with
                                // playbackLeaksIntoCapture off every quiet
                                // frame counts, so one limit's worth of nobody
                                // speaking — six seconds on this profile —
                                // retired a working source.  A few of those
                                // exhausted the source list and capture stayed
                                // dead for the rest of the call: the agent
                                // stopped hearing the caller and never got
                                // them back.
                                val now = System.currentTimeMillis()
                                if (now - lastDeadAirLog > 30_000) {
                                    lastDeadAirLog = now
                                    val msg = "Dead air ${silenceFrameCount / 50}s on " +
                                        "$audioSourceName (source proven — keeping it)"
                                    Log.w(TAG, msg)
                                    listener?.onRtpStats(msg)
                                }
                                silenceFrameCount = 0
                            } else {
                                val msg = "Source $audioSourceName SILENT ($silenceFrameCount non-echo frames) — trying fallback"
                                Log.w(TAG, msg)
                                listener?.onRtpStats(msg)
                                silentSourceIds.add(currentSourceId)
                                try { record.stop() } catch (_: Exception) {}
                                record.release()
                                audioRecord = null
                                return false  // Signal: try another source
                            }
                        }
                    } else {
                        // Source delivered audio during non-echo → working
                        silenceFrameCount = 0
                        sourceProven = true
                    }
                }
                // During echo periods: don't update counter (can't distinguish
                // caller audio from incall_music echo)

                // Double-talk-aware gating: replaces the old hard echo gate
                // that made the bridge half-duplex (caller completely silenced
                // during agent speech).  Now uses adaptive echo level estimation
                // to detect when the caller is speaking over the agent.
                //
                // VOICE_CALL captures uplink+downlink.  incall_music injects
                // the agent's voice digitally into the uplink with a consistent
                // gain ratio.  We track that ratio and detect when capture energy
                // exceeds the expected echo — that excess is the caller's voice.
                // Update decaying echo reference: tracks playback level
                // through brief inter-word gaps to suppress echo tails.
                if (currentPlaybackActive && playbackRms > 0) {
                    decayingPlaybackRms = playbackRms
                } else if (decayingPlaybackRms > 0) {
                    decayingPlaybackRms = (decayingPlaybackRms * 0.80).toInt()
                }

                val shouldForward: Boolean
                if (profile.playbackLeaksIntoCapture &&
                    decayingPlaybackRms > echoGateThreshold) {
                    // Agent is speaking (or echo tail still decaying) —
                    // check for double-talk (barge-in).
                    val expectedEcho = (echoGainRatio * decayingPlaybackRms).toInt()
                        .coerceAtLeast(noiseGateThreshold)
                    if (rawCaptureRms > (expectedEcho * DOUBLE_TALK_RATIO).toInt()) {
                        // Double-talk: caller speaking over agent — forward.
                        // Some echo leaks through but caller is audible.
                        shouldForward = true
                        doubleTalkFrames++
                    } else {
                        // Echo-only: agent speaking, caller silent — send silence.
                        // Update echo gain estimate from confirmed echo frames.
                        if (currentPlaybackActive && playbackRms > 500) {
                            val r = rawCaptureRms.toFloat() / playbackRms
                            echoGainRatio = echoGainRatio * 0.95f + r * 0.05f
                            echoGainSamples++
                        }
                        shouldForward = false
                        echoGatedFrames++
                    }
                } else if (rawCaptureRms < noiseGateThreshold) {
                    // Noise gate: only modem digital noise, no caller speech.
                    shouldForward = false
                    noiseGatedFrames++
                } else {
                    // Caller speaking, agent silent — forward normally.
                    shouldForward = true
                }

                if (shouldForward) {
                    // Apply gain boost
                    if (captureGain > 1) {
                        for (i in 0 until read / 2) {
                            val lo = pcmBuf[i * 2].toInt() and 0xFF
                            val hi = pcmBuf[i * 2 + 1].toInt()
                            val sample = ((hi shl 8) or lo) * captureGain
                            val clamped = sample.coerceIn(-32768, 32767)
                            pcmBuf[i * 2] = (clamped and 0xFF).toByte()
                            pcmBuf[i * 2 + 1] = ((clamped shr 8) and 0xFF).toByte()
                        }
                    }
                    captureRms = pcmRms(pcmBuf)
                    forwardedFrames++
                } else {
                    java.util.Arrays.fill(pcmBuf, 0, read, 0.toByte())
                    captureRms = 0
                }

                // Encode based on codec and capture sample rate.
                // G.722 expects 16 kHz PCM; if capture is 8 kHz, upsample first.
                val encoded = when (payloadType) {
                    RtpPacket.PT_G722 -> {
                        val pcm16k = if (captureRate == 8000) upsample8kTo16k(pcmBuf) else pcmBuf
                        g722Encoder.encode(pcm16k)
                    }
                    RtpPacket.PT_PCMA -> {
                        if (captureRate == 8000) PcmaCodec.encode8k(pcmBuf)
                        else PcmaCodec.encode(pcmBuf)
                    }
                    RtpPacket.PT_PCMU -> {
                        if (captureRate == 8000) PcmuCodec.encode8k(pcmBuf)
                        else PcmuCodec.encode16k(pcmBuf)
                    }
                    else -> {
                        val pcm16k = if (captureRate == 8000) upsample8kTo16k(pcmBuf) else pcmBuf
                        g722Encoder.encode(pcm16k)
                    }
                }

                val destAddr = latchedAddr ?: defaultRemoteInet
                val destPort = if (latchedAddr != null) latchedPort else remotePort

                val packet = RtpPacket(payloadType, txSequence, txTimestamp, txSsrc, encoded)
                val data = packet.encode()
                sendRtp(data, destAddr, destPort)

                txSequence = (txSequence + 1) and 0xFFFF
                txPacketCount++
                txTimestamp += 160 // 20ms at 8000Hz RTP clock
            } catch (e: Exception) {
                if (running.get()) Log.e(TAG, "Capture error: ${e.message}")
            }
        }
        return true  // Normal exit (call ended)
    }

    // ── Receive: RTP recv → jitter buffer ───────────────

    private fun receiveLoop() {
        val buf = ByteArray(4096)
        while (running.get()) {
            try {
                val packet = DatagramPacket(buf, buf.size)
                socket?.receive(packet) ?: break
                rxDatagramCount++

                // Authenticate before parsing.  A packet that fails is a
                // forgery, a replay or a key mismatch, and none of those
                // should reach the jitter buffer.
                var data = buf
                var len = packet.length
                val ctx = srtpRecv
                if (ctx != null) {
                    val plain = ctx.unprotect(buf, packet.length)
                    if (plain == null) {
                        srtpAuthFailures++
                        // Said out loud, because the symptom of dropping every
                        // packet is a call that simply dies at the 30s media
                        // timeout with nothing explaining why.  Rate-limited so
                        // a wrong key cannot flood the log at 50 packets/s.
                        if (srtpAuthFailures == 1L || srtpAuthFailures % 100L == 0L) {
                            Log.w(TAG, "SRTP auth failed on $srtpAuthFailures packet(s) — wrong key or forged")
                        }
                        continue
                    }
                    data = plain
                    len = plain.size
                }
                val rtp = RtpPacket.decode(data, len)
                if (rtp == null) { rxMalformedCount++; continue }

                val isAudio = RtpPacket.acceptsAudio(rtp.payloadType, payloadType)
                val isEvent = rtp.payloadType in telephoneEventPts && rtp.payloadType != payloadType
                if (!isAudio && !isEvent) { rxUnexpectedPayloadCount++; continue }

                // Symmetric RTP: latch onto the actual source address
                if (latchedAddr == null) {
                    latchedAddr = packet.address
                    latchedPort = packet.port
                    Log.i(TAG, "Symmetric RTP: latched to ${packet.address.hostAddress}:${packet.port}")
                }

                lastRtpReceivedTime = System.currentTimeMillis()
                rxPacketCount++
                // Log first packet details for debugging
                if (rxPacketCount == 1L) {
                    Log.i(TAG, "First RX: pt=${rtp.payloadType} len=${rtp.payload.size}")
                }
                // Telephone-event first: a DTMF packet must never reach the
                // jitter buffer, and it must not be dropped either — that is
                // how IVR menus used to miss every key press.
                if (isEvent) {
                    rxDtmfPackets++
                    dtmfDetector?.onPacket(rtp.timestamp, rtp.payload)
                    continue
                }
                if (isAudio) {
                    rxAudioPacketCount++
                    // The native FIFO is released only after both final SIP
                    // confirmation and an authenticated negotiated audio packet.
                    // Marker fsync stays off the receive and Telecom threads.
                    if (BuildConfig.ORIGINAL_SIM_STARTUP_BUFFER && ctx != null && rtp.payload.isNotEmpty() && sipMediaConfirmed() &&
                        running.get() && startupReleaseRequested.compareAndSet(false, true)) {
                        val ownedAudio = requireNotNull(nativeCallAudio)
                        Thread({
                            try {
                                if (running.get()) ownedAudio.releaseStartupMedia()
                            } catch (error: Exception) {
                                if (running.get()) listener?.onRtpError("Startup media release failed")
                            }
                        }, "Native-Media-Release").apply { isDaemon = true; start() }
                    }
                    if (!jitterBuffer.offer(rtp.payload)) {
                        jitterBuffer.poll() // drop oldest
                        jitterBuffer.offer(rtp.payload)
                        rxDropped++
                    }
                }
            } catch (_: SocketTimeoutException) {
                // normal
            } catch (e: Exception) {
                if (running.get()) Log.e(TAG, "Receive error: ${e.message}")
            }
        }
    }

    // ── RTP inactivity timeout ─────────────────────────

    private fun timeoutLoop() {
        // Early re-assertion at 3s: combat Android re-revoking RECORD_AUDIO
        // when screen is off, and re-toggle incall_music after speaker route
        // is fully settled (~1.5s after configureAudioBridge).
        try { Thread.sleep(3_000) } catch (_: InterruptedException) { return }
        if (running.get()) {
            reAssertAppOps()
            reToggleIncallMusic()
        }

        var tick = 0
        while (running.get()) {
            try {
                // Close together at first, then settle down.  At a flat 15s a
                // call that lasted sixteen seconds ended before a single stats
                // line was emitted, so there was nothing at all to diagnose it
                // with afterwards — which is exactly when it is wanted.
                Thread.sleep(if (tick < 3) 5_000L else 15_000L)
                tick++

                // Periodic appops check: Android's AppOpsService can revoke
                // RECORD_AUDIO for background apps when the screen goes off.
                // The check is cheap now (see reAssertAppOps), but there is no
                // reason to make it at all once a call has been up and
                // capturing for a while — the revocation, when it happens,
                // happens early.  First minute at 15s, then once a minute.
                if (tick <= 4 || tick % 4 == 0) reAssertAppOps()

                // Snapshot actual route and mute state as well as PCM progress:
                // Telecom or the HAL can change them after bridge setup.
                diagnosticSnapshot = readDiagnosticFields()
                val stats = "tx=$txPacketCount rx=$rxPacketCount play=$playbackFrames " +
                        "capRMS=$captureRms rawCapRMS=$rawCaptureRms playRMS=$playbackRms src=$audioSourceName " +
                        "rate=${captureRate}/${playbackRate} jbuf=${jitterBuffer.size} " +
                        "drop=$rxDropped under=$underruns trim=$trimmedFrames dtmf=$rxDtmfPackets " +
                        "gates:echo=$echoGatedFrames noise=$noiseGatedFrames fwd=$forwardedFrames dt=$doubleTalkFrames" +
                        " ${audioProgress(audioTrack)}" +
                        getCpuStats()
                Log.i(TAG, "RTP: $stats")
                listener?.onRtpStats(stats)

                val elapsed = System.currentTimeMillis() - lastRtpReceivedTime
                if (elapsed > RTP_TIMEOUT_MS) {
                    Log.w(TAG, "RTP timeout: no packets received for ${elapsed / 1000}s")
                    listener?.onRtpTimeout()
                    break
                }
            } catch (_: InterruptedException) {
                break
            }
        }
    }

    // ── Playback: jitter buffer → decode → speaker → mic → GSM uplink ──

    /**
     * Ask this recorder to take its audio from the telephony downlink.
     *
     * Logs the available input device types, since whether TYPE_TELEPHONY is
     * offered at all is the thing worth knowing when the agent ends up hearing
     * the room instead of the caller.
     */
    private fun routeCaptureToTelephonyRx(rec: AudioRecord) {
        try {
            if (rec.audioSource != MediaRecorder.AudioSource.VOICE_DOWNLINK &&
                rec.audioSource != MediaRecorder.AudioSource.VOICE_CALL) {
                Log.i(TAG, "Microphone source ${rec.audioSource}: retaining default input routing")
                return
            }
            val am = context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager ?: return
            val inputs = am.getDevices(AudioManager.GET_DEVICES_INPUTS)
            val telephony = inputs.firstOrNull { it.type == AudioDeviceInfo.TYPE_TELEPHONY }
            if (telephony == null) {
                Log.w(TAG, "No TYPE_TELEPHONY input exposed — capture stays on the mic; " +
                    "inputs: " + inputs.joinToString { "${it.type}/${it.productName}" })
                return
            }
            val accepted = rec.setPreferredDevice(telephony)
            Log.i(TAG, "Capture preferred device -> TELEPHONY id=${telephony.id} accepted=$accepted")
        } catch (e: Exception) {
            Log.w(TAG, "routeCaptureToTelephonyRx failed: ${e.message}")
        }
    }

    /**
     * Ask for this track to be routed to the telephony uplink.
     *
     * Logs every output device type it can see, because whether the platform
     * exposes TYPE_TELEPHONY at all is the thing worth knowing when injection
     * does not work.
     */
    private fun routeToTelephonyTx(track: AudioTrack) {
        try {
            val am = context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager ?: return
            val outputs = am.getDevices(AudioManager.GET_DEVICES_OUTPUTS)
            val telephony = outputs.firstOrNull { it.type == AudioDeviceInfo.TYPE_TELEPHONY }
            if (telephony == null) {
                Log.w(TAG, "No TYPE_TELEPHONY output exposed — cannot request the uplink route; " +
                    "outputs: " + outputs.joinToString { "${it.type}/${it.productName}" })
                return
            }
            val accepted = track.setPreferredDevice(telephony)
            Log.i(TAG, "Preferred device -> TELEPHONY id=${telephony.id} accepted=$accepted")
        } catch (e: Exception) {
            Log.w(TAG, "routeToTelephonyTx failed: ${e.message}")
        }
    }

    // ── Per-frame scratch buffers ────────────────────────────────────
    // Fifty frames a second, each of these used to allocate a fresh array:
    // the upsampler's two, the stereo interleave, and the monitor mix.  Over a
    // ten-minute call that is on the order of a hundred thousand short-lived
    // arrays whose only effect is GC pressure — and a GC pause on a 20ms audio
    // loop is an audible glitch.  Each buffer belongs to exactly one thread
    // (upsample to capture; stereo and monitor to playback) and is handed
    // straight to the next call on that same thread, so reuse is safe.
    private var upsampleIn: IntArray = IntArray(0)
    private var upsampleOut: ByteArray = ByteArray(0)
    private var stereoBuf: ByteArray = ByteArray(0)
    private var monitorBuf: ByteArray = ByteArray(0)

    /**
     * Write one playback frame without allowing a wedged Qualcomm incall
     * output to block the RTP thread for seconds.  Blocking AudioTrack.write()
     * was observed to stall for 6-10 seconds when the voice route changed;
     * that left the old incall_music_uplink alive and made the next call
     * intermittently one-way.
     */
    /** Numeric progress only: neither accepted bytes nor the playback head
     * proves that samples reached the cellular uplink. head32 is deliberately
     * the unsigned framework counter, which can wrap or reset on track stop. */
    private fun audioProgress(track: AudioTrack?): String {
        val counters = "acceptedFrames=${playbackBytesAccepted / (2 * playbackChannels)} " +
            "writeFailures=$playbackWriteFailures peakRawCapRMS=$peakRawCaptureRms " +
            "peakPlayRMS=$peakPlaybackRms"
        if (track == null) return "$counters track=unavailable"
        return try {
            "$counters head32=${track.playbackHeadPosition.toLong() and 0xffffffffL} " +
                "trackUnder=${track.underrunCount} playState=${track.playState} " +
                "routedTo=${track.routedDevice?.type}"
        } catch (_: IllegalStateException) {
            "$counters track=released"
        }
    }

    /** SIP reads only an immutable numeric snapshot, with its own timestamp. */
    fun diagnosticFields(): Map<String, String> = diagnosticSnapshot

    internal fun awaitNativeForwardingReady(): Long {
        check(BuildConfig.ORIGINAL_SIM_NATIVE_SESSION && running.get())
        return requireNotNull(nativeCallAudio).awaitForwardingReady()
    }

    private fun captureClientSilenced(): Boolean? {
        if (Build.VERSION.SDK_INT < 29) return null
        val record = audioRecord ?: return null
        if (record.recordingState != AudioRecord.RECORDSTATE_RECORDING) return null
        return try {
            val config = record.activeRecordingConfiguration ?: return null
            // A fallback or teardown may replace the recorder during the IPC.
            // Do not attribute a previous stream's policy state to this one.
            if (record !== audioRecord || config.clientAudioSessionId != record.audioSessionId ||
                record.recordingState != AudioRecord.RECORDSTATE_RECORDING) null
            else config.isClientSilenced
        } catch (_: LinkageError) { null }
    }

    private fun readDiagnosticFields(): Map<String, String> {
        val fields = mutableMapOf(
            "audioAtMs" to android.os.SystemClock.elapsedRealtime().toString(),
            "txPackets" to txPacketCount.toString(), "rxPackets" to rxPacketCount.toString(),
            "rxDatagrams" to rxDatagramCount.toString(),
            "rxAuthFailures" to srtpAuthFailures.toString(),
            "rxMalformed" to rxMalformedCount.toString(),
            "rxUnexpectedPt" to rxUnexpectedPayloadCount.toString(),
            "rxAudioPackets" to rxAudioPacketCount.toString(),
            "acceptedFrames" to (playbackBytesAccepted / (2 * playbackChannels)).toString(),
            "signalAcceptedFrames" to (signalBytesAccepted / (2 * playbackChannels)).toString(),
            "signalWriteFailures" to signalWriteFailures.toString(),
            "playRate" to playbackRate.toString(),
            "writeFailures" to playbackWriteFailures.toString(),
            "peakRawCapRMS" to peakRawCaptureRms.toString(),
            "peakPlayRMS" to peakPlaybackRms.toString(), "captureSource" to audioSourceName
        )
        val track = audioTrack
        fields["audioState"] = "unavailable"
        if (track != null) try {
            fields["head32"] = (track.playbackHeadPosition.toLong() and 0xffffffffL).toString()
            fields["trackUnder"] = track.underrunCount.toString()
            fields["audioState"] = track.playState.toString()
            fields["routedTo"] = track.routedDevice?.type?.toString() ?: "unknown"
        } catch (_: IllegalStateException) { fields["audioState"] = "released" }
        // Preserve the last ACTIVE observation: Telecom may restore the normal
        // handset route before stop(), which must not overwrite call evidence.
        // Only this worker queries Android; SIP reads the immutable cached map.
        if (GsmCallManager.activeCallState == android.telecom.Call.STATE_ACTIVE) {
            val routeFields = mutableMapOf<String, String>()
            fun read(key: String, value: () -> Any?) {
                routeFields[key] = try { value()?.toString() ?: "unknown" } catch (_: Exception) { "unknown" }
            }
            val am = context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager
            val callAudio = GsmCallManager.inCallService?.callAudioState
            read("captureSource") { audioSourceName }
            read("captureRate") { captureRate }
            read("routedFrom") { audioRecord?.routedDevice?.type }
            read("captureSilenced") { captureClientSilenced() }
            read("audioMode") { am?.mode }
            read("micMuted") { am?.isMicrophoneMute }
            read("musicMuted") { am?.isStreamMute(AudioManager.STREAM_MUSIC) }
            read("musicVol") { am?.getStreamVolume(AudioManager.STREAM_MUSIC) }
            read("musicMax") { am?.getStreamMaxVolume(AudioManager.STREAM_MUSIC) }
            read("musicDb100") {
                if (android.os.Build.VERSION.SDK_INT >= 28 && am != null && track?.routedDevice?.type == AudioDeviceInfo.TYPE_BUILTIN_SPEAKER) {
                    val db = am.getStreamVolumeDb(AudioManager.STREAM_MUSIC,
                        am.getStreamVolume(AudioManager.STREAM_MUSIC), AudioDeviceInfo.TYPE_BUILTIN_SPEAKER)
                    if (db.isFinite()) (db * 100).toInt() else null
                } else null
            }
            read("voiceVol") { am?.getStreamVolume(AudioManager.STREAM_VOICE_CALL) }
            read("telecomMuted") { callAudio?.isMuted }
            read("telecomRoute") { callAudio?.route }
            // Discard a read overlapping hangup, rather than report the restored
            // route as the route used while the caller was still connected.
            if (GsmCallManager.activeCallState == android.telecom.Call.STATE_ACTIVE) {
                routeFields["routeAtMs"] = android.os.SystemClock.elapsedRealtime().toString()
                lastActiveRouteSnapshot = routeFields.toMap()
            }
        }
        fields.putAll(lastActiveRouteSnapshot)
        return fields.toMap()
    }

    private fun writePlaybackFrame(track: AudioTrack, data: ByteArray) {
        // Count energetic PCM separately from silence. Aggregate playback-head
        // progress alone cannot show that the three-second test was accepted.
        val hasSignal = pcmRms(data) >= 500
        val result = PlaybackWriter.write(
            size = data.size,
            timeoutMs = profile.playbackWriteTimeoutMs,
            running = running::get,
            output = { offset, remaining ->
                track.write(data, offset, remaining, AudioTrack.WRITE_NON_BLOCKING)
            },
            accepted = { bytes ->
                playbackBytesAccepted += bytes
                if (hasSignal) signalBytesAccepted += bytes
            },
        )
        when (result.status) {
            PlaybackWriter.Status.COMPLETE, PlaybackWriter.Status.CANCELLED,
            PlaybackWriter.Status.INTERRUPTED -> return
            else -> {
                playbackWriteFailures++
                if (hasSignal) signalWriteFailures++
                Log.w(TAG, "AudioTrack nonblocking write ${result.status}: " +
                    "${data.size - result.acceptedBytes} bytes left, code=${result.errorCode}")
            }
        }
    }

    /**
     * Duplicate each 16-bit mono sample into both channels.
     *
     * Needed only so the track can match the HAL's stereo-only
     * incall_music_uplink mixPort; the content is still mono.
     */
    private fun monoToStereo(mono: ByteArray): ByteArray {
        if (stereoBuf.size != mono.size * 2) stereoBuf = ByteArray(mono.size * 2)
        val out = stereoBuf
        var i = 0
        var j = 0
        while (i + 1 < mono.size) {
            val lo = mono[i]
            val hi = mono[i + 1]
            out[j] = lo; out[j + 1] = hi
            out[j + 2] = lo; out[j + 3] = hi
            i += 2
            j += 4
        }
        return out
    }

    /**
     * Mark the voice sessions ACTIVE (2) or INACTIVE (1) with the audio HAL.
     * See DeviceProfile.halCallActiveVsids for why this is needed at all.
     */
    private fun setHalCallState(state: Int) {
        if (profile.halCallActiveVsids.isEmpty()) return
        try {
            val am = context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager ?: return
            for (vsid in profile.halCallActiveVsids) {
                am.setParameters("vsid=$vsid;call_state=$state")
            }
            Log.i(TAG, "HAL call_state=$state for ${profile.halCallActiveVsids}")
        } catch (e: Exception) {
            Log.w(TAG, "setHalCallState($state) failed: ${e.message}")
        }
    }

    /** Mute or unmute the agent towards the caller. */
    fun setAgentMuted(on: Boolean) {
        agentMuted = on
        Log.i(TAG, if (on) "Agent MUTED towards caller" else "Agent unmuted")
        listener?.onRtpStats(if (on) "Agent muted" else "Agent unmuted")
    }

    /** Turn the speaker monitor on or off mid-call.  Safe to call repeatedly. */
    fun setMonitorEnabled(on: Boolean) {
        if (on && (BuildConfig.ORIGINAL_SIM_NATIVE_PCM_TRIAL || profile.recognitionCaptureOnly || profile.androidAudioDisabled)) return
        if (on) {
            if (monitorTrack != null) return
            try {
                val minBuf = AudioTrack.getMinBufferSize(
                    playbackRate, AudioFormat.CHANNEL_OUT_MONO, AudioFormat.ENCODING_PCM_16BIT
                )
                val t = AudioTrack.Builder()
                    .setAudioAttributes(
                        AudioAttributes.Builder()
                            // Deliberately NOT USAGE_MEDIA.  Media maps to
                            // STREAM_MUSIC, and this bridge sets
                            // incall_music_enabled=true precisely so that
                            // STREAM_MUSIC is injected into the modem uplink —
                            // so a monitor track on USAGE_MEDIA would be sent
                            // to the caller instead of the speaker, which is
                            // the opposite of what monitoring is for.
                            .setUsage(AudioAttributes.USAGE_ASSISTANCE_SONIFICATION)
                            .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                            .build()
                    )
                    .setAudioFormat(
                        AudioFormat.Builder()
                            .setSampleRate(playbackRate)
                            .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                            .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                            .build()
                    )
                    .setBufferSizeInBytes(minBuf)
                    .setTransferMode(AudioTrack.MODE_STREAM)
                    .build()
                // Force it to the loudspeaker; the call itself is elsewhere.
                try {
                    val am = context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager
                    am?.getDevices(AudioManager.GET_DEVICES_OUTPUTS)
                        ?.firstOrNull { it.type == AudioDeviceInfo.TYPE_BUILTIN_SPEAKER }
                        ?.let { t.setPreferredDevice(it) }
                } catch (_: Exception) {}
                t.play()
                monitorTrack = t
                Log.i(TAG, "Monitor ON — both sides on the speaker, mic stays muted")
                listener?.onRtpStats("Monitor ON")
            } catch (e: Exception) {
                Log.w(TAG, "Monitor start failed: ${e.message}")
            }
        } else {
            monitorTrack?.let {
                try { it.stop() } catch (_: Exception) {}
                try { it.release() } catch (_: Exception) {}
            }
            monitorTrack = null
            Log.i(TAG, "Monitor OFF")
            listener?.onRtpStats("Monitor OFF")
        }
    }

    /**
     * Mix the agent's frame with the most recent caller frame and play the
     * result on the speaker.
     *
     * Weighted 3:1 towards the agent rather than mixed evenly.  The caller
     * arrives from the modem downlink at close to full scale while the agent's
     * side is quieter, so an even mix buries the agent — and the agent is
     * usually the half worth listening to, since the point of monitoring is to
     * hear what it is saying.  The weights still sum to 1, so two loud sides
     * cannot clip against each other.
     */
    private fun feedMonitor(agentPcm: ByteArray) {
        val t = monitorTrack ?: return
        try {
            val caller = lastCallerFrame
            if (monitorBuf.size != agentPcm.size) monitorBuf = ByteArray(agentPcm.size)
            val out = monitorBuf
            var i = 0
            while (i + 1 < agentPcm.size) {
                val a = ((agentPcm[i + 1].toInt() shl 8) or (agentPcm[i].toInt() and 0xFF)).toShort().toInt()
                val c = if (caller != null && i + 1 < caller.size) {
                    ((caller[i + 1].toInt() shl 8) or (caller[i].toInt() and 0xFF)).toShort().toInt()
                } else 0
                val mixed = (((a * 3) + c) / 4).coerceIn(-32768, 32767)
                out[i] = (mixed and 0xFF).toByte()
                out[i + 1] = ((mixed shr 8) and 0xFF).toByte()
                i += 2
            }
            t.write(out, 0, out.size)
        } catch (e: Exception) {
            Log.w(TAG, "Monitor write failed: ${e.message}")
        }
    }

    private fun playbackLoop() {
        shizukuPcm?.let { bridge ->
            try {
                val frames = Pcm8kFrameQueue()
                var next = System.nanoTime()
                while (running.get()) {
                    val delay = next - System.nanoTime()
                    if (delay > 0) TimeUnit.NANOSECONDS.sleep(delay)
                    next = maxOf(next + 20_000_000L, System.nanoTime())
                    val encoded = jitterBuffer.poll()
                    val decoded = if (encoded == null) ByteArray(0) else when (payloadType) {
                        RtpPacket.PT_PCMA -> PcmaCodec.decode8k(encoded)
                        RtpPacket.PT_PCMU -> PcmuCodec.decode8k(encoded)
                        else -> ShizukuPcmClient.downsample16k(g722Decoder.decodeToBytes(encoded))
                    }
                    frames.offer(decoded)
                    val pcm = frames.nextFrame()
                    if (agentMuted) pcm.fill(0)
                    playbackRms = pcmRms(pcm)
                    peakPlaybackRms = maxOf(peakPlaybackRms, playbackRms)
                    bridge.writeFrame(pcm)
                    playbackFrames++
                    if (jitterBuffer.size > JITTER_HIGH_WATER) { jitterBuffer.poll(); trimmedFrames++ }
                }
            } catch (error: Exception) {
                if (running.get()) listener?.onRtpError("Shizuku playback failed: ${error.javaClass.simpleName}")
            } finally { bridge.close() }
            return
        }
        if (BuildConfig.ORIGINAL_SIM_NATIVE_DUPLEX_TRIAL) {
            val capture = requireNotNull(nativeCapturePipe)
            val deadline = System.nanoTime() + 15_000_000_000L
            // Establish downlink before uplink. Legacy diagnostics have a
            // five-second sink; live calls retain both until teardown.
            while (running.get() && !capture.connected && System.nanoTime() < deadline) Thread.sleep(20)
            if (!running.get()) return
            if (!capture.connected) {
                listener?.onRtpError("Native downlink did not connect before duplex startup")
                return
            }
            // A live call keeps its owned duplex hardware ready with local
            // silence while the remote ICE/DTLS path settles. Finite probes
            // still require authenticated RTP before acquiring playback.
            if (!BuildConfig.ORIGINAL_SIM_NATIVE_SESSION) {
                val inputDeadline = System.nanoTime() + 8_000_000_000L
                while (running.get() && jitterBuffer.isEmpty() && System.nanoTime() < inputDeadline) Thread.sleep(20)
                if (!running.get()) return
                if (jitterBuffer.isEmpty()) {
                    listener?.onRtpError("Native duplex received no authenticated RTP before startup")
                    listener?.onNativePcmTrialEnded(false)
                    return
                }
            }
            val pipe = NativePcmPipe.open(context, requireNotNull(pendingNativePlayback), running::get)
            nativePcmPipe = pipe
            nativePlaybackLoop(pipe)
            while (running.get()) jitterBuffer.poll(100, TimeUnit.MILLISECONDS)
            return
        }
        if (profile.recognitionCaptureOnly || profile.androidAudioDisabled) {
            // Drain bounded incoming RTP without creating a playback device.
            // Keeping the receiver alive preserves normal SIP/RTP termination.
            while (running.get()) jitterBuffer.poll(100, TimeUnit.MILLISECONDS)
            return
        }
        nativePcmPipe?.let { nativePlaybackLoop(it); return }
        val track = audioTrack ?: return

        // No prefill — the silence-frame loop below feeds the AudioTrack
        // continuously, preventing underruns.  Removing the old 20ms prefill
        // saves that much initial latency.
        track.play()
        Log.i(TAG, "Playback started (rate=$playbackRate usage=$playbackUsageName deepBuffer=true) " +
            "routedTo=${track.routedDevice?.type}")

        // Set incall_music_enabled=true AFTER AudioTrack.play(): the Qualcomm
        // HAL on MSM8930 starts the incall-music usecase only once there is an
        // active STREAM_MUSIC output.
        //
        // Skipped where the profile already set it before the track existed.
        // Toggling it again here reconfigures the voice path and tears down the
        // in-call record session the HAL has just started — measured on SM6150:
        // VOICE_CALL delivered real audio (rawRMS=208) until this second toggle
        // fired 8ms later, after which capture went to zero.
        if (!profile.incallMusicBeforeTrack) {
            enableIncallMusic()
        }
        // Set mixer controls via root — also handles Voice Tx Mute=0.
        // No separate ensureVoiceTxOpen() call here: the mixer thread below
        // already issues that command, and waiting for su -c was blocking
        // the playback thread for ~100ms.
        enableIncallMusicViaMixer()

        // Silence frame for when jitter buffer is empty — prevents underruns
        // that cause BUFFER TIMEOUT and AudioTrack disable/restart cycles.
        val silenceFrame = ByteArray(playbackRate * 2 * playbackChannels / 50) // 20ms

        // Track silence→speech transitions for fade-in.
        // Modem DSP AGC/DTX settles during silence; abrupt speech onset
        // gets over-amplified causing distortion at the start of each phrase.
        // A short fade-in smooths the transition.
        var wasPlayingSilence = true

        while (running.get()) {
            try {
                // Drain excess packets to bound latency.  When network
                // jitter causes burst arrivals, the buffer can accumulate.
                // Keep at most 5 (100ms) — enough headroom to absorb
                // jitter without audible gaps.  100ms is still well within
                // the GSM bridge's inherent latency budget.

                // Longer than the 20ms frame period, deliberately: at 18ms a
                // packet that was merely a little late was treated as missing
                // and a silence frame went to the caller instead.
                val encoded = jitterBuffer.poll(JITTER_POLL_MS, TimeUnit.MILLISECONDS)
                if (encoded == null) {
                    // Write silence to keep AudioTrack fed and prevent underruns.
                    writePlaybackFrame(track, silenceFrame)
                    underruns++
                    playbackRms = 0
                    currentPlaybackActive = false
                    wasPlayingSilence = true
                    continue
                }

                // Shed one frame if a burst has left the queue deep.  Without
                // this the depth reached after a burst is simply kept, and the
                // caller hears every later word that much later.
                if (jitterBuffer.size > JITTER_HIGH_WATER) {
                    jitterBuffer.poll()
                    trimmedFrames++
                }

                // Decode based on codec.  G.722 outputs 16 kHz natively;
                // PCMA always decodes to 8 kHz (playbackRate==8000).
                val pcm = when (payloadType) {
                    RtpPacket.PT_G722 -> g722Decoder.decodeToBytes(encoded)
                    RtpPacket.PT_PCMA -> {
                        if (playbackRate == 8000) PcmaCodec.decode8k(encoded)
                        else PcmaCodec.decode(encoded)
                    }
                    RtpPacket.PT_PCMU -> PcmuCodec.decode8k(encoded)
                    else -> g722Decoder.decodeToBytes(encoded)
                }

                // Fade-in after silence: prevents modem DSP AGC spike that
                // causes distorted/harsh beginning of each agent phrase.
                // 5ms ramp (40 samples @ 8kHz) is enough to smooth the onset.
                if (wasPlayingSilence) {
                    applyFadeIn(pcm)
                    wasPlayingSilence = false
                }

                // Measure RMS BEFORE gain for the echo gate.  The echo gate
                // threshold was calibrated to raw codec output levels.  If
                // playbackGain > 1, measuring after gain would lower the
                // effective threshold, over-suppressing caller speech.
                val rawRms = pcmRms(pcm)
                currentPlaybackActive = rawRms > echoGateThreshold

                // Software gain: boost PCM before writing to AudioTrack.
                // This increases the digital level injected via incall_music
                // without changing STREAM_MUSIC volume (which clips at >14%).
                val gain = playbackGain
                if (gain != 1.0) {
                    for (i in 0 until pcm.size / 2) {
                        val lo = pcm[i * 2].toInt() and 0xFF
                        val hi = pcm[i * 2 + 1].toInt()
                        val sample = ((((hi shl 8) or lo) * gain).toInt())
                        val clamped = sample.coerceIn(-32768, 32767)
                        pcm[i * 2] = (clamped and 0xFF).toByte()
                        pcm[i * 2 + 1] = ((clamped shr 8) and 0xFF).toByte()
                    }
                }

                if (agentMuted) {
                    // Zero before both the modem and the monitor, so someone
                    // listening in hears the mute take effect rather than
                    // audio the caller is no longer getting.
                    java.util.Arrays.fill(pcm, 0)
                }
                playbackRms = if (playbackGain > 1) pcmRms(pcm) else rawRms
                peakPlaybackRms = maxOf(peakPlaybackRms, pcmRms(pcm))
                feedMonitor(pcm)
                val out = if (playbackChannels == 2) monoToStereo(pcm) else pcm
                writePlaybackFrame(track, out)
                playbackFrames++
            } catch (e: InterruptedException) {
                break
            } catch (e: Exception) {
                if (running.get()) Log.e(TAG, "Playback error: ${e.message}")
            }
        }
    }

    /** Same authenticated receive/jitter queue, different playback sink.
     * Finite diagnostics report their drain result. Live calls normally close
     * on call/socket termination, well before their emergency frame ceiling.
     * Neither route falls back to a physical speaker track.
     */
    private fun nativePlaybackLoop(pipe: NativePcmPipe) {
        var report = false
        var localPassed = false
        // Native setup can take seconds. Begin with recent RTP rather than
        // replaying every packet accumulated while waiting for the endpoint.
        while (jitterBuffer.size > JITTER_HIGH_WATER) {
            jitterBuffer.poll()
            trimmedFrames++
        }
        val input = NativePcmPacketSource(
            poll = { waitMs -> jitterBuffer.poll(waitMs, TimeUnit.MILLISECONDS) },
            running = running::get,
            liveBootstrap = BuildConfig.ORIGINAL_SIM_NATIVE_SESSION,
        )
        try {
            while (running.get()) {
                val encoded = input.next()
                if (jitterBuffer.size > JITTER_HIGH_WATER) {
                    jitterBuffer.poll()
                    trimmedFrames++
                }
                val pcm = if (encoded == null) {
                    underruns++
                    ByteArray(640)
                } else g722Decoder.decodeToBytes(encoded)
                pipe.recordReceivePacket(encoded != null)
                if (agentMuted) java.util.Arrays.fill(pcm, 0)
                playbackRms = pcmRms(pcm)
                peakPlaybackRms = maxOf(peakPlaybackRms, playbackRms)
                currentPlaybackActive = playbackRms > echoGateThreshold
                val more = pipe.write(pcm)
                playbackFrames++
                if (!more) {
                    localPassed = pipe.finish()
                    report = true
                    break
                }
            }
        } catch (_: InterruptedException) {
            Thread.currentThread().interrupt()
        } catch (error: Exception) {
            if (running.get()) {
                report = true
                listener?.onRtpError("Native PCM diagnostic failed: ${error.javaClass.simpleName}")
            }
        } finally {
            pipe.close()
        }
        if (report && running.get()) listener?.onNativePcmTrialEnded(localPassed)
    }

    /**
     * Apply a 5ms linear fade-in to the start of a PCM buffer.
     * Smooths the silence→speech transition that otherwise causes
     * the modem's uplink AGC/DTX to over-amplify the first samples.
     */
    private fun applyFadeIn(pcm: ByteArray, fadeMs: Int = 5) {
        val fadeSamples = playbackRate * fadeMs / 1000
        val totalSamples = pcm.size / 2
        val count = fadeSamples.coerceAtMost(totalSamples)
        for (i in 0 until count) {
            val lo = pcm[i * 2].toInt() and 0xFF
            val hi = pcm[i * 2 + 1].toInt()
            val sample = (hi shl 8) or lo
            val faded = (sample.toLong() * (i + 1) / count).toInt().coerceIn(-32768, 32767)
            pcm[i * 2] = (faded and 0xFF).toByte()
            pcm[i * 2 + 1] = ((faded shr 8) and 0xFF).toByte()
        }
    }

    /**
     * Upsample 8 kHz PCM16 to 16 kHz using 4-tap Catmull-Rom interpolation.
     * Each input sample produces two output samples: the original sample
     * and a midpoint computed as (-s[i-1] + 9*s[i] + 9*s[i+1] - s[i+2]) / 16.
     *
     * This provides ~35 dB spectral image rejection vs ~6 dB for simple
     * linear interpolation, suppressing artifacts in the 4-8 kHz band that
     * G.722's upper sub-band would otherwise encode as spurious content.
     */
    private fun upsample8kTo16k(input: ByteArray): ByteArray {
        val n = input.size / 2
        if (upsampleIn.size != n) {
            upsampleIn = IntArray(n)
            upsampleOut = ByteArray(n * 4) // 2x samples, 2 bytes each
        }
        val output = upsampleOut

        // Read all input samples into an array for random access
        val s = upsampleIn
        for (i in 0 until n) {
            val lo = input[i * 2].toInt() and 0xFF
            val hi = input[i * 2 + 1].toInt()
            s[i] = (hi shl 8) or lo
        }

        for (i in 0 until n) {
            // Even output: original sample (pass-through)
            val even = s[i]

            // Odd output: 4-tap Catmull-Rom midpoint interpolation
            val sm1 = if (i > 0) s[i - 1] else s[0]
            val s0 = s[i]
            val s1 = if (i + 1 < n) s[i + 1] else s[n - 1]
            val s2 = if (i + 2 < n) s[i + 2] else s[n - 1]
            val mid = ((-sm1 + 9 * s0 + 9 * s1 - s2 + 8) shr 4).coerceIn(-32768, 32767)

            output[i * 4] = (even and 0xFF).toByte()
            output[i * 4 + 1] = ((even shr 8) and 0xFF).toByte()
            output[i * 4 + 2] = (mid and 0xFF).toByte()
            output[i * 4 + 3] = ((mid shr 8) and 0xFF).toByte()
        }
        return output
    }

    /** Compute RMS level of PCM16 little-endian audio buffer (0-32767) */
    private fun pcmRms(pcm: ByteArray): Int {
        val sampleCount = pcm.size / 2
        if (sampleCount == 0) return 0
        var sumSquares = 0L
        for (i in 0 until sampleCount) {
            val lo = pcm[i * 2].toInt() and 0xFF
            val hi = pcm[i * 2 + 1].toInt()
            val sample = (hi shl 8) or lo
            sumSquares += sample.toLong() * sample
        }
        return Math.sqrt(sumSquares.toDouble() / sampleCount).toInt()
    }

    /**
     * Set incall_music_enabled=true via AudioManager.
     * Must be called AFTER AudioTrack.play() so the HAL has an active
     * STREAM_MUSIC output to route through the incall-music usecase.
     *
     * Also re-enforces stream volumes here as a secondary safeguard.
     * GsmCallManager sets volumes in configureAudioBridge(), but Android's
     * AudioPolicyManager can reset them when the speaker route change
     * completes.  By the time we get here (after AudioTrack.play()),
     * the route change is long finished, so our volume sticks.
     *
     * On Samsung Exynos (ABOX HAL), the audio_hw_proxy should handle
     * incall_music_enabled internally by routing SIFS→NSRC→voice TX.
     * We also try Samsung-specific parameter names as fallbacks in case
     * the standard parameter is not implemented in this LineageOS build.
     */
    private fun enableIncallMusic() {
        try {
            val am = context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager
            am?.let {
                // Force a false→true transition to start the incall-music
                // usecase in the HAL.  configureAudioBridge() no longer
                // primes true (it caused problems: the earpiece→speaker
                // route change would tear down the voice path and lose the
                // incall-music state, then the second true here was a no-op).
                //
                // By this point:
                //  1. AudioTrack.play() has started (active STREAM_MUSIC output)
                //  2. Speaker route is settled (configureAudioBridge ran 1+ sec ago)
                //  3. restoreAudio from previous call set false (clean slate)
                //
                // The explicit false first ensures the HAL processes it as a
                // genuine state transition, even if some stale true leaked.
                // 50ms gap lets the HAL fully tear down before re-creating.
                val param = profile.incallMusicParam
                if (param.isNotEmpty()) {
                    it.setParameters("${param}=false")
                    Thread.sleep(50)
                    it.setParameters("${param}=true")
                }

                // Samsung Exynos: additional HAL params for incall music injection.
                // Only when incallMusicParam is configured (empty = skip to avoid
                // breaking VOICE_CALL capture).
                // Samsung Exynos: additional HAL params for incall music.
                // These are "best effort" — on Exynos 9820, no visible mixer
                // effect is observed, but they may help on other Exynos devices.
                if (profile.name.contains("Exynos") && param.isNotEmpty()) {
                    it.setParameters("g_call_path=on")
                    it.setParameters("abox_incall_music=on")
                    it.setParameters("incall_music=1")
                }

                GsmCallManager.enforceVolumes(it)

                val msg = "incall_music: param=${param.ifEmpty { "NONE" }}, mode=${it.mode}" +
                    if (param.isNotEmpty() && profile.name.contains("Exynos")) " +g_call_path +abox_incall_music +incall_music=1" else ""
                Log.i(TAG, msg)
                listener?.onRtpStats(msg)
            }
        } catch (e: Exception) {
            Log.w(TAG, "Failed to set incall_music_enabled: ${e.message}")
            listener?.onRtpStats("incall_music FAILED: ${e.message}")
        }
    }

    /**
     * Fallback: use root (Magisk) to set incall_music mixer controls
     * directly via tinymix.  Device-specific commands from the profile.
     *
     * The bare 'tinymix' in profile commands is resolved to the
     * discovered full path via [DeviceProfile.resolveCmd].
     */
    private fun enableIncallMusicViaMixer() {
        val mixerCmd = profile.mixerIncallMusicCmd
        if (mixerCmd.isEmpty()) {
            Log.i(TAG, "Mixer: no incall_music commands for ${profile.name}")
            return
        }
        val resolvedMixerCmd = DeviceProfile.resolveCmd(mixerCmd)
        if (resolvedMixerCmd.isEmpty()) {
            val msg = "Mixer: tinymix not found — cannot set incall_music mixer"
            Log.e(TAG, msg)
            listener?.onRtpStats(msg)
            return
        }
        Thread({
            try {
                // Just the routing commands.  This used to append a readback of
                // four 'ABOX ...' controls, which exist only on Exynos — on
                // every call, on a Qualcomm device, that was four more root
                // round-trips during audio setup to print "Invalid mixer ctl".
                val output = RootShell.execForOutput(resolvedMixerCmd, timeoutMs = 8000)
                if (output.isNotBlank()) Log.i(TAG, "Mixer incall_music: $output")
            } catch (e: Exception) {
                Log.w(TAG, "Mixer fallback failed: ${e.message}")
                listener?.onRtpStats("Mixer incall_music FAILED: ${e.message}")
            }
        }, "RTP-Mixer").start()
    }

    /**
     * Re-assert RECORD_AUDIO appops via root.  Android's AppOpsService
     * re-revokes this permission for background apps when the screen turns
     * off, killing VOICE_CALL capture (rawCapRMS drops to ~6).  Called
     * at 3s and then every 5s from timeoutLoop to keep capture alive.
     *
     * CRITICAL: Must use --uid flag to set the UID-level mode.
     * `appops set <pkg>` sets the package mode, but AudioFlinger checks
     * the UID mode (set by PermissionController).  UID mode overrides
     * package mode.  Without --uid, the command "succeeds" (exit=0) but
     * AudioFlinger still denies with "Request denied by app op: 27".
     */
    private fun reAssertAppOps() {
        if (profile.shizukuPcmBridge) return
        try {
            val pkg = context.packageName
            val uidProbe = if (Build.VERSION.SDK_INT >= 29) "--uid " else ""
            // Ask before acting.  The sequence below is eight root commands,
            // two of them killing PermissionController, and pm/appops/cmd each
            // fork an app_process; running it unconditionally every 15s cost
            // hundreds of process launches across a single call to re-grant a
            // permission that was already granted.  One `appops get` is cheap,
            // and the expensive path now only runs when something really has
            // revoked it — which is the situation it was written for.
            val probe = RootShell.execForOutput(
                "appops get ${uidProbe}$pkg RECORD_AUDIO 2>&1"
            )
            if (probe.contains("allow", ignoreCase = true)) {
                Log.d(TAG, "appops RECORD_AUDIO still allow — nothing to do")
                return
            }
            Log.w(TAG, "appops RECORD_AUDIO not allowed [$probe] — re-granting")
            val t0 = System.currentTimeMillis()
            // Use execForOutput to capture stderr/stdout from appops commands.
            // Previous approach hid all errors and put killall last (exit=1 always).
            // Now: appops get --uid is the LAST command so exit code is meaningful,
            // and all errors are captured via 2>&1.
            // AUTO_REVOKE_PERMISSIONS_IF_UNUSED: Android 11+ (API 30)
            // appops --uid flag: Android 10+ (API 29)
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
            Log.i(TAG, "appops re-assert: [$result] ok=$allowed (${elapsed}ms)")

            if (!allowed) {
                // Fallback: try cmd appops (different IPC path to AppOpsService)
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
            Log.w(TAG, "appops re-assert failed: ${e.message}")
        }
    }

    /**
     * Re-toggle incall_music_enabled false→true as a safety net.
     * Called ~3s after RTP start when the speaker route change is
     * guaranteed to be complete.  Handles edge cases where the initial
     * toggle in enableIncallMusic() fired before the route settled.
     */
    private fun reToggleIncallMusic() {
        val param = profile.incallMusicParam
        if (param.isEmpty()) return
        if (profile.incallMusicBeforeTrack) {
            // The toggle is what kills in-call capture on this HAL; the
            // pre-track set has already done the job.
            return
        }
        try {
            val am = context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager
            am?.let {
                it.setParameters("${param}=false")
                Thread.sleep(50)
                it.setParameters("${param}=true")
                GsmCallManager.enforceVolumes(it)
                Log.i(TAG, "${param} re-toggled (3s safety), mode=${it.mode}")
            }
        } catch (e: Exception) {
            Log.w(TAG, "${param} re-toggle failed: ${e.message}")
        }
    }

    /**
     * Log diagnostic info about capture capability:
     * Phase 1: NSRC routing + bridge state
     * Phase 2: mixer_paths.xml incall_music voice path definitions
     * Phase 3: /proc/asound capture/playback PCM status
     * Phase 6: Delayed NSRC re-check (t+5s)
     * Phase 7: ALSA capture PCM probe (tinycap, if available)
     */
    /**
     * Whether to run the full capture diagnostic sweep at call setup.
     *
     * That sweep greps every mixer_paths XML, walks all of /proc/asound,
     * sleeps five seconds and re-checks, then tinycaps every running PCM and
     * pipes each through od|grep — a 30s root budget, on every single call.
     * It is what established the routing on this SoC and on the Exynos that
     * turned out to have no digital path at all; with that settled it is pure
     * cost on the call path.  Left switchable for the next unknown device:
     *
     *   adb shell su -c "am broadcast ..."  — or simply set the pref:
     *   getSharedPreferences("gateway", 0).edit().putBoolean("audio_diag", true)
     */
    private fun audioDiagnosticsEnabled(): Boolean = try {
        context.getSharedPreferences("gateway", Context.MODE_PRIVATE)
            .getBoolean("audio_diag", false)
    } catch (_: Exception) { false }

    private fun logCaptureDiagnostics(record: AudioRecord) {
        try {
            // Check CAPTURE_AUDIO_OUTPUT (system permission, not runtime)
            val hasCaptureOutput = context.checkCallingOrSelfPermission(
                "android.permission.CAPTURE_AUDIO_OUTPUT"
            ) == PackageManager.PERMISSION_GRANTED
            Log.i(TAG, "Diag: CAPTURE_AUDIO_OUTPUT=$hasCaptureOutput " +
                "session=${record.audioSessionId} state=${record.state} " +
                "recState=${record.recordingState} source=$audioSourceName")
            listener?.onRtpStats("Diag: CAPTURE_AUDIO_OUTPUT=$hasCaptureOutput")

            // Comprehensive ABOX routing dump via root
            val tinymix = DeviceProfile.tinymixBin
            if (tinymix.isNotEmpty()) {
                Thread({
                    try {
                        // Phase 1: NSRC routing + bridge state
                        val routingCmd = buildString {
                            append("echo '=== NSRC routing ==='; ")
                            for (i in 0..2) {
                                append("echo -n 'NSRC${i}='; $tinymix 'ABOX NSRC${i}' 2>/dev/null || echo 'N/A'; ")
                                append("echo -n 'NSRC${i}_Bridge='; $tinymix 'ABOX NSRC${i} Bridge' 2>/dev/null || echo 'N/A'; ")
                            }
                            append("echo -n 'SoundType='; $tinymix 'ABOX Sound Type' 2>/dev/null || echo 'N/A'")
                        }
                        val routing = RootShell.execForOutput(routingCmd, timeoutMs = 8000)
                        for (line in routing.lines().filter { it.isNotBlank() }) {
                            Log.i(TAG, "Diag: $line")
                        }

                        // Phase 2: mixer_paths.xml — voice call & incall_music paths
                        val mixerPathsCmd = buildString {
                            append("echo '=== mixer_paths voice/incall ==='; ")
                            // Search for incall_music path definitions
                            append("for f in /vendor/etc/mixer_paths*.xml /vendor/etc/audio/mixer_paths*.xml; do ")
                            append("  if [ -f \"\$f\" ]; then ")
                            append("    echo \"--- \$f ---\"; ")
                            // Grep for incall_music path (if it exists, shows what controls to set)
                            append("    grep -B2 -A15 'incall.music\\|incallmusic' \"\$f\" 2>/dev/null | head -40; ")
                            // Also show voice_call path for comparison
                            append("    echo '--- voice_call path ---'; ")
                            append("    grep -B1 -A10 'name=\"voice-call\"\\|name=\"voice_call\"' \"\$f\" 2>/dev/null | head -30; ")
                            // Search for any path that mentions UAIF (modem TX)
                            append("    echo '--- UAIF paths ---'; ")
                            append("    grep -i 'uaif' \"\$f\" 2>/dev/null | head -20; ")
                            append("  fi; done")
                        }
                        val mixerPaths = RootShell.execForOutput(mixerPathsCmd, timeoutMs = 5000)
                        for (line in mixerPaths.lines().filter { it.isNotBlank() }) {
                            Log.i(TAG, "Diag: $line")
                        }

                        // Phase 3: Active capture/playback PCMs + hw_params (all cards)
                        val pcmCmd = buildString {
                            append("echo '=== capture PCMs (all cards) ==='; ")
                            append("for f in /proc/asound/card*/pcm*c/sub0/status; do ")
                            append("s=\$(head -1 \$f 2>/dev/null); d=\${f%/status}; ")
                            append("card=\${f#/proc/asound/}; card=\${card%%/*}; ")
                            append("pcm=\${d##*/}; ")
                            append("echo \"\$card/\$pcm: \$s\"; ")
                            append("if echo \"\$s\" | grep -q RUNNING; then ")
                            append("echo \"  hw: \$(cat \${d}/hw_params 2>/dev/null | head -5 | tr '\\n' ' ')\"; ")
                            append("name=\$(cat \${d%/sub0}/info 2>/dev/null | grep '^name:' | head -1); ")
                            append("[ -n \"\$name\" ] && echo \"  \$name\"; ")
                            append("fi; done; ")
                            // Also dump playback PCMs (all cards)
                            append("echo '=== playback PCMs (all cards) ==='; ")
                            append("for f in /proc/asound/card*/pcm*p/sub0/status; do ")
                            append("s=\$(head -1 \$f 2>/dev/null); d=\${f%/status}; ")
                            append("card=\${f#/proc/asound/}; card=\${card%%/*}; ")
                            append("pcm=\${d##*/}; ")
                            append("if echo \"\$s\" | grep -q RUNNING; then ")
                            append("echo \"\$card/\$pcm: \$s  hw: \$(cat \${d}/hw_params 2>/dev/null | head -3 | tr '\\n' ' ')\"; ")
                            append("fi; done")
                        }
                        val pcmResult = RootShell.execForOutput(pcmCmd, timeoutMs = 3000)
                        for (line in pcmResult.lines().filter { it.isNotBlank() }) {
                            Log.i(TAG, "Diag: $line")
                        }

                        // Phase 4-5 removed in v2.8.43 — routing map fully
                        // established (Madera codec, SLIMTX, HPOUT, DSP, ASRC).

                        // Phase 6: Delayed re-check (5s) — see if routing changes
                        // after enableIncallMusic/enableIncallMusicViaMixer run.
                        Thread.sleep(5000)
                        if (running.get()) {
                            val recheck = buildString {
                                append("echo '=== NSRC re-check (t+5s) ==='; ")
                                for (i in 0..2) {
                                    append("echo -n 'NSRC${i}='; $tinymix 'ABOX NSRC${i}' 2>/dev/null || echo 'N/A'; ")
                                    append("echo -n 'NSRC${i}_Bridge='; $tinymix 'ABOX NSRC${i} Bridge' 2>/dev/null || echo 'N/A'; ")
                                }
                                append("echo -n 'SoundType='; $tinymix 'ABOX Sound Type' 2>/dev/null || echo 'N/A'")
                            }
                            val recheckResult = RootShell.execForOutput(recheck, timeoutMs = 8000)
                            for (line in recheckResult.lines().filter { it.isNotBlank() }) {
                                Log.i(TAG, "Diag: $line")
                            }
                        }

                        // Phase 7: Probe ALSA capture PCMs for non-zero audio data.
                        // All AudioRecord sources return silence (rawCapRMS=0) on this
                        // device.  This probe reads raw bytes from each RUNNING capture
                        // PCM across ALL cards to find which device has modem downlink
                        // audio.  Card 1 (aboxvdma) may carry modem voice data.
                        if (running.get()) {
                            val probeCmd = buildString {
                                append("echo '=== ALSA capture PCM probe (all cards) ==='; ")
                                append("if [ ! -x /data/local/tmp/tinycap ]; then ")
                                append("  echo 'tinycap not found'; ")
                                append("else ")
                                // Iterate all capture PCMs across all cards
                                append("for d in /proc/asound/card*/pcm*c; do ")
                                append("  [ -d \"\$d/sub0\" ] || continue; ")
                                append("  s=\$(head -1 \$d/sub0/status 2>/dev/null); ")
                                append("  card=\${d#/proc/asound/}; card=\${card%%/*}; ")
                                append("  cardnum=\${card#card}; ")
                                append("  pcm=\${d##*/}; devnum=\${pcm#pcm}; devnum=\${devnum%c}; ")
                                append("  name=\$(cat \$d/info 2>/dev/null | grep '^name:' | head -1 | cut -d: -f2-); ")
                                append("  echo \"\$card/\$pcm:\$name status=\$s\"; ")
                                append("  if echo \"\$s\" | grep -q RUNNING; then ")
                                // Parse actual hw_params for this PCM
                                append("    ch=\$(cat \$d/sub0/hw_params 2>/dev/null | grep '^channels:' | awk '{print \$2}'); ")
                                append("    rate=\$(cat \$d/sub0/hw_params 2>/dev/null | grep '^rate:' | awk '{print \$2}'); ")
                                append("    fmt=\$(cat \$d/sub0/hw_params 2>/dev/null | grep '^format:' | awk '{print \$2}'); ")
                                append("    bits=16; echo \"\$fmt\" | grep -q S32 && bits=32; ")
                                append("    echo \"  hw: fmt=\$fmt ch=\$ch rate=\$rate bits=\$bits\"; ")
                                // Capture 1 second of raw audio with actual params
                                append("    timeout 2 /data/local/tmp/tinycap /data/local/tmp/probe_\${cardnum}_\${devnum}.raw ")
                                append("-D \$cardnum -d \$devnum -c \${ch:-2} -r \${rate:-48000} -b \${bits} -p 480 -n 4 2>&1 | head -2; ")
                                append("    f=/data/local/tmp/probe_\${cardnum}_\${devnum}.raw; ")
                                append("    if [ -f \"\$f\" ] && [ -s \"\$f\" ]; then ")
                                append("      sz=\$(wc -c < \"\$f\"); ")
                                append("      nz=\$(od -An -tx1 \"\$f\" | tr ' ' '\\n' | grep -cv '^00\$\\|^\$'); ")
                                append("      echo \"  probe: \${sz}B, \${nz} non-zero bytes\"; ")
                                append("      rm -f \"\$f\"; ")
                                append("    else ")
                                append("      echo '  probe: no data captured'; ")
                                append("    fi; ")
                                append("  fi; ")
                                append("done; ")
                                append("fi")
                            }
                            val probeResult = RootShell.execForOutput(probeCmd, timeoutMs = 30000)
                            for (line in probeResult.lines().filter { it.isNotBlank() }) {
                                Log.i(TAG, "Diag: $line")
                            }
                        }
                    } catch (e: Exception) {
                        Log.w(TAG, "Diag routing check failed: ${e.message}")
                    }
                }, "CaptureDiag").start()
            }
        } catch (e: Exception) {
            Log.w(TAG, "Capture diagnostics failed: ${e.message}")
        }
    }

    /**
     * Read CPU/memory/thread stats for diagnostics.
     * - System load from /proc/loadavg (1/5/15 min averages; >2.0 = overloaded on dual-core)
     * - Process CPU% from /proc/self/stat utime+stime delta over sample interval
     * - JVM heap usage and thread count
     */
    private fun getCpuStats(): String {
        return try {
            val sb = StringBuilder()

            // /proc/loadavg is blocked by SELinux (proc_loadavg) on priv_app.
            // Process CPU% — read utime(14) + stime(15) from /proc/self/stat
            // These are in clock ticks (typically 100 Hz on ARM).
            try {
                val statFields = java.io.File("/proc/self/stat").readText().trim()
                    .substringAfter(") ")  // skip past "(comm) "
                    .split(" ")
                // Fields after ") ": index 0=state, ..., 11=utime, 12=stime
                val utime = statFields.getOrNull(11)?.toLongOrNull() ?: 0L
                val stime = statFields.getOrNull(12)?.toLongOrNull() ?: 0L
                val totalTicks = utime + stime
                val nowMs = System.currentTimeMillis()

                if (lastCpuSampleMs > 0) {
                    val tickDelta = totalTicks - lastCpuTicks
                    val msDelta = nowMs - lastCpuSampleMs
                    if (msDelta > 0) {
                        // Convert ticks to ms (100 ticks/sec = 10ms/tick)
                        val cpuMs = tickDelta * 10
                        val cpuPct = (cpuMs * 100) / msDelta
                        sb.append(" cpu=${cpuPct}%")
                    }
                }
                lastCpuTicks = totalTicks
                lastCpuSampleMs = nowMs
            } catch (_: Exception) {}

            // Thread count and JVM heap
            val rt = Runtime.getRuntime()
            val usedMb = (rt.totalMemory() - rt.freeMemory()) / (1024 * 1024)
            val maxMb = rt.maxMemory() / (1024 * 1024)
            val threads = Thread.activeCount()
            sb.append(" mem=${usedMb}/${maxMb}M thr=$threads")

            sb.toString()
        } catch (_: Exception) { "" }
    }

    companion object {
        private const val TAG = "RtpSession"

        /** Per-thread wait in [stop] before the audio devices are released
         *  anyway.  A capture read is one 20ms frame and the playback poll is
         *  18ms, so a healthy loop is gone well inside this. */
        private const val JOIN_TIMEOUT_MS = 400L

        /** Jitter buffer ceiling, in 20ms frames (240ms). */
        private const val JITTER_CAPACITY = 12
        /** Depth above which one frame per cycle is shed (140ms). */
        private const val JITTER_HIGH_WATER = 7
        /** How long playback waits for a late frame before writing silence. */
        private const val JITTER_POLL_MS = 30L
    }
}

/**
 * G.711 A-law (PCMA) codec — fallback if G.722 is not negotiated.
 * Narrowband (8 kHz), adequate for basic voice.
 */
object PcmaCodec {
    fun encodeSample(pcm: Short): Byte {
        val scaled = pcm.toInt() shr 3
        val magnitude = if (scaled < 0) -scaled - 1 else scaled
        var segment = 0
        var edge = 31
        while (segment < 8 && magnitude > edge) {
            segment++
            edge = (edge shl 1) or 1
        }
        val packed = if (segment == 8) 127 else
            (segment shl 4) or ((magnitude shr if (segment < 2) 1 else segment) and 15)
        return (packed xor if (scaled < 0) 0x55 else 0xd5).toByte()
    }

    fun decodeSample(alaw: Byte): Short {
        var value = (alaw.toInt() and 0xFF) xor 0xD5
        val sign = value and 0x80
        val exponent = (value shr 4) and 7
        var mantissa = value and 0x0F

        mantissa = (mantissa shl 4) + 8
        if (exponent > 0) mantissa = (mantissa + 256) shl (exponent - 1)

        return if (sign != 0) (-mantissa).toShort() else mantissa.toShort()
    }

    /** Encode 8kHz PCM16 to A-law directly (no sample rate conversion). */
    fun encode8k(pcm: ByteArray): ByteArray {
        require(pcm.size % 2 == 0) { "Incomplete PCM16 sample" }
        val sampleCount = pcm.size / 2
        val out = ByteArray(sampleCount)
        for (i in 0 until sampleCount) {
            val lo = pcm[i * 2].toInt() and 0xFF
            val hi = pcm[i * 2 + 1].toInt()
            val sample = ((hi shl 8) or lo).toShort()
            out[i] = encodeSample(sample)
        }
        return out
    }

    /** Encode 16kHz PCM16 to A-law with 2:1 averaging downsample.
     *  Averages each pair of adjacent samples before encoding, acting as
     *  a simple low-pass filter that prevents aliasing artifacts from
     *  high frequencies folding back into the 4kHz output band. */
    fun encode(pcm: ByteArray): ByteArray {
        require(pcm.size % 4 == 0) { "Incomplete 16k sample pair" }
        val sampleCount = pcm.size / 2
        val outSize = sampleCount / 2
        val out = ByteArray(outSize)
        var outIdx = 0
        for (i in 0 until sampleCount step 2) {
            val lo0 = pcm[i * 2].toInt() and 0xFF
            val hi0 = pcm[i * 2 + 1].toInt()
            val s0 = (hi0 shl 8) or lo0
            val s1 = if (i + 1 < sampleCount) {
                val lo1 = pcm[(i + 1) * 2].toInt() and 0xFF
                val hi1 = pcm[(i + 1) * 2 + 1].toInt()
                (hi1 shl 8) or lo1
            } else s0
            val avg = ((s0 + s1) / 2).toShort()
            out[outIdx++] = encodeSample(avg)
            if (outIdx >= outSize) break
        }
        return out
    }

    /** Decode A-law to 8kHz PCM16 directly (no sample rate conversion). */
    fun decode8k(alaw: ByteArray): ByteArray {
        val out = ByteArray(alaw.size * 2)
        var outIdx = 0
        for (byte in alaw) {
            val sample = decodeSample(byte)
            out[outIdx++] = (sample.toInt() and 0xFF).toByte()
            out[outIdx++] = ((sample.toInt() shr 8) and 0xFF).toByte()
        }
        return out
    }

    /** Decode A-law to 16kHz PCM16 with 1:2 linear-interpolation upsampling.
     *  Each input sample produces two output samples: the original and a
     *  midpoint interpolated toward the next sample.  Eliminates the
     *  aliasing/zipper noise from the previous zero-order hold approach. */
    fun decode(alaw: ByteArray): ByteArray {
        val out = ByteArray(alaw.size * 4)
        var outIdx = 0
        for (i in alaw.indices) {
            val s0 = decodeSample(alaw[i]).toInt()
            val s1 = if (i + 1 < alaw.size) decodeSample(alaw[i + 1]).toInt() else s0
            val mid = (s0 + s1) / 2
            out[outIdx++] = (s0 and 0xFF).toByte()
            out[outIdx++] = ((s0 shr 8) and 0xFF).toByte()
            out[outIdx++] = (mid and 0xFF).toByte()
            out[outIdx++] = ((mid shr 8) and 0xFF).toByte()
        }
        return out
    }
}
