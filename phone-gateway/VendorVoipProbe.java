// Specific TYH211U/ud710 HAL state check. Never opens audio or controls a call.
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.InputStream;
import java.lang.reflect.InvocationTargetException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.security.MessageDigest;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

public final class VendorVoipProbe {
    private static final String HAL_SHA256 = "e84f278411815bb9b7e7546a668cfe2ffb7a633a29768a897192c0d6ffaf4d41";
    private static final String TRIAL_HAL_SHA256 = "d3ed748fc754493d5d7b6736fa0ed6e749196a4cd66d78f7a00127553c02250b";
    static boolean knownLibrary(String hash, boolean readOnlySnapshot) {
        return HAL_SHA256.equals(hash) || (readOnlySnapshot && TRIAL_HAL_SHA256.equals(hash));
    }
    private static Object audio, phone;

    static int parseVoipState(String dump) {
        Matcher matcher = Pattern.compile("\\bvoip_start:0x([01])(?=\\s|$)").matcher(dump);
        if (!matcher.find()) throw new IllegalStateException("unknown_voip_state");
        int state = Integer.parseInt(matcher.group(1));
        if (matcher.find()) throw new IllegalStateException("ambiguous_voip_state");
        // Reject another malformed field that did not match the allowlist.
        if (dump.split("voip_start:", -1).length != 2) throw new IllegalStateException("ambiguous_voip_state");
        return state;
    }

    // Only the current CallsManager block; never search historical event logs.
    static boolean singleActiveCall(String dump) {
        return currentCallState(dump).equals("ACTIVE");
    }

    // Device-wide cellular state, not a verified subscription or audio route.
    static String currentCallState(String dump) {
        String[] lines = dump.split("\\r?\\n");
        int section = -1, sections = 0;
        for (int i = 0; i < lines.length; i++) if (lines[i].equals("  mCalls: ") || lines[i].equals("  mCalls:")) {
            section = i; sections++;
        }
        if (sections != 1 || section < 1 || !lines[section - 1].trim().equals("CallsManager:")) return "UNKNOWN";
        int calls = 0;
        String state = "IDLE";
        boolean ended = false;
        for (int i = section + 1; i < lines.length; i++) {
            String line = lines[i];
            if (!line.startsWith("    ")) { ended = line.startsWith("  mCallAudioManager:"); break; }
            // Exact current call state and telephony connection service.
            Matcher entry = Pattern.compile("^    \\[TC@[A-Za-z0-9_]+, ([A-Z_]+), com\\.android\\.phone/(?:com\\.android\\.services\\.telephony\\.TelephonyConnectionService|\\.TelephonyConnectionService), .+\\]$").matcher(line);
            if (!entry.matches()) return "UNKNOWN";
            calls++; state = entry.group(1);
            if (!state.matches("NEW|CONNECTING|SELECT_PHONE_ACCOUNT|DIALING|RINGING|ANSWERED|ACTIVE|HOLDING|DISCONNECTED|DISCONNECTING")) return "UNKNOWN";
        }
        return !ended ? "UNKNOWN" : calls > 1 ? "MULTIPLE" : state;
    }

    private static String callStateSnapshot() throws Exception {
        String state = currentCallState(dumpService("telecom"));
        int aggregate = (Integer) call(phone, "getCallState");
        // IDLE remains observable while audio services are being restored.
        int mode = state.equals("ACTIVE") && aggregate == 2 ? (Integer) call(audio, "getMode") : -1;
        if (aggregate < 0 || aggregate > 2 || state.equals("UNKNOWN"))
            throw new IllegalStateException("unknown_call_state");
        boolean connected = state.equals("ACTIVE") && aggregate == 2 && mode == 2;
        boolean ringing = state.equals("RINGING") && aggregate == 1;
        return "{\"status\":\"ok\",\"scope\":\"cellular_device\",\"current_call_state\":\"" + state
            + "\",\"aggregate_call_state\":" + aggregate + ",\"call_active_verified\":" + connected
            + ",\"incoming_ringing_observed\":" + ringing + ",\"subscription_verified\":false"
            + ",\"remote_voice_verified\":false,\"answer_enabled\":false,\"calls_placed\":0"
            + ",\"audio_objects_created\":false,\"settings_written\":false}";
    }

    interface SnapshotReader { String read() throws Exception; }
    interface WaitPause { void pause(long milliseconds) throws InterruptedException; }

