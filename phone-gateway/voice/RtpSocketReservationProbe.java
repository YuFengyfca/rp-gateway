import com.callagent.gateway.rtp.RtpSocketReservation;
import java.io.IOException;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.SocketException;
import java.util.Arrays;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.atomic.AtomicReference;

/** Exercises the production lease class on Android. Loopback only, no SIP/audio. */
public final class RtpSocketReservationProbe {
    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
    private static void exclusive(int port) throws Exception {
        try (DatagramSocket other = new DatagramSocket(null)) {
            other.setReuseAddress(true);
            try { other.bind(new InetSocketAddress(port)); }
            catch (SocketException expected) { return; }
            throw new AssertionError("Exclusive lease was shared");
        }
    }
    public static void main(String[] args) throws Exception {
        if(args.length==2) {
            int port=Integer.parseInt(args[1]);check(port>=1024&&port<=65535,"Invalid observed port");
            if(args[0].equals("occupied"))exclusive(port);
            else if(args[0].equals("available"))try(RtpSocketReservation lease=RtpSocketReservation.bind(port)){check(lease.getPort()==port,"Unexpected port");}
            else throw new IllegalArgumentException("Unknown probe mode");
            System.out.println("{\"mode\":\""+args[0]+"\",\"verified\":true,\"cellularCalls\":0,\"audioOpened\":false}");
            return;
        }
        byte[] known = {82,84,80,9};
        try (RtpSocketReservation lease = RtpSocketReservation.bind(0);
             DatagramSocket sender = new DatagramSocket()) {
            int port=lease.getPort();exclusive(port);
            sender.send(new DatagramPacket(known,known.length,InetAddress.getByName("127.0.0.1"),port));
            try (DatagramSocket media=lease.claim()) {
                check(media.getLocalPort()==port&&!media.getReuseAddress(),"Port identity changed");
                lease.close();check(!media.isClosed(),"Signalling closed media ownership");exclusive(port);
                media.setSoTimeout(1000);DatagramPacket packet=new DatagramPacket(new byte[32],32);media.receive(packet);
                check(Arrays.equals(known,Arrays.copyOf(packet.getData(),packet.getLength())),"Early packet lost");
                try { lease.claim();throw new AssertionError("Double claim"); } catch(IOException expected) { }
            }
            try(RtpSocketReservation next=RtpSocketReservation.bind(port)){check(next.getPort()==port,"Port leaked");}
        }
        RtpSocketReservation cancelled=RtpSocketReservation.bind(0);int cancelledPort=cancelled.getPort();cancelled.close();cancelled.close();
        try { cancelled.claim();throw new AssertionError("Late claim accepted"); } catch(IOException expected) { }
        try(RtpSocketReservation next=RtpSocketReservation.bind(cancelledPort)){check(next.getPort()==cancelledPort,"Cancel leaked port");}
        for(int i=0;i<50;i++) {
            RtpSocketReservation lease=RtpSocketReservation.bind(0);int port=lease.getPort();
            CountDownLatch start=new CountDownLatch(1);AtomicReference<DatagramSocket> adopted=new AtomicReference<>();AtomicReference<Throwable> failure=new AtomicReference<>();
            Thread claim=new Thread(()->{try{start.await();adopted.set(lease.claim());}catch(IOException expected){}catch(Throwable error){failure.set(error);}});
            Thread cancel=new Thread(()->{try{start.await();lease.close();}catch(Throwable error){failure.set(error);}});
            claim.start();cancel.start();start.countDown();claim.join(1000);cancel.join(1000);
            check(!claim.isAlive()&&!cancel.isAlive()&&failure.get()==null,"Race did not terminate");
            DatagramSocket media=adopted.get();if(media!=null){check(!media.isClosed(),"Both owners closed");exclusive(port);media.close();}
            try(RtpSocketReservation next=RtpSocketReservation.bind(port)){check(next.getPort()==port,"Race leaked port");}
        }
        System.out.println("{\"productionLeaseClass\":true,\"exclusiveBeforeAndAfterHandoff\":true,\"queuedEarlyPacketPreserved\":true,\"signallingCannotCloseMediaOwner\":true,\"doubleAndLateClaimRejected\":true,\"cancelClaimRaceRounds\":50,\"allPortsReleased\":true,\"loopbackOnly\":true,\"cellularCalls\":0,\"audioOpened\":false}");
    }
}
