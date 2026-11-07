// Diagnostic only: original-HAL, single DIALING call; no audio or call control.
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.LinkOption;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.nio.file.StandardCopyOption;
import java.nio.file.StandardOpenOption;

public final class PreparingCallProbe {
    static boolean dialing(String dump, int aggregate, int mode) {
        return VendorVoipProbe.currentCallState(dump).equals("DIALING") && aggregate == 2 && mode == 2;
    }
    static String result(String state, int aggregate, int mode, long began, long ended, String attempt) {
        if (!attempt.matches("[0-9a-f]{32}") || began < 0 || ended < began ||
                !state.matches("IDLE|NEW|CONNECTING|SELECT_PHONE_ACCOUNT|DIALING|RINGING|ANSWERED|ACTIVE|HOLDING|DISCONNECTED|DISCONNECTING|MULTIPLE|UNKNOWN"))
            throw new IllegalArgumentException("invalid_snapshot");
        boolean verified=state.equals("DIALING") && aggregate==2 && mode==2;
        return "{\"preparing_call_verified\":"+verified+",\"phase\":\""+state+
            "\",\"original_hal_verified\":true,\"began_elapsed_ms\":"+began+
            ",\"checked_elapsed_ms\":"+ended+",\"attempt\":\""+attempt+"\"}";
    }
    private static Object field(String name) throws Exception {
        Field field=VendorVoipProbe.class.getDeclaredField(name);field.setAccessible(true);return field.get(null);
    }
    private static long now() throws Exception {
        return (Long)Class.forName("android.os.SystemClock").getMethod("elapsedRealtime").invoke(null);
    }
    private static String snapshot(String attempt) throws Exception {
        long began=now();
        Method dump=VendorVoipProbe.class.getDeclaredMethod("dumpService",String.class);dump.setAccessible(true);
        String state=VendorVoipProbe.currentCallState((String)dump.invoke(null,"telecom"));
        Object phone=field("phone"),audio=field("audio");
        int aggregate=(Integer)phone.getClass().getMethod("getCallState").invoke(phone);
        int mode=(Integer)audio.getClass().getMethod("getMode").invoke(audio);
        return result(state,aggregate,mode,began,now(),attempt);
    }
    public static void main(String[] args) {
        try {
            if(args.length!=2 || !args[1].matches("[0-9a-f]{32}") ||
                    !(args[0].equals("--check-now") || args[0].equals("--await-request")))throw new IllegalArgumentException();
            // Reuse the reviewed setup's model/UID/original-HAL gates. Build
            // evidence pins that source; neither production jar is replaced.
            Method setup=VendorVoipProbe.class.getDeclaredMethod("setup",boolean.class);setup.setAccessible(true);setup.invoke(null,false);
            if(args[0].equals("--check-now")){System.out.println(snapshot(args[1]));return;}
            Path directory=Paths.get("/data/local/tmp/original-sim-native-voice/"+args[1]);
            if(!Files.isDirectory(directory,LinkOption.NOFOLLOW_LINKS))throw new IllegalStateException("missing_stage");
            Path request=directory.resolve("early-check-request");
            Path stop=Paths.get("/data/user/0/com.callagent.gateway/files/native-call-assets/"+args[1]+"/stop");
            long began=now();
            while(!Files.exists(request,LinkOption.NOFOLLOW_LINKS)) {
                long age=now()-began;
                if(age<0)throw new IllegalStateException("clock_reversed");
                if(age>=65000 || Files.exists(stop,LinkOption.NOFOLLOW_LINKS) ||
                        Files.exists(directory.resolve("early-stop"),LinkOption.NOFOLLOW_LINKS))return;
                Thread.sleep(10);
            }
            if(!new String(Files.readAllBytes(request),StandardCharsets.US_ASCII).equals(args[1]+"\n"))throw new IllegalStateException("wrong_request");
            String value=snapshot(args[1]);Path temporary=directory.resolve("early-call-state.tmp"),target=directory.resolve("early-call-state.json");
            if(Files.exists(target,LinkOption.NOFOLLOW_LINKS))throw new IllegalStateException("duplicate_result");
            Files.write(temporary,(value+"\n").getBytes(StandardCharsets.US_ASCII),StandardOpenOption.CREATE_NEW,StandardOpenOption.WRITE);
            Files.move(temporary,target,StandardCopyOption.ATOMIC_MOVE);
            System.out.println(value);
        } catch(Throwable error) {
            System.err.println("{\"preparing_probe_failed\":true,\"audio_opened\":false}");System.exit(3);
        }
    }
}