    /** One initialized, read-only framework client. The budget is monotonic,
     * includes each state read, and never accepts a response after expiry. */
    static String awaitActive(long milliseconds, SnapshotReader reader,
            java.util.function.LongSupplier clock, WaitPause pause) throws Exception {
        if (milliseconds < 1 || milliseconds > 65000) throw new IllegalArgumentException("invalid_wait_budget");
        long began = clock.getAsLong(), budget = milliseconds * 1000000L;
        for (;;) {
            if (Thread.currentThread().isInterrupted()) throw new InterruptedException();
            long elapsed = clock.getAsLong() - began;
            if (elapsed < 0) throw new IllegalStateException("backward_clock");
            if (elapsed >= budget) return null;
            String snapshot;
            try { snapshot = reader.read(); }
            catch (IllegalStateException transientState) {
                // Telecom may briefly publish an incomplete Call while binding
                // its selected PhoneAccount. Unknown is never ACTIVE; keep the
                // existing deadline and cancellation checks until a full read.
                if (!"unknown_call_state".equals(transientState.getMessage())) throw transientState;
                snapshot = "{\"call_active_verified\":false}";
            }
            elapsed = clock.getAsLong() - began;
            if (elapsed < 0) throw new IllegalStateException("backward_clock");
            if (elapsed >= budget) return null;
            if (snapshot.contains("\"call_active_verified\":true")) return snapshot;
            long left = budget - elapsed;
            pause.pause(Math.min(50L, Math.max(1L, (left + 999999L) / 1000000L)));
        }
    }

    static String completedWaitSnapshot(String snapshot, long elapsedRealtimeMs) {
        if (snapshot == null || !snapshot.endsWith("}") ||
                !snapshot.contains("\"call_active_verified\":true") || elapsedRealtimeMs < 0)
            throw new IllegalArgumentException("invalid_active_snapshot");
        return snapshot.substring(0, snapshot.length()-1) +
            ",\"active_wait_completed\":true,\"verified_elapsed_ms\":" + elapsedRealtimeMs + "}";
    }

    static String completedCheckedWait(String snapshot, long elapsedRealtimeMs, String attempt) {
        completedWaitSnapshot(snapshot, elapsedRealtimeMs); // Same strict completion validation.
        if (attempt == null || !attempt.matches("[0-9a-f]{32}")) throw new IllegalArgumentException("invalid_attempt");
        return "{\"single_active_call\":true,\"audio_objects_created\":false,\"settings_written\":false"
            + ",\"verified_elapsed_ms\":" + elapsedRealtimeMs + ",\"attempt\":\"" + attempt + "\"}";
    }

    private static String dump() throws Exception {
        return dumpService("media.audio_flinger");
    }

    private static String dumpService(String name) throws Exception {
        Process process = new ProcessBuilder("/system/bin/timeout", "3", "/system/bin/dumpsys", name).start();
        ByteArrayOutputStream bytes = new ByteArrayOutputStream();
        try (InputStream stream = process.getInputStream();
                InputStream errors = process.getErrorStream();
                java.io.OutputStream input = process.getOutputStream()) {
            byte[] buffer = new byte[4096];
            int count;
            while ((count = stream.read(buffer)) != -1) {
                if (bytes.size() + count > 262144) throw new IllegalStateException();
                bytes.write(buffer, 0, count);
            }
            if (process.waitFor() != 0) throw new IllegalStateException();
            return new String(bytes.toByteArray(), StandardCharsets.UTF_8);
        } finally { process.destroy(); }
    }

    private static Object call(Object object, String method) throws Exception {
        return object.getClass().getMethod(method).invoke(object);
    }

    private static void setup(boolean readOnlySnapshot) throws Exception {
        if ((Integer) Class.forName("android.os.Process").getMethod("myUid").invoke(null) != 0)
            throw new SecurityException();
        Class<?> build = Class.forName("android.os.Build");
        if (!build.getField("MODEL").get(null).equals("TYH211U")
                || !build.getField("HARDWARE").get(null).equals("ud710_7h10")
                || (Integer) Class.forName("android.os.Build$VERSION").getField("SDK_INT").get(null) != 29)
            throw new SecurityException();
        byte[] library = Files.readAllBytes(new File("/vendor/lib/hw/audio.primary.ud710.so").toPath());
        byte[] hash = MessageDigest.getInstance("SHA-256").digest(library);
        StringBuilder hex = new StringBuilder();
        for (byte value : hash) hex.append(String.format("%02x", value & 255));
        if (!knownLibrary(hex.toString(), readOnlySnapshot)) throw new SecurityException();
        Class<?> looper = Class.forName("android.os.Looper");
        if (looper.getMethod("getMainLooper").invoke(null) == null) looper.getMethod("prepareMainLooper").invoke(null);
        Object thread = Class.forName("android.app.ActivityThread").getMethod("systemMain").invoke(null);
        Object context = call(thread, "getSystemContext");
        Class<?> type = Class.forName("android.content.Context");
        audio = type.getMethod("getSystemService", String.class).invoke(context, "audio");
        phone = type.getMethod("getSystemService", String.class).invoke(context, "phone");
    }

