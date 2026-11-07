// Read-only rooted Android capability probe. Never starts recording or playback.
// Compile with a JDK, convert with D8, run via app_process on the owned device.
import java.lang.reflect.Array;
import java.lang.reflect.InvocationTargetException;
import java.util.List;

public final class DeviceProbe {
    private static Object context;

    private static Object service(String name) throws Exception {
        return Class.forName("android.content.Context").getMethod("getSystemService", String.class)
            .invoke(context, name);
    }

    private static Object call(Object target, String method) throws Exception {
        return target.getClass().getMethod(method).invoke(target);
    }

    private static String error(Throwable value) {
        while (value instanceof InvocationTargetException && value.getCause() != null)
            value = value.getCause();
        String name = value.getClass().getSimpleName();
        return name.matches("[A-Za-z0-9_]{1,80}") ? name : "UnknownError";
    }

    // Fixed, owned APKs only. Instantiate the pure profile data object, never
    // the app, service, audio builder or hardware discovery methods.
    private static String packagedProfile(String mode) throws Exception {
        String path;
        if (mode.equals("--profile-installed")) {
            Object pm = call(context, "getPackageManager");
            Object info = Class.forName("android.content.pm.PackageManager")
                .getMethod("getApplicationInfo", String.class, int.class)
                .invoke(pm, "com.callagent.gateway", 0);
            path = (String) info.getClass().getField("sourceDir").get(info);
        } else if (mode.equals("--profile-candidate")) {
            path = "/data/local/tmp/phone-voip-gateway.apk";
        } else if (mode.equals("--profile-downlink")) {
            path = "/data/local/tmp/phone-downlink-gateway.apk";
        } else {
            path = "/data/local/tmp/phone-normal-gateway.apk";
        }
        ClassLoader loader = (ClassLoader) Class.forName("dalvik.system.PathClassLoader")
            .getConstructor(String.class, ClassLoader.class)
            .newInstance(path, DeviceProbe.class.getClassLoader());
        Class<?> config = Class.forName("com.callagent.gateway.BuildConfig", true, loader);
        boolean trial = config.getField("ORIGINAL_SIM_NATIVE_VOIP_TRIAL").getBoolean(null);
        Class<?> type = Class.forName("com.callagent.gateway.DeviceProfile", true, loader);
        Object companion = type.getField("Companion").get(null);
        Object profile = call(companion, "ud710Acoustic");
        return "{\"status\":\"ok\",\"mode\":\"packaged_profile_only\",\"trial\":" + trial
            + ",\"playback_usage\":" + call(profile, "getPlaybackUsage")
            + ",\"prefer_native_incall_mic\":" + call(profile, "getPreferNativeInCallMic")
            + ",\"voice_downlink_preference\":" + call(profile, "getVoiceDownlinkWorks")
            + ",\"settings_written\":false,\"audio_objects_created\":false,\"calls_placed\":0}";
    }

    private static String audioInputs() throws Exception {
        Object devices = Class.forName("android.media.AudioManager").getMethod("getDevices", int.class)
            .invoke(service("audio"), 3);
        StringBuilder out = new StringBuilder("[");
        for (int n = 0; n < Array.getLength(devices); n++) {
            Object d = Array.get(devices, n);
            if (n > 0) out.append(',');
            out.append("{\"id\":").append(call(d, "getId"))
                .append(",\"type\":").append(call(d, "getType"))
                .append(",\"source\":").append(call(d, "isSource"))
                .append(",\"sink\":").append(call(d, "isSink")).append('}');
        }
        return out.append(']').toString();
    }

