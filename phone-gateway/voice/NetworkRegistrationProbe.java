// Fixed-device telephony inspection and compare-and-set26<->9 network trial.
// No dialling, audio, SIM identities or AT writes. Caller supplies recovery ownership.
// Android10 implementation reference:
// https://android.googlesource.com/platform/frameworks/base/+/refs/heads/android10-release/telephony/java/android/telephony/TelephonyManager.java
import java.lang.reflect.Method;
import java.util.List;

public final class NetworkRegistrationProbe {
    private static Object invoke(Object object, String name) throws Exception {
        return object.getClass().getMethod(name).invoke(object);
    }

    // Vendor builds may omit these hidden Android10 methods. Preserve null
    // for an unreadable method; Android itself may also return false for an
    // unavailable/unknown capability. Neither value proves call reachability.
    private static String optionalRead(Object object, String name, Class<?> expected) {
        try {
            Object value = invoke(object, name);
            return expected.isInstance(value) ? value.toString() : "null";
        } catch (Exception unavailable) {
            return "null";
        }
    }

    public static void main(String[] args) throws Exception {
        boolean readOnly = args.length == 1 && args[0].equals("--read-only");
        boolean change = args.length == 3 && args[0].equals("--compare-set-mode") &&
            ((args[1].equals("26") && args[2].equals("9")) ||
             (args[1].equals("9") && args[2].equals("26")));
        if (!readOnly && !change) throw new IllegalArgumentException("Unsupported network operation");
        if ((Integer) Class.forName("android.os.Process").getMethod("myUid").invoke(null) != 0)
            throw new SecurityException("Root required for privileged telephony reads");
        Class<?> build = Class.forName("android.os.Build");
        if (!"TYH211U".equals(build.getField("MODEL").get(null)) ||
            (Integer) Class.forName("android.os.Build$VERSION").getField("SDK_INT").get(null) != 29)
            throw new SecurityException("Unexpected device");
        Class<?> looper = Class.forName("android.os.Looper");
        if (looper.getMethod("getMainLooper").invoke(null) == null)
            looper.getMethod("prepareMainLooper").invoke(null);
        Object thread = Class.forName("android.app.ActivityThread").getMethod("systemMain").invoke(null);
        Object context = invoke(thread, "getSystemContext");
        Method service = Class.forName("android.content.Context").getMethod("getSystemService", String.class);
        Object subscriptions = service.invoke(context, "telephony_subscription_service");
        List<?> active = (List<?>) invoke(subscriptions, "getActiveSubscriptionInfoList");
        if (active == null || active.size() != 1) throw new IllegalStateException("Single active SIM required");
        Object info = active.get(0);
        int id = (Integer) invoke(info, "getSubscriptionId");
        int slot = (Integer) invoke(info, "getSimSlotIndex");
        if (id < 0 || slot != 0) throw new IllegalStateException("Unexpected active slot");
        Object phone = service.invoke(context, "phone");
        Class<?> type = Class.forName("android.telephony.TelephonyManager");
        int mode = (Integer) type.getMethod("getPreferredNetworkType", int.class).invoke(phone, id);
        Object scoped = type.getMethod("createForSubscriptionId", int.class).invoke(phone, id);
        boolean ims = (Boolean) type.getMethod("isImsRegistered").invoke(scoped);
        int calls = (Integer) type.getMethod("getCallState").invoke(scoped);
        if (change) {
            if (calls != 0 || mode != Integer.parseInt(args[1]))
                throw new IllegalStateException("Busy phone or mode changed by another owner");
            Object audio = service.invoke(context, "audio");
            if ((Integer) invoke(audio, "getMode") != 0)
                throw new IllegalStateException("Audio mode not idle");
            if (type.getField("NETWORK_MODE_NR_LTE_GSM_WCDMA").getInt(null) != 26 ||
                type.getField("NETWORK_MODE_LTE_GSM_WCDMA").getInt(null) != 9)
                throw new IllegalStateException("Vendor mode constants differ");
            if (!(Boolean) type.getMethod("setPreferredNetworkType", int.class, int.class)
                    .invoke(phone, id, Integer.parseInt(args[2])))
                throw new IllegalStateException("Modem rejected network change");
            mode = (Integer) type.getMethod("getPreferredNetworkType", int.class).invoke(phone, id);
            if (mode != Integer.parseInt(args[2])) throw new IllegalStateException("Mode readback differs");
            ims = (Boolean) type.getMethod("isImsRegistered").invoke(scoped);
            calls = (Integer) type.getMethod("getCallState").invoke(scoped);
        }
        String volte = optionalRead(scoped, "isVolteAvailable", Boolean.class);
        String wifiCalling = optionalRead(scoped, "isWifiCallingAvailable", Boolean.class);
        String registrationTechnology = optionalRead(scoped, "getImsRegTechnologyForMmTel", Integer.class);
        System.out.println("{\"activeSimCount\":1,\"slot\":" + slot + ",\"subscriptionId\":" + id +
            ",\"preferredNetworkMode\":" + mode + ",\"imsRegistered\":" + ims +
            ",\"volteAvailable\":" + volte + ",\"wifiCallingAvailable\":" + wifiCalling +
            ",\"imsMmTelRegistrationTechnology\":" + registrationTechnology +
            ",\"aggregateCallState\":" + calls + ",\"networkModeChanged\":" + change +
            ",\"settingsProviderWritten\":false,\"callsPlaced\":0}");
    }
}
