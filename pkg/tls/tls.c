#include <openssl/err.h>
#include <openssl/pem.h>
#include <openssl/ssl.h>
#include <limits.h>
#include <stdint.h>

// Server-side TLS over memory BIOs. The caller owns the socket and moves
// ciphertext in both directions, so no call here can wait on a peer.

// Never prompt on the terminal for an encrypted private key.
static int no_password(char *buf, int size, int writing, void *data) {
    (void)buf, (void)size, (void)writing, (void)data;
    return -1;
}

static int use_chain(SSL_CTX *ctx, const unsigned char *pem, size_t len) {
    BIO *in = BIO_new_mem_buf(pem, (int)len);
    X509 *cert = in ? PEM_read_bio_X509_AUX(in, NULL, no_password, NULL) : NULL;
    int ok = cert && SSL_CTX_use_certificate(ctx, cert) == 1;
    X509_free(cert);
    while (ok && (cert = PEM_read_bio_X509(in, NULL, no_password, NULL))) {
        ok = SSL_CTX_add0_chain_cert(ctx, cert) == 1;
        if (!ok) X509_free(cert);
    }
    // Only the end of the input may stop the chain, not a damaged entry.
    if (ok) ok = ERR_GET_REASON(ERR_peek_last_error()) == PEM_R_NO_START_LINE;
    BIO_free(in);
    return ok;
}

static int use_key(SSL_CTX *ctx, const unsigned char *pem, size_t len) {
    BIO *in = BIO_new_mem_buf(pem, (int)len);
    EVP_PKEY *key = in ? PEM_read_bio_PrivateKey(in, NULL, no_password, NULL) : NULL;
    int ok = key && SSL_CTX_use_PrivateKey(ctx, key) == 1 && SSL_CTX_check_private_key(ctx) == 1;
    EVP_PKEY_free(key);
    BIO_free(in);
    return ok;
}

SSL_CTX *zdb_tls_context(const unsigned char *cert, size_t cert_len, const unsigned char *key, size_t key_len) {
    if (cert_len > INT_MAX || key_len > INT_MAX) return NULL;
    ERR_clear_error();
    SSL_CTX *ctx = SSL_CTX_new(TLS_server_method());
    // Match PostgreSQL: no renegotiation, resumption or compression.
    int ok = ctx && SSL_CTX_set_min_proto_version(ctx, TLS1_2_VERSION) == 1 &&
        SSL_CTX_set_num_tickets(ctx, 0) == 1 && use_chain(ctx, cert, cert_len) && use_key(ctx, key, key_len);
    if (ok) {
        SSL_CTX_set_options(ctx, SSL_OP_NO_RENEGOTIATION | SSL_OP_NO_TICKET | SSL_OP_NO_COMPRESSION);
        SSL_CTX_set_session_cache_mode(ctx, SSL_SESS_CACHE_OFF);
    } else {
        SSL_CTX_free(ctx);
        ctx = NULL;
    }
    ERR_clear_error();
    return ctx;
}

void zdb_tls_context_free(SSL_CTX *ctx) { SSL_CTX_free(ctx); }

// SSL holds its own reference to the context.
SSL *zdb_tls_accept(SSL_CTX *ctx) {
    ERR_clear_error();
    SSL *ssl = SSL_new(ctx);
    BIO *in = BIO_new(BIO_s_mem()), *out = BIO_new(BIO_s_mem());
    if (!ssl || !in || !out) {
        SSL_free(ssl);
        BIO_free(in);
        BIO_free(out);
        return NULL;
    }
    SSL_set_bio(ssl, in, out);
    SSL_set_accept_state(ssl);
    return ssl;
}

void zdb_tls_free(SSL *ssl) { SSL_free(ssl); }

// Memory BIOs grow to accept the whole input.
int32_t zdb_tls_feed(SSL *ssl, const unsigned char *raw, size_t len) {
    size_t n = 0;
    return !len || (BIO_write_ex(SSL_get_rbio(ssl), raw, len, &n) == 1 && n == len);
}

// Advance the handshake, then decrypt. Return a byte count, zero if more
// input is needed, -1 after close_notify or -2 on a fatal error.
int64_t zdb_tls_read(SSL *ssl, unsigned char *out, size_t size) {
    size_t n = 0;
    ERR_clear_error();
    if (SSL_read_ex(ssl, out, size, &n) == 1) return (int64_t)n;
    int err = SSL_get_error(ssl, 0);
    ERR_clear_error();
    if (err == SSL_ERROR_WANT_READ) return 0;
    if (err == SSL_ERROR_ZERO_RETURN) return -1;
    SSL_set_quiet_shutdown(ssl, 1);
    return -2;
}

int32_t zdb_tls_write(SSL *ssl, const unsigned char *data, size_t len) {
    size_t n = 0;
    ERR_clear_error();
    int ok = SSL_write_ex(ssl, data, len, &n) == 1 && n == len;
    if (!ok) SSL_set_quiet_shutdown(ssl, 1);
    ERR_clear_error();
    return ok;
}

// Take pending ciphertext, including handshake replies and alerts.
size_t zdb_tls_pending(SSL *ssl, unsigned char *out, size_t size) {
    size_t n = 0;
    return BIO_read_ex(SSL_get_wbio(ssl), out, size, &n) == 1 ? n : 0;
}

void zdb_tls_shutdown(SSL *ssl) {
    ERR_clear_error();
    if (SSL_is_init_finished(ssl)) SSL_shutdown(ssl);
    ERR_clear_error();
}
