#include <curl/curl.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

// One HTTPS exchange that trusts only the supplied CA file. libcurl checks
// the certificate chain and the host name or address in the URL.
typedef struct {
    char *bytes;
    size_t length, limit;
} Body;

static size_t append(char *data, size_t unit, size_t count, void *context) {
    Body *body = context;
    size_t n = unit * count;
    if (n > body->limit - body->length) return 0;
    char *grown = realloc(body->bytes, body->length + n + 1);
    if (!grown) return 0;
    memcpy(grown + body->length, data, n);
    body->bytes = grown;
    body->length += n;
    return n;
}

// Keep the token in the request header only. Never enable verbose output,
// redirects or a proxy, any of which could show it to another party.
char *zdb_https_send(const char *url, const char *ca, const char *method, const char *authorization,
                     const unsigned char *data, size_t data_len, uint64_t limit,
                     uint64_t *size, int32_t *status) {
    CURL *curl = curl_easy_init();
    struct curl_slist *headers = curl_slist_append(NULL, authorization), *last = headers;
    if (last) last = curl_slist_append(headers, "Content-Type: application/json");
    if (last) last = curl_slist_append(headers, "Expect:");
    Body body = {.limit = limit};
    long code = 0;
    int ok = curl && last &&
        curl_easy_setopt(curl, CURLOPT_URL, url) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_PROTOCOLS_STR, "https") == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_PROXY, "") == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_NOSIGNAL, 1L) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_CONNECTTIMEOUT_MS, 10000L) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_TIMEOUT_MS, 60000L) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_SSLVERSION, (long)CURL_SSLVERSION_TLSv1_2) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_SSL_VERIFYPEER, 1L) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_SSL_VERIFYHOST, 2L) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_CAPATH, NULL) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_CAINFO, ca) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_HTTP_VERSION, (long)CURL_HTTP_VERSION_1_1) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_HTTPHEADER, headers) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_CUSTOMREQUEST, method) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, append) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_WRITEDATA, &body) == CURLE_OK;
    if (ok && data_len) {
        ok = curl_easy_setopt(curl, CURLOPT_POSTFIELDSIZE_LARGE, (curl_off_t)data_len) == CURLE_OK &&
            curl_easy_setopt(curl, CURLOPT_POSTFIELDS, data) == CURLE_OK;
    }
    ok = ok && curl_easy_perform(curl) == CURLE_OK &&
        curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &code) == CURLE_OK && body.length;
    curl_easy_cleanup(curl);
    curl_slist_free_all(headers);
    if (!ok) {
        free(body.bytes);
        return NULL;
    }
    *status = (int32_t)code;
    *size = body.length;
    return body.bytes;
}

void zdb_https_take(char *bytes, unsigned char *out, size_t size) {
    if (size) memcpy(out, bytes, size);
    free(bytes);
}
