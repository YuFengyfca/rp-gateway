package com.callagent.gateway.rtp;

import android.content.Context;
import android.os.Binder;
import android.os.IBinder;
import android.os.Parcel;
import android.os.RemoteException;
import android.app.PendingIntent;
import android.telephony.SmsManager;
import android.util.Log;
import org.json.JSONObject;
import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

/** Shizuku owns this process. Only the owner package can use its fixed audio
 * and typed SMS operations; it exposes no arbitrary command or pathname. */
public final class TelephonyPcmUserService extends Binder {
    public static final String DESCRIPTOR = "com.callagent.gateway.TelephonyPcm.v1";
    private final String apk;
    private final int ownerUid;
    private final Context shellContext;
    private final java.io.File quietState;
    private String childOwner;
    private java.lang.Process child;
    private CountDownLatch listening;
    private String token;
    private IBinder clientLifetime;
    private IBinder.DeathRecipient clientDeath;

    public TelephonyPcmUserService(Context context) throws Exception {
        if (!"com.callagent.gateway".equals(context.getPackageName()))
            throw new SecurityException("Unexpected PCM service package");
        ownerUid = context.getPackageManager().getApplicationInfo(context.getPackageName(), 0).uid;
        shellContext = context.createPackageContext("com.android.shell", 0);
        apk = context.getApplicationInfo().sourceDir;
        quietState = new java.io.File(context.getFilesDir(), "telephony-quiet.properties");
        QuietOutputLease.system(quietState, java.util.UUID.randomUUID().toString()).recoverStale();
    }

    @Override protected boolean onTransact(int code, Parcel data, Parcel reply, int flags)
            throws RemoteException {
        if (code == IBinder.INTERFACE_TRANSACTION) {
            if (reply != null) reply.writeString(DESCRIPTOR);
            return true;
        }
        int caller = Binder.getCallingUid();
        if (code == 16777115 || code == 16777114) {
            if (caller != ownerUid && caller != 0 && caller != 2000 && caller != 1000)
                throw new SecurityException("PCM service owner required");
            stopChild();
            System.exit(0);
            return true;
        }
        if (caller != ownerUid) throw new SecurityException("PCM service owner required");
        data.enforceInterface(DESCRIPTOR);
        try {
            String result;
            if (code == 1) { attachClient(data.readStrongBinder()); result = ensureStarted(); }
            else if (code == 2) result = status();
            else if (code == 3) { stopChild(); result = "{\"alive\":false}"; }
            else if (code == 4) result = applySmsPolicy();
            else if (code == 5) result = sendOwnedSms(data);
            else return super.onTransact(code, data, reply, flags);
            reply.writeNoException();
            reply.writeString(result);
        } catch (Exception error) {
            if (code == 5) {
                StringBuilder frames = new StringBuilder(error.getClass().getSimpleName());
                for (StackTraceElement frame : error.getStackTrace()) {
                    if (frames.length() > 800) break;
                    frames.append(" ").append(frame.getClassName()).append(".").append(frame.getMethodName())
                            .append(":").append(frame.getLineNumber());
                }
                Log.w("GatewaySMS", frames.toString());
            }
            reply.writeException(new IllegalStateException("PCM service operation failed: "
                    + error.getClass().getSimpleName()));
        }
        return true;
    }

    private synchronized void attachClient(IBinder client) throws RemoteException {
        if (client == null) throw new SecurityException("PCM client lifecycle required");
        if (clientLifetime == client) return;
        if (clientLifetime != null && clientDeath != null)
            clientLifetime.unlinkToDeath(clientDeath, 0);
        clientLifetime = client;
        clientDeath = () -> {
            synchronized (TelephonyPcmUserService.this) {
                if (clientLifetime != client) return;
                stopChild();
            }
            System.exit(0);
        };
        client.linkToDeath(clientDeath, 0);
    }