    // The installed ud710 HAL exposes these as get_parameters usecase queries.
    // They are not writable switches and do not prove remote audible audio.
    private static String voiceUsecase(String key) {
        if (!(key.equals("voice_txup_on") || key.equals("voice_txdl_on")))
            throw new IllegalArgumentException();
        try {
            Object audio = service("audio");
            String reply = (String) Class.forName("android.media.AudioManager")
                .getMethod("getParameters", String.class).invoke(audio, key);
            if (reply != null) for (String field : reply.split(";")) {
                if (field.equals(key + "=true")) return "{\"known\":true,\"active\":true}";
                if (field.equals(key + "=false")) return "{\"known\":true,\"active\":false}";
            }
            return "{\"known\":false}";
        } catch (Throwable e) {
            return "{\"known\":false,\"error\":\"" + error(e) + "\"}";
        }
    }

    private static boolean hasMethod(String type, String name, Class<?>... parameters) {
        try {
            Class.forName(type).getMethod(name, parameters);
            return true;
        } catch (ReflectiveOperationException e) {
            return false;
        }
    }

    private static String callControlStatus() throws Exception {
        Class<?> callType = Class.forName("android.telecom.Call");
        String dialer = (String) call(service("telecom"), "getDefaultDialerPackage");
        if (dialer == null || !dialer.matches("[A-Za-z][A-Za-z0-9_.]{0,160}")) dialer = "";
        return "{\"status\":\"ok\",\"mode\":\"call_control_status_only\",\"call_state\":"
            + call(service("phone"), "getCallState")
            + ",\"default_dialer_package\":\"" + dialer + "\""
            + ",\"api_methods_present\":{\"incoming_events\":"
            + hasMethod("android.telecom.InCallService", "onCallAdded", callType)
            + ",\"call_removal_events\":"
            + hasMethod("android.telecom.InCallService", "onCallRemoved", callType)
            + ",\"answer\":" + hasMethod("android.telecom.Call", "answer", int.class)
            + ",\"reject\":" + hasMethod("android.telecom.Call", "reject", boolean.class, String.class)
            + ",\"disconnect\":" + hasMethod("android.telecom.Call", "disconnect")
            + ",\"place_call\":" + hasMethod("android.telecom.TelecomManager", "placeCall",
                Class.forName("android.net.Uri"), Class.forName("android.os.Bundle"))
            + "},\"runtime_control_permission_tested\":false,\"remote_call_control_verified\":false"
            + ",\"control_commands_executed\":0,\"audio_objects_created\":false} ";
    }

    /** Read-only eUICC capability check; does not download, enable or delete a profile. */
    private static String esimStatus() {
        try {
            Object pm = call(context, "getPackageManager");
            boolean feature = (Boolean) pm.getClass().getMethod("hasSystemFeature", String.class)
                .invoke(pm, "android.hardware.telephony.euicc");
            boolean mep = (Boolean) pm.getClass().getMethod("hasSystemFeature", String.class)
                .invoke(pm, "android.hardware.telephony.euicc.mep");
            boolean apiPresent = true;
            boolean enabled = false;
            Object manager = null;
            try {
                manager = service("euicc");
                if (manager != null)
                    enabled = (Boolean) call(manager, "isEnabled");
            } catch (Throwable ignored) {
                apiPresent = false;
            }
            return "{\"status\":\"ok\",\"mode\":\"esim_status_only\","
                + "\"feature_telephony_euicc\":" + feature
                + ",\"feature_telephony_euicc_mep\":" + mep
                + ",\"euicc_api_present\":" + apiPresent
                + ",\"euicc_enabled\":" + enabled
                + ",\"profile_operation_attempted\":false"
                + ",\"writes_performed\":false}";
        } catch (Throwable e) {
            return "{\"status\":\"error\",\"mode\":\"esim_status_only\",\"error\":\""
                + error(e) + "\",\"profile_operation_attempted\":false,\"writes_performed\":false}";
        }
    }

