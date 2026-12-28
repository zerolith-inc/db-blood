#include <curl/curl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

// Keep libcurl's varargs and the binary response buffer on the C side.
// The pinned libcurl enforces MAXFILESIZE during transfer even without
// Content-Length. Only a complete 200 may return an owned body.
char *zdb_s3_get(const char *url, uint64_t limit, uint64_t *size, int32_t *status) {
    CURL *curl = curl_easy_init();
    if (!curl) return NULL;
    char *bytes = NULL;
    size_t length = 0;
    FILE *stream = open_memstream(&bytes, &length);
    long code = 0;
    int ok = stream &&
        curl_easy_setopt(curl, CURLOPT_URL, url) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_PROXY, "") == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_NOSIGNAL, 1L) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_TIMEOUT_MS, 5000L) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_MAXFILESIZE_LARGE, (curl_off_t)limit) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_WRITEDATA, stream) == CURLE_OK &&
        curl_easy_perform(curl) == CURLE_OK &&
        curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &code) == CURLE_OK;
    curl_easy_cleanup(curl);
    if (stream && fclose(stream) != 0) ok = 0;
    *status = code;
    if (!ok || code != 200 || length > limit) {
        free(bytes);
        return NULL;
    }
    *size = length;
    return bytes;
}

void zdb_s3_take(char *bytes, unsigned char *out, size_t size) {
    if (size) memcpy(out, bytes, size);
    free(bytes);
}
