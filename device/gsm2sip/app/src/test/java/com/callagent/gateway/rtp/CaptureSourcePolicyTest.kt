package com.callagent.gateway.rtp

import com.callagent.gateway.BuildConfig
import com.callagent.gateway.DeviceProfile
import org.junit.Assert.*
import org.junit.Test

class CaptureSourcePolicyTest {
    @Test fun strictRecognitionCaptureRejectsEveryOtherSource() {
        val profile = DeviceProfile.ud710Acoustic().copy(recognitionCaptureOnly = true, androidAudioDisabled = false)
        for (source in -1..12) assertEquals(source == 6, profile.allowsCaptureSource(source))
    }

    @Test fun experimentalProfileDoesNotSelectTelephonyOrMicFallback() {
        val profile = DeviceProfile.ud710Acoustic()
        val trial = BuildConfig.ORIGINAL_SIM_RECOGNITION_CAPTURE_TRIAL
        assertEquals(trial, profile.recognitionCaptureOnly)
        assertEquals(trial, profile.preferVoiceRecognition)
        assertEquals(!trial, profile.captureFromTelephonyRx)
        if (trial) {
            assertEquals(1500, profile.captureSilenceFrames)
            assertFalse(profile.preferNativeInCallMic)
            assertFalse(profile.voiceDownlinkWorks)
            assertFalse(profile.allowsCaptureSource(1))
            assertFalse(profile.allowsCaptureSource(3))
        } else {
            assertEquals(100, profile.captureSilenceFrames)
            for (source in 0..10) assertEquals(!(BuildConfig.ORIGINAL_SIM_NATIVE_DUMP_TRIAL || BuildConfig.ORIGINAL_SIM_NATIVE_DUPLEX_TRIAL),
                profile.allowsCaptureSource(source))
        }
    }

    @Test fun nativeDumpCannotOpenAnyAndroidCaptureSource() {
        val profile = DeviceProfile.ud710Acoustic().copy(androidAudioDisabled = true)
        for (source in -1..12) assertFalse(profile.allowsCaptureSource(source))
        assertEquals(BuildConfig.ORIGINAL_SIM_NATIVE_DUMP_TRIAL || BuildConfig.ORIGINAL_SIM_NATIVE_DUPLEX_TRIAL,
            DeviceProfile.ud710Acoustic().androidAudioDisabled)
    }
}
