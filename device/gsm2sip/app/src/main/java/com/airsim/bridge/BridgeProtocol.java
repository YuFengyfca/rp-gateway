package com.airsim.bridge;

import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.net.SocketTimeoutException;

/** Local authenticated extension of AirSIM PCM. No fallback to v1. */
final class BridgeProtocol {
    static final int FRAME_BYTES = 320;
    static final byte[] SERVER_READY = "AIRSIMREADY".getBytes(StandardCharsets.US_ASCII);
    private BridgeProtocol() {}
    static int readFrame(InputStream input, byte[] frame) throws IOException {
        int offset = 0;
        long deadline = System.nanoTime() + 2_500_000_000L;
        while (offset < frame.length) {
            if (System.nanoTime() >= deadline)
                throw new IOException("Incomplete PCM frame deadline");
            int count;
            try { count = input.read(frame, offset, frame.length - offset); }
            catch (SocketTimeoutException timeout) {
                // An idle read may be polled by the caller. Once a prefix has
                // arrived, retain it across socket timeouts to preserve PCM
                // sample alignment; a stalled partial frame ends the session.
                if (offset == 0) throw timeout;
                continue;
            }
            if (count < 0) {
                if (offset == 0) return -1;
                throw new IOException("Truncated PCM frame");
            }
            offset += count;
        }
        return offset;
    }
    static void acceptHandshake(InputStream input, OutputStream output, String token) throws IOException {
        byte[] expected = ("AIRSIMPCM2 " + token + "\n").getBytes(StandardCharsets.US_ASCII);
        byte[] received = new byte[expected.length];
        int offset = 0;
        while (offset < received.length) {
            int n = input.read(received, offset, received.length - offset);
            if (n < 0) throw new IOException("Incomplete authenticated PCM handshake");
            offset += n;
        }
        if (!MessageDigest.isEqual(expected, received)) throw new IOException("PCM authentication rejected");
        output.write(SERVER_READY);
        output.flush();
    }
}
