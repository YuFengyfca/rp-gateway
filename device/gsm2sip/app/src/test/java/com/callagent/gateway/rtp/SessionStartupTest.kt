package com.callagent.gateway.rtp

import org.junit.Assert.*
import org.junit.Test
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

class SessionStartupTest {
    @Test fun cancelledBeforeStartCannotAcquireALateTransport() {
        val startup = SessionStartup()
        val reservation = RtpSocketReservation.bind(0)
        var socket: java.net.DatagramSocket? = null
        assertTrue(startup.prepare { socket = reservation.claim() })
        assertTrue(startup.cancel { socket?.close() })
        assertFalse(startup.prepare { fail("Late transport attached") })
        startup.initialize({ fail("Cancelled session started") }) { fail("Cancelled audio opened") }
        assertTrue(requireNotNull(socket).isClosed)
        RtpSocketReservation.bind(reservation.port).close()
        val running = SessionStartup()
        running.initialize({}) {}
        assertFalse(running.prepare { fail("Transport replaced after initialization") })
    }
    @Test fun metadataBorrowCannotOutliveCancellationOrOwnershipTransfer() {
        class Resource : AutoCloseable { override fun close() {} }
        val gate=PreparedResource { Resource() }
        assertNull(gate.useIfAvailable { "unstarted" })
        gate.start();assertTrue(gate.awaitAvailable(1000))
        assertEquals("metadata",gate.useIfAvailable { "metadata" })
        val owned=gate.acquire();assertNull(gate.useIfAvailable { "claimed" });owned.close()
        val cancelled=PreparedResource { Resource() };cancelled.start();assertTrue(cancelled.awaitAvailable(1000));cancelled.cancelUnclaimed()
        assertNull(cancelled.useIfAvailable { "closed" });assertTrue(cancelled.awaitCancelledRelease(1000))
    }

    @Test fun forwardingConfirmationIsSeparateFromCreatingWorkers() {
        val gate = ForwardingReadyGate()
        assertTrue(gate.confirm(1234)); assertFalse(gate.confirm(5678))
        assertEquals(1234L, gate.awaitReady(1000) { true })
        gate.cancel()
        try { gate.awaitReady(1000) { true }; fail("closed confirmation used") } catch (_: java.io.IOException) {}
    }

    @Test fun forwardingCancellationWakesAWaitingAnswerAndRejectsLateConfirmation() {
        val gate = ForwardingReadyGate(); val entered = CountDownLatch(1); val done = CountDownLatch(1)
        val accepted = AtomicBoolean(false)
        val waiter = Thread {
            entered.countDown()
            try { gate.awaitReady(10000) { true }; accepted.set(true) } catch (_: java.io.IOException) {}
            finally { done.countDown() }
        }
        waiter.start(); assertTrue(entered.await(1, TimeUnit.SECONDS)); gate.cancel()
        assertTrue(done.await(1, TimeUnit.SECONDS)); waiter.join(1000)
        assertFalse(accepted.get()); assertFalse(gate.confirm(9999))
        val nextCall = ForwardingReadyGate(); assertTrue(nextCall.confirm(10000))
        assertEquals(10000L, nextCall.awaitReady(1000) { true })
    }

    @Test fun forwardingTimeoutAndInactiveOwnerNeverConfirmAnAnswer() {
        val timedOut = ForwardingReadyGate()
        try { timedOut.awaitReady(10) { true }; fail("unconfirmed answer") } catch (_: java.io.IOException) {}
        assertFalse(timedOut.confirm(2))
        val inactive = ForwardingReadyGate(); assertTrue(inactive.confirm(3))
        try { inactive.awaitReady(1000) { false }; fail("inactive answer") } catch (_: java.io.IOException) {}
    }

    @Test fun forwardingInterruptionCancelsThePendingAnswer() {
        val gate = ForwardingReadyGate(); val entered = CountDownLatch(1); val done = CountDownLatch(1)
        val interrupted = AtomicBoolean(false)
        val waiter = Thread {
            entered.countDown()
            try { gate.awaitReady(10000) { true } } catch (_: InterruptedException) { interrupted.set(true) }
            finally { done.countDown() }
        }
        waiter.start(); assertTrue(entered.await(1, TimeUnit.SECONDS)); waiter.interrupt()
        assertTrue(done.await(1, TimeUnit.SECONDS)); waiter.join(1000)
        assertTrue(interrupted.get()); assertFalse(gate.confirm(4))
    }

    @Test fun warmCancelledBeforeStartNeverCreatesAnything() {
        val warm = PreparedResource<AutoCloseable> { fail("cancelled warm started"); AutoCloseable {} }
        warm.close(); warm.start()
        try { warm.acquire(10); fail("cancelled warm acquired") } catch (_: IllegalStateException) {}
    }
    @Test fun warmResourceCancelledDuringCreationIsDisposedAfterPublication() {
        val creating = CountDownLatch(1); val release = CountDownLatch(1); val disposed = CountDownLatch(1)
        val warm = PreparedResource<AutoCloseable> {
            creating.countDown(); check(release.await(3, TimeUnit.SECONDS))
            AutoCloseable { disposed.countDown() }
        }
        warm.start(); assertTrue(creating.await(1, TimeUnit.SECONDS)); warm.close()
        assertFalse(warm.awaitCancelledRelease(10))
        release.countDown(); assertTrue(disposed.await(2, TimeUnit.SECONDS))
        assertTrue(warm.awaitCancelledRelease(1000))
        try { warm.acquire(10); fail("cancelled resource acquired") } catch (_: IllegalStateException) {}
    }

