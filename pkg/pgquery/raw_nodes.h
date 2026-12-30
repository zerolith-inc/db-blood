// libpg_query exposes the raw parser in its archive but installs only the
// public pg_query.h. These are the layouts used here from its pinned
// src/postgres/include/nodes/{pg_list,value,primnodes,parsenodes}.h.
// Check these against that source before changing the libpg_query pin.
// PostgreSQL (c) 1996-2025 PostgreSQL Global Development Group.
#if PG_VERSION_NUM != 180004 || __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error "Review the raw parser ABI and tape encoding for this target"
#endif

typedef enum {
    T_Invalid = 0,
#include <server/nodes/nodetags.h>
} NodeTag;

typedef struct { NodeTag type; } Node;
typedef struct { NodeTag type; int length, max_length; Node **elements; } List;
typedef struct { NodeTag type; Node *stmt; int stmt_location, stmt_len; } RawStmt;
typedef struct { NodeTag type; char *sval; } String;
typedef struct { NodeTag type; int number, location; } ParamRef;
typedef struct { NodeTag type; unsigned typeId; int typeMod; unsigned collation; int location; } SetToDefault;
typedef struct {
    NodeTag type;
    union {
        Node node;
        struct { NodeTag type; int ival; } ival;
        struct { NodeTag type; bool boolval; } boolval;
        String sval;
    } val;
    bool isnull;
    int location;
} A_Const;
typedef struct { NodeTag type; List *fields; int location; } ColumnRef;
typedef struct { NodeTag type; char *name; List *indirection; Node *val; int location; } ResTarget;
typedef struct { NodeTag type; List *options, *exprs; } ReturningClause;
typedef struct {
    NodeTag type;
    char *catalogname, *schemaname, *relname;
    bool inh;
    char relpersistence;
    void *alias;
    int location;
} RangeVar;
typedef struct {
    NodeTag type;
    int kind;
    List *name;
    Node *lexpr, *rexpr;
    int rexpr_list_start, rexpr_list_end, location;
} A_Expr;
typedef enum { AND_EXPR, OR_EXPR, NOT_EXPR } BoolExprType;
typedef struct { NodeTag type; BoolExprType boolop; List *args; int location; } BoolExpr;
typedef struct { NodeTag type; Node *arg; int nulltesttype; bool argisrow; int location; } NullTest;
typedef struct {
    NodeTag type;
    List *funcname, *args, *agg_order;
    Node *agg_filter, *over;
    bool agg_within_group, agg_star, agg_distinct, func_variadic;
    int funcformat, location;
} FuncCall;
typedef struct { NodeTag type; Node *node; int sortby_dir, sortby_nulls; List *useOp; int location; } SortBy;
typedef struct { NodeTag type; List *lockedRels; int strength, waitPolicy; } LockingClause;
typedef struct {
    NodeTag type;
    List *distinctClause;
    void *intoClause;
    List *targetList, *fromClause;
    Node *whereClause;
    List *groupClause;
    bool groupDistinct;
    Node *havingClause;
    List *windowClause, *valuesLists, *sortClause;
    Node *limitOffset, *limitCount;
    int limitOption;
    List *lockingClause;
    void *withClause;
    int op;
    bool all;
    Node *larg, *rarg;
} SelectStmt;
typedef struct {
    NodeTag type;
    RangeVar *relation;
    List *cols;
    Node *selectStmt, *onConflictClause;
    ReturningClause *returningClause;
    Node *withClause;
    int override;
} InsertStmt;
typedef struct {
    NodeTag type;
    RangeVar *relation;
    List *targetList;
    Node *whereClause;
    List *fromClause;
    ReturningClause *returningClause;
    Node *withClause;
} UpdateStmt;
typedef struct {
    NodeTag type;
    RangeVar *relation;
    List *usingClause;
    Node *whereClause;
    ReturningClause *returningClause;
    Node *withClause;
} DeleteStmt;
typedef struct {
    NodeTag type;
    int kind;
    List *options;
    char *savepoint_name, *gid;
    bool chain;
    int location;
} TransactionStmt;

typedef struct {
    NodeTag type;
    char *defnamespace, *defname;
    Node *arg;
    int defaction, location;
} DefElem;
typedef struct {
    NodeTag type;
    int kind;
    char *name;
    List *args;
    bool jumble_args, is_local;
    int location;
} VariableSetStmt;

typedef struct { List *tree; char *stderr_buffer; PgQueryError *error; } RawParse;
extern RawParse pg_query_raw_parse(const char *, int);
extern void *pg_query_enter_memory_context(void);
extern void pg_query_exit_memory_context(void *);
extern char *pg_query_nodes_to_json(const void *);