    private static String recordInit(int source) {
        Object recorder = null;
        try {
            Class<?> c = Class.forName("android.media.AudioRecord");
            int min = (Integer) c.getMethod("getMinBufferSize", int.class, int.class, int.class)
                .invoke(null, 16000, 16, 2); // CHANNEL_IN_MONO, PCM_16_BIT
            if (min < 0) return "{\"initialized\":false,\"error\":\"unsupported_format\"}";
            recorder = c.getConstructor(int.class, int.class, int.class, int.class, int.class)
                .newInstance(source, 16000, 16, 2, Math.max(min, 8192));
            int state = (Integer) c.getMethod("getState").invoke(recorder);
            return "{\"initialized\":" + (state == 1) + ",\"started\":false}";
        } catch (Throwable e) {
            return "{\"initialized\":false,\"error\":\"" + error(e) + "\"}";
        } finally {
            if (recorder != null) try { call(recorder, "release"); } catch (Throwable ignored) { }
        }
    }

    private static String volumeCurve() throws Exception {
        Object audio = service("audio");
        Class<?> type = Class.forName("android.media.AudioManager");
        int current = (Integer) type.getMethod("getStreamVolume", int.class).invoke(audio, 3);
        int max = (Integer) type.getMethod("getStreamMaxVolume", int.class).invoke(audio, 3);
        if (max < 1 || max > 1000) throw new IllegalStateException();
        StringBuilder points = new StringBuilder("[");
        for (int percent : new int[] {20, 40, 60, 70, 80, 100}) {
            int index = Math.max(1, max * percent / 100);
            float db = (Float) type.getMethod("getStreamVolumeDb", int.class, int.class, int.class)
                .invoke(audio, 3, index, 2); // MUSIC, fixed index, BUILTIN_SPEAKER
            if (Float.isInfinite(db) || Float.isNaN(db)) throw new IllegalStateException();
            if (points.length() > 1) points.append(',');
            points.append("{\"index\":").append(index).append(",\"db\":").append(db).append('}');
        }
        return "{\"status\":\"ok\",\"mode\":\"volume_curve_only\",\"audio_mode\":" + call(audio, "getMode")
            + ",\"music_current\":" + current + ",\"music_max\":" + max + ",\"speaker_curve\":"
            + points.append(']') + ",\"settings_written\":false,\"audio_objects_created\":false,\"calls_placed\":0}";
    }

    private static String playbackInit() {
        Object track = null;
        try {
            Object devices = Class.forName("android.media.AudioManager").getMethod("getDevices", int.class)
                .invoke(service("audio"), 2);
            Object telephony = null;
            for (int i = 0; i < Array.getLength(devices); i++) {
                Object device = Array.get(devices, i);
                if ((Integer) call(device, "getType") == 18) telephony = device;
            }
            if (telephony == null) return "{\"initialized\":false,\"error\":\"no_telephony_sink\"}";
            Object attrs = Class.forName("android.media.AudioAttributes$Builder").getConstructor().newInstance();
            attrs.getClass().getMethod("setUsage", int.class).invoke(attrs, 2);
            attrs.getClass().getMethod("setContentType", int.class).invoke(attrs, 1);
            Object format = Class.forName("android.media.AudioFormat$Builder").getConstructor().newInstance();
            format.getClass().getMethod("setSampleRate", int.class).invoke(format, 16000);
            format.getClass().getMethod("setEncoding", int.class).invoke(format, 2);
            format.getClass().getMethod("setChannelMask", int.class).invoke(format, 4);
            Object builder = Class.forName("android.media.AudioTrack$Builder").getConstructor().newInstance();
            builder.getClass().getMethod("setAudioAttributes", Class.forName("android.media.AudioAttributes"))
                .invoke(builder, call(attrs, "build"));
            builder.getClass().getMethod("setAudioFormat", Class.forName("android.media.AudioFormat"))
                .invoke(builder, call(format, "build"));
            builder.getClass().getMethod("setBufferSizeInBytes", int.class).invoke(builder, 8192);
            track = call(builder, "build");
            boolean preferred = (Boolean) track.getClass()
                .getMethod("setPreferredDevice", Class.forName("android.media.AudioDeviceInfo"))
                .invoke(track, telephony);
            return "{\"initialized\":" + ((Integer) call(track, "getState") == 1)
                + ",\"preferred_telephony_accepted\":" + preferred
                + ",\"started\":false,\"active_route_tested\":false}";
        } catch (Throwable e) {
            return "{\"initialized\":false,\"error\":\"" + error(e) + "\"}";
        } finally {
            if (track != null) try { call(track, "release"); } catch (Throwable ignored) { }
        }
    }

