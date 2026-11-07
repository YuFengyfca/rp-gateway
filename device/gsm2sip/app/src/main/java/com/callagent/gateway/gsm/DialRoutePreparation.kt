package com.callagent.gateway.gsm

/** A short-lived outbound request, then an identity-bound Call lease.
 * A foreign callback cannot consume it; ending another call cannot release it.
 */
internal class DialRoutePreparation(private val now: () -> Long) {
    private var destination: String? = null
    private var deadline = 0L
    private var owner: Any? = null

    @Synchronized fun arm(number: String): Boolean {
        if (owner != null || destination != null) return false
        val normalized = normalize(number) ?: return false
        destination = normalized
        deadline = now() + 10000
        return true
    }

    @Synchronized fun claim(call: Any, number: String): Boolean {
        if (owner != null) return owner === call
        val expected = destination ?: return false
        if (now() >= deadline) { destination = null; return false }
        if (normalize(number) != expected) return false
        destination = null
        owner = call
        return true
    }

    @Synchronized fun owns(call: Any): Boolean = owner === call
    @Synchronized fun cancelPending() { destination = null }
    @Synchronized fun release(call: Any) { if (owner === call) owner = null }

    private fun normalize(number: String): String? {
        if (!number.matches(Regex("[+]?[1-9][0-9]{2,14}"))) return null
        return if (number.matches(Regex("[+]861[3-9][0-9]{9}"))) number.removePrefix("+86") else number
    }
}
