package com.callagent.gateway.sip

/** Exact SAN matching for the dedicated gateway. No CN or wildcard fallback. */
internal object TlsServerIdentity {
    fun matches(host: String, names: Collection<List<*>>?): Boolean {
        if (host.isEmpty() || host.any { it.isWhitespace() } || names == null) return false
        val ipv4 = host.matches(Regex("[0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+"))
        if (ipv4 && host.split('.').any { (it.toIntOrNull() ?: 256) !in 0..255 }) return false
        val expectedType = if (ipv4) 7 else 2
        return names.any { entry ->
            entry.size >= 2 && entry[0] == expectedType &&
                entry[1] is String && host.equals(entry[1] as String, ignoreCase = !ipv4)
        }
    }
}
