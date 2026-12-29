#define _GNU_SOURCE
#include <limits.h>
#include <fcntl.h>
#include <unistd.h>
#include <sys/statvfs.h>
#include <curl/curl.h>
#include <curl/mprintf.h>
#include <libxml/parser.h>
#include <stdint.h>
#include <stdatomic.h>
#include <time.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

// Query the filesystem of the already locked journal without opening a
// path or spending another descriptor. Zero fragments signal an error.
uint64_t zdb_s3_capacity(int32_t fd, uint64_t *blocks, uint64_t *files) {
    struct statvfs sample;
    if (fstatvfs(fd, &sample) != 0) return 0;
    *blocks = sample.f_bavail;
    *files = sample.f_favail;
    return sample.f_frsize;
}

// Linux OFD read locks are independent of the exclusive flock used for
// writer admission. Encode each live diagnostic as the length of a range
// on the owner's open directory description. The kernel drops both on
// last close, including SIGKILL. No new descriptor or disk space is needed.
static off_t health_offset(int32_t field) {
    return 0x5a444200 + 8 * field;
}

void zdb_s3_report(int32_t fd, int32_t field, int32_t value) {
    struct flock range = {.l_type = F_RDLCK, .l_whence = SEEK_SET,
                          .l_start = health_offset(field), .l_len = value};
    // Grow before trimming, so a change between two refusal reasons
    // never briefly looks like a successful admission.
    if (value && fcntl(fd, F_OFD_SETLK, &range) < 0) goto failed;
    range.l_type = F_UNLCK;
    range.l_start += value;
    range.l_len = 4 - value;
    if (fcntl(fd, F_OFD_SETLK, &range) == 0) return;
failed:
    perror("zerolith: could not report writer health");
}

int32_t zdb_s3_health(int32_t fd, int32_t field) {
    // GETLK only queries conflicts. It never takes or releases a lock.
    struct flock range = {.l_type = F_WRLCK, .l_whence = SEEK_SET,
                          .l_start = health_offset(field), .l_len = 1};
    if (fcntl(fd, F_OFD_GETLK, &range) < 0) return -1;
    if (range.l_type == F_UNLCK) return 0;
    if (range.l_type != F_RDLCK || range.l_pid != -1 ||
        range.l_start != health_offset(field) || range.l_len < 1 || range.l_len > 3) return -1;
    return range.l_len;
}

// Give the long-lived worker its own descriptor table before SQL listens.
// Retain the writer's pinned directory descriptors at their original numbers.
// Refuse inline execution if the runtime could not start a worker thread.
int32_t zdb_s3_isolate_worker(void) {
    return gettid() != getpid() &&
        close_range(3, UINT_MAX, CLOSE_RANGE_UNSHARE | CLOSE_RANGE_CLOEXEC) == 0;
}

int32_t zdb_s3_writable(int32_t fd) {
    return faccessat(fd, ".", W_OK | X_OK, AT_EACCESS) == 0;
}

// A resident process runs one SQL server. Cancel the current transfer and
// any further requests in its job before joining the worker on shutdown.
static atomic_bool stopping;

void zdb_s3_cancel(void) {
    atomic_store(&stopping, 1);
}

struct progress {
    curl_off_t sent, received;
    int64_t changed;
};

static int64_t now_ms(void) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

static int progress(void *data, curl_off_t total_in, curl_off_t received,
                    curl_off_t total_out, curl_off_t sent) {
    (void)total_in;
    if (atomic_load(&stopping)) return 1;
    struct progress *p = data;
    int64_t now = now_ms();
    if (sent != p->sent || received != p->received)
        *p = (struct progress){sent, received, now};
    // A gateway may buffer the whole PUT before forwarding it. Allow
    // 256 KiB/s upstream only until the first response body byte.
    int64_t timeout = 5000;
    if (total_out > 0 && sent >= total_out && !received)
        timeout += total_out * 1000 / (256 * 1024);
    return now - p->changed >= timeout;
}

