// Host-only parser checks. No Android, calls, audio, or network access.
public final class VendorVoipProbeChecks {
    private static int checks;
    private static final String HEADER = "CallsManager: \n  mCalls: \n";
    private static final String END = "  mCallAudioManager:\n";

    private static String entry(String id, String state, String component) {
        return "    [" + id + ", " + state + ", " + component + ", tel:***, A, childs(0), has_parent(false), caps, props]\n";
    }

    private static void expect(String dump, String state) {
        String actual = VendorVoipProbe.currentCallState(dump);
        if (!actual.equals(state)) throw new AssertionError("state mismatch: " + actual + " expected " + state);
        if (VendorVoipProbe.singleActiveCall(dump) != state.equals("ACTIVE"))
            throw new AssertionError("ACTIVE gate mismatch");
        checks++;
    }

    public static void main(String[] args) throws Exception {
        String original = "e84f278411815bb9b7e7546a668cfe2ffb7a633a29768a897192c0d6ffaf4d41";
        String trial = "d3ed748fc754493d5d7b6736fa0ed6e749196a4cd66d78f7a00127553c02250b";
        if (!VendorVoipProbe.knownLibrary(original, false) || !VendorVoipProbe.knownLibrary(original, true)
                || !VendorVoipProbe.knownLibrary(trial, true) || VendorVoipProbe.knownLibrary(trial, false)
                || VendorVoipProbe.knownLibrary("unknown", true) || VendorVoipProbe.knownLibrary("unknown", false))
            throw new AssertionError("library identity and read-only boundary mismatch");
        checks += 6;
        String service = "com.android.phone/com.android.services.telephony.TelephonyConnectionService";
        String active = entry("TC@1", "ACTIVE", service);
        expect(HEADER + END, "IDLE");
        for (String state : new String[]{"NEW", "CONNECTING", "SELECT_PHONE_ACCOUNT", "DIALING", "RINGING", "ANSWERED", "ACTIVE", "HOLDING", "DISCONNECTED", "DISCONNECTING"})
            expect(HEADER + entry("TC@1", state, service) + END, state);
        expect(HEADER + entry("TC@1", "ACTIVE", "com.android.phone/.TelephonyConnectionService") + END, "ACTIVE");
        expect(HEADER + active + active + END, "MULTIPLE");
        expect(HEADER + active + entry("TC@2", "RINGING", service) + END, "MULTIPLE");
        expect(HEADER + END + "History:\n" + active, "IDLE");
        expect("History:\n" + active, "UNKNOWN");
        expect(HEADER + active, "UNKNOWN");
        expect(HEADER + active + "unfamiliar section:\n", "UNKNOWN");
        expect(HEADER + active + END + HEADER + END, "UNKNOWN");
        expect(HEADER + entry("TC@1", "MYSTERY", service) + END, "UNKNOWN");
        expect(HEADER + entry("TC@1", "ACTIVE", "other/ConnectionService") + END, "UNKNOWN");
        expect(HEADER + entry("VOIP@1", "ACTIVE", service) + END, "UNKNOWN");
        expect(HEADER + "    unexpected content\n" + END, "UNKNOWN");
        expect("  mCalls:\n" + active + END, "UNKNOWN");
        expect((HEADER + active + END).replace("\n", "\r\n"), "ACTIVE");
        String nonce = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
        String state = "{\"call_active_verified\":true}";
        String checked = VendorVoipProbe.completedCheckedWait(state, 1234, nonce);
        if (!checked.equals("{\"single_active_call\":true,\"audio_objects_created\":false,\"settings_written\":false,\"verified_elapsed_ms\":1234,\"attempt\":\"" + nonce + "\"}"))
            throw new AssertionError("checked wait schema mismatch");
        checks++;
        for (String bad : new String[]{null, "a", nonce.toUpperCase(), nonce + "0"}) {
            try { VendorVoipProbe.completedCheckedWait(state, 1234, bad); throw new AssertionError("bad nonce accepted"); }
            catch (IllegalArgumentException expected) { checks++; }
        }
        for (String bad : new String[]{null, "{}", "{\"call_active_verified\":false}", "{\"call_active_verified\":true"}) {
            try { VendorVoipProbe.completedCheckedWait(bad, 1234, nonce); throw new AssertionError("bad state accepted"); }
            catch (IllegalArgumentException expected) { checks++; }
        }
        try { VendorVoipProbe.completedCheckedWait(state, -1, nonce); throw new AssertionError("bad clock accepted"); }
        catch (IllegalArgumentException expected) { checks++; }
        long[] clock = {0}; int[] reads = {0};
        String result = VendorVoipProbe.awaitActive(200,
            () -> { clock[0] += 10000000L; return ++reads[0] == 3 ? state : "{\"call_active_verified\":false}"; },
            () -> clock[0], millis -> clock[0] += millis * 1000000L);
        if (!state.equals(result) || reads[0] != 3) throw new AssertionError("wait did not observe ACTIVE");
        checks++;
        clock[0] = 0;
        if (VendorVoipProbe.awaitActive(10, () -> { clock[0] = 10000000L; return state; },
                () -> clock[0], millis -> {}) != null) throw new AssertionError("late ACTIVE accepted");
        checks++;
        Thread.currentThread().interrupt();
        try { VendorVoipProbe.awaitActive(10, () -> state, () -> 0, millis -> {}); throw new AssertionError("interrupted wait accepted"); }
        catch (InterruptedException expected) { checks++; }
        finally { Thread.interrupted(); }
        System.out.println("{\"parser_checks_passed\":" + checks + ",\"device_io_performed\":false}");
    }
}
