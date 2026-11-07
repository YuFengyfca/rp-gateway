package com.callagent.gateway.service;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.os.Build;
import android.os.Bundle;
import android.os.SystemClock;
import android.telecom.TelecomManager;
import androidx.test.platform.app.InstrumentationRegistry;
import org.junit.Test;
import static org.junit.Assert.*;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;

/** Runs against the installed target APK, including an unchanged baseline.
 * No Activity, call, message, permission change, or credential output. */
public final class ColdServiceStartTest {
    @Test public void testAuxiliaryIntentLoadsSavedConnection() throws Exception {
        Context context = InstrumentationRegistry.getInstrumentation().getTargetContext();
        TelecomManager telecom = context.getSystemService(TelecomManager.class);
        assertFalse("Existing phone call must be preserved", telecom.isInCall());
        assertEquals(context.getPackageName(), telecom.getDefaultDialerPackage());
        assertTrue(context.getSharedPreferences("gateway", 0).getBoolean("autoconnect", true));
        Bundle args = InstrumentationRegistry.getArguments();
        boolean expected = !"false".equals(args.getString("expectRegistration"));
        AtomicBoolean registered = new AtomicBoolean(false), stopped = new AtomicBoolean(false);
        AtomicInteger responses = new AtomicInteger();
        AtomicLong earliestOnline = new AtomicLong();
        BroadcastReceiver receiver = new BroadcastReceiver() {
            @Override public void onReceive(Context c, Intent intent) {
                responses.incrementAndGet();
                registered.set(intent.getBooleanExtra("registered", false) &&
                    intent.getLongExtra("online_since", 0) >= earliestOnline.get());
                if ("STOPPED".equals(intent.getStringExtra("state"))) stopped.set(true);
            }
        };
        IntentFilter filter = new IntentFilter(GatewayService.STATUS_ACTION);
        if (Build.VERSION.SDK_INT >= 33) context.registerReceiver(receiver, filter, Context.RECEIVER_NOT_EXPORTED);
        else context.registerReceiver(receiver, filter);
        try {
            // Positive control proves the receiver, saved credentials, network
            // and PCM privilege are functional before expecting any failure.
            context.startForegroundService(new Intent(context, GatewayService.class).setAction(GatewayService.ACTION_START));
            long warmDeadline = SystemClock.elapsedRealtime() + 35000;
            while (!registered.get() && SystemClock.elapsedRealtime() < warmDeadline) {
                context.startService(new Intent(context, GatewayService.class).setAction(GatewayService.ACTION_STATUS));
                SystemClock.sleep(200);
            }
            assertTrue("Normal START positive control failed", registered.get());
            // Stop only the owned service. A fresh Service instance receives
            // an empty report command, which promotes FGS but submits no SMS.
            boolean wasRunning = context.stopService(new Intent(context, GatewayService.class));
            long stopDeadline = SystemClock.elapsedRealtime() + 5000;
            while (wasRunning && !stopped.get() && SystemClock.elapsedRealtime() < stopDeadline) SystemClock.sleep(50);
            assertTrue("Owned service did not stop", !wasRunning || stopped.get());
            earliestOnline.set(System.currentTimeMillis()); registered.set(false);
            int precedingResponses = responses.get();
            long started = SystemClock.elapsedRealtime();
            context.startForegroundService(new Intent(context, GatewayService.class).setAction(GatewayService.ACTION_SMS_REPORT));
            long deadline = started + (expected ? 35000 : 15000);
            while (!registered.get() && SystemClock.elapsedRealtime() < deadline) {
                context.startService(new Intent(context, GatewayService.class).setAction(GatewayService.ACTION_STATUS));
                SystemClock.sleep(200);
            }
            Bundle result = new Bundle();
            result.putString("coldStartObserved", registered.get() ? "registered" : "unregistered");
            result.putLong("elapsedMs", SystemClock.elapsedRealtime() - started);
            InstrumentationRegistry.getInstrumentation().sendStatus(0, result);
            assertTrue("No current status responses", responses.get() > precedingResponses + 1);
            assertEquals("Auxiliary cold-start registration", expected, registered.get());
            if (expected) {
                stopped.set(false);
                context.startService(new Intent(context, GatewayService.class).setAction(GatewayService.ACTION_STOP));
                long stoppedDeadline = SystemClock.elapsedRealtime() + 5000;
                while (!stopped.get() && SystemClock.elapsedRealtime() < stoppedDeadline) SystemClock.sleep(50);
                assertTrue("Explicit stop must finish", stopped.get());
                assertTrue("Explicit stop must persist", context.getSharedPreferences("gateway",0).getBoolean(GatewayService.PREF_USER_STOPPED,false));
                registered.set(false);precedingResponses = responses.get();
                context.startForegroundService(new Intent(context, GatewayService.class).setAction(GatewayService.ACTION_SMS_REPORT));
                long quietDeadline = SystemClock.elapsedRealtime() + 13000;
                while (SystemClock.elapsedRealtime() < quietDeadline) {
                    context.startService(new Intent(context, GatewayService.class).setAction(GatewayService.ACTION_STATUS));
                    assertFalse("Auxiliary intent must not undo user stop", registered.get());
                    SystemClock.sleep(200);
                }
                assertTrue("Stopped-service current status required", responses.get() > precedingResponses + 1);
                context.startForegroundService(new Intent(context, GatewayService.class).setAction(GatewayService.ACTION_START));
                long resumeDeadline = SystemClock.elapsedRealtime() + 35000;
                while (!registered.get() && SystemClock.elapsedRealtime() < resumeDeadline) SystemClock.sleep(100);
                assertTrue("Explicit start must resume registration", registered.get());
                assertFalse("Explicit start clears manual stop", context.getSharedPreferences("gateway",0).getBoolean(GatewayService.PREF_USER_STOPPED,false));
                Bundle controls = new Bundle();controls.putBoolean("stopSurvivedAuxiliaryStart",true);controls.putBoolean("explicitResumeRegistered",true);
                InstrumentationRegistry.getInstrumentation().sendStatus(0, controls);
            }
        } finally {
            context.unregisterReceiver(receiver);
            // Restore normal service entry even after the unchanged baseline
            // demonstrates the failure; never leave the test as the owner.
            context.startForegroundService(new Intent(context, GatewayService.class).setAction(GatewayService.ACTION_START));
        }
    }
}
