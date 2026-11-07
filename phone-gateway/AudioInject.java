// Explicitly consented, short in-call uplink test. Test tones are generated in RAM.
// No audio is saved and no system mixer parameters are changed.
import java.lang.reflect.Array;
import java.lang.reflect.InvocationTargetException;
import java.io.BufferedReader;
import java.io.InputStreamReader;

public final class AudioInject {
    private static Object call(Object o, String method) throws Exception {
        return o.getClass().getMethod(method).invoke(o);
    }

    private static Object service(Object context, String name) throws Exception {
        return context.getClass().getMethod("getSystemService", String.class).invoke(context, name);
    }

    private static Object outputSink(Object audio, int type) throws Exception {
        Object devices = audio.getClass().getMethod("getDevices", int.class).invoke(audio, 2);
        for (int i = 0; i < Array.getLength(devices); i++) {
            Object device = Array.get(devices, i);
            if ((Integer) call(device, "getType") == type) return device;
        }
        return null;
    }

    private static int callState(Object phone) throws Exception {
        return (Integer) call(phone, "getCallState");
    }

    private static int tone(long sample, double hz) {
        return (int) Math.round(Math.sin(2.0 * Math.PI * hz * sample / 16000.0) * 3000.0);
    }

    private static boolean dac0Selected() throws Exception {
        Process process = new ProcessBuilder("/system/bin/tinymix", "VBC_MUX_ADC2").start();
        try (BufferedReader reader = new BufferedReader(new InputStreamReader(process.getInputStream()))) {
            String line = reader.readLine();
            return process.waitFor() == 0 && line != null && line.contains(">ADC_IN_DAC0 ");
        } finally {
            process.destroy();
        }
    }

