// Explicitly consented, 10-second in-call downlink test. PCM stays in RAM.
// No dialling, answering, audio playback, saved audio or system parameter changes.
import java.lang.reflect.Array;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;

public final class AudioMeasure {
    private static Object call(Object o, String method) throws Exception {
        return o.getClass().getMethod(method).invoke(o);
    }
    public static void main(String[] args) {
        Object record = null;
        boolean started = false;
        short[] buffer = null;
        try {
            if (args.length != 1 || !args[0].equals("--consented-10s-test"))
                throw new IllegalArgumentException();
            if ((Integer) Class.forName("android.os.Process").getMethod("myUid").invoke(null) != 0)
                throw new SecurityException();
            Class<?> looper = Class.forName("android.os.Looper");
            if (looper.getMethod("getMainLooper").invoke(null) == null)
                looper.getMethod("prepareMainLooper").invoke(null);
            Object thread = Class.forName("android.app.ActivityThread").getMethod("systemMain").invoke(null);
            Object context = call(thread, "getSystemContext");
            Method getService = Class.forName("android.content.Context").getMethod("getSystemService", String.class);
            Object phone = getService.invoke(context, "phone");
            if ((Integer) call(phone, "getCallState") != 2) {
                System.out.println("{\"status\":\"no_active_call\",\"audio_captured\":false}");
                return;
            }
            Class<?> c = Class.forName("android.media.AudioRecord");
            int min = (Integer) c.getMethod("getMinBufferSize", int.class, int.class, int.class)
                .invoke(null, 16000, 16, 2);
            if (min < 0) throw new IllegalStateException();
            record = c.getConstructor(int.class, int.class, int.class, int.class, int.class)
                .newInstance(3, 16000, 16, 2, Math.max(8192, min));
            if ((Integer) call(record, "getState") != 1) throw new IllegalStateException();
            Object audio = getService.invoke(context, "audio");
            Object devices = Class.forName("android.media.AudioManager").getMethod("getDevices", int.class)
                .invoke(audio, 1);
            boolean preferred = false;
            for (int i = 0; i < Array.getLength(devices); i++) {
                Object d = Array.get(devices, i);
                if ((Integer) call(d, "getType") == 18)
                    preferred = (Boolean) c.getMethod("setPreferredDevice", Class.forName("android.media.AudioDeviceInfo"))
                        .invoke(record, d);
            }
            c.getMethod("startRecording").invoke(record);
            started = true;
            if ((Integer) call(record, "getRecordingState") != 3)
                throw new IllegalStateException();
            Method read = c.getMethod("read", short[].class, int.class, int.class, int.class);
            buffer = new short[1024];
            long samples = 0, nonzero = 0;
            double energy = 0;
            int peak = 0, readError = 0;
            long[] windowSamples = new long[10], windowNonzero = new long[10];
            double[] windowEnergy = new double[10];
            int[] windowPeak = new int[10];
            boolean speakCueSent = false;
            System.out.println("{\"event\":\"measurement_started\",\"instruction\":\"remote_party_silent_first_5_seconds\"}");
            System.out.flush();
            long began = System.nanoTime();
            while (System.nanoTime() - began < 10_000_000_000L
                    && (Integer) call(phone, "getCallState") == 2) {
                long elapsed = System.nanoTime() - began;
                if (elapsed >= 10_000_000_000L) break;
                if (elapsed >= 5_000_000_000L && !speakCueSent) {
                    System.out.println("{\"event\":\"speak_now\",\"instruction\":\"remote_party_speak_until_measurement_ends\"}");
                    System.out.flush();
                    speakCueSent = true;
                }
                int window = (int) (elapsed / 1_000_000_000L);
                int n = (Integer) read.invoke(record, buffer, 0, buffer.length, 1); // nonblocking
                if (n < 0) { readError = n; break; }
                if (n == 0) { Thread.sleep(5); continue; }
                for (int i = 0; i < n; i++) {
                    int value = buffer[i];
                    energy += (double) value * value;
                    windowEnergy[window] += (double) value * value;
                    peak = Math.max(peak, Math.abs(value));
                    windowPeak[window] = Math.max(windowPeak[window], Math.abs(value));
                    if (value != 0) { nonzero++; windowNonzero[window]++; }
                    buffer[i] = 0;
                }
                samples += n;
                windowSamples[window] += n;
            }
            long durationMs = (System.nanoTime() - began) / 1_000_000L;
            Object route = c.getMethod("getRoutedDevice").invoke(record);
            int routeType = route == null ? -1 : (Integer) call(route, "getType");
            int recordingState = (Integer) call(record, "getRecordingState");
            call(record, "stop");
            started = false;
            StringBuilder windows = new StringBuilder("[");
            for (int i = 0; i < 10; i++) {
                if (i > 0) windows.append(',');
                windows.append("{\"second\":").append(i).append(",\"samples\":").append(windowSamples[i])
                    .append(",\"nonzero_samples\":").append(windowNonzero[i])
                    .append(",\"peak\":").append(windowPeak[i]).append(",\"rms\":")
                    .append(windowSamples[i] == 0 ? 0 : Math.sqrt(windowEnergy[i] / windowSamples[i]))
                    .append('}');
            }
            windows.append(']');
            System.out.println("{\"status\":\"measured\",\"samples\":" + samples
                + ",\"nonzero_samples\":" + nonzero + ",\"peak\":" + peak
                + ",\"rms\":" + (samples == 0 ? 0 : Math.sqrt(energy / samples))
                + ",\"preferred_telephony_accepted\":" + preferred + ",\"route_type\":" + routeType
                + ",\"read_error\":" + readError + ",\"duration_ms\":" + durationMs
                + ",\"call_still_active\":" + ((Integer) call(phone, "getCallState") == 2)
                + ",\"recording_state\":" + recordingState
                + ",\"windows\":" + windows
                + ",\"downlink_verified\":false,\"pcm_saved\":false,\"audio_played\":false}");
        } catch (Throwable e) {
            while (e instanceof InvocationTargetException && e.getCause() != null) e = e.getCause();
            String type = e.getClass().getSimpleName();
            if (!type.matches("[A-Za-z0-9_]{1,80}")) type = "UnknownError";
            System.out.println("{\"status\":\"error\",\"error\":\"" + type + "\",\"pcm_saved\":false}");
        } finally {
            if (buffer != null) java.util.Arrays.fill(buffer, (short) 0);
            if (record != null) {
                if (started) try { call(record, "stop"); } catch (Throwable ignored) { }
                try { call(record, "release"); } catch (Throwable ignored) { }
            }
            System.out.flush();
            System.exit(0);
        }
    }
}
