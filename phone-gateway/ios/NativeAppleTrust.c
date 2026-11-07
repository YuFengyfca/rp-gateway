#include "NativeAppleTrust.h"
#include <errno.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <CoreFoundation/CoreFoundation.h>
#include <Security/Security.h>
#include <openssl/ssl.h>
#include <openssl/x509.h>
#include <openssl/pem.h>
#include <openssl/err.h>

/* Internal ABI from the pinned libre commit, checked by the native build. */
extern SSL_CTX *tls_ssl_ctx(const struct tls *tls);
struct trust_policy {
    char hostname[254];
    atomic_uint accepted, rejected;
};
static pthread_once_t index_once = PTHREAD_ONCE_INIT;
static int policy_index = -1;

static void free_policy(void *parent, void *ptr, CRYPTO_EX_DATA *data,
                         int index, long number, void *arg)
{
    (void)parent; (void)data; (void)index; (void)number; (void)arg;
    free(ptr);
}
static void make_index(void)
{
    policy_index = SSL_CTX_get_ex_new_index(0, NULL, NULL, NULL, free_policy);
}

static SecCertificateRef apple_certificate(X509 *certificate)
{
    int size = i2d_X509(certificate, NULL);
    CFMutableDataRef data;
    SecCertificateRef result = NULL;
    if (size <= 0 || size > 65536) return NULL;
    data = CFDataCreateMutable(kCFAllocatorDefault, size);
    if (!data) return NULL;
    CFDataSetLength(data, size);
    unsigned char *bytes = CFDataGetMutableBytePtr(data);
    if (i2d_X509(certificate, &bytes) == size)
        result = SecCertificateCreateWithData(kCFAllocatorDefault, data);
    CFRelease(data);
    return result;
}

static bool append_certificate(CFMutableArrayRef chain, X509 *certificate)
{
    SecCertificateRef converted = apple_certificate(certificate);
    if (!converted) return false;
    CFArrayAppendValue(chain, converted); CFRelease(converted);
    return true;
}

static bool evaluate(CFArrayRef chain, const char *hostname,
                      CFArrayRef anchors, CFDateRef date)
{
    CFStringRef name = NULL;
    SecPolicyRef policy = NULL;
    SecTrustRef trust = NULL;
    CFErrorRef error = NULL;
    bool accepted = false;
    name = CFStringCreateWithCString(kCFAllocatorDefault, hostname, kCFStringEncodingASCII);
    if (!name) goto out;
    policy = SecPolicyCreateSSL(true, name);
    if (!policy || SecTrustCreateWithCertificates(chain, policy, &trust) != errSecSuccess) goto out;
    if (SecTrustSetNetworkFetchAllowed(trust, false) != errSecSuccess) goto out;
    if (anchors && (SecTrustSetAnchorCertificates(trust, anchors) != errSecSuccess ||
                    SecTrustSetAnchorCertificatesOnly(trust, true) != errSecSuccess)) goto out;
    if (date && SecTrustSetVerifyDate(trust, date) != errSecSuccess) goto out;
    accepted = SecTrustEvaluateWithError(trust, &error);
out:
    if (error) CFRelease(error);
    if (trust) CFRelease(trust);
    if (policy) CFRelease(policy);
    if (name) CFRelease(name);
    return accepted;
}

static int verify_certificate(X509_STORE_CTX *store, void *arg)
{
    struct trust_policy *policy = arg;
    CFMutableArrayRef chain = NULL;
    X509 *leaf = X509_STORE_CTX_get0_cert(store);
    STACK_OF(X509) *untrusted = X509_STORE_CTX_get0_untrusted(store);
    SSL *ssl = X509_STORE_CTX_get_ex_data(store, SSL_get_ex_data_X509_STORE_CTX_idx());
    const char *sni = ssl ? SSL_get_servername(ssl, TLSEXT_NAMETYPE_host_name) : NULL;
    bool accepted = false;
    if (!sni || strcmp(sni, policy->hostname) || !leaf || sk_X509_num(untrusted) > 16) goto out;
    chain = CFArrayCreateMutable(kCFAllocatorDefault, 0, &kCFTypeArrayCallBacks);
    if (!chain || !append_certificate(chain, leaf)) goto out;
    for (int i = 0; i < sk_X509_num(untrusted); i++) {
        X509 *certificate = sk_X509_value(untrusted, i);
        if (!X509_cmp(certificate, leaf)) continue;
        if (!append_certificate(chain, certificate)) goto out;
    }
    accepted = evaluate(chain, policy->hostname, NULL, NULL);
out:
    if (chain) CFRelease(chain);
    if (accepted) atomic_fetch_add_explicit(&policy->accepted, 1, memory_order_relaxed);
    else atomic_fetch_add_explicit(&policy->rejected, 1, memory_order_relaxed);
    X509_STORE_CTX_set_error(store, accepted ? X509_V_OK : X509_V_ERR_APPLICATION_VERIFICATION);
    return accepted ? 1 : 0;
}

