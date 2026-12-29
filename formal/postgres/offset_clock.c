// Loaded only by the agent work process test. Shift the tested server's UTC
// by the seconds in a file, leaving monotonic time and the host clock alone.
#include <stdio.h>
#include <stdlib.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

int clock_gettime(clockid_t id, struct timespec *ts) {
    int result = syscall(SYS_clock_gettime, id, ts);
    if (id != CLOCK_REALTIME)
        return result;

    long offset = 0;
    FILE *file = fopen(getenv("TEST_CLOCK_OFFSET"), "r");
    if (file) {
        if (fscanf(file, "%ld", &offset) != 1)
            offset = 0;
        fclose(file);
    }
    ts->tv_sec += offset;
    return result;
}
