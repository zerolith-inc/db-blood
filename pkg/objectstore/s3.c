#define _GNU_SOURCE
#include <curl/curl.h>
#include <curl/mprintf.h>
#include <libxml/parser.h>
#include <stdint.h>
#include <inttypes.h>
#include <stdatomic.h>
#include <time.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

// Cancel current and subsequent transfers before joining worker threads.
static atomic_bool stopping;

void objectstore_cancel(void) {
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

// The multi handle owns the connection cache. Keep both handles local to
// one worker and release the pool when that worker exits.
struct transport { CURL *easy; CURLM *multi; };
static pthread_once_t transport_once = PTHREAD_ONCE_INIT;
static pthread_key_t transport_key;
static int transport_ready;

static void release_transport(void *ptr) {
    struct transport *t = ptr;
    if (t->easy) curl_easy_cleanup(t->easy);
    if (t->multi) curl_multi_cleanup(t->multi);
    free(t);
}

static void init_transport(void) {
    transport_ready = pthread_key_create(&transport_key, release_transport) == 0;
}

static CURL *request_handle(void) {
    if (pthread_once(&transport_once, init_transport) || !transport_ready) return NULL;
    struct transport *t = pthread_getspecific(transport_key);
    if (t) return t->easy;
    t = calloc(1, sizeof(*t));
    if (!t) return NULL;
    t->easy = curl_easy_init();
    t->multi = curl_multi_init();
    if (!t->easy || !t->multi || pthread_setspecific(transport_key, t)) {
        release_transport(t);
        return NULL;
    }
    return t->easy;
}

// easy_perform can sleep a full second between progress callbacks on
// an idle socket. Bound that sleep even while a gateway buffers a PUT.
static int perform(CURL *curl) {
    struct transport *t = pthread_getspecific(transport_key);
    CURLM *multi = t->multi;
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
    return ok;
}

// Capture the strong ETag from the same GET as the object. Never use a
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

// A 206 alone does not establish which bytes arrived. Require exactly one
// Content-Range for the requested inclusive endpoints and a numeric extent.
static int range_extent(CURL *curl, const char *interval, uint64_t *extent) {
    struct curl_header *header;
    if (curl_easy_header(curl, "Content-Range", 0, CURLH_HEADER, -1, &header) != CURLHE_OK ||
        header->amount != 1) return 0;
    const char *value = header->value;
    size_t n = strlen(interval);
    if (strncmp(value, "bytes ", 6) || strncmp(value + 6, interval, n) ||
        value[6 + n] != '/' || !value[7 + n]) return 0;
    uint64_t total = 0;
    for (const char *p = value + 7 + n; *p; ++p) {
        if (*p < '0' || *p > '9' || total > (UINT64_MAX - (*p - '0')) / 10) return 0;
        total = total * 10 + (*p - '0');
    }
    *extent = total;
    return 1;
}

// UINT64_MAX requests the complete object. An empty interval uses HEAD
// because even bytes=0-0 is unsatisfiable on an empty object. Limit the
// transfer itself, including when a server ignores Range or omits a size.
char *objectstore_get(const char *url, uint64_t limit, uint64_t offset, uint64_t requested,
                      uint64_t *size, uint64_t *extent, int32_t *status,
                      unsigned char *tag, size_t capacity, uint64_t *tag_size) {
    int whole = requested == UINT64_MAX;
    if (!whole && (offset > limit || requested > limit - offset)) return NULL;
    CURL *curl = request_handle();
    if (!curl) return NULL;
    char *bytes = NULL;
    size_t length = 0;
    FILE *stream = open_memstream(&bytes, &length);
    struct progress p;
    char interval[48];
    long code = 0;
    int ok = stream && setup(curl, url, whole || !requested ? limit : requested, &p) &&
        curl_easy_setopt(curl, CURLOPT_WRITEDATA, stream) == CURLE_OK;
    if (ok && !requested) ok = curl_easy_setopt(curl, CURLOPT_NOBODY, 1L) == CURLE_OK;
    if (ok && !whole && requested) {
        snprintf(interval, sizeof(interval), "%" PRIu64 "-%" PRIu64, offset, offset + requested - 1);
        ok = curl_easy_setopt(curl, CURLOPT_RANGE, interval) == CURLE_OK;
    }
    ok = ok && perform(curl) &&
        curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &code) == CURLE_OK;
    if (stream && fclose(stream) != 0) ok = 0;
    *status = ok ? code : 0;
    if (ok && !requested) {
        curl_off_t total;
        ok = code == 200 && !length &&
            curl_easy_getinfo(curl, CURLINFO_CONTENT_LENGTH_DOWNLOAD_T, &total) == CURLE_OK &&
            total >= 0 && (uint64_t)total >= offset && (uint64_t)total <= limit;
        if (ok) *extent = (uint64_t)total;
    } else if (ok && !whole) {
        ok = code == 206 && length == requested && range_extent(curl, interval, extent) &&
            *extent >= offset + requested && *extent <= limit;
    } else if (ok) {
        ok = code == 200 && length <= limit;
        *extent = length;
    }
    if (ok && capacity) ok = read_tag(curl, tag, capacity, tag_size);
    curl_easy_reset(curl);
    if (!ok) {
        free(bytes);
        return NULL;
    }
    *size = length;
    return bytes;
}

void objectstore_take(char *bytes, unsigned char *out, size_t size) {
    if (size) memcpy(out, bytes, size);
    free(bytes);
}

static size_t discard(char *ptr, size_t size, size_t n, void *arg) {
    (void)ptr;
    (void)arg;
    return size * n;
}

int32_t objectstore_put(const char *url, const unsigned char *data, size_t size, const char *condition) {
    CURL *curl = request_handle();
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
    curl_easy_reset(curl);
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

char *objectstore_list(const char *url, const char *bucket, const char *prefix,
                  const char *token, uint64_t max_keys, uint64_t *size) {
    if (!max_keys || max_keys > 64) return NULL;
    char *escaped = curl_easy_escape(NULL, token, 0);
    if (!escaped) return NULL;
    char *request = curl_maprintf("%s%s%s", url, *token ? "&continuation-token=" : "", escaped);
    curl_free(escaped);
    if (!request) return NULL;
    int32_t status;
    uint64_t length, extent;
    char *body = objectstore_get(request, 262144, 0, UINT64_MAX, &length, &extent, &status, NULL, 0, NULL);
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
