package com.callagent.gateway.gsm;

import android.content.Context;
import android.os.Build;
import android.os.Looper;
import android.os.SystemClock;
import android.telecom.PhoneAccount;
import android.telecom.PhoneAccountHandle;
import android.telecom.TelecomManager;
import android.telephony.SubscriptionInfo;
import android.telephony.SubscriptionManager;
import android.telephony.TelephonyManager;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Map;
import java.util.TreeMap;

/** Read-only Android 10 account mapping. Never reads line numbers or changes SIM settings. */
public final class SimSlotAccountProbe {
    public static String fingerprint(PhoneAccountHandle account) throws Exception {
        String identity=account.getComponentName().flattenToString()+"\n"+account.getId()+"\n"+account.getUserHandle();
        byte[] digest=MessageDigest.getInstance("SHA-256").digest(identity.getBytes(StandardCharsets.UTF_8));
        StringBuilder hex=new StringBuilder();for(byte value:digest)hex.append(String.format(java.util.Locale.ROOT,"%02x",value&255));return hex.toString();
    }
    public static void main(String[] args) {
        String stage="guard";
        try {
            if(args.length!=1 || !args[0].equals("--read-only") || android.os.Process.myUid()!=0 ||
                    !Build.MODEL.equals("TYH211U") || Build.VERSION.SDK_INT!=29)throw new SecurityException();
            stage="context";if(Looper.getMainLooper()==null)Looper.prepareMainLooper();
            Object thread=Class.forName("android.app.ActivityThread").getMethod("systemMain").invoke(null);
            Context context=(Context)thread.getClass().getMethod("getSystemContext").invoke(thread);
            TelecomManager telecom=context.getSystemService(TelecomManager.class);
            TelephonyManager phone=context.getSystemService(TelephonyManager.class);
            SubscriptionManager subscriptions=context.getSystemService(SubscriptionManager.class);
            Map<Integer,String> slots=new TreeMap<>();
            stage="accounts";for(PhoneAccountHandle account:telecom.getCallCapablePhoneAccounts()) {
                PhoneAccount info=telecom.getPhoneAccount(account);
                if(info==null || !info.hasCapabilities(PhoneAccount.CAPABILITY_SIM_SUBSCRIPTION))continue;
                stage="scoped-manager";TelephonyManager scoped=phone.createForPhoneAccountHandle(account);
                if(scoped==null)throw new IllegalStateException();
                // Android 10's public account-scoped manager exists, but the
                // subscription accessor is hidden. Read it only in this root process.
                stage="subscription-accessor";java.lang.reflect.Method accessor=TelephonyManager.class.getDeclaredMethod("getSubId");accessor.setAccessible(true);int sub=(Integer)accessor.invoke(scoped);
                stage="subscription-info";SubscriptionInfo subscription=subscriptions.getActiveSubscriptionInfo(sub);
                if(subscription==null)throw new IllegalStateException();
                stage="slot";int slot=subscription.getSimSlotIndex()+1;
                if(slot<1 || slot>2 || slots.put(slot,fingerprint(account))!=null)throw new IllegalStateException();
            }
            stage="result";if(slots.isEmpty())throw new IllegalStateException();
            System.out.println("SIM-SLOTS-1 "+SystemClock.elapsedRealtime());
            for(Map.Entry<Integer,String> entry:slots.entrySet())System.out.println(entry.getKey()+":"+entry.getValue());
        } catch(Throwable error) {System.err.println("SIM_SLOT_MAPPING_UNAVAILABLE "+stage+" "+error.getClass().getSimpleName());System.exit(3);}
    }
}