    @Test fun warmResourceTransfersOnceAndIsReleasedByItsNewOwner() {
        val disposed = AtomicBoolean(false)
        val warm = PreparedResource<AutoCloseable> { AutoCloseable { disposed.set(true) } }
        warm.start(); val resource = warm.acquire(); warm.close(); assertFalse(disposed.get())
        resource.close(); assertTrue(disposed.get())
        try { warm.acquire(10); fail("double acquisition") } catch (_: IllegalStateException) {}
    }

    @Test fun readinessWaitDoesNotConsumeTheResourceAndCancellationWakesIt() {
        val creating = CountDownLatch(1); val release = CountDownLatch(1)
        val resource = AutoCloseable {}
        val warm = PreparedResource { creating.countDown(); check(release.await(3, TimeUnit.SECONDS)); resource }
        warm.start(); assertTrue(creating.await(1, TimeUnit.SECONDS))
        assertFalse(warm.awaitAvailable(10)); release.countDown()
        assertTrue(warm.awaitAvailable(1000)); assertTrue(warm.awaitAvailable(10))
        assertSame(resource, warm.acquire()); assertFalse(warm.awaitAvailable(10)); resource.close(); warm.close()

        val blocked = CountDownLatch(1); val unblock = CountDownLatch(1); val finished = CountDownLatch(1)
        val cancelled = PreparedResource<AutoCloseable> { blocked.countDown(); check(unblock.await(3, TimeUnit.SECONDS)); AutoCloseable {} }
        cancelled.start(); assertTrue(blocked.await(1, TimeUnit.SECONDS))
        val waiter = Thread { assertFalse(cancelled.awaitAvailable(2000)); finished.countDown() }
        waiter.start(); cancelled.close(); assertTrue(finished.await(1, TimeUnit.SECONDS))
        unblock.countDown(); assertTrue(cancelled.awaitCancelledRelease(1000)); waiter.join(1000)
    }

    @Test fun failedWarmProducerCannotBlockCancellationOrCreateAResource() {
        val warm = PreparedResource<AutoCloseable> { throw IllegalArgumentException("fixture") }
        warm.start()
        try { warm.acquire(1000); fail("failed producer acquired") } catch (_: IllegalStateException) {}
        warm.close(); warm.close()
    }

    @Test fun stopBeforeStartAndRepeatedStartsCannotOpenResources() {
        val gate = SessionStartup()
        assertTrue(gate.cancel {})
        gate.initialize({ fail("cancelled start") }) { fail("cancelled initialization") }
        assertFalse(gate.cancel { fail("duplicate cancellation") })
        assertFalse(gate.publishWorkers { fail("late workers") })
        val used = SessionStartup(); var starts = 0
        repeat(2) { used.initialize({ starts++ }) {} }
        assertEquals(1, starts)
    }

    @Test fun hangupDuringRouteDelayCancelsWithoutWaitingAndPreventsWorkerPublication() {
        val gate = SessionStartup(); val running = AtomicBoolean(false)
        val entered = CountDownLatch(1); val resume = CountDownLatch(1)
        val stopped = CountDownLatch(1); val cleaned = CountDownLatch(1)
        val workersCreated = AtomicBoolean(false)
        var objects = 0
        val init = Thread { gate.initialize({ running.set(true) }) {
            entered.countDown(); check(resume.await(3, TimeUnit.SECONDS))
            if (running.get()) objects++
            gate.publishWorkers { workersCreated.set(true) }
        } }
        init.start(); assertTrue(entered.await(3, TimeUnit.SECONDS))
        val stop = Thread {
            assertTrue(gate.cancel { running.set(false) }); stopped.countDown()
            gate.afterInitialization { assertEquals(0, objects); cleaned.countDown() }
        }
        stop.start()
        // Cancellation finishes while initialization is deliberately blocked.
        assertTrue(stopped.await(1, TimeUnit.SECONDS)); assertEquals(1, cleaned.count)
        resume.countDown(); assertTrue(cleaned.await(3, TimeUnit.SECONDS))
        init.join(1000); stop.join(1000)
        assertFalse(workersCreated.get())
    }

    @Test fun cleanupSeesObjectsFromAConstructorAlreadyInFlight() {
        val gate = SessionStartup(); val creating = CountDownLatch(1)
        val resume = CountDownLatch(1); val cleaned = CountDownLatch(1)
        var objectCreated = false
        val workersCreated = AtomicBoolean(false)
        val init = Thread { gate.initialize({}) {
            creating.countDown(); check(resume.await(3, TimeUnit.SECONDS)); objectCreated = true
            gate.publishWorkers { workersCreated.set(true) }
        } }
        init.start(); assertTrue(creating.await(3, TimeUnit.SECONDS)); assertTrue(gate.cancel {})
        val cleanup = Thread { gate.afterInitialization {
            assertTrue(objectCreated); objectCreated = false; cleaned.countDown()
        } }
        cleanup.start(); resume.countDown(); assertTrue(cleaned.await(3, TimeUnit.SECONDS))
        init.join(1000); cleanup.join(1000); assertFalse(objectCreated); assertFalse(workersCreated.get())
    }
}
