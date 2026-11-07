package com.callagent.gateway.sip

import org.junit.Assert.*
import org.junit.Test

class TlsServerIdentityTest {
    @Test fun correctDnsSanMatchesCaseInsensitively() {
        assertTrue(TlsServerIdentity.matches("works.caufo.me", listOf(listOf(2, "WORKS.caufo.me"))))
    }
    @Test fun unrelatedCertificatesAreRejected() {
        for (names in listOf(null, emptyList(), listOf(listOf(2, "caufo.me")),
                listOf(listOf(2, "works.caufo.me.attacker.example")), listOf(listOf(2, "*.caufo.me")))) {
            assertFalse(TlsServerIdentity.matches("works.caufo.me", names))
        }
    }
    @Test fun ipAddressRequiresIpSan() {
        assertTrue(TlsServerIdentity.matches("8.138.81.18", listOf(listOf(7, "8.138.81.18"))))
        assertFalse(TlsServerIdentity.matches("8.138.81.18", listOf(listOf(2, "8.138.81.18"))))
        assertFalse(TlsServerIdentity.matches("8.138.81.18", listOf(listOf(7, "8.138.81.19"))))
    }
    @Test fun malformedNamesCannotMatch() {
        assertFalse(TlsServerIdentity.matches("works.caufo.me", listOf(emptyList(), listOf(2), listOf(2, 1))))
        assertFalse(TlsServerIdentity.matches("", listOf(listOf(2, ""))))
        assertFalse(TlsServerIdentity.matches("works.caufo.me ", listOf(listOf(2, "works.caufo.me "))))
        assertFalse(TlsServerIdentity.matches("300.138.81.18", listOf(listOf(7, "300.138.81.18"))))
    }
}