static int setup(CURL *curl, const char *url, uint64_t limit, struct progress *p) {
    *p = (struct progress){.changed = now_ms()};
    return curl_easy_setopt(curl, CURLOPT_URL, url) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_PROXY, "") == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_NOSIGNAL, 1L) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_CONNECTTIMEOUT_MS, 5000L) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_XFERINFOFUNCTION, progress) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_XFERINFODATA, p) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_NOPROGRESS, 0L) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_MAXFILESIZE_LARGE, (curl_off_t)limit) == CURLE_OK;
}

// easy_perform can sleep a full second between progress callbacks on
// an idle socket. Bound that sleep even while a gateway buffers a PUT.
static int perform(CURL *curl) {
    CURLM *multi = curl_multi_init();
    if (!multi) return 0;
    int ok = 0;
    if (curl_multi_add_handle(multi, curl) == CURLM_OK) {
        int running, pending;
        while (!atomic_load(&stopping) &&
               curl_multi_perform(multi, &running) == CURLM_OK) {
            if (!running) {
                CURLMsg *msg = curl_multi_info_read(multi, &pending);
                ok = msg && msg->msg == CURLMSG_DONE && msg->data.result == CURLE_OK;
                break;
            }
            if (curl_multi_poll(multi, NULL, 0, 200, NULL) != CURLM_OK) break;
        }
        curl_multi_remove_handle(multi, curl);
    }
    curl_multi_cleanup(multi);
    return ok;
}

// Capture the strong ETag from the same GET as the selector. Never use a
// separate HEAD, a weak validator, or a list of validators for If-Match.
static int read_tag(CURL *curl, unsigned char *out, size_t capacity, uint64_t *length) {
    struct curl_header *header;
    if (curl_easy_header(curl, "ETag", 0, CURLH_HEADER, -1, &header) != CURLHE_OK ||
        header->amount != 1) return 0;
    const char *tag = header->value;
    size_t n = strlen(tag);
    if (!n || n > capacity) return 0;
    memcpy(out, tag, n);
    *length = n;
    return 1;
}

// Keep libcurl's varargs and the binary response buffer on the C side.
// The pinned libcurl enforces MAXFILESIZE during transfer even without
// Content-Length. Only a complete 200 may return an owned body.
char *zdb_s3_get(const char *url, uint64_t limit, uint64_t *size, int32_t *status,
                 unsigned char *tag, size_t capacity, uint64_t *tag_size) {
    CURL *curl = curl_easy_init();
    if (!curl) return NULL;
    char *bytes = NULL;
    size_t length = 0;
    FILE *stream = open_memstream(&bytes, &length);
    struct progress p;
    long code = 0;
    int ok = stream && setup(curl, url, limit, &p) &&
        curl_easy_setopt(curl, CURLOPT_WRITEDATA, stream) == CURLE_OK &&
        perform(curl) &&
        curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &code) == CURLE_OK;
    if (ok && code == 200 && capacity) ok = read_tag(curl, tag, capacity, tag_size);
    curl_easy_cleanup(curl);
    if (stream && fclose(stream) != 0) ok = 0;
    *status = ok ? code : 0;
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

static size_t discard(char *ptr, size_t size, size_t n, void *arg) {
    (void)ptr;
    (void)arg;
    return size * n;
}

int32_t zdb_s3_put(const char *url, const unsigned char *data, size_t size, const char *condition) {
    CURL *curl = curl_easy_init();
    if (!curl) return 0;
    struct curl_slist *headers = curl_slist_append(NULL, condition);
    struct progress p;
    long code = 0;
    int ok = headers && setup(curl, url, 65536, &p) &&
        curl_easy_setopt(curl, CURLOPT_CUSTOMREQUEST, "PUT") == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_HTTPHEADER, headers) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_POSTFIELDSIZE_LARGE, (curl_off_t)size) == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_POSTFIELDS, size ? (const char *)data : "") == CURLE_OK &&
        curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, discard) == CURLE_OK &&
        perform(curl) &&
        curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &code) == CURLE_OK;
    curl_easy_cleanup(curl);
    curl_slist_free_all(headers);
    return ok ? code : 0;
}

// Accept a single scalar value. XML text cannot contain NUL, so a page
// crosses the FFI as NUL-terminated keys followed by the opaque cursor.
static int field(xmlNode *node, const char **out) {
    xmlNode *text = node->children;
    if (*out || !text || text->type != XML_TEXT_NODE || text->next) return 0;
    *out = (const char *)text->content;
    return *out && **out;
}

