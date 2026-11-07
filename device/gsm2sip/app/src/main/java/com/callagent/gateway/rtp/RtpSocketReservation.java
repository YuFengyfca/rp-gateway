package com.callagent.gateway.rtp;

import java.io.IOException;
import java.net.BindException;
import java.net.DatagramSocket;
import java.net.InetSocketAddress;
import java.util.concurrent.ThreadLocalRandom;

/** Holds an exclusive advertised UDP port until one media session claims it. */
public final class RtpSocketReservation implements AutoCloseable {
    private DatagramSocket socket;
    private final int port;

    private RtpSocketReservation(DatagramSocket socket) {
        this.socket = socket;
        this.port = socket.getLocalPort();
    }

    public static RtpSocketReservation bind(int port) throws IOException {
        if (port < 0 || port > 65535) throw new IllegalArgumentException("Invalid RTP port");
        DatagramSocket socket = new DatagramSocket(null);
        try {
            socket.setReuseAddress(false);
            socket.setReceiveBufferSize(262144);
            socket.setSoTimeout(100);
            socket.bind(new InetSocketAddress(port));
            return new RtpSocketReservation(socket);
        } catch (IOException | RuntimeException error) {
            socket.close();
            throw error;
        }
    }

    public static RtpSocketReservation reserve(int minimum, int maximum) throws IOException {
        if (minimum < 2 || maximum > 65535 || minimum % 2 != 0 || maximum <= minimum)
            throw new IllegalArgumentException("Invalid RTP range");
        int count = (maximum - minimum) / 2;
        int start = ThreadLocalRandom.current().nextInt(count);
        for (int index = 0; index < count; index++) {
            try { return bind(minimum + ((start + index) % count) * 2); }
            catch (BindException occupied) { /* Try another even RTP port. */ }
        }
        throw new BindException("No exclusive RTP port available");
    }

    public int getPort() { return port; }

    /** Claim and close are mutually exclusive; a claimed socket has a new owner. */
    public synchronized DatagramSocket claim() throws IOException {
        if (socket == null || socket.isClosed()) throw new IOException("RTP reservation unavailable");
        DatagramSocket result = socket;
        socket = null;
        return result;
    }

    @Override public synchronized void close() {
        if (socket != null) { socket.close(); socket = null; }
    }
}