    private synchronized String ensureStarted() throws Exception {
        if (child == null || !child.isAlive()) {
            byte[] random = new byte[32];
            new SecureRandom().nextBytes(random);
            StringBuilder hex = new StringBuilder(64);
            for (byte b : random) hex.append(String.format("%02x", b & 255));
            token = hex.toString();
            listening = new CountDownLatch(1);
            CountDownLatch ready = listening;
            ProcessBuilder builder = new ProcessBuilder("/system/bin/app_process", "/system/bin",
                    "com.airsim.bridge.PhoneAudioBridge", "--listen-host", "127.0.0.1",
                    "--listen-port", "7581", "--auth-token", token,
                    "--owner-pid", Integer.toString(android.os.Process.myPid()));
            childOwner = java.util.UUID.randomUUID().toString();
            String launchedOwner = childOwner;
            builder.environment().put("GATEWAY_QUIET_STATE", quietState.getAbsolutePath());
            builder.environment().put("GATEWAY_QUIET_OWNER", launchedOwner);
            builder.environment().put("CLASSPATH", apk);
            builder.redirectErrorStream(true);
            child = builder.start();
            java.lang.Process launched = child;
            Thread monitor = new Thread(() -> {
                try (BufferedReader reader = new BufferedReader(new InputStreamReader(
                        launched.getInputStream(), StandardCharsets.UTF_8))) {
                    String line;
                    while ((line = reader.readLine()) != null) {
                        // The helper emits only routing/counters/errors, never credentials or PCM.
                        if (line.contains("\"event\":\"bridge_listening\"")) ready.countDown();
                        Log.i("GatewayPCM", line);
                    }
                } catch (Exception error) {
                    Log.w("GatewayPCM", "PCM helper output ended");
                } finally {
                    try {
                        if (launched.waitFor(2, TimeUnit.SECONDS))
                            QuietOutputLease.system(quietState, launchedOwner).release();
                    } catch (Exception error) {
                        Log.e("GatewayPCM", "Helper-death output restoration unconfirmed");
                    }
                }
            }, "gateway-pcm-output");
            monitor.setDaemon(true);
            monitor.start();
        }
        if (!listening.await(2500, TimeUnit.MILLISECONDS) || !child.isAlive()) {
            stopChild();
            throw new IllegalStateException("PCM helper not listening");
        }
        return status();
    }

    private synchronized String status() throws Exception {
        boolean alive = child != null && child.isAlive() && listening.getCount() == 0;
        return new JSONObject().put("version", 1).put("alive", alive)
                .put("port", 7581).put("token", alive ? token : "").toString();
    }

    /**
     * Apply the gateway's SMS policy with the Shizuku shell identity.  The
     * command is fixed and takes no caller-provided text, so this helper is
     * not an arbitrary shell bridge.  It exists because this MI build does
     * not grant the app a Magisk `su` shell even after Shizuku authorization.
     */
    private String applySmsPolicy() throws Exception {
        String command = "settings put global sms_outgoing_check_interval_ms 1000; " +
                "settings put global sms_outgoing_check_max_count 1000000; " +
                "settings put global sms_short_code_confirmation 0; " +
                "pm grant cn.ppps.forwarder android.permission.SEND_SMS 2>/dev/null || true; " +
                "appops set --uid cn.ppps.forwarder SEND_SMS allow 2>/dev/null || true; " +
                "appops set --uid com.callagent.gateway SEND_SMS allow 2>/dev/null || " +
                "appops set com.callagent.gateway SEND_SMS allow 2>/dev/null; " +
                "printf 'interval='; settings get global sms_outgoing_check_interval_ms; " +
                "printf ' max='; settings get global sms_outgoing_check_max_count; " +
                "printf ' short='; settings get global sms_short_code_confirmation; " +
                "printf ' op='; appops get --uid com.callagent.gateway SEND_SMS 2>/dev/null || " +
                "appops get com.callagent.gateway SEND_SMS 2>/dev/null";
        Process process = new ProcessBuilder("/system/bin/sh", "-c", command)
                .redirectErrorStream(true).start();
        String output;
        try (BufferedReader reader = new BufferedReader(new InputStreamReader(
                process.getInputStream(), StandardCharsets.UTF_8))) {
            StringBuilder text = new StringBuilder();
            String line;
            while ((line = reader.readLine()) != null) text.append(line).append(' ');
            output = text.toString().trim();
        }
        if (!process.waitFor(5, TimeUnit.SECONDS)) {
            process.destroyForcibly();
            throw new IllegalStateException("SMS policy shell timeout");
        }
        return output;
    }

