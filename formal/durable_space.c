// The test changes the sample, never the filesystem. Restrict it to the
// writer's locked journal directory so sampling another volume cannot pass.
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <sys/statvfs.h>

int fstatvfs(int fd, struct statvfs *out) {
    struct stat opened, journal;
    if (fstat(fd, &opened) || stat(getenv("TEST_JOURNAL"), &journal) ||
        opened.st_dev != journal.st_dev || opened.st_ino != journal.st_ino) {
        errno = EBADF;
        return -1;
    }
    FILE *sample = fopen(getenv("TEST_SPACE"), "r");
    if (!sample) return -1;
    unsigned long blocks, files, unit;
    int count = fscanf(sample, "%lu %lu %lu", &blocks, &files, &unit);
    fclose(sample);
    if (count != 3) {
        errno = EIO;
        return -1;
    }
    *out = (struct statvfs){
        .f_bsize = 8192, .f_frsize = unit,
        .f_blocks = 65536, .f_bfree = 65536, .f_bavail = blocks,
        .f_files = 65536, .f_ffree = 65536, .f_favail = files,
    };
    return 0;
}
