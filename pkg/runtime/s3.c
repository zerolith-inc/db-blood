#define _GNU_SOURCE
#include <limits.h>
#include <fcntl.h>
#include <unistd.h>
#include <sys/statvfs.h>
#include <stdint.h>
#include <stdio.h>

// Query the filesystem of the already locked journal without opening a
// path or spending another descriptor. Zero fragments signal an error.
uint64_t zdb_s3_capacity(int32_t fd, uint64_t *blocks, uint64_t *files) {
    struct statvfs sample;
    if (fstatvfs(fd, &sample) != 0) return 0;
    *blocks = sample.f_bavail;
    *files = sample.f_favail;
    return sample.f_frsize;
}

// Linux OFD read locks are independent of the exclusive flock used for
// writer admission. Encode each live diagnostic as the length of a range
// on the owner's open directory description. The kernel drops both on
// last close, including SIGKILL. No new descriptor or disk space is needed.
static off_t health_offset(int32_t field) {
    return 0x5a444200 + 8 * field;
}

void zdb_s3_report(int32_t fd, int32_t field, int32_t value) {
    struct flock range = {.l_type = F_RDLCK, .l_whence = SEEK_SET,
                          .l_start = health_offset(field), .l_len = value};
    // Grow before trimming, so a change between two refusal reasons
    // never briefly looks like a successful admission.
    if (value && fcntl(fd, F_OFD_SETLK, &range) < 0) goto failed;
    range.l_type = F_UNLCK;
    range.l_start += value;
    range.l_len = 4 - value;
    if (fcntl(fd, F_OFD_SETLK, &range) == 0) return;
failed:
    perror("zerolith: could not report writer health");
}

int32_t zdb_s3_health(int32_t fd, int32_t field) {
    // GETLK only queries conflicts. It never takes or releases a lock.
    struct flock range = {.l_type = F_WRLCK, .l_whence = SEEK_SET,
                          .l_start = health_offset(field), .l_len = 1};
    if (fcntl(fd, F_OFD_GETLK, &range) < 0) return -1;
    if (range.l_type == F_UNLCK) return 0;
    if (range.l_type != F_RDLCK || range.l_pid != -1 ||
        range.l_start != health_offset(field) || range.l_len < 1 || range.l_len > 3) return -1;
    return range.l_len;
}

// Give the long-lived worker its own descriptor table before SQL listens.
// Retain the writer's pinned directory descriptors at their original numbers.
// Refuse inline execution if the runtime could not start a worker thread.
int32_t zdb_s3_isolate_worker(void) {
    return gettid() != getpid() &&
        close_range(3, UINT_MAX, CLOSE_RANGE_UNSHARE | CLOSE_RANGE_CLOEXEC) == 0;
}

int32_t zdb_s3_writable(int32_t fd) {
    return faccessat(fd, ".", W_OK | X_OK, AT_EACCESS) == 0;
}
