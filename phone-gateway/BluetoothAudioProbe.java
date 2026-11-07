// Owned Android 10 headset metadata and explicitly authorized short SCO check.
// Root remains UID 0. No carrier control, virtual call, voice recognition or audio I/O.
import java.lang.reflect.Proxy;
import java.util.List;
import java.util.concurrent.atomic.AtomicBoolean;
import java.io.ByteArrayOutputStream;
import java.nio.charset.StandardCharsets;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

public final class BluetoothAudioProbe {
    private static final AtomicBoolean finished = new AtomicBoolean();
    private static Object adapter, headset, device, phone, handler;
    private static Class<?> deviceType;
    private static boolean authorized, forceAuthorized, forceChanged, activeChanged, audioRequested, audioObserved;
    private static boolean cleanupVerified = true;

    private BluetoothAudioProbe() { }

    private static Object call(String method) throws Exception {
        return BluetoothPair.call(headset, method);
    }

    private static int callState() throws Exception {
        return (Integer) BluetoothPair.call(phone, "getCallState");
    }

    private static int deviceState(String method) throws Exception {
        return (Integer) headset.getClass().getMethod(method, deviceType).invoke(headset, device);
    }

    private static boolean ownActive() throws Exception {
        return device.equals(call("getActiveDevice"));
    }

    private static String routeSnapshot() throws Exception {
        Process process = new ProcessBuilder("dumpsys", "bluetooth_manager").start();
        ByteArrayOutputStream bytes = new ByteArrayOutputStream();
        try {
            byte[] buffer = new byte[4096];
            int size;
            while ((size = process.getInputStream().read(buffer)) != -1) {
                if (bytes.size() + size > 131072) throw new IllegalStateException();
                bytes.write(buffer, 0, size);
            }
            if (process.waitFor() != 0) throw new IllegalStateException();
        } finally { process.destroy(); }
        String dump = new String(bytes.toByteArray(), StandardCharsets.UTF_8);
        int begin = dump.indexOf("Profile: HeadsetService");
        if (begin < 0) throw new IllegalStateException();
        int end = dump.indexOf("Profile:", begin + 1);
        return end < 0 ? dump.substring(begin) : dump.substring(begin, end);
    }

    private static boolean forceState(String section) {
        Matcher matcher = Pattern.compile("(?m)^\\s*mForceScoAudio:\\s*(true|false)\\s*$").matcher(section);
        if (!matcher.find()) throw new IllegalStateException();
        boolean value = matcher.group(1).equals("true");
        if (matcher.find()) throw new IllegalStateException();
        return value;
    }

    private static void later(Runnable runnable, long delay) throws Exception {
        handler.getClass().getMethod("postDelayed", Runnable.class, long.class).invoke(handler, runnable, delay);
    }

    private static void finish(String status, int exit) {
        if (!finished.compareAndSet(false, true)) return;
        int audioAfter = -1;
        if (headset != null) {
            try {
                if (audioRequested) {
                    if (ownActive()) call("disconnectAudio");
                    else cleanupVerified = false;
                    long end = System.nanoTime() + 500_000_000L;
                    while (deviceState("getAudioState") != 10 && System.nanoTime() < end) Thread.sleep(20);
                }
                audioAfter = deviceState("getAudioState");
                if (audioRequested && audioAfter != 10) cleanupVerified = false;
            } catch (Throwable value) { cleanupVerified = false; }
            try {
                if (forceChanged) {
                    headset.getClass().getMethod("setForceScoAudio", boolean.class).invoke(headset, false);
                    cleanupVerified &= !forceState(routeSnapshot());
                }
            } catch (Throwable value) { cleanupVerified = false; }
            try {
                if (activeChanged) {
                    if (ownActive()) {
                        boolean restored = (Boolean) headset.getClass().getMethod("setActiveDevice", deviceType)
                            .invoke(headset, new Object[] {null});
                        cleanupVerified &= restored && call("getActiveDevice") == null;
                    } else cleanupVerified = false;
                }
            } catch (Throwable value) { cleanupVerified = false; }
            try {
                adapter.getClass().getMethod("closeProfileProxy", int.class,
                    Class.forName("android.bluetooth.BluetoothProfile")).invoke(adapter, 1, headset);
            } catch (Throwable value) { cleanupVerified = false; }
        }
        System.out.println("{\"status\":\"" + status + "\",\"audio_requested\":" + audioRequested
            + ",\"audio_connected_observed\":" + audioObserved + ",\"audio_state_after\":" + audioAfter
            + ",\"own_active_device_temporarily_selected\":" + activeChanged
            + ",\"force_sco_temporarily_enabled\":" + forceChanged
            + ",\"cleanup_verified\":" + cleanupVerified + ",\"phone_control_commands\":0"
            + ",\"virtual_call_started\":false,\"audio_io_started\":false}");
        System.out.flush();
        System.exit(cleanupVerified ? exit : 3);
    }

    private static void sample() {
        try {
            audioObserved |= deviceState("getAudioState") == 12;
            if (callState() != 0 || !ownActive()) { finish("state_changed_stopped", 3); return; }
            later(BluetoothAudioProbe::sample, 100);
        } catch (Throwable value) { finish("sample_failed_" + BluetoothPair.error(value), 3); }
    }

