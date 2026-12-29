#include <pg_query.h>
#include <string.h>

// Borrow the JSON or diagnostic until pg_query_free_parse_result. Keep pointer
// dereferencing inside this adapter so Blood callers need no std.Unsafe.
const char *blood_pgquery_text(const PgQueryParseResult *result, int *position, int *scanner) {
    if (!result->error) return result->parse_tree;
    *position = result->error->cursorpos;
    const char *source = result->error->funcname;
    *scanner = source && strcmp(source, "core_yylex") == 0;
    return result->error->message;
}