static int named(xmlNode *node, const char *name) {
    return xmlStrEqual(node->name, BAD_CAST name);
}

static int page(xmlDoc *doc, const char *bucket, const char *prefix, const char *token,
                uint64_t max_keys, char *out, uint64_t *size) {
    xmlNode *root = xmlDocGetRootElement(doc);
    if (!root || !named(root, "ListBucketResult") || doc->intSubset || doc->extSubset) return 0;
    const char *name = NULL, *base = NULL, *limit = NULL, *count = NULL;
    const char *more = NULL, *next = NULL, *echo = NULL, *last = NULL;
    size_t n = 0, used = 0;
    for (xmlNode *node = xmlFirstElementChild(root); node; node = xmlNextElementSibling(node)) {
        if (named(node, "Contents")) {
            const char *key = NULL;
            for (xmlNode *item = xmlFirstElementChild(node); item; item = xmlNextElementSibling(item))
                if (named(item, "Key") && !field(item, &key)) return 0;
            if (!key || ++n > max_keys || strlen(key) > 1024 ||
                strncmp(key, prefix, strlen(prefix)) || (last && strcmp(key, last) <= 0)) return 0;
            last = key;
            size_t len = strlen(key) + 1;
            memcpy(out + used, key, len);
            used += len;
        } else if (named(node, "Name")) {
            if (!field(node, &name)) return 0;
        } else if (named(node, "Prefix")) {
            if (!field(node, &base)) return 0;
        } else if (named(node, "MaxKeys")) {
            if (!field(node, &limit)) return 0;
        } else if (named(node, "KeyCount")) {
            if (!field(node, &count)) return 0;
        } else if (named(node, "IsTruncated")) {
            if (!field(node, &more)) return 0;
        } else if (named(node, "NextContinuationToken")) {
            if (!field(node, &next)) return 0;
        } else if (named(node, "ContinuationToken")) {
            if (!field(node, &echo)) return 0;
        } else return 0; // No delimiter, common prefixes or encoded names requested.
    }
    char decimal[24];
    snprintf(decimal, sizeof(decimal), "%zu", (size_t)max_keys);
    if (!name || strcmp(name, bucket) || !base || strcmp(base, prefix) ||
        !limit || strcmp(limit, decimal) || (echo && strcmp(echo, token))) return 0;
    // rclone omits KeyCount for an empty prefix.
    snprintf(decimal, sizeof(decimal), "%zu", n);
    if ((count ? strcmp(count, decimal) : n != 0) || !more ||
        strcmp(more, next ? "true" : "false")) return 0;
    if (next) {
        if (!n || !strcmp(next, token) || strlen(next) > 4096) return 0;
        memcpy(out + used, next, strlen(next));
        used += strlen(next);
    }
    *size = used;
    return 1;
}

char *zdb_s3_list(const char *url, const char *bucket, const char *prefix,
                  const char *token, uint64_t max_keys, uint64_t *size) {
    if (!max_keys || max_keys > 64) return NULL;
    char *escaped = curl_easy_escape(NULL, token, 0);
    if (!escaped) return NULL;
    char *request = curl_maprintf("%s%s%s", url, *token ? "&continuation-token=" : "", escaped);
    curl_free(escaped);
    if (!request) return NULL;
    int32_t status;
    uint64_t length;
    char *body = zdb_s3_get(request, 262144, &length, &status, NULL, 0, NULL);
    curl_free(request);
    if (!body) return NULL;
    // Without NOENT or DTDLOAD no version loads external entities, and page()
    // rejects any DTD. libxml2 2.13 can also refuse them outright.
    int options = XML_PARSE_NONET | XML_PARSE_NOERROR | XML_PARSE_NOWARNING;
#if LIBXML_VERSION >= 21300
    options |= XML_PARSE_NO_XXE;
#endif
    xmlDoc *doc = xmlReadMemory(body, (int)length, NULL, "UTF-8", options);
    free(body);
    if (!doc) return NULL;
    char *out = malloc(max_keys * 1025 + 4096);
    if (out && !page(doc, bucket, prefix, token, max_keys, out, size)) {
        free(out);
        out = NULL;
    }
    xmlFreeDoc(doc);
    return out;
}
