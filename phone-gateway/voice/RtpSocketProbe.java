import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.SocketException;
import java.net.SocketTimeoutException;
import java.util.Arrays;

/** Loopback-only UDP ownership check. No SIP, GSM or audio APIs. */
public final class RtpSocketProbe {
    private static DatagramSocket bind(InetAddress address, int port, boolean reuse) throws Exception {
        DatagramSocket socket = new DatagramSocket(null);
        try {
            socket.setReuseAddress(reuse);
            socket.bind(new InetSocketAddress(address, port));
            socket.setSoTimeout(200);
            return socket;
        } catch (Exception error) {
            socket.close();
            throw error;
        }
    }

    public static void main(String[] args) throws Exception {
        InetAddress loopback = InetAddress.getByName("127.0.0.1");
        byte[] known = {82, 84, 80, 1};
        boolean duplicateBound = false, duplicateReceived = false, firstTimedOut = false;
        try (DatagramSocket first = bind(loopback, 0, true);
             DatagramSocket second = bind(loopback, first.getLocalPort(), true);
             DatagramSocket sender = bind(loopback, 0, false)) {
            duplicateBound = first.getLocalPort() == second.getLocalPort();
            sender.send(new DatagramPacket(known, known.length, loopback, first.getLocalPort()));
            DatagramPacket received = new DatagramPacket(new byte[32], 32);
            second.receive(received);
            duplicateReceived = received.getLength() == known.length &&
                Arrays.equals(Arrays.copyOf(received.getData(), received.getLength()), known);
            try { first.receive(new DatagramPacket(new byte[32], 32)); }
            catch (SocketTimeoutException expected) { firstTimedOut = true; }
        }
        boolean exclusiveRejected = false;
        int exclusivePort;
        try (DatagramSocket exclusive = bind(loopback, 0, false)) {
            exclusivePort = exclusive.getLocalPort();
            try (DatagramSocket ignored = bind(loopback, exclusivePort, true)) {
                throw new AssertionError("Exclusive port was shared");
            } catch (SocketException expected) { exclusiveRejected = true; }
        }
        boolean released;
        try (DatagramSocket rebound = bind(loopback, exclusivePort, false)) {
            released = rebound.getLocalPort() == exclusivePort;
        }
        if (!duplicateBound || !duplicateReceived || !firstTimedOut || !exclusiveRejected || !released)
            throw new AssertionError("UDP ownership check did not pass");
        System.out.println("{\"duplicateReuseBindAllowed\":" + duplicateBound +
            ",\"lastSocketReceivedKnownPacket\":" + duplicateReceived +
            ",\"firstSocketReceivedNothing\":" + firstTimedOut +
            ",\"exclusivePortRejectedSharing\":" + exclusiveRejected +
            ",\"closedPortReusable\":" + released +
            ",\"loopbackOnly\":true,\"cellularCalls\":0,\"audioOpened\":false}");
    }
}
