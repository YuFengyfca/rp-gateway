package com.callagent.gateway.rtp;

import org.junit.Test;
import static org.junit.Assert.*;
import java.io.IOException;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.SocketException;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.atomic.AtomicReference;

public class RtpSocketReservationTest {
    private static void assertOccupied(int port) throws Exception {
        try (DatagramSocket competitor = new DatagramSocket(null)) {
            competitor.setReuseAddress(true);
            try { competitor.bind(new InetSocketAddress(port)); fail("Exclusive port was shared"); }
            catch (SocketException expected) { }
        }
    }

    @Test public void advertisedPortRemainsExclusiveUntilItsOwnerCloses() throws Exception {
        try (RtpSocketReservation reservation = RtpSocketReservation.bind(0)) {
            int port = reservation.getPort();assertOccupied(port);
            try (DatagramSocket adopted = reservation.claim()) {
                assertEquals(port, adopted.getLocalPort());assertFalse(adopted.getReuseAddress());
                reservation.close(); // The old signalling owner cannot close the media owner's socket.
                assertFalse(adopted.isClosed());assertOccupied(port);
                try { reservation.claim(); fail("Claimed twice"); } catch (IOException expected) { }
            }
            try (RtpSocketReservation next = RtpSocketReservation.bind(port)) { assertEquals(port,next.getPort()); }
        }
    }

    @Test public void packetReceivedDuringSignallingSurvivesMediaHandoff() throws Exception {
        try (RtpSocketReservation reservation = RtpSocketReservation.bind(0);
             DatagramSocket sender = new DatagramSocket()) {
            byte[] known = {82,84,80,7};
            sender.send(new DatagramPacket(known,known.length,InetAddress.getByName("127.0.0.1"),reservation.getPort()));
            try (DatagramSocket adopted = reservation.claim()) {
                adopted.setSoTimeout(1000);
                DatagramPacket packet = new DatagramPacket(new byte[known.length],known.length);
                adopted.receive(packet);assertArrayEquals(known,packet.getData());
            }
        }
    }

    @Test public void cancelledUnclaimedReservationReleasesThePortAndRejectsLateClaim() throws Exception {
        RtpSocketReservation reservation = RtpSocketReservation.bind(0);int port=reservation.getPort();
        reservation.close();reservation.close();
        try { reservation.claim(); fail("Cancelled port claimed"); } catch (IOException expected) { }
        try (RtpSocketReservation next = RtpSocketReservation.bind(port)) { assertEquals(port,next.getPort()); }
    }

    @Test public void cancelAndClaimHaveExactlyOneSocketOwner() throws Exception {
        for (int index=0;index<50;index++) {
            RtpSocketReservation reservation=RtpSocketReservation.bind(0);int port=reservation.getPort();
            CountDownLatch start=new CountDownLatch(1);AtomicReference<DatagramSocket> adopted=new AtomicReference<>();
            AtomicReference<Throwable> failure=new AtomicReference<>();
            Thread claimant=new Thread(() -> {try {start.await();adopted.set(reservation.claim());}
                catch (IOException cancelled) { } catch(Throwable error) {failure.set(error);} });
            Thread canceller=new Thread(() -> {try {start.await();reservation.close();}
                catch(Throwable error) {failure.set(error);} });
            claimant.start();canceller.start();start.countDown();claimant.join(1000);canceller.join(1000);
            assertFalse(claimant.isAlive());assertFalse(canceller.isAlive());assertNull(failure.get());
            DatagramSocket media=adopted.get();
            if(media!=null) {assertFalse(media.isClosed());assertOccupied(port);media.close();}
            try(RtpSocketReservation next=RtpSocketReservation.bind(port)) {assertEquals(port,next.getPort());}
        }
    }
}
