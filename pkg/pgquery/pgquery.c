#include <pg_query.h>
#include <string.h>
#include <stdlib.h>
#include "raw_nodes.h"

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

// A tape is a sequence of complete statements. Tags and flags are bytes,
// counts and one-based positions are little-endian u32, and strings have
// a u32 byte length. No pointers into PostgreSQL survive the parse.
typedef struct { char *data; size_t len, cap; } Tape;

static bool append(Tape *t, const void *src, size_t n) {
    if (n > UINT32_MAX - t->len) return false;
    if (t->len + n > t->cap) {
        size_t cap = 2 * (t->len + n) + 256;
        char *p = realloc(t->data, cap);
        if (!p) return false;
        t->data = p;
        t->cap = cap;
    }
    memcpy(t->data + t->len, src, n);
    t->len += n;
    return true;
}

static bool tag(Tape *t, uint8_t value) { return append(t, &value, 1); }
static bool word(Tape *t, uint32_t value) { return append(t, &value, 4); }
static bool position(Tape *t, int loc) {
    return word(t, loc < 0 || loc == INT32_MAX ? 0 : (uint32_t)loc + 1);
}
static bool string(Tape *t, const char *s) {
    size_t n = s ? strlen(s) : 0;
    return n <= UINT32_MAX && word(t, n) && (!n || append(t, s, n));
}
static int count(List *list) { return list ? list->length : 0; }
static Node *one(List *list) { return count(list) == 1 ? list->elements[0] : NULL; }
static bool is(Node *n, NodeTag type) { return n && n->type == type; }
static bool named(List *list, const char *name) {
    Node *n = one(list);
    return is(n, T_String) && !strcmp(((String *)n)->sval, name);
}

static bool operand(Tape *t, Node *node, bool allow_default) {
    if (is(node, T_ParamRef)) {
        ParamRef *p = (ParamRef *)node;
        return p->number >= 0 && position(t, p->location) && tag(t, '$') && word(t, p->number);
    }
    if (allow_default && is(node, T_SetToDefault))
        return position(t, ((SetToDefault *)node)->location) && tag(t, 'd');
    if (!is(node, T_A_Const)) return false;
    A_Const *v = (A_Const *)node;
    if (!position(t, v->location)) return false;
    if (v->isnull) return tag(t, 'n');
    switch (v->val.node.type) {
    case T_Integer: return tag(t, 'i') && word(t, v->val.ival.ival);
    case T_Boolean: return tag(t, v->val.boolval.boolval ? 't' : 'f');
    case T_Float: return tag(t, 'r') && string(t, v->val.sval.sval);
    case T_String: return tag(t, 's') && string(t, v->val.sval.sval);
    default: return false;
    }
}

static bool relation(Tape *t, RangeVar *r) {
    return r && r->type == T_RangeVar && !r->catalogname && !r->alias && r->inh &&
        r->relpersistence == 'p' && position(t, r->location) &&
        string(t, r->schemaname) && string(t, r->relname);
}

// Qualified projections and transition expressions stay with the general
// decoder. A star is never a filter, sort column or aliased result.
static bool column(Tape *t, Node *node, bool star) {
    if (!is(node, T_ColumnRef)) return false;
    ColumnRef *ref = (ColumnRef *)node;
    Node *field = one(ref->fields);
    if (star && is(field, T_A_Star)) return position(t, ref->location) && string(t, NULL);
    return is(field, T_String) && position(t, ref->location) && string(t, ((String *)field)->sval);
}

static bool targets(Tape *t, List *list, bool aliases) {
    if (!word(t, count(list))) return false;
    for (int i = 0; i < count(list); i++) {
        ResTarget *r = (ResTarget *)list->elements[i];
        if (r->type != T_ResTarget || r->indirection || (r->name && !aliases) ||
            !column(t, r->val, !r->name) || !string(t, r->name)) return false;
    }
    return true;
}

