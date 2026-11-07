package com.callagent.gateway.ipcchecks;

import android.app.Activity;
import android.app.Instrumentation;
import android.os.Bundle;
import java.nio.file.Files;
import java.nio.file.Paths;

/** Isolated test entry; requests no audio, phone, or root permission itself. */
public final class NativePcmPipeInstrumentation extends Instrumentation {
    private Bundle arguments;
    @Override public void onCreate(Bundle args) { arguments = args; start(); }
    @Override public void onStart() {
        Bundle result = new Bundle();
        int status = Activity.RESULT_CANCELED;
        try {
            result.putInt("uid", android.os.Process.myUid());
            result.putString("selinux", new String(Files.readAllBytes(Paths.get("/proc/self/attr/current")), "US-ASCII").trim());
            String attempt = arguments.getString("attempt");
            if (attempt == null || !attempt.matches("[a-f0-9]{32}"))
                throw new IllegalArgumentException("Fresh fixture nonce required");
            String files = "/data/user/0/com.callagent.gateway/files";
            String stem = files + "/ipc-check-" + attempt;
            Class.forName("NativePcmPipeChecks").getMethod("main", String[].class).invoke(null,
                (Object)new String[] { files, stem + ".apk", stem + ".opt", "ipc-only-sha256-fixture" });
            result.putBoolean("ipc_fixture_completed", true);
            result.putBoolean("audio_proven", false);
            status = Activity.RESULT_OK;
        } catch (Throwable error) {
            while (error.getCause() != null) error = error.getCause();
            result.putString("failure", error.getClass().getName() + ": " + error.getMessage());
        } finally { finish(status, result); }
    }
}