int oc_native_tls_use_apple_trust(struct tls *tls, const char *hostname)
{
    struct trust_policy *policy;
    SSL_CTX *context = tls_ssl_ctx(tls);
    size_t size;
    if (!context || !hostname || !(size = strlen(hostname)) || size > 253) return EINVAL;
    for (const char *p = hostname; *p; p++)
        if (!((*p >= 'a' && *p <= 'z') || (*p >= '0' && *p <= '9') || *p == '.' || *p == '-')) return EINVAL;
    pthread_once(&index_once, make_index);
    if (policy_index < 0) return ENOMEM;
    if (SSL_CTX_get_ex_data(context, policy_index)) return EALREADY;
    if (!SSL_CTX_set_min_proto_version(context, TLS1_2_VERSION)) return EPROTO;
    policy = calloc(1, sizeof(*policy));
    if (!policy) return ENOMEM;
    memcpy(policy->hostname, hostname, size + 1);
    atomic_init(&policy->accepted, 0); atomic_init(&policy->rejected, 0);
    if (!SSL_CTX_set_ex_data(context, policy_index, policy)) { free(policy); return ENOMEM; }
    SSL_CTX_set_verify(context, SSL_VERIFY_PEER, NULL);
    SSL_CTX_set_cert_verify_callback(context, verify_certificate, policy);
    return 0;
}

int oc_native_tls_trust_counts(struct tls *tls, struct oc_native_trust_counts *out)
{
    SSL_CTX *context = tls_ssl_ctx(tls);
    struct trust_policy *policy;
    pthread_once(&index_once, make_index);
    if (!context || !out || policy_index < 0 || !(policy = SSL_CTX_get_ex_data(context, policy_index))) return EINVAL;
    out->accepted = atomic_load_explicit(&policy->accepted, memory_order_relaxed);
    out->rejected = atomic_load_explicit(&policy->rejected, memory_order_relaxed);
    return 0;
}

#ifdef OC_NATIVE_TRUST_TEST
int oc_native_trust_test_pem(const char *chain_path, const char *anchor_path,
                            const char *hostname, double unix_time)
{
    CFMutableArrayRef chain = CFArrayCreateMutable(kCFAllocatorDefault, 0, &kCFTypeArrayCallBacks);
    CFMutableArrayRef anchors = CFArrayCreateMutable(kCFAllocatorDefault, 0, &kCFTypeArrayCallBacks);
    CFDateRef date = CFDateCreate(kCFAllocatorDefault, unix_time - kCFAbsoluteTimeIntervalSince1970);
    BIO *chain_bio = BIO_new_file(chain_path, "r"), *anchor_bio = BIO_new_file(anchor_path, "r");
    X509 *certificate;
    bool ok = false;
    if (!chain || !anchors || !date || !chain_bio || !anchor_bio) goto out;
    while ((certificate = PEM_read_bio_X509(chain_bio, NULL, NULL, NULL))) {
        ok = append_certificate(chain, certificate); X509_free(certificate); if (!ok) goto out;
    }
    while ((certificate = PEM_read_bio_X509(anchor_bio, NULL, NULL, NULL))) {
        ok = append_certificate(anchors, certificate); X509_free(certificate); if (!ok) goto out;
    }
    ok = CFArrayGetCount(chain) > 0 && CFArrayGetCount(anchors) > 0 && evaluate(chain, hostname, anchors, date);
out:
    BIO_free(chain_bio); BIO_free(anchor_bio); ERR_clear_error();
    if (chain) CFRelease(chain); if (anchors) CFRelease(anchors); if (date) CFRelease(date);
    return ok ? 1 : 0;
}
#endif