static bool returning(Tape *t, ReturningClause *r) {
    if (!r) return word(t, 0);
    return !r->options && r->exprs && targets(t, r->exprs, false);
}

static bool predicate(Tape *t, Node *n, bool allow_range) {
    if (!n) return tag(t, 0);
    if (is(n, T_NullTest)) {
        NullTest *x = (NullTest *)n;
        return tag(t, x->nulltesttype ? '!' : 'n') && column(t, x->arg, false) && position(t, x->location);
    }
    if (!is(n, T_A_Expr)) return false;
    A_Expr *e = (A_Expr *)n;
    bool in = e->kind == 6; // AEXPR_IN
    if (!in && e->kind != 0) return false; // AEXPR_OP
    uint8_t op = '=';
    if (!named(e->name, "=")) {
        if (in || !allow_range) return false; // NOT IN and non-equality writes
        if (named(e->name, "<>")) op = '#';
        else if (named(e->name, "<")) op = '<';
        else if (named(e->name, "<=")) op = 'l';
        else if (named(e->name, ">")) op = '>';
        else if (named(e->name, ">=")) op = 'g';
        else return false;
    }
    bool flip = !in && is(e->rexpr, T_ColumnRef);
    if (flip) {
        switch (op) {
        case '<': op = '>'; break;
        case '>': op = '<'; break;
        case 'l': op = 'g'; break;
        case 'g': op = 'l'; break;
        }
    }
    if (!tag(t, op) || !column(t, flip ? e->rexpr : e->lexpr, false) || !position(t, e->location)) return false;
    if (!in) return word(t, 1) && operand(t, flip ? e->lexpr : e->rexpr, false);
    if (!is(e->rexpr, T_List)) return false;
    List *list = (List *)e->rexpr;
    if (!count(list) || !word(t, count(list))) return false;
    for (int i = 0; i < count(list); i++)
        if (!operand(t, list->elements[i], false)) return false;
    return true;
}

// OR uses the existing IN tape only for like-typed operands. In particular,
// grouping unknown strings with numeric literals can change their coercion.
// Keep the count offset, not a pointer: operand() may reallocate the tape.
typedef struct {
    const char *name;
    size_t offset;
    uint32_t size;
    NodeTag type;
} Alternatives;

static bool alternatives(Tape *t, Node *n, Alternatives *out) {
    if (is(n, T_BoolExpr)) {
        BoolExpr *group = (BoolExpr *)n;
        if (group->boolop != OR_EXPR || count(group->args) < 2) return false;
        for (int i = 0; i < count(group->args); i++)
            if (!alternatives(t, group->args->elements[i], out)) return false;
        return true;
    }
    if (!is(n, T_A_Expr)) return false;
    A_Expr *e = (A_Expr *)n;
    if ((e->kind != 0 && e->kind != 6) || !named(e->name, "=")) return false;
    bool flip = e->kind == 0 && is(e->rexpr, T_ColumnRef);
    Node *col = flip ? e->rexpr : e->lexpr;
    Node *arg = flip ? e->lexpr : e->rexpr;
    if (!is(col, T_ColumnRef)) return false;
    List *fields = ((ColumnRef *)col)->fields;
    if (!out->name) {
        if (!tag(t, '=') || !column(t, col, false) || !position(t, e->location)) return false;
        out->name = ((String *)one(fields))->sval;
        out->offset = t->len;
        if (!word(t, 0)) return false;
    } else if (!named(fields, out->name)) return false;
    List *list = e->kind == 6 && is(arg, T_List) ? (List *)arg : NULL;
    if (e->kind == 6 && !count(list)) return false;
    for (int i = 0; i < (list ? count(list) : 1); i++) {
        Node *item = list ? list->elements[i] : arg;
        // Parameters need separate operator positions and type inference.
        // An initial NULL cannot supply a later operator's error position.
        if (!is(item, T_A_Const)) return false;
        A_Const *value = (A_Const *)item;
        if (!value->isnull) {
            NodeTag type = value->val.node.type;
            if (type == T_Float || (out->size && type != out->type)) return false;
            out->type = type;
        }
        if (!operand(t, item, false)) return false;
        out->size++;
    }
    return true;
}

