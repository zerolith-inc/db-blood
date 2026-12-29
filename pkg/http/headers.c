#include <llhttp.h>
#include <stdbool.h>
#include <string.h>
#include <strings.h>

// One contiguous input per execute, so each completed token has one span.
// Return offsets into the caller's buffer, never borrowed pointers.
typedef struct {
    int64_t end;
    uint64_t length, method_end, target, target_len, status;
    uint64_t authorization;
    uint32_t authorization_len, authorizations;
} Headers;

typedef struct {
    Headers headers;
    const char *input;
    bool http, any_host, host_field, authorization_field, has_host, invalid_host;
} Capture;

// llhttp also accepts RTSP with the same major and minor numbers.
static int protocol(llhttp_t *p, const char *at, size_t len) {
    Capture *c = p->data;
    c->http = len == 4 && memcmp(at, "HTTP", 4) == 0;
    return 0;
}

static int method(llhttp_t *p, const char *at, size_t len) {
    Capture *c = p->data;
    if (at != c->input) return HPE_USER;
    c->headers.method_end = len;
    return 0;
}

static int target(llhttp_t *p, const char *at, size_t len) {
    Capture *c = p->data;
    c->headers.target = at - c->input;
    c->headers.target_len = len;
    return 0;
}

static int field(llhttp_t *p, const char *at, size_t len) {
    Capture *c = p->data;
    c->host_field = len == 4 && strncasecmp(at, "Host", 4) == 0;
    c->authorization_field = len == 13 && strncasecmp(at, "Authorization", 13) == 0;
    // Count the field itself. An empty value must never look like an absent one.
    c->headers.authorizations += c->authorization_field;
    return 0;
}

static int value(llhttp_t *p, const char *at, size_t len) {
    Capture *c = p->data;
    if (!c->host_field && !c->authorization_field) return 0;
    while (len && (at[len - 1] == ' ' || at[len - 1] == '\t')) len--;
    if (c->authorization_field) {
        c->headers.authorization = at - c->input;
        c->headers.authorization_len = len;
        return 0;
    }
    // A callback can also be a prefix at the end of the input. Only
    // interpret this result once on_headers_complete has paused the parser.
    // A remote client names the address it dialed. TLS and the bearer token
    // authenticate that request, so only require a single nonempty value.
    c->invalid_host = c->has_host || (c->any_host ? !len : len != 9 || strncasecmp(at, "localhost", 9));
    c->has_host = true;
    return 0;
}

static int complete(llhttp_t *p) {
    Capture *c = p->data;
    if (!c->http || p->http_major != 1 || p->http_minor != 1 ||
        (p->flags & (F_TRANSFER_ENCODING | F_UPGRADE | F_CONNECTION_UPGRADE)))
        return -1;
    if (p->type == HTTP_REQUEST && (!c->has_host || c->invalid_host || c->headers.authorizations > 1)) return -1;
    if (p->type == HTTP_RESPONSE && !(p->flags & F_CONTENT_LENGTH)) return -1;
    return HPE_PAUSED;
}

// Mode 0 is a local request, 1 a response and 2 a remote request.
Headers zdb_http_headers(const char *input, size_t len, int32_t mode) {
    bool response = mode == 1;
    Capture c = {.input = input, .any_host = mode == 2};
    llhttp_settings_t settings;
    llhttp_settings_init(&settings);
    if (!response) {
        settings.on_method = method;
        settings.on_url = target;
        settings.on_header_field = field;
        settings.on_header_value = value;
    }
    settings.on_protocol = protocol;
    settings.on_headers_complete = complete;
    llhttp_t p;
    llhttp_init(&p, response ? HTTP_RESPONSE : HTTP_REQUEST, &settings);
    p.data = &c;
    llhttp_errno_t err = llhttp_execute(&p, input, len);
    if (err == HPE_OK) return (Headers){0};
    if (err != HPE_PAUSED) return (Headers){.end = -1};
    c.headers.end = llhttp_get_error_pos(&p) - input;
    c.headers.length = p.content_length;
    c.headers.status = p.status_code;
    return c.headers;
}