    private static void idle() throws Exception {
        if ((Integer) call(phone, "getCallState") != 0 || (Integer) call(audio, "getMode") != 0)
            throw new IllegalStateException("busy_phone");
        File[] pcmDirs = new File("/proc/asound/card0").listFiles();
        if (pcmDirs == null) throw new IllegalStateException("unknown_pcm_state");
        int statuses = 0;
        for (File pcm : pcmDirs) {
            if (!pcm.getName().matches("pcm[0-9]+[pc]")) continue;
            File[] subs = pcm.listFiles();
            if (subs == null) throw new IllegalStateException();
            for (File sub : subs) {
                if (!sub.getName().matches("sub[0-9]+")) continue;
                String state = new String(Files.readAllBytes(new File(sub, "status").toPath()), StandardCharsets.UTF_8).trim();
                if (!state.equals("closed")) throw new IllegalStateException("busy_pcm");
                statuses++;
            }
        }
        if (statuses < 1) throw new IllegalStateException("unknown_pcm_state");
    }

    private static File marker(String lease) throws Exception {
        if (!lease.matches("/data/local/tmp/phone-voip-check\\.[A-Za-z0-9_]{6,}")) throw new SecurityException();
        File dir = new File(lease);
        if (!dir.isDirectory() || !dir.getCanonicalPath().equals(lease)) throw new SecurityException();
        File value = new File(dir, "pending");
        if (!value.getCanonicalPath().equals(lease + "/pending")) throw new SecurityException();
        return value;
    }

    private static void set(boolean enabled) throws Exception {
        Class.forName("android.media.AudioManager").getMethod("setParameters", String.class)
            .invoke(audio, "sprd_voip_start=" + enabled);
    }

    private static boolean restore(File marker) throws Exception {
        if (!marker.exists()) return true;
        if (!new String(Files.readAllBytes(marker.toPath()), StandardCharsets.UTF_8).equals("baseline=0\n"))
            throw new SecurityException();
        set(false);
        if (parseVoipState(dump()) != 0) return false;
        return marker.delete();
    }