// A standalone BETWEEN supplies two inclusive comparisons at the original
// operator position. Compound ranges keep the complete catalog expression.
static bool select_terms(Tape *t, Node *n, bool root) {
    if (root && is(n, T_A_Expr) && ((A_Expr *)n)->kind == 10) { // AEXPR_BETWEEN
        A_Expr *e = (A_Expr *)n;
        if (!is(e->rexpr, T_List)) return false;
        List *bounds = (List *)e->rexpr;
        if (count(bounds) != 2) return false;
        for (int i = 0; i < 2; i++)
            if (!tag(t, i ? 'l' : 'g') || !column(t, e->lexpr, false) || !position(t, e->location) ||
                !word(t, 1) || !operand(t, bounds->elements[i], false)) return false;
        return true;
    }
    if (!is(n, T_BoolExpr)) return n && predicate(t, n, true);
    BoolExpr *expr = (BoolExpr *)n;
    if (expr->boolop == OR_EXPR) {
        Alternatives out = {0};
        if (!alternatives(t, n, &out)) return false;
        memcpy(t->data + out.offset, &out.size, sizeof out.size);
        return true;
    }
    if (expr->boolop != AND_EXPR || count(expr->args) < 2) return false;
    for (int i = 0; i < count(expr->args); i++)
        if (!select_terms(t, expr->args->elements[i], false)) return false;
    return true;
}

static bool plain(SelectStmt *s) {
    return !s->distinctClause && !s->intoClause && !s->groupClause && !s->groupDistinct &&
        !s->havingClause && !s->windowClause && !s->withClause && !s->op && !s->all && !s->larg && !s->rarg;
}

static bool insert_rows(Tape *t, InsertStmt *s) {
    if (s->withClause || s->onConflictClause || s->override || !relation(t, s->relation) ||
        !word(t, count(s->cols))) return false;
    for (int i = 0; i < count(s->cols); i++) {
        ResTarget *r = (ResTarget *)s->cols->elements[i];
        if (r->type != T_ResTarget || r->val || r->indirection || !r->name ||
            !position(t, r->location) || !string(t, r->name)) return false;
    }
    if (!returning(t, s->returningClause)) return false;
    if (!s->selectStmt) return word(t, 1) && word(t, 0);
    if (!is(s->selectStmt, T_SelectStmt)) return false;
    SelectStmt *v = (SelectStmt *)s->selectStmt;
    if (!plain(v) || !v->valuesLists || v->fromClause || v->whereClause || v->targetList ||
        v->sortClause || v->lockingClause || v->limitOffset || v->limitCount || v->limitOption ||
        !word(t, count(v->valuesLists))) return false;
    for (int i = 0; i < count(v->valuesLists); i++) {
        List *row = (List *)v->valuesLists->elements[i];
        if (row->type != T_List || !word(t, count(row))) return false;
        for (int j = 0; j < count(row); j++)
            if (!operand(t, row->elements[j], true)) return false;
    }
    return true;
}

static bool update_rows(Tape *t, UpdateStmt *s) {
    if (s->withClause || s->fromClause || !relation(t, s->relation) ||
        !s->targetList || !word(t, count(s->targetList))) return false;
    for (int i = 0; i < count(s->targetList); i++) {
        ResTarget *r = (ResTarget *)s->targetList->elements[i];
        if (r->type != T_ResTarget || r->indirection || !r->name || !position(t, r->location) ||
            !string(t, r->name) || !operand(t, r->val, i == 0)) return false;
    }
    return predicate(t, s->whereClause, false) && returning(t, s->returningClause);
}

