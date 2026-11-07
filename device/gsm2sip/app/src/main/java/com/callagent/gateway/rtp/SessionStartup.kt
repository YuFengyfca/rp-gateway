package com.callagent.gateway.rtp

/** A per-call confirmation, distinct from starting RTP worker threads. */
internal class ForwardingReadyGate {
    private val lock = Object()
    private var closed = false

    private var bootMillis: Long? = null

    fun confirm(value: Long): Boolean = synchronized(lock) {
        require(value >= 0)
        if (closed || bootMillis != null) false
        else { bootMillis = value; lock.notifyAll(); true }
    }

    fun cancel() = synchronized(lock) { closed = true; lock.notifyAll() }

    fun awaitReady(timeoutMs: Long, active: () -> Boolean): Long {
        require(timeoutMs in 1..10000)
        val deadline = System.nanoTime() + timeoutMs * 1_000_000
        synchronized(lock) {
            while (!closed && bootMillis == null && active()) {
                val remaining = deadline - System.nanoTime()
                if (remaining <= 0) break
                try { lock.wait((remaining / 1_000_000).coerceIn(1, 50)) }
                catch (error: InterruptedException) {
                    closed = true; lock.notifyAll(); throw error
                }
            }
            if (closed || bootMillis == null || !active() || System.nanoTime() - deadline >= 0) {
                closed = true; lock.notifyAll()
                throw java.io.IOException("Native forwarding readiness unavailable")
            }
            return requireNotNull(bootMillis)
        }
    }
}

/** A one-use session: cancellation never waits for slow audio initialization.
 * Cleanup waits on a background thread, then sees resources created in flight.
 * Worker publication and cancellation share only a short state lock. */
internal class SessionStartup {
    private val initialization = Any()
    private val state = Any()
    private var used = false
    private var closed = false

    /** Adopt an already-open transport before initialization or cancellation. */
    fun prepare(action: () -> Unit): Boolean = synchronized(state) {
        if (used || closed) false else { action(); true }
    }

    fun initialize(onStart: () -> Unit, body: () -> Unit) = synchronized(initialization) {
        val accepted = synchronized(state) {
            if (used || closed) false else { used = true; onStart(); true }
        }
        if (accepted) body()
    }

    fun publishWorkers(action: () -> Unit): Boolean = synchronized(state) {
        if (!used || closed) false else { action(); true }
    }

    fun cancel(onCancel: () -> Unit): Boolean = synchronized(state) {
        if (closed) false else { closed = true; onCancel(); true }
    }

    fun afterInitialization(cleanup: () -> Unit) = synchronized(initialization) { cleanup() }
}

/** Prepare metadata/resources before answer, with one atomic ownership handoff.
 * A cancelled producer disposes even if it finishes after the call ended. */
internal class PreparedResource<T : AutoCloseable>(private val factory: () -> T) : AutoCloseable {
    private val state = Object()
    private var value: T? = null
    private var failure: Throwable? = null
    private var started = false
    private var closed = false
    private var claimed = false
    private val released = java.util.concurrent.CountDownLatch(1)

    fun start() {
        val accepted = synchronized(state) {
            if (closed) false else { check(!started); started = true; true }
        }
        if (!accepted) return
        Thread({
            try {
                val created = factory()
                val discard = synchronized(state) {
                    if (closed) true else { value = created; state.notifyAll(); false }
                }
                if (discard) try { created.close() } finally { released.countDown() }
            } catch (error: Throwable) {
                synchronized(state) { failure = error; state.notifyAll() }
                released.countDown()
            }
        }, "NativeAudioWarm").apply { isDaemon = true; start() }
    }

    /** Wait for producer readiness without transferring the one-use resource.
     * SIP cancellation can wake this wait; never call it on the SIP reader.
     */
    fun awaitAvailable(timeoutMs: Long = 10000): Boolean {
        require(timeoutMs in 0..60000)
        val deadline = System.nanoTime() + timeoutMs * 1_000_000
        synchronized(state) {
            while (!closed && !claimed && value == null && failure == null) {
                val remaining = deadline - System.nanoTime()
                if (remaining <= 0) break
                state.wait((remaining / 1_000_000).coerceAtLeast(1))
            }
            failure?.let { throw IllegalStateException("Native preparation failed", it) }
            return !closed && !claimed && value != null
        }
    }

    /** Short metadata action; the producer keeps ownership until acquire(). */
    fun <R> useIfAvailable(action: (T) -> R): R? = synchronized(state) {
        if (closed || claimed || value == null || failure != null) null
        else action(requireNotNull(value))
    }

    fun acquire(timeoutMs: Long = 10000): T {
        val deadline = System.nanoTime() + timeoutMs * 1_000_000
        synchronized(state) {
            while (!closed && !claimed && value == null && failure == null) {
                val remaining = deadline - System.nanoTime()
                if (remaining <= 0) break
                state.wait((remaining / 1_000_000).coerceAtLeast(1))
            }
            failure?.let { throw IllegalStateException("Native preparation failed", it) }
            check(!closed && !claimed && value != null) { "Native preparation cancelled or unavailable" }
            val result = requireNotNull(value); value = null; claimed = true
            return result
        }
    }

    fun cancelUnclaimed(): Boolean {
        val discard: T?
        val pending: Boolean
        synchronized(state) {
            if (closed) return false
            closed = true; state.notifyAll(); discard = value; value = null; pending = !claimed
            if (!started) released.countDown()
        }
        // Never block Telecom cancellation on device cleanup.
        if (discard != null) Thread({
            try { discard.close() } catch (error: Throwable) { synchronized(state) { failure = error } }
            finally { released.countDown() }
        }, "NativeWarmCleanup").apply { isDaemon = true; start() }
        return pending
    }
    fun awaitCancelledRelease(timeoutMs: Long): Boolean = released.await(timeoutMs, java.util.concurrent.TimeUnit.MILLISECONDS)
    override fun close() { cancelUnclaimed() }
}
