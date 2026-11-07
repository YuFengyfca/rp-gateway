package com.callagent.gateway.service

/** Service-owned retry timing survives replacement of a failed SipClient. */
class ConnectionRecovery {
    private var delayMs = 15_000L
    private var nextAttemptAt = 0L

    @Synchronized
    fun allowed(now: Long): Boolean = now >= nextAttemptAt

    @Synchronized
    fun failed(now: Long) {
        nextAttemptAt = now + delayMs
        delayMs = (delayMs * 2).coerceAtMost(300_000L)
    }

    @Synchronized
    fun reset() {
        delayMs = 15_000L
        nextAttemptAt = 0L
    }

    fun needsRecovery(stopped: Boolean, configured: Boolean, initializing: Boolean,
                      busy: Boolean, clientRunning: Boolean, now: Long): Boolean =
        !stopped && configured && !initializing && !busy && !clientRunning && allowed(now)

    /** A pending SMS/status intent can be the first command after process
     * death. START_STICKY does not guarantee a null/START command first. */
    fun needsSavedConfiguration(stopped: Boolean, configured: Boolean,
                                autoConnect: Boolean, savedConfigurationValid: Boolean,
                                initializing: Boolean, busy: Boolean): Boolean =
        !stopped && !configured && autoConnect && savedConfigurationValid && !initializing && !busy
}
