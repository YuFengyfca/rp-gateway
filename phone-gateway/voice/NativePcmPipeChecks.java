// On-device IPC-only fixture. Loads the candidate classes without installing
// the candidate APK. The pinned helper must be the sha256-only fixture, never
// the playback executable. No phone/capture/playback/ALSA APIs are used here.
import android.content.Context;
import android.content.ContextWrapper;
import dalvik.system.DexClassLoader;
import java.io.File;
import java.lang.reflect.InvocationHandler;
import java.lang.reflect.Method;
import java.lang.reflect.Proxy;

public final class NativePcmPipeChecks {
    public static void main(String[] args) throws Exception {
        if (args.length != 4 || !args[3].equals("ipc-only-sha256-fixture"))
            throw new IllegalArgumentException("IPC-only fixture gate required");
        if (!args[0].equals("/data/user/0/com.callagent.gateway/files"))
            throw new IllegalArgumentException("Fixed app-private directory required");
        // user 0 may canonicalize to /data/data on this Android build.
        final File files = new File(args[0]).getCanonicalFile();
        // Refuse a real playback helper even if a caller accidentally arms it.
        String config = new String(java.nio.file.Files.readAllBytes(
            new File(files, "native-pcm-route.properties").toPath()), "US-ASCII");
        java.util.regex.Matcher match = java.util.regex.Pattern.compile(
            "card=31\\nattempt=([a-f0-9]{32})\\nhelper_sha256=([a-f0-9]{64})\\nframes=80000\\n").matcher(config);
        if (!match.matches()) throw new IllegalArgumentException("Fixed IPC-only route required");
        if (!match.group(2).equals("cfaa2f3d68f0f7522698644696045457be091173b4b8f4058cb01432e94b24a7"))
            throw new IllegalArgumentException("SHA-only socket fixture required");
        final Context context = new ContextWrapper(null) {
            @Override public File getFilesDir() { return files; }
        };
        DexClassLoader loader = new DexClassLoader(args[1], args[2], null,
            NativePcmPipeChecks.class.getClassLoader());
        Class<?> pipeClass = Class.forName("com.callagent.gateway.rtp.NativePcmPipe", true, loader);
        Class<?> routeClass = Class.forName("com.callagent.gateway.rtp.NativePcmRoute", true, loader);
        Class<?> callback = Class.forName("kotlin.jvm.functions.Function0", true, loader);
        Object running = Proxy.newProxyInstance(loader, new Class<?>[] { callback }, new InvocationHandler() {
            @Override public Object invoke(Object proxy, Method method, Object[] values) {
                if (method.getName().equals("invoke")) return Boolean.TRUE;
                if (method.getName().equals("hashCode")) return System.identityHashCode(proxy);
                if (method.getName().equals("equals")) return proxy == values[0];
                if (method.getName().equals("toString")) return "ipc-only-running";
                throw new UnsupportedOperationException();
            }
        });
        Object companion = pipeClass.getField("Companion").get(null);
        String attempt = match.group(1);
        companion.getClass().getMethod("verifyProvisionedAttempt", Context.class, String.class).invoke(companion, context, attempt);
        Object route = companion.getClass().getMethod("claimRoute", Context.class, String.class).invoke(companion, context, attempt);
        Object pipe = companion.getClass().getMethod("open", Context.class, routeClass, callback)
            .invoke(companion, context, route, running);
        Method write = pipeClass.getMethod("write", byte[].class);
        Method finish = pipeClass.getMethod("finish");
        int periods = 250;
        byte[] data = new byte[640];
        try {
            for (int period = 0; period < periods; period++) {
                for (int i = 0; i < data.length; i++) data[i] = (byte)((period * 640 + i) * 7 + 11);
                boolean more = (Boolean) write.invoke(pipe, (Object)data);
                if (more != (period + 1 < periods)) throw new IllegalStateException("Incorrect finite boundary");
            }
            boolean localAudioPassed = (Boolean) finish.invoke(pipe);
            if (localAudioPassed) throw new IllegalStateException("IPC fixture must never prove audio execution");
            File source = new File(files, "native-pcm-route.properties");
            java.nio.file.Files.write(source.toPath(), config.getBytes("US-ASCII"));
            android.system.Os.chmod(source.getPath(), 0600);
            boolean refusedReplay = false;
            try {
                companion.getClass().getMethod("claimRoute", Context.class, String.class).invoke(companion, context, attempt);
            } catch (java.lang.reflect.InvocationTargetException error) {
                if (error.getCause() instanceof android.system.ErrnoException)
                    refusedReplay = ((android.system.ErrnoException)error.getCause()).errno == android.system.OsConstants.EEXIST;
                if (!refusedReplay) throw error;
            } finally { source.delete(); }
            if (!refusedReplay) throw new IllegalStateException("Existing claim must refuse a replay");
            System.out.println("{\"ipc_fixture_completed\":true,\"bytes_offered\":160000,\"audio_proven\":false}");
        } finally {
            pipeClass.getMethod("close").invoke(pipe);
            java.util.Arrays.fill(data, (byte)0);
        }
    }
}
