package com.callagent.gateway.rtp;

import java.io.*;
import java.nio.channels.FileLock;
import java.nio.file.Files;
import java.nio.file.StandardCopyOption;
import java.util.Properties;
import java.util.concurrent.TimeUnit;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** Per authenticated PCM session: mute only the handset's voice-call output.
 * The journal precedes the write. A separate parent can restore after helper
 * death; an old process cannot restore a newer session's lease. No PCM gain,
 * microphone, ring stream, speaker route or stream-volume index is changed. */
public final class QuietOutputLease {
    interface Audio { boolean muted() throws Exception; void mute(boolean value) throws Exception; }
    interface Identity { String current(); boolean alive(String identity); }
    private final File state;
    private final Audio audio;
    private final Identity identity;
    private final String owner;
    private boolean closed;
    private static volatile String stateReadBackend = "unknown";
    public static String stateReadBackend() { return stateReadBackend; }

    QuietOutputLease(File state, String owner, Audio audio, Identity identity) {
        this.state = state; this.owner = owner; this.audio = audio; this.identity = identity;
    }

    public static QuietOutputLease system(File state, String owner) {
        if (owner == null || !owner.matches("[0-9a-f-]{36}"))
            throw new IllegalArgumentException("Quiet output owner missing");
        return new QuietOutputLease(state, owner, new Audio() {
            public boolean muted() throws Exception {
                try {
                    boolean muted = AudioMuteStateReader.read(state.getParentFile());
                    stateReadBackend = "binder-dump";
                    return muted;
                } catch(AudioMuteStateReader.Unavailable unsupported) {
                    boolean muted = parseMuted(command("/system/bin/dumpsys", "audio"));
                    stateReadBackend = "command-fallback";
                    return muted;
                }
            }
            public void mute(boolean value) throws Exception {
                command("/system/bin/cmd", "audio", value ? "adj-mute" : "adj-unmute", "0");
            }
        }, new Identity() {
            public String current() { return processIdentity(android.os.Process.myPid()); }
            public boolean alive(String value) {
                try { return value.equals(processIdentity(Integer.parseInt(value.split(":", 3)[1]))); }
                catch (RuntimeException error) { return false; }
            }
        });
    }

    public void acquire() throws Exception {
        locked(() -> {
            if (closed) throw new IOException("Quiet output owner closed");
            Properties previous = read();
            if (previous != null) {
                if (owner.equals(previous.getProperty("owner")))
                    throw new IOException("Prior quiet output restoration unresolved");
                if (identity.alive(previous.getProperty("process")))
                    throw new IOException("Quiet output already owned");
                restore(previous);
            }
            Properties saved = new Properties();
            saved.setProperty("owner", owner);
            saved.setProperty("process", identity.current());
            saved.setProperty("muted", Boolean.toString(audio.muted()));
            write(saved);
            try {
                audio.mute(true);
                if (!audio.muted()) throw new IOException("Voice output mute not confirmed");
            } catch (Exception error) {
                try { restore(saved); } catch (Exception cleanup) { error.addSuppressed(cleanup); }
                throw error;
            }
        });
    }

    public void release() throws Exception {
        locked(() -> {
            Properties saved = read();
            if (saved != null && owner.equals(saved.getProperty("owner"))) restore(saved);
        });
    }

    public void close() throws Exception {
        locked(() -> {
            closed = true;
            Properties saved = read();
            if (saved != null && owner.equals(saved.getProperty("owner"))) restore(saved);
        });
    }

    /** Startup only: never disturb an independently living helper. */
    public void recoverStale() throws Exception {
        locked(() -> {
            Properties saved = read();
            if (saved != null && !identity.alive(saved.getProperty("process"))) restore(saved);
        });
    }

    private void restore(Properties saved) throws Exception {
        String original = saved.getProperty("muted");
        if (!"true".equals(original) && !"false".equals(original))
            throw new IOException("Invalid quiet output journal");
        boolean muted = Boolean.parseBoolean(original);
        audio.mute(muted);
        if (audio.muted() != muted) throw new IOException("Voice output restore not confirmed");
        Files.delete(state.toPath()); // Retain journal until actual readback succeeds.
    }

    private Properties read() throws IOException {
        if (!state.exists()) return null;
        Properties p = new Properties();
        try (InputStream in = new FileInputStream(state)) { p.load(in); }
        if (!p.getProperty("owner", "").matches("[0-9a-f-]{36}") || p.getProperty("process", "").isEmpty())
            throw new IOException("Invalid quiet output ownership");
        return p;
    }
    private void write(Properties p) throws IOException {
        File next = new File(state.getPath() + ".next");
        try (FileOutputStream out = new FileOutputStream(next)) { p.store(out, "Owned voice output restoration"); out.getFD().sync(); }
        Files.move(next.toPath(), state.toPath(), StandardCopyOption.REPLACE_EXISTING, StandardCopyOption.ATOMIC_MOVE);
    }
    private interface Operation { void run() throws Exception; }
    private void locked(Operation operation) throws Exception {
        // JVM lock and file lock cover threads and the independently dying helper.
        synchronized (QuietOutputLease.class) {
            try (RandomAccessFile lock = new RandomAccessFile(state.getPath() + ".lock", "rw");
                 FileLock held = lock.getChannel().lock()) { operation.run(); }
        }
    }
    static boolean parseMuted(String dump) throws IOException {
        String[] parts = dump.split("- STREAM_VOICE_CALL:", 2);
        if (parts.length != 2) throw new IOException("Voice stream metadata unavailable");
        String voice = parts[1].split("\\n- STREAM_", 2)[0];
        Matcher result = Pattern.compile("(?m)^\\s*Muted: (true|false)\\s*$").matcher(voice);
        if (!result.find()) throw new IOException("Unknown voice output mute state");
        return Boolean.parseBoolean(result.group(1));
    }
    private static String processIdentity(int pid) {
        try {
            String boot = new String(Files.readAllBytes(new File("/proc/sys/kernel/random/boot_id").toPath())).trim();
            String stat = new String(Files.readAllBytes(new File("/proc/" + pid + "/stat").toPath()));
            String[] fields = stat.substring(stat.lastIndexOf(')') + 2).split(" ");
            return boot + ":" + pid + ":" + fields[19]; // field22, process start ticks
        } catch (Exception error) { throw new IllegalStateException("Process identity unavailable", error); }
    }
    private static String command(String... argv) throws Exception {
        java.lang.Process process = new ProcessBuilder(argv).redirectErrorStream(true).start();
        ByteArrayOutputStream output = new ByteArrayOutputStream();
        Thread drain = new Thread(() -> {
            try (InputStream in = process.getInputStream()) {
                byte[] buffer = new byte[4096]; int count;
                while ((count = in.read(buffer)) >= 0) {
                    if (output.size() + count > 1048576) { process.destroyForcibly(); break; }
                    output.write(buffer, 0, count);
                }
            } catch (IOException ignored) { }
        }, "quiet-output-readback");
        drain.setDaemon(true); drain.start();
        try {
            if (!process.waitFor(3, TimeUnit.SECONDS)) throw new IOException("Audio command timed out");
            drain.join(1000);
            if (drain.isAlive() || process.exitValue() != 0) throw new IOException("Audio command failed");
            return output.toString("UTF-8");
        } finally { if (process.isAlive()) process.destroyForcibly(); }
    }
}