    public static void main(String[] args) {
        try {
            boolean voiceStatusOnly = args.length == 1 && args[0].equals("--voice-status");
            boolean controlStatusOnly = args.length == 1 && args[0].equals("--call-control-status");
            boolean esimStatusOnly = args.length == 1 && args[0].equals("--esim-status");
            boolean volumeCurveOnly = args.length == 1 && args[0].equals("--volume-curve");
            boolean profileOnly = args.length == 1 && (args[0].equals("--profile-installed")
                || args[0].equals("--profile-candidate") || args[0].equals("--profile-normal") || args[0].equals("--profile-downlink"));
            if (args.length != 0 && !voiceStatusOnly && !controlStatusOnly && !esimStatusOnly && !volumeCurveOnly && !profileOnly)
                throw new IllegalArgumentException();
            int uid = (Integer) Class.forName("android.os.Process").getMethod("myUid").invoke(null);
            if (uid != 0) throw new SecurityException();
            Class<?> looper = Class.forName("android.os.Looper");
            if (looper.getMethod("getMainLooper").invoke(null) == null)
                looper.getMethod("prepareMainLooper").invoke(null);
            Object thread = Class.forName("android.app.ActivityThread").getMethod("systemMain").invoke(null);
            context = call(thread, "getSystemContext");
            if (profileOnly) { System.out.println(packagedProfile(args[0])); return; }
            if (volumeCurveOnly) { System.out.println(volumeCurve()); return; }
            if (voiceStatusOnly) {
                System.out.println("{\"status\":\"ok\",\"mode\":\"voice_status_only\",\"call_state\":"
                    + call(service("phone"), "getCallState")
                    + ",\"hal_voice_txup_flag\":" + voiceUsecase("voice_txup_on")
                    + ",\"hal_voice_txdl_flag\":" + voiceUsecase("voice_txdl_on")
                    + ",\"remote_audible_verified\":false,\"audio_objects_created\":false"
                    + ",\"audio_captured\":false,\"audio_injected\":false,\"calls_placed\":0}");
                return;
            }
            if (controlStatusOnly) {
                System.out.println(callControlStatus());
                return;
            }
            if (esimStatusOnly) {
                System.out.println(esimStatus());
                return;
            }
            List<?> sims = (List<?>) call(service("telephony_subscription_service"), "getActiveSubscriptionInfoList");
            StringBuilder slots = new StringBuilder("[");
            if (sims != null) for (Object sim : sims) {
                if (slots.length() > 1) slots.append(',');
                slots.append("{\"slot\":").append(call(sim, "getSimSlotIndex"))
                    .append(",\"subscription_id\":").append(call(sim, "getSubscriptionId")).append('}');
            }
            slots.append(']');
            System.out.println("{\"status\":\"ok\",\"uid\":" + uid + ",\"call_state\":" + call(service("phone"), "getCallState")
                + ",\"slots\":" + slots + ",\"audio_devices\":" + audioInputs()
                + ",\"voice_downlink\":" + recordInit(3) + ",\"voice_call\":" + recordInit(4)
                + ",\"telephony_playback\":" + playbackInit()
                + ",\"sms\":{\"tested\":false,\"integration\":\"normal_app_permissions\"}"
                + ",\"audio_captured\":false,\"audio_injected\":false,\"messages_sent\":0,\"calls_placed\":0}");
        } catch (Throwable e) {
            System.out.println("{\"status\":\"error\",\"error\":\"" + error(e) + "\"}");
        } finally {
            // ActivityThread/provider Binder threads otherwise keep this one-shot probe alive.
            System.out.flush();
            System.exit(0);
        }
    }
}
