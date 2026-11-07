#ifndef ORIGINAL_CARD_NATIVE_APPLE_TRUST_H
#define ORIGINAL_CARD_NATIVE_APPLE_TRUST_H
#include <stdint.h>
struct tls;
struct oc_native_trust_counts { uint32_t accepted, rejected; };
/* Install before connections are created. Uses Apple system SSL trust for
 * this DNS name, never installs anchors, and requires matching outgoing SNI.
 * Network fetching of missing certificates is disabled on the SIP worker.
 * This is not a guarantee of fresh online revocation information. */
int oc_native_tls_use_apple_trust(struct tls *, const char *hostname);
int oc_native_tls_trust_counts(struct tls *, struct oc_native_trust_counts *);
#ifdef OC_NATIVE_TRUST_TEST
/* Per-object anchors/date for offline fixtures only; absent from product build. */
int oc_native_trust_test_pem(const char *chain, const char *anchor,
                            const char *hostname, double unix_time);
#endif
#endif
