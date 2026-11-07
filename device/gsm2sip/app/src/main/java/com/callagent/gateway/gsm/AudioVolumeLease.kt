package com.callagent.gateway.gsm

/** Own temporary stream levels for one call. Old delayed work cannot cross
 * teardown or a new call, and a failed restore retains the original values. */
internal class AudioVolumeLease {
    data class Levels(val music: Int, val voice: Int)
    private val lock = Any()
    private var owner: Any? = null
    private var saved: Levels? = null

    fun capture(call: Any, read: () -> Levels): Boolean = synchronized(lock) {
        if (saved != null) return@synchronized owner === call
        val original = read()
        saved = original; owner = call
        true
    }

    fun apply(call: Any, stillActive: () -> Boolean, write: () -> Unit): Boolean = synchronized(lock) {
        if (owner !== call || saved == null || !stillActive()) return@synchronized false
        write()
        true
    }

    fun hasPendingRestore(): Boolean = synchronized(lock) { saved != null }

    fun restore(write: (Levels) -> Unit): Boolean = synchronized(lock) {
        val original = saved ?: return@synchronized false
        write(original)
        saved = null; owner = null
        true
    }
}
