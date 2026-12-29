// Stop the release server after a real socket write. The verifier can
// inspect the reply and queue the next input before the server continues.
#include <signal.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <sys/syscall.h>
#include <unistd.h>
#include <time.h>

ssize_t send(int fd, const void *data, size_t size, int flags) {
    ssize_t n = syscall(SYS_sendto, fd, data, size, flags, NULL, 0);
    if (n > 0 && access(getenv("TEST_STEP"), F_OK) == 0)
        raise(SIGSTOP);
    return n;
}

// The holder is the only writer during this step. Consume the gate
// once so all remaining syncs in the same commit run normally.
int fsync(int fd) {
    int rc = syscall(SYS_fsync, fd);
    const char *gate = getenv("TEST_COMMIT");
    if (rc == 0 && gate && access(gate, F_OK) == 0 && unlink(gate) == 0)
        raise(SIGSTOP);
    return rc;
}

// After the mover's reply, selection reads the live roots and then
// resume_live samples the dispatch time for the waiting DROP INDEX.
int clock_gettime(clockid_t id, struct timespec *ts) {
    static unsigned samples;
    int rc = syscall(SYS_clock_gettime, id, ts);
    const char *gate = getenv("TEST_RETRY");
    if (rc == 0 && id == CLOCK_REALTIME && gate && access(gate, F_OK) == 0 &&
        ++samples == 2 && unlink(gate) == 0)
        raise(SIGSTOP);
    return rc;
}
