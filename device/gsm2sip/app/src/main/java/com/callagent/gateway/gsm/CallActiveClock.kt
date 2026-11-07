package com.callagent.gateway.gsm

/** Immutable owner/timestamp pair, captured before slow audio setup. */
internal class CallActiveClock<T : Any> {
    private data class Entry<T>(val owner: T, val bootMs: Long)
    @Volatile private var entry: Entry<T>? = null

    @Synchronized fun note(owner: T, bootMs: Long) {
        require(bootMs > 0)
        if (entry?.owner !== owner) entry = Entry(owner, bootMs)
    }
    fun get(owner: T): Long = entry?.takeIf { it.owner === owner }?.bootMs ?: 0
    @Synchronized fun clear(owner: T) {
        if (entry?.owner === owner) entry = null
    }
}