    public static void main(String[] args) {
        Object track = null;
        boolean playing = false;
        short[] buffer = null;
        try {
            if (args.length != 1 || !(args[0].equals("--consented-3s-test")
                    || args[0].equals("--consented-3s-dac0-test")
                    || args[0].equals("--check-call")))
                throw new IllegalArgumentException();
            boolean mediaPath = args[0].equals("--consented-3s-dac0-test");
            if ((Integer) Class.forName("android.os.Process").getMethod("myUid").invoke(null) != 0)
                throw new SecurityException();
            Class<?> looper = Class.forName("android.os.Looper");
            if (looper.getMethod("getMainLooper").invoke(null) == null)
                looper.getMethod("prepareMainLooper").invoke(null);
            Object thread = Class.forName("android.app.ActivityThread").getMethod("systemMain").invoke(null);
            Object context = call(thread, "getSystemContext");
            Object phone = service(context, "phone");
            if (args[0].equals("--check-call")) {
                System.out.println("{\"status\":\"" + (callState(phone) == 2 ? "call_offhook" : "no_active_call")
                    + "\",\"audio_injected\":false}");
                return;
            }
            if (callState(phone) != 2) {
                System.out.println("{\"status\":\"no_active_call\",\"audio_injected\":false}");
                return;
            }
            Object sink = outputSink(service(context, "audio"), mediaPath ? 2 : 18);
            if (sink == null) {
                System.out.println("{\"status\":\"no_requested_sink\",\"audio_injected\":false}");
                return;
            }
            Class<?> trackClass = Class.forName("android.media.AudioTrack");
            Class<?> builderClass = Class.forName("android.media.AudioTrack$Builder");
            Object attrs = Class.forName("android.media.AudioAttributes$Builder").getConstructor().newInstance();
            attrs.getClass().getMethod("setUsage", int.class).invoke(attrs, mediaPath ? 1 : 2);
            attrs.getClass().getMethod("setContentType", int.class).invoke(attrs, 1);
            Object format = Class.forName("android.media.AudioFormat$Builder").getConstructor().newInstance();
            format.getClass().getMethod("setSampleRate", int.class).invoke(format, 16000);
            format.getClass().getMethod("setEncoding", int.class).invoke(format, 2);
            format.getClass().getMethod("setChannelMask", int.class).invoke(format, 4);
            Object builder = builderClass.getConstructor().newInstance();
            builder.getClass().getMethod("setAudioAttributes", Class.forName("android.media.AudioAttributes"))
                .invoke(builder, call(attrs, "build"));
            builder.getClass().getMethod("setAudioFormat", Class.forName("android.media.AudioFormat"))
                .invoke(builder, call(format, "build"));
            builder.getClass().getMethod("setBufferSizeInBytes", int.class).invoke(builder, 8192);
            track = call(builder, "build");
            boolean preferred = (Boolean) trackClass
                .getMethod("setPreferredDevice", Class.forName("android.media.AudioDeviceInfo"))
                .invoke(track, sink);
            if (mediaPath && !preferred) throw new IllegalStateException();
            int volumeResult = (Integer) trackClass.getMethod("setVolume", float.class).invoke(track, 1.0f);
            if ((Integer) call(track, "getState") != 1) throw new IllegalStateException();
            trackClass.getMethod("play").invoke(track);
            playing = true;
            if ((Integer) call(track, "getPlayState") != 3) throw new IllegalStateException();
            buffer = new short[1600];
            long writtenTotal = 0;
            int writeError = 0;
            long deadline = System.nanoTime() + 8_000_000_000L;
            long mixerCheckAt = 0;
            while (writtenTotal < 48000 && callState(phone) == 2
                    && System.nanoTime() < deadline) {
                if (mediaPath && System.nanoTime() >= mixerCheckAt) {
                    if (!dac0Selected()) throw new IllegalStateException();
                    mixerCheckAt = System.nanoTime() + 200_000_000L;
                }
                long sampleBase = writtenTotal;
                Object currentRoute = trackClass.getMethod("getRoutedDevice").invoke(track);
                if (mediaPath && currentRoute != null && (Integer) call(currentRoute, "getType") != 2)
                    throw new IllegalStateException();
                int count = (int) Math.min(buffer.length, 48000 - writtenTotal);
                for (int i = 0; i < count; i++) {
                    long sample = sampleBase + i;
                    double hz = sample < 16000 ? 440.0 : (sample < 32000 ? 0.0 : 660.0);
                    buffer[i] = hz == 0.0 ? 0 : (short) tone(sample, hz);
                }
                int n = (Integer) trackClass.getMethod("write", short[].class, int.class, int.class, int.class)
                    .invoke(track, buffer, 0, count, 1); // WRITE_NON_BLOCKING
                if (n < 0) { writeError = n; break; }
                writtenTotal += n;
                if (n == 0) Thread.sleep(5);
            }
            long consumed = Integer.toUnsignedLong((Integer) call(track, "getPlaybackHeadPosition"));
            while (consumed < writtenTotal && writeError == 0 && callState(phone) == 2
                    && System.nanoTime() < deadline) {
                Thread.sleep(10);
                consumed = Integer.toUnsignedLong((Integer) call(track, "getPlaybackHeadPosition"));
            }
            boolean drained = writtenTotal == 48000 && consumed >= writtenTotal;
            Object routed = trackClass.getMethod("getRoutedDevice").invoke(track);
            int routeType = routed == null ? -1 : (Integer) call(routed, "getType");
            if (mediaPath && routeType != 2) throw new IllegalStateException();
            int playState = (Integer) call(track, "getPlayState");
            trackClass.getMethod("stop").invoke(track);
            playing = false;
            System.out.println("{\"status\":\"submitted\",\"samples_written\":" + writtenTotal
                + ",\"frames_consumed\":" + consumed + ",\"playback_drained\":" + drained
                + ",\"remote_audible_verified\":false"
                + ",\"test_path\":\"" + (mediaPath ? "media_dac0_candidate" : "telephony_tx") + "\""
                + ",\"preferred_route_accepted\":" + preferred
                + ",\"preferred_telephony_accepted\":" + (!mediaPath && preferred)
                + ",\"volume_result\":" + volumeResult
                + ",\"route_type\":" + routeType + ",\"write_error\":" + writeError
                + ",\"play_state\":" + playState
                + ",\"call_still_active\":" + (callState(phone) == 2)
                + ",\"audio_saved\":false}");
        } catch (Throwable e) {
            while (e instanceof InvocationTargetException && e.getCause() != null) e = e.getCause();
            String type = e.getClass().getSimpleName();
            if (!type.matches("[A-Za-z0-9_]{1,80}")) type = "UnknownError";
            System.out.println("{\"status\":\"error\",\"error\":\"" + type + "\",\"audio_saved\":false}");
        } finally {
            if (buffer != null) java.util.Arrays.fill(buffer, (short) 0);
            if (track != null) {
                if (playing) try { call(track, "stop"); } catch (Throwable ignored) { }
                try { call(track, "release"); } catch (Throwable ignored) { }
            }
            System.out.flush();
            System.exit(0);
        }
    }
}
