#include <server/postgres_fe.h>
#include <server/common/pg_lzcompress.h>
#include <pthread.h>
#include <stdint.h>

// pg_lzcompress.c reuses static history arrays across calls. Only the
// compressor needs serialization, not the allocation or the SQL operation.
int32 zdb_pglz_size(const unsigned char *src, size_t len) {
    static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
    if (len > INT32_MAX) return -1;
    char *dest = malloc(PGLZ_MAX_OUTPUT(len));
    if (!dest) return -2;
    pthread_mutex_lock(&lock);
    int32 size = pglz_compress((const char *)src, (int32)len, dest, PGLZ_strategy_default);
    pthread_mutex_unlock(&lock);
    free(dest);
    return size;
}
