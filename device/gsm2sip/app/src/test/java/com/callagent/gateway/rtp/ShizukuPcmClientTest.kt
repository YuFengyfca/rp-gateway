package com.callagent.gateway.rtp

import org.junit.Assert.*
import org.junit.Test
import java.net.ServerSocket
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.Executors

class ShizukuPcmClientTest {
    @Test fun fragmentedHandshakeAndFrameThenCancelBlockedRead() {
        ServerSocket(0).use { server ->
            val connected = CountDownLatch(1)
            val pool = Executors.newFixedThreadPool(2)
            val peer = pool.submit {
                server.accept().use { socket ->
                    assertEquals("AIRSIMPCM2 " + "a".repeat(64) + "\n", String(socket.getInputStream().readNBytes(76)))
                    for (b in "AIRSIMREADY".toByteArray()) socket.getOutputStream().write(b.toInt())
                    val frame = ByteArray(320) { (it % 127).toByte() }
                    socket.getOutputStream().write(frame, 0, 7)
                    socket.getOutputStream().write(frame, 7, 313)
                    assertArrayEquals(ByteArray(320) { 42 }, socket.getInputStream().readNBytes(320))
                    connected.countDown()
                    assertEquals(-1, socket.getInputStream().read())
                }
            }
            try {
                val client = ShizukuPcmClient("a".repeat(64), server.localPort)
                client.connect()
                assertArrayEquals(ByteArray(320) { (it % 127).toByte() }, client.readFrame())
                client.writeFrame(ByteArray(320) { 42 })
                assertTrue(connected.await(2, TimeUnit.SECONDS))
                val pending = pool.submit<Boolean> {
                    try { client.readFrame(); false } catch (_: Exception) { true }
                }
                client.close()
                assertTrue(pending.get(2, TimeUnit.SECONDS))
                peer.get(2, TimeUnit.SECONDS)
            } finally { pool.shutdownNow() }
        }
    }

    @Test fun rejectsWrongBridgeHandshake() {
        ServerSocket(0).use { server ->
            val pool = Executors.newSingleThreadExecutor()
            val peer = pool.submit { server.accept().use { s ->
                s.getInputStream().readNBytes(76)
                s.getOutputStream().write("WRONGBRIDGE".toByteArray())
            } }
            try {
                val client = ShizukuPcmClient("a".repeat(64), server.localPort)
                try { client.connect(); fail("Wrong bridge must fail closed") }
                catch (_: java.io.IOException) {} finally { client.close() }
                peer.get(2, TimeUnit.SECONDS)
            } finally { pool.shutdownNow() }
        }
    }

    @Test fun signedDownsampleDoesNotOverflowOrSwapEndian() {
        val input = ByteArray(640)
        for (i in 0 until 160) {
            input[i * 4] = 0xff.toByte(); input[i * 4 + 1] = 0x7f
            input[i * 4 + 2] = 0; input[i * 4 + 3] = 0x80.toByte()
        }
        assertArrayEquals(ByteArray(320), ShizukuPcmClient.downsample16k(input))
        input.fill(0xff.toByte())
        assertArrayEquals(ByteArray(320) { 0xff.toByte() }, ShizukuPcmClient.downsample16k(input))
    }
    @Test fun shortTailAndMultiPeriodPayloadStayOrdered() {
        val queue = Pcm8kFrameQueue()
        val first = ByteArray(640) { (it % 127).toByte() }
        queue.offer(first)
        assertArrayEquals(first.copyOfRange(0, 320), queue.nextFrame())
        assertArrayEquals(first.copyOfRange(320, 640), queue.nextFrame())
        queue.offer(ByteArray(160) { 3 })
        val tail = queue.nextFrame()
        assertArrayEquals(ByteArray(160) { 3 }, tail.copyOfRange(0, 160))
        assertArrayEquals(ByteArray(160), tail.copyOfRange(160, 320))
        assertArrayEquals(ByteArray(320), queue.nextFrame())
        assertEquals(160, ShizukuPcmClient.downsample16k(ByteArray(320)).size)
    }
    @Test fun frameQueueRejectsUnboundedBacklog() {
        val queue = Pcm8kFrameQueue()
        queue.offer(ByteArray(16384))
        try { queue.offer(ByteArray(2)); fail("Backlog must be bounded") }
        catch (_: java.io.IOException) {}
    }

}
