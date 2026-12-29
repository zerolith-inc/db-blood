// Interrupt the last rename after the operator has synced the decision and
// data. All earlier durable writes use their real filesystem operations.
#include <signal.h>
#include <string.h>
#include <sys/syscall.h>
#include <unistd.h>

static void before_publish(const char *src, const char *dst) {
    if (strstr(src, "/.stage-") && strstr(dst, "/database-"))
        raise(SIGKILL);
}

int rename(const char *src, const char *dst) {
    before_publish(src, dst);
    return syscall(SYS_rename, src, dst);
}

int renameat(int from, const char *src, int to, const char *dst) {
    before_publish(src, dst);
    return syscall(SYS_renameat, from, src, to, dst);
}