    /** Typed SMS dispatch for this already-authorized owner only. PendingIntent
     * callbacks retain their original app identity; no arbitrary shell command
     * or caller-selected attribution package crosses this boundary. */
    private String sendOwnedSms(Parcel data) throws Exception {
        int subscription = data.readInt();
        String recipient = data.readString();
        java.util.ArrayList<String> parts = data.createStringArrayList();
        java.util.ArrayList<PendingIntent> sent = data.createTypedArrayList(PendingIntent.CREATOR);
        java.util.ArrayList<PendingIntent> delivered = data.createTypedArrayList(PendingIntent.CREATOR);
        if (data.dataAvail() != 0 || subscription < 0 || recipient == null ||
                !recipient.matches("(?:10010|\\+[1-9][0-9]{6,14})") ||
                parts == null || parts.isEmpty() || parts.size() > 255 ||
                sent == null || delivered == null || sent.size() != parts.size() || delivered.size() != parts.size())
            throw new IllegalArgumentException("Invalid owned SMS request");
        int size = 0;
        for (String part : parts) {
            if (part == null || part.isEmpty() || part.indexOf(0) >= 0)
                throw new IllegalArgumentException("Invalid owned SMS content");
            size += part.getBytes(StandardCharsets.UTF_8).length;
        }
        if (size > 16384) throw new IllegalArgumentException("Owned SMS too large");
        for (PendingIntent callback : sent) checkSmsCallback(callback);
        for (PendingIntent callback : delivered) checkSmsCallback(callback);
        long identity = Binder.clearCallingIdentity();
        try {
            initializeTelephonyServices();
            SmsManager base = shellContext.getSystemService(SmsManager.class);
            if (base == null) throw new IllegalStateException("SMS service unavailable");
            SmsManager manager = base.createForSubscriptionId(subscription);
            if (manager.getSubscriptionId() != subscription)
                throw new IllegalStateException("SMS subscription mismatch");
            manager.sendMultipartTextMessage(recipient, null, parts, sent, delivered);
            return "{\"submitted\":true}";
        } finally { Binder.restoreCallingIdentity(identity); }
    }

    /** A Shizuku app_process does not run the normal application's framework
     * initializer. Android's SmsManager otherwise dereferences a null service
     * manager before making any modem request. Preserve an existing instance. */
    private static synchronized void initializeTelephonyServices() throws Exception {
        Class<?> initializer = Class.forName("android.telephony.TelephonyFrameworkInitializer");
        java.lang.reflect.Method get = initializer.getMethod("getTelephonyServiceManager");
        if (get.invoke(null) != null) return;
        Class<?> manager = Class.forName("android.os.TelephonyServiceManager");
        Object instance = manager.getDeclaredConstructor().newInstance();
        initializer.getMethod("setTelephonyServiceManager", manager).invoke(null, instance);
    }

    private void checkSmsCallback(PendingIntent callback) {
        if (callback == null || callback.getCreatorUid() != ownerUid ||
                !"com.callagent.gateway".equals(callback.getCreatorPackage()))
            throw new SecurityException("Owned SMS callback required");
    }

    private synchronized void stopChild() {
        java.lang.Process owned = child;
        String ownedId = childOwner;
        child = null;
        token = null;
        if (owned == null) return;
        owned.destroy();
        try {
            if (!owned.waitFor(2, TimeUnit.SECONDS)) {
                owned.destroyForcibly();
                if (!owned.waitFor(2, TimeUnit.SECONDS))
                    Log.e("GatewayPCM", "Owned PCM helper termination unconfirmed");
            }
            if (!owned.isAlive()) {
                try { QuietOutputLease.system(quietState, ownedId).release(); }
                catch (Exception error) { Log.e("GatewayPCM", "Owned output restoration unconfirmed"); }
            }
        } catch (InterruptedException error) { Thread.currentThread().interrupt(); }
    }
}
