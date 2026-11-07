package com.airsim.bridge;

import java.io.*;
import org.junit.Test;
import static org.junit.Assert.*;

public class BridgeAuthenticationTest {
    private static final String TOKEN = "a".repeat(64);
    @Test public void partialFrameSurvivesSocketTimeoutWithoutShiftingSamples() throws Exception {
        byte[] expected = new byte[320];
        for (int i = 0; i < expected.length; i++) expected[i] = (byte)i;
        InputStream fragmented = new ByteArrayInputStream(expected) {
            @Override public synchronized int read(byte[] b, int off, int len) {
                // ByteArrayInputStream cannot declare checked exceptions.
                return super.read(b, off, Math.min(len, 7));
            }
        };
        InputStream timed = new java.io.FilterInputStream(fragmented) {
            private boolean timeout;
            @Override public int read(byte[] b, int off, int len) throws IOException {
                timeout = !timeout;
                if (!timeout) throw new java.net.SocketTimeoutException("fragment pause");
                return in.read(b, off, len);
            }
        };
        byte[] actual = new byte[320];
        assertEquals(320, BridgeProtocol.readFrame(timed, actual));
        assertArrayEquals(expected, actual);
    }
    @Test public void truncatedFrameIsRejectedInsteadOfPlayedAsMisalignedPcm() throws Exception {
        try { BridgeProtocol.readFrame(new ByteArrayInputStream(new byte[319]), new byte[320]); fail(); }
        catch (IOException expected) { assertTrue(expected.getMessage().contains("Truncated")); }
        assertEquals(-1, BridgeProtocol.readFrame(new ByteArrayInputStream(new byte[0]), new byte[320]));
    }
    @Test public void authenticatedClientReceivesReady() throws Exception {
        ByteArrayOutputStream output = new ByteArrayOutputStream();
        BridgeProtocol.acceptHandshake(new ByteArrayInputStream(("AIRSIMPCM2 " + TOKEN + "\n").getBytes()), output, TOKEN);
        assertEquals("AIRSIMREADY", output.toString());
    }
    @Test public void wrongOrLegacyClientsReceiveNoReady() throws Exception {
        for (String hello : new String[]{"AIRSIMPCM1\n", "AIRSIMPCM2 " + "b".repeat(64) + "\n"}) {
            ByteArrayOutputStream output = new ByteArrayOutputStream();
            try { BridgeProtocol.acceptHandshake(new ByteArrayInputStream(hello.getBytes()), output, TOKEN); fail("Unauthenticated client accepted"); }
            catch (IOException expected) { assertEquals(0, output.size()); }
        }
    }
    @Test public void privilegedHelperRejectsNonlocalOrMissingOwner() {
        String[][] rejected = {
            {"--listen-host","0.0.0.0","--auth-token",TOKEN,"--owner-pid","100"},
            {"--listen-host","192.168.1.2","--auth-token",TOKEN,"--owner-pid","100"},
            {"--listen-host","127.0.0.1","--listen-port","7580","--auth-token",TOKEN,"--owner-pid","100"},
            {"--listen-host","127.0.0.1","--auth-token",TOKEN},
            {"--listen-host","127.0.0.1","--owner-pid","100"}
        };
        for (String[] argv : rejected) {
            try { BridgeArguments.parse(argv); fail("Invalid privileged helper config accepted"); }
            catch (IllegalArgumentException expected) {}
        }
    }
    @Test public void fixedLocalCapabilityConfigAccepted() {
        BridgeArguments a = BridgeArguments.parse(new String[]{"--listen-host","127.0.0.1","--auth-token",TOKEN,"--owner-pid","123"});
        assertEquals(7581, a.listenPort()); assertEquals(123, a.ownerPid()); assertEquals(TOKEN,a.authToken());
    }
}