    public static void main(String[] args) {
        int exit = 0;
        File pending = null;
        boolean attempted = false, observed = false, restored = true;
        try {
            if (args.length == 1 && (args[0].equals("--parse-voip-state") || args[0].equals("--parse-active-call") || args[0].equals("--parse-call-state"))) {
                ByteArrayOutputStream data = new ByteArrayOutputStream();
                byte[] buffer = new byte[4096]; int count;
                while ((count = System.in.read(buffer)) != -1) {
                    if (data.size() + count > 262144) throw new IllegalStateException();
                    data.write(buffer, 0, count);
                }
                String input = new String(data.toByteArray(), StandardCharsets.UTF_8);
                if (args[0].equals("--parse-call-state"))
                    System.out.println("{\"current_call_state\":\"" + currentCallState(input) + "\"}");
                else System.out.println(args[0].equals("--parse-voip-state")
                        ? "{\"voip_state\":" + parseVoipState(input) + "}"
                        : "{\"single_active_call\":" + singleActiveCall(input) + "}");
                return;
            }
            boolean inspect = args.length == 1 && args[0].equals("--inspect");
            boolean active = args.length == 1 && args[0].equals("--check-active-call");
            boolean snapshot = args.length == 1 && args[0].equals("--call-state");
            boolean checkedWait = args.length == 3 && args[0].equals("--await-active-checked");
            boolean awaiting = checkedWait || args.length == 2 && args[0].equals("--await-active");
            boolean check = args.length == 2 && args[0].equals("--switch-check");
            boolean cleanup = args.length == 2 && args[0].equals("--restore-if-pending");
            if (!inspect && !check && !cleanup && !active && !snapshot && !awaiting) throw new IllegalArgumentException();
            long waitMs = 0;
            if (awaiting) {
                if (!args[1].matches("[1-9][0-9]{0,4}")) throw new IllegalArgumentException("invalid_wait_budget");
                waitMs = Long.parseLong(args[1]);
                if (waitMs > 65000) throw new IllegalArgumentException("invalid_wait_budget");
                if (checkedWait && !args[2].matches("[0-9a-f]{32}")) throw new IllegalArgumentException("invalid_attempt");
            }
            // The capture-side waiter accepts only the original HAL, just as
            // --check-active-call does; generic read-only snapshots may inspect
            // the separately approved diagnostic library too.
            setup(snapshot || awaiting && !checkedWait);
            if (awaiting) {
                final java.lang.reflect.Method bootClock = Class.forName("android.os.SystemClock")
                    .getMethod("elapsedRealtimeNanos");
                String result = awaitActive(waitMs, VendorVoipProbe::callStateSnapshot,
                    () -> { try { return (Long) bootClock.invoke(null); }
                        catch (Exception error) { throw new IllegalStateException("clock_unavailable", error); } },
                    Thread::sleep);
                if (result == null) {
                    System.out.println("{\"status\":\"timeout\",\"call_active_verified\":false}");
                    exit = 2;
                } else {
                    long verified = (Long) Class.forName("android.os.SystemClock")
                        .getMethod("elapsedRealtime").invoke(null);
                    System.out.println(checkedWait ? completedCheckedWait(result, verified, args[2])
                        : completedWaitSnapshot(result, verified));
                }
                return;
            }
            if (snapshot) {
                System.out.println(callStateSnapshot());
                return;
            }
            if (active) {
                boolean ready = (Integer) call(phone, "getCallState") == 2 && (Integer) call(audio, "getMode") == 2
                    && singleActiveCall(dumpService("telecom"));
                System.out.println("{\"single_active_call\":" + ready + ",\"audio_objects_created\":false,\"settings_written\":false}");
                if (!ready) exit = 2;
                return;
            }
            if (inspect) {
                idle();
                System.out.println("{\"status\":\"idle_checked\",\"voip_state\":" + parseVoipState(dump())
                    + ",\"audio_objects_created\":false,\"settings_written\":false}");
                return;
            }
            pending = marker(args[1]);
            if (cleanup) {
                restored = restore(pending);
                System.out.println("{\"cleanup_verified\":" + restored + "}");
                if (!restored) exit = 3;
                return;
            }
            idle();
            if (pending.exists() || parseVoipState(dump()) != 0) throw new IllegalStateException("existing_state_preserved");
            if (!pending.createNewFile()) throw new IllegalStateException();
            Files.write(pending.toPath(), "baseline=0\n".getBytes(StandardCharsets.UTF_8));
            idle();
            attempted = true;
            set(true);
            observed = parseVoipState(dump()) == 1;
            if (!observed) exit = 3;
        } catch (Throwable value) {
            while (value instanceof InvocationTargetException && value.getCause() != null) value = value.getCause();
            String failureSite="unknown";
            for(StackTraceElement frame:value.getStackTrace())if(frame.getClassName().equals("VendorVoipProbe")){failureSite=frame.getMethodName()+":"+frame.getLineNumber();break;}
            String reason=value.getMessage();if(reason==null||!reason.matches("[a-z_]{1,50}"))reason="unclassified";
            System.err.println("PROBE_FAILURE "+failureSite+" "+reason);
            String error = value.getClass().getSimpleName();
            if (!error.matches("[A-Za-z0-9_]{1,80}")) error = "UnknownError";
            System.out.println("{\"status\":\"error\",\"error\":\"" + error + "\"}");
            exit = 2;
        } finally {
            if (pending != null && pending.exists()) {
                try { restored = restore(pending); } catch (Throwable value) { restored = false; }
                if (!restored) exit = 3;
            }
            if (attempted) System.out.println("{\"status\":\"" + (observed && restored ? "state_switch_verified" : "state_switch_failed")
                + "\",\"enabled_state_observed\":" + observed + ",\"cleanup_verified\":" + restored
                + ",\"audio_objects_created\":false,\"calls_placed\":0,\"audio_io_started\":false,\"duplex_voice_verified\":false}");
            System.out.flush();
            System.exit(exit);
        }
    }
}
