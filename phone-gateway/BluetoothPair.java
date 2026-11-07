// Directed pairing or service query on the owned, rooted Android phone.
// Uses normal OS flows; never confirms a passkey, scans nearby devices or starts audio.
import java.lang.reflect.InvocationTargetException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;

public final class BluetoothPair {
    private BluetoothPair() { }

    static Object call(Object target, String method) throws Exception {
        return target.getClass().getMethod(method).invoke(target);
    }

    static String error(Throwable value) {
        while (value instanceof InvocationTargetException && value.getCause() != null)
            value = value.getCause();
        String name = value.getClass().getSimpleName();
        return name.matches("[A-Za-z0-9_]{1,80}") ? name : "UnknownError";
    }

    static String target(String path) throws Exception {
        Object stat = Class.forName("android.system.Os").getMethod("lstat", String.class)
            .invoke(null, path);
        int mode = stat.getClass().getField("st_mode").getInt(stat);
        int owner = stat.getClass().getField("st_uid").getInt(stat);
        long size = stat.getClass().getField("st_size").getLong(stat);
        if ((mode & 0170000) != 0100000 || (mode & 0077) != 0 || owner != 0
                || size < 17 || size > 32) throw new SecurityException();
        String address = new String(Files.readAllBytes(Paths.get(path)), StandardCharsets.US_ASCII).trim();
        if (!address.matches("(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}"))
            throw new IllegalArgumentException();
        return address;
    }

    public static void main(String[] args) {
        int exit = 2;
        try {
            boolean request = args.length == 2 && args[0].equals("--request");
            boolean refresh = args.length == 2 && args[0].equals("--refresh-sdp");
            if (args.length != 2 || (!request && !refresh && !args[0].equals("--status")))
                throw new IllegalArgumentException();
            int uid = (Integer) Class.forName("android.os.Process").getMethod("myUid").invoke(null);
            if (uid != 0) throw new SecurityException();
            String address = target(args[1]);
            Class<?> looper = Class.forName("android.os.Looper");
            if (looper.getMethod("getMainLooper").invoke(null) == null)
                looper.getMethod("prepareMainLooper").invoke(null);
            Object thread = Class.forName("android.app.ActivityThread").getMethod("systemMain").invoke(null);
            Object context = call(thread, "getSystemContext");
            Object phone = Class.forName("android.content.Context")
                .getMethod("getSystemService", String.class).invoke(context, "phone");
            int callState = (Integer) call(phone, "getCallState");
            Class<?> adapterType = Class.forName("android.bluetooth.BluetoothAdapter");
            Object adapter = adapterType.getMethod("getDefaultAdapter").invoke(null);
            if (adapter == null || !(Boolean) call(adapter, "isEnabled"))
                throw new IllegalStateException();
            Object device = adapterType.getMethod("getRemoteDevice", String.class).invoke(adapter, address);
            int before = (Integer) call(device, "getBondState");
            boolean handsfree = false;
            boolean headset = false;
            boolean gateway = false;
            Object[] uuids = (Object[]) call(device, "getUuids");
            if (uuids != null) for (Object uuid : uuids) {
                String value = call(uuid, "getUuid").toString();
                handsfree |= value.equalsIgnoreCase("0000111e-0000-1000-8000-00805f9b34fb");
                headset |= value.equalsIgnoreCase("00001108-0000-1000-8000-00805f9b34fb");
                gateway |= value.equalsIgnoreCase("0000111f-0000-1000-8000-00805f9b34fb");
            }
            boolean requested = false;
            boolean queried = false;
            String status;
            if (refresh) {
                if (callState != 0) status = "phone_not_idle";
                else if (before != 12) status = "pairing_required";
                else {
                    queried = (Boolean) call(device, "fetchUuidsWithSdp");
                    status = queried ? "service_query_requested" : "service_query_rejected";
                }
            }
            else if (!request) status = "bond_status";
            else if (callState != 0) status = "phone_not_idle";
            else if (before == 12) status = "already_bonded";
            else if (before == 11) status = "existing_pairing_preserved";
            else if (before != 10) status = "unknown_bond_state";
            else {
                requested = (Boolean) call(device, "createBond");
                status = requested ? "pairing_requested" : "pairing_request_rejected";
            }
            int after = (Integer) call(device, "getBondState");
            System.out.println("{\"status\":\"" + status + "\",\"call_state\":" + callState
                + ",\"bond_state_before\":" + before + ",\"bond_state_after\":" + after
                + ",\"pairing_request_accepted\":" + requested
                + ",\"explicit_service_query_requested\":" + queried
                + ",\"cached_remote_handsfree_advertised\":" + handsfree
                + ",\"cached_remote_headset_advertised\":" + headset
                + ",\"cached_remote_gateway_advertised\":" + gateway
                + ",\"numeric_confirmation_performed\":false,\"device_inquiry_started\":false"
                + ",\"calls_placed\":0,\"audio_io_started\":false}");
            exit = refresh ? (queried ? 0 : 3)
                : ((!request || requested || status.equals("already_bonded")
                    || status.equals("existing_pairing_preserved")) ? 0 : 3);
        } catch (Throwable value) {
            System.out.println("{\"status\":\"error\",\"error\":\"" + error(value)
                + "\",\"calls_placed\":0,\"audio_io_started\":false}");
        } finally {
            System.out.flush();
            System.exit(exit);
        }
    }
}