static bool projection(Tape *t, SelectStmt *s) {
    ResTarget *r = (ResTarget *)one(s->targetList);
    if (!r || r->type != T_ResTarget || !is(r->val, T_FuncCall))
        return tag(t, 0) && targets(t, s->targetList, true);
    FuncCall *f = (FuncCall *)r->val;
    return !s->sortClause && !s->lockingClause && !r->indirection && named(f->funcname, "count") &&
        f->agg_star && !f->args && !f->agg_order && !f->agg_filter && !f->over &&
        !f->agg_within_group && !f->agg_distinct && !f->func_variadic &&
        tag(t, 1) && string(t, r->name ? r->name : "count");
}

static bool locking(Tape *t, List *clauses, const char *table) {
    if (!clauses) return tag(t, 0);
    LockingClause *lock = (LockingClause *)one(clauses);
    if (!lock || lock->type != T_LockingClause || lock->strength < 1 || lock->strength > 4 ||
        lock->waitPolicy < 0 || lock->waitPolicy > 2) return false;
    if (!tag(t, lock->strength) || !tag(t, lock->waitPolicy)) return false;
    int total = count(lock->lockedRels);
    int kept = 0, err_kind = 0, err_loc = 0;
    for (int i = 0; i < total; i++) {
        if (!is(lock->lockedRels->elements[i], T_RangeVar)) return false;
        if (err_kind) break;
        RangeVar *r = (RangeVar *)lock->lockedRels->elements[i];
        if (!r->relname) return false;
        kept++;
        if (r->schemaname || r->catalogname) { err_kind = 1; err_loc = r->location; }
        else if (strcmp(r->relname, table)) { err_kind = 2; err_loc = r->location; }
    }
    if (!word(t, kept)) return false;
    for (int i = 0; i < kept; i++) {
        RangeVar *r = (RangeVar *)lock->lockedRels->elements[i];
        if (!string(t, r->relname)) return false;
    }
    return tag(t, err_kind) && (!err_kind || position(t, err_loc));
}

static bool select_rows(Tape *t, SelectStmt *s) {
    if (!plain(s) || s->valuesLists || !is(one(s->fromClause), T_RangeVar)) return false;
    RangeVar *r = (RangeVar *)one(s->fromClause);
    if (!strncmp(r->relname, "pg_", 3) || (r->schemaname &&
        (!strcmp(r->schemaname, "pg_catalog") || !strcmp(r->schemaname, "information_schema")))) return false;
    if (!relation(t, r) || !projection(t, s) ||
        (s->whereClause && !select_terms(t, s->whereClause, true)) || !tag(t, 0)) return false;
    if (s->sortClause) {
        SortBy *b = (SortBy *)one(s->sortClause);
        if (!b || b->type != T_SortBy || b->sortby_nulls || b->useOp || b->sortby_dir > 2 ||
            !tag(t, b->sortby_dir == 2 ? 2 : 1) || !column(t, b->node, false)) return false;
    } else if (!tag(t, 0)) return false;
    if (s->limitOption != (s->limitCount || s->limitOffset)) return false;
    return tag(t, s->limitCount != NULL) && (!s->limitCount || operand(t, s->limitCount, false)) &&
        tag(t, s->limitOffset != NULL) && (!s->limitOffset || operand(t, s->limitOffset, false)) &&
        locking(t, s->lockingClause, r->relname);
}

static bool characteristics(Tape *t, int kind, List *options) {
    if (!options || !tag(t, 'B') || !tag(t, kind) || !word(t, count(options))) return false;
    for (int i = 0; i < count(options); i++) {
        DefElem *d = (DefElem *)options->elements[i];
        if (d->type != T_DefElem || d->defnamespace || !is(d->arg, T_A_Const) ||
            !string(t, d->defname) || !operand(t, d->arg, false)) return false;
    }
    return true;
}

