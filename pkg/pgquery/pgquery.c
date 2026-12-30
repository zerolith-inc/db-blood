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

// Use the pinned PostgreSQL scanner's dictionary. Only non-keywords and
// UNRESERVED_KEYWORD (0) are ordinary identifiers in every supported slot.
// The static library exports these symbols but omits its backend headers.
struct ScanKeywordList;
extern const struct ScanKeywordList ScanKeywords;
extern const uint8_t ScanKeywordCategories[];
extern int ScanKeywordLookup(const char *, const struct ScanKeywordList *);

int32_t zdb_plain_name(const unsigned char *word, size_t size) {
    char name[63];
    if (!size || size >= sizeof(name)) return 0;
    memcpy(name, word, size);
    name[size] = '\0';
    int keyword = ScanKeywordLookup(name, &ScanKeywords);
    return keyword < 0 || ScanKeywordCategories[keyword] == 0;
}
