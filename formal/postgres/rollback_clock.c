// Loaded only by the local process test. Freeze UTC at the test's start,
// then step back one second after the transaction appends its WAL frame.
#include <stdlib.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

int clock_gettime(clockid_t id, struct timespec *ts) {
    if (id != CLOCK_REALTIME)
        return syscall(SYS_clock_gettime, id, ts);

    struct stat wal;
    ts->tv_sec = atol(getenv("TEST_UTC"));
    ts->tv_nsec = 0;
    if (!stat(getenv("TEST_WAL"), &wal) && wal.st_size > atol(getenv("TEST_OFFSET")))
        ts->tv_sec--;
    return 0;
}
