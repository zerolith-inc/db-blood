#include <pg_query.h>

// Borrow the JSON or diagnostic until pg_query_free_parse_result. Keep pointer
// dereferencing inside this adapter so Blood callers need no std.Unsafe.
const char *zdb_parse_text(const PgQueryParseResult *result, int *position) {
    if (!result->error) return result->parse_tree;
    *position = result->error->cursorpos;
    return result->error->message;
}