    private static void ready(Object proxy) {
        headset = proxy;
        try {
            int connected = deviceState("getConnectionState");
            int audio = deviceState("getAudioState");
            boolean active = ownActive();
            System.out.println("{\"event\":\"headset_metadata\",\"connection_state\":" + connected
                + ",\"audio_state\":" + audio + ",\"owned_active_device\":" + active
                + ",\"phone_idle\":" + (callState() == 0) + ",\"audio_requested\":false}");
            System.out.flush();
            if (!authorized) { finish("metadata_checked", 0); return; }
            List<?> devices = (List<?>) call("getConnectedDevices");
            if (callState() != 0 || connected != 2 || audio != 10 || devices.size() != 1
                    || !devices.get(0).equals(device)) { finish("existing_or_unavailable_session_preserved", 3); return; }
            if (!active) {
                if (call("getActiveDevice") != null) { finish("other_active_device_preserved", 3); return; }
                activeChanged = (Boolean) headset.getClass().getMethod("setActiveDevice", deviceType).invoke(headset, device);
                if (!activeChanged || !ownActive()) { finish("owned_active_device_unavailable", 3); return; }
            }
            if (callState() != 0 || deviceState("getAudioState") != 10) { finish("fresh_idle_check_failed", 3); return; }
            if (forceAuthorized) {
                String snapshot = routeSnapshot();
                if (forceState(snapshot) || !snapshot.contains("mVirtualCallStarted: false")
                        || !snapshot.contains("mVoiceRecognitionStarted: false")) {
                    finish("existing_or_unknown_route_preserved", 3); return;
                }
                forceChanged = true;
                headset.getClass().getMethod("setForceScoAudio", boolean.class).invoke(headset, true);
                if (!forceState(routeSnapshot()) || callState() != 0) {
                    finish("force_route_not_verified", 3); return;
                }
            }
            // Track the request before Binder invocation, including exceptions.
            audioRequested = true;
            boolean accepted = (Boolean) call("connectAudio");
            System.out.println("{\"event\":\"phone_sco_request\",\"accepted\":" + accepted + "}");
            System.out.flush();
            if (!accepted) { finish("phone_audio_request_rejected", 3); return; }
            sample();
            // HFP SCO negotiation can outlive the Binder request by several seconds.
            // Keep the explicitly authorized probe alive long enough to observe the
            // native audio-state callback, while remaining below the ten-second cap.
            later(() -> finish(audioObserved ? "phone_audio_observed" : "phone_audio_not_verified",
                audioObserved ? 0 : 3), 6000);
        } catch (Throwable value) { finish("headset_failed_" + BluetoothPair.error(value), 3); }
    }

    public static void main(String[] args) {
        try {
            forceAuthorized = args.length == 4 && args[3].equals("--allow-forced-sco");
            authorized = (args.length == 3 || forceAuthorized) && args[0].equals("--check-audio-link")
                && args[2].equals("--authorized-audio-link");
            boolean metadata = args.length == 2 && args[0].equals("--status");
            if (!authorized && !metadata) throw new IllegalArgumentException();
            int uid = (Integer) Class.forName("android.os.Process").getMethod("myUid").invoke(null);
            if (uid != 0) throw new SecurityException();
            String address = BluetoothPair.target(args[1]);
            Class<?> looper = Class.forName("android.os.Looper");
            if (looper.getMethod("getMainLooper").invoke(null) == null) looper.getMethod("prepareMainLooper").invoke(null);
            Object thread = Class.forName("android.app.ActivityThread").getMethod("systemMain").invoke(null);
            Object context = BluetoothPair.call(thread, "getSystemContext");
            Class<?> contextType = Class.forName("android.content.Context");
            phone = contextType.getMethod("getSystemService", String.class).invoke(context, "phone");
            adapter = Class.forName("android.bluetooth.BluetoothAdapter").getMethod("getDefaultAdapter").invoke(null);
            if (adapter == null || !(Boolean) BluetoothPair.call(adapter, "isEnabled")) throw new IllegalStateException();
            device = adapter.getClass().getMethod("getRemoteDevice", String.class).invoke(adapter, address);
            deviceType = Class.forName("android.bluetooth.BluetoothDevice");
            if ((Integer) BluetoothPair.call(device, "getBondState") != 12 || callState() != 0) throw new IllegalStateException();
            handler = Class.forName("android.os.Handler").getConstructor(looper).newInstance(looper.getMethod("getMainLooper").invoke(null));
            later(() -> finish("phone_probe_deadline", 3), 9000);
            Thread watchdog = new Thread(() -> {
                try { Thread.sleep(9000); }
                catch (InterruptedException value) { Thread.currentThread().interrupt(); }
                finish("phone_probe_watchdog", 3);
            }, "owned-headset-watchdog");
            watchdog.setDaemon(true);
            watchdog.start();
            Class<?> listenerType = Class.forName("android.bluetooth.BluetoothProfile$ServiceListener");
            Object listener = Proxy.newProxyInstance(listenerType.getClassLoader(), new Class<?>[] {listenerType},
                (object, method, values) -> {
                    if (method.getName().equals("onServiceConnected")) ready(values[1]);
                    else if (method.getName().equals("onServiceDisconnected")) finish("profile_service_lost", 3);
                    else if (method.getName().equals("hashCode")) return System.identityHashCode(object);
                    else if (method.getName().equals("equals")) return object == values[0];
                    else if (method.getName().equals("toString")) return "OwnedHeadsetListener";
                    return null;
                });
            boolean registered = (Boolean) adapter.getClass().getMethod("getProfileProxy", contextType,
                listenerType, int.class).invoke(adapter, context, listener, 1);
            if (!registered) { finish("profile_proxy_unavailable", 3); return; }
            looper.getMethod("loop").invoke(null);
        } catch (Throwable value) { finish("probe_failed_" + BluetoothPair.error(value), 3); }
    }
}
