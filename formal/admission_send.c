// Stop the release server after a real socket write. The verifier can
// inspect the reply and queue the next input before the server continues.
#include <signal.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <sys/syscall.h>
#include <unistd.h>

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