static bool statement(Tape *t, Node *n) {
    switch (n->type) {
    case T_InsertStmt: return tag(t, 'I') && insert_rows(t, (InsertStmt *)n);
    case T_SelectStmt: return tag(t, 'S') && select_rows(t, (SelectStmt *)n);
    case T_UpdateStmt: return tag(t, 'U') && update_rows(t, (UpdateStmt *)n);
    case T_DeleteStmt: {
        DeleteStmt *s = (DeleteStmt *)n;
        return !s->usingClause && !s->withClause && tag(t, 'D') && relation(t, s->relation) &&
            predicate(t, s->whereClause, false) && returning(t, s->returningClause);
    }
    case T_VariableSetStmt: {
        VariableSetStmt *v = (VariableSetStmt *)n;
        if (v->kind != 3 || v->is_local || !v->name) return false; // VAR_SET_MULTI
        if (!strcmp(v->name, "TRANSACTION")) return characteristics(t, 2, v->args);
        if (!strcmp(v->name, "SESSION CHARACTERISTICS")) return characteristics(t, 3, v->args);
        return false;
    }
    case T_TransactionStmt: {
        TransactionStmt *x = (TransactionStmt *)n;
        if (x->options) return x->kind <= 1 && characteristics(t, x->kind, x->options);
        return !x->gid && x->kind <= 6 && tag(t, 'T') &&
            tag(t, x->kind) && tag(t, x->chain) && string(t, x->savepoint_name);
    }
    default: return false;
    }
}

// A miss projects the original entire tree to JSON in the same context.
// Error strings, stderr and the result buffer follow pg_query_free_parse_result.
static char *copy_cstr(const unsigned char *sql, size_t len, char *stack_buf, size_t stack_cap) {
    char *buf = len < stack_cap ? stack_buf : (char *)malloc(len + 1);
    if (!buf) return NULL;
    if (len) memcpy(buf, sql, len);
    buf[len] = '\0';
    return buf;
}

PgQueryParseResult zdb_parse_slice(const unsigned char *sql, size_t len) {
    char scratch[4096];
    char *cstr = copy_cstr(sql, len, scratch, sizeof(scratch));
    if (!cstr) {
        PgQueryParseResult empty = {0};
        return empty;
    }
    PgQueryParseResult res = pg_query_parse(cstr);
    if (cstr != scratch) free(cstr);
    return res;
}

PgQueryParseResult zdb_parse_tape(const unsigned char *raw_sql, size_t raw_len, uint64_t *size) {
    char scratch[4096];
    char *sql = copy_cstr(raw_sql, raw_len, scratch, sizeof(scratch));
    if (!sql) {
        *size = 0;
        PgQueryParseResult empty = {0};
        return empty;
    }
    void *ctx = pg_query_enter_memory_context();
    RawParse parsed = pg_query_raw_parse(sql, PG_QUERY_PARSE_DEFAULT);
    if (sql != scratch) free(sql);
    PgQueryParseResult result = { NULL, parsed.stderr_buffer, parsed.error };
    *size = 0;
    if (!parsed.error) {
        Tape t = {0};
        bool ok = word(&t, count(parsed.tree));
        for (int i = 0; ok && i < count(parsed.tree); i++) {
            RawStmt *raw = (RawStmt *)parsed.tree->elements[i];
            ok = raw->type == T_RawStmt && statement(&t, raw->stmt);
        }
        if (ok) {
            result.parse_tree = t.data;
            *size = t.len;
        } else {
            free(t.data);
            const char *json = pg_query_nodes_to_json(parsed.tree);
            size_t len = strlen(json) + 1;
            result.parse_tree = malloc(len);
            if (result.parse_tree) memcpy(result.parse_tree, json, len);
        }
    }
    pg_query_exit_memory_context(ctx);
    return result;
}

void zdb_copy_tape(const PgQueryParseResult *result, unsigned char *out, size_t size) {
    memcpy(out, result->parse_tree, size);
}
