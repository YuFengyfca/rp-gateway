package com.callagent.gateway.gsm

/** The PhoneAccountHandle overload was added in Android 11 (API 30). */
internal object SubscriptionApiCompat {
    fun lookup(sdk: Int, platformLookup: () -> Int): Int? {
        if (sdk < 30) return null
        return try { platformLookup() } catch (_: LinkageError) { null }
    }
}
