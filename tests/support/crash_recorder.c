/* Record every change a process makes to the files under one directory.
 *
 * Preloaded into the real service, it repeats each mutating libc call and
 * then appends one record of it to a trace, both under one lock, so the
 * trace is the exact order the changes happened in.
 * `tests/support/crash_volume.py` replays any prefix of a trace into the
 * directory a killed process, or a host that lost power, would leave.
 *
 * Shared memory maps are not seen: only SQLite's `-shm` file uses one, and
 * SQLite rebuilds that file on the first open.
 *
 * Build: cc -O2 -shared -fPIC -o crash_recorder.so crash_recorder.c
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <pthread.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <sys/uio.h>
#include <time.h>
#include <unistd.h>

enum {
    CREATE = 1,
    WRITE = 2,
    TRUNCATE = 3,
    FSYNC = 4,
    FDATASYNC = 5,
    LINK = 6,
    RENAME = 7,
    UNLINK = 8,
    MKDIR = 9,
    RMDIR = 10,
    CHMOD = 11,
};

/* One record: this header, `first` path bytes, `second` path bytes, `data`
 * bytes. Paths are relative to the recorded directory. */
struct header {
    uint32_t kind;
    uint32_t mode;
    uint64_t time;
    uint64_t inode;
    uint64_t offset;
    uint32_t first;
    uint32_t second;
    uint64_t data;
};

static pthread_mutex_t order = PTHREAD_MUTEX_INITIALIZER;
static char root[PATH_MAX];
static size_t root_length;
static int trace = -1;

__attribute__((constructor)) static void start(void) {
    const char *directory = getenv("CRASH_RECORDER_ROOT");
    const char *output = getenv("CRASH_RECORDER_TRACE");
    if (!directory || !output || strlen(directory) >= sizeof root) return;
    int opened = syscall(SYS_openat, AT_FDCWD, output,
                         O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0600);
    if (opened < 0) return;
    /* Out of the way of code that counts on low descriptor numbers. */
    trace = syscall(SYS_fcntl, opened, F_DUPFD_CLOEXEC, 700);
    syscall(SYS_close, opened);
    if (trace < 0) return;
    strcpy(root, directory);
    root_length = strlen(root);
}

static const char *inside(const char *path) {
    if (!root_length || strncmp(path, root, root_length) != 0) return NULL;
    if (path[root_length] == 0) return path + root_length;
    return path[root_length] == '/' ? path + root_length + 1 : NULL;
}

static int descriptor_path(int fd, char *out, size_t size) {
    char link[64];
    snprintf(link, sizeof link, "/proc/self/fd/%d", fd);
    long length = syscall(SYS_readlinkat, AT_FDCWD, link, out, size - 1);
    if (length < 0) return -1;
    out[length] = 0;
    return 0;
}

/* The path under the recorded directory, or NULL when it is elsewhere. */
static const char *resolve(int directory, const char *path, char *out, size_t size) {
    char base[PATH_MAX];
    if (!root_length || !path) return NULL;
    /* A name under an open directory, as `/proc/self/fd/7/name`. */
    int held, start = 0;
    if (sscanf(path, "/proc/self/fd/%d/%n", &held, &start) == 1 && start > 0) {
        directory = held;
        path += start;
    }
    if (path[0] == '/') {
        snprintf(out, size, "%s", path);
        return inside(out);
    }
    if (directory == AT_FDCWD) {
        if (syscall(SYS_getcwd, base, sizeof base) < 0) return NULL;
    } else if (descriptor_path(directory, base, sizeof base) < 0) {
        return NULL;
    }
    snprintf(out, size, "%s/%s", base, path);
    return inside(out);
}

static int descriptor_inside(int fd) {
    char path[PATH_MAX];
    if (!root_length || descriptor_path(fd, path, sizeof path) < 0) return 0;
    return inside(path) != NULL;
}

static uint64_t descriptor_inode(int fd) {
    struct stat information;
    return fstat(fd, &information) == 0 ? information.st_ino : 0;
}

static void record(uint32_t kind, uint64_t inode, uint32_t mode, uint64_t offset,
                   const char *first, const char *second, const void *data,
                   size_t length) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    struct header header = {
        .kind = kind,
        .mode = mode,
        .time = (uint64_t)now.tv_sec * 1000000000u + (uint64_t)now.tv_nsec,
        .inode = inode,
        .offset = offset,
        .first = first ? strlen(first) : 0,
        .second = second ? strlen(second) : 0,
        .data = length,
    };
    struct iovec parts[4] = {
        {&header, sizeof header},
        {(void *)first, header.first},
        {(void *)second, header.second},
        {(void *)data, length},
    };
    /* A trace with a hole in it proves nothing, so stop the process. */
    size_t total = sizeof header + header.first + header.second + length;
    if (syscall(SYS_writev, trace, parts, 4) != (long)total) abort();
}

#define LOCKED(statements)                                                     \
    do {                                                                       \
        pthread_mutex_lock(&order);                                            \
        statements;                                                            \
        int kept = errno;                                                      \
        pthread_mutex_unlock(&order);                                          \
        errno = kept;                                                          \
    } while (0)

static int open_file(int directory, const char *path, int flags, mode_t mode) {
    char full[PATH_MAX * 2];
    const char *name = NULL;
    if (flags & (O_CREAT | O_TRUNC)) name = resolve(directory, path, full, sizeof full);
    if (!name) return syscall(SYS_openat, directory, path, flags, mode);
    int result;
    LOCKED({
        struct stat before;
        int existed = fstatat(directory, path, &before, 0) == 0;
        result = syscall(SYS_openat, directory, path, flags, mode);
        if (result >= 0) {
            int kept = errno;
            struct stat after;
            fstat(result, &after);
            if (!existed)
                record(CREATE, after.st_ino, after.st_mode, 0, name, NULL, NULL, 0);
            else if (flags & O_TRUNC && S_ISREG(after.st_mode))
                record(TRUNCATE, after.st_ino, 0, 0, NULL, NULL, NULL, 0);
            errno = kept;
        }
    });
    return result;
}

#define MODE                                                                   \
    mode_t mode = 0;                                                           \
    if (flags & (O_CREAT | __O_TMPFILE)) {                                     \
        va_list arguments;                                                     \
        va_start(arguments, flags);                                            \
        mode = va_arg(arguments, mode_t);                                      \
        va_end(arguments);                                                     \
    }

int open(const char *path, int flags, ...) { MODE return open_file(AT_FDCWD, path, flags, mode); }
int open64(const char *path, int flags, ...) { MODE return open_file(AT_FDCWD, path, flags, mode); }
int openat(int directory, const char *path, int flags, ...) { MODE return open_file(directory, path, flags, mode); }
int openat64(int directory, const char *path, int flags, ...) { MODE return open_file(directory, path, flags, mode); }

static ssize_t write_file(int fd, const void *data, size_t count, off_t offset, int at) {
    if (!descriptor_inside(fd))
        return at ? syscall(SYS_pwrite64, fd, data, count, offset)
                  : syscall(SYS_write, fd, data, count);
    ssize_t result;
    LOCKED({
        off_t position = offset;
        if (!at) {
            long flags = syscall(SYS_fcntl, fd, F_GETFL);
            position = syscall(SYS_lseek, fd, 0, flags & O_APPEND ? SEEK_END : SEEK_CUR);
        }
        result = at ? syscall(SYS_pwrite64, fd, data, count, offset)
                    : syscall(SYS_write, fd, data, count);
        if (result > 0)
            record(WRITE, descriptor_inode(fd), 0, position, NULL, NULL, data, result);
    });
    return result;
}

ssize_t write(int fd, const void *data, size_t count) { return write_file(fd, data, count, 0, 0); }
ssize_t pwrite(int fd, const void *data, size_t count, off_t offset) { return write_file(fd, data, count, offset, 1); }
ssize_t pwrite64(int fd, const void *data, size_t count, off_t offset) { return write_file(fd, data, count, offset, 1); }

ssize_t writev(int fd, const struct iovec *parts, int count) {
    if (!descriptor_inside(fd)) return syscall(SYS_writev, fd, parts, count);
    ssize_t total = 0;
    for (int index = 0; index < count; index++) {
        ssize_t written = write_file(fd, parts[index].iov_base, parts[index].iov_len, 0, 0);
        if (written < 0) return total ? total : written;
        total += written;
        if ((size_t)written < parts[index].iov_len) break;
    }
    return total;
}

/* Python's fast copies: done by hand here, so their bytes are recorded. */
static ssize_t copy(int out, off_t *to, int in, off_t *from, size_t count) {
    char buffer[65536];
    size_t wanted = count < sizeof buffer ? count : sizeof buffer;
    ssize_t held = from ? syscall(SYS_pread64, in, buffer, wanted, *from)
                        : syscall(SYS_read, in, buffer, wanted);
    if (held <= 0) return held;
    ssize_t written = write_file(out, buffer, held, to ? *to : 0, to != NULL);
    if (written > 0 && from) *from += written;
    if (written > 0 && to) *to += written;
    return written;
}

ssize_t sendfile(int out, int in, off_t *offset, size_t count) {
    if (!descriptor_inside(out)) return syscall(SYS_sendfile, out, in, offset, count);
    return copy(out, NULL, in, offset, count);
}
ssize_t sendfile64(int out, int in, off_t *offset, size_t count) { return sendfile(out, in, offset, count); }
ssize_t copy_file_range(int in, off_t *from, int out, off_t *to, size_t count, unsigned flags) {
    if (!descriptor_inside(out))
        return syscall(SYS_copy_file_range, in, from, out, to, count, flags);
    return copy(out, to, in, from, count);
}

static int sync_file(int fd, uint32_t kind) {
    long number = kind == FSYNC ? SYS_fsync : SYS_fdatasync;
    if (!descriptor_inside(fd)) return syscall(number, fd);
    int result;
    LOCKED({
        result = syscall(number, fd);
        if (result == 0) record(kind, descriptor_inode(fd), 0, 0, NULL, NULL, NULL, 0);
    });
    return result;
}

int fsync(int fd) { return sync_file(fd, FSYNC); }
int fdatasync(int fd) { return sync_file(fd, FDATASYNC); }

int ftruncate(int fd, off_t length) {
    if (!descriptor_inside(fd)) return syscall(SYS_ftruncate, fd, length);
    int result;
    LOCKED({
        result = syscall(SYS_ftruncate, fd, length);
        if (result == 0)
            record(TRUNCATE, descriptor_inode(fd), 0, length, NULL, NULL, NULL, 0);
    });
    return result;
}
int ftruncate64(int fd, off_t length) { return ftruncate(fd, length); }

int fchmod(int fd, mode_t mode) {
    if (!descriptor_inside(fd)) return syscall(SYS_fchmod, fd, mode);
    int result;
    LOCKED({
        result = syscall(SYS_fchmod, fd, mode);
        if (result == 0) record(CHMOD, descriptor_inode(fd), mode, 0, NULL, NULL, NULL, 0);
    });
    return result;
}

static int change_mode(int directory, const char *path, mode_t mode) {
    char full[PATH_MAX * 2];
    const char *name = resolve(directory, path, full, sizeof full);
    if (!name) return syscall(SYS_fchmodat, directory, path, mode);
    int result;
    LOCKED({
        result = syscall(SYS_fchmodat, directory, path, mode);
        struct stat after;
        if (result == 0 && fstatat(directory, path, &after, 0) == 0)
            record(CHMOD, after.st_ino, mode, 0, NULL, NULL, NULL, 0);
    });
    return result;
}

int chmod(const char *path, mode_t mode) { return change_mode(AT_FDCWD, path, mode); }
int fchmodat(int directory, const char *path, mode_t mode, int flags) {
    if (flags) {
#ifdef SYS_fchmodat2
        return syscall(SYS_fchmodat2, directory, path, mode, flags);
#else
        errno = ENOSYS; /* as a kernel older than the call answers */
        return -1;
#endif
    }
    return change_mode(directory, path, mode);
}

static int rename_file(int from_directory, const char *from, int to_directory,
                       const char *to, unsigned flags) {
    char old_path[PATH_MAX * 2], new_path[PATH_MAX * 2];
    const char *old_name = resolve(from_directory, from, old_path, sizeof old_path);
    const char *new_name = resolve(to_directory, to, new_path, sizeof new_path);
    if (!old_name && !new_name)
        return syscall(SYS_renameat2, from_directory, from, to_directory, to, flags);
    /* Neither an exchange nor a move across the edge can be replayed. */
    if (!old_name || !new_name || flags & ~1u) abort();
    int result;
    LOCKED({
        result = syscall(SYS_renameat2, from_directory, from, to_directory, to, flags);
        if (result == 0) record(RENAME, 0, 0, 0, old_name, new_name, NULL, 0);
    });
    return result;
}

int rename(const char *from, const char *to) { return rename_file(AT_FDCWD, from, AT_FDCWD, to, 0); }
int renameat(int a, const char *from, int b, const char *to) { return rename_file(a, from, b, to, 0); }
int renameat2(int a, const char *from, int b, const char *to, unsigned flags) { return rename_file(a, from, b, to, flags); }

static int remove_name(int directory, const char *path, int flags) {
    char full[PATH_MAX * 2];
    const char *name = resolve(directory, path, full, sizeof full);
    if (!name) return syscall(SYS_unlinkat, directory, path, flags);
    int result;
    LOCKED({
        result = syscall(SYS_unlinkat, directory, path, flags);
        if (result == 0)
            record(flags & AT_REMOVEDIR ? RMDIR : UNLINK, 0, 0, 0, name, NULL, NULL, 0);
    });
    return result;
}

int unlink(const char *path) { return remove_name(AT_FDCWD, path, 0); }
int unlinkat(int directory, const char *path, int flags) { return remove_name(directory, path, flags); }
int rmdir(const char *path) { return remove_name(AT_FDCWD, path, AT_REMOVEDIR); }

int linkat(int from_directory, const char *from, int to_directory, const char *to, int flags) {
    char full[PATH_MAX * 2];
    const char *name = resolve(to_directory, to, full, sizeof full);
    if (!name) return syscall(SYS_linkat, from_directory, from, to_directory, to, flags);
    int result;
    LOCKED({
        result = syscall(SYS_linkat, from_directory, from, to_directory, to, flags);
        struct stat after;
        if (result == 0 && fstatat(to_directory, to, &after, AT_SYMLINK_NOFOLLOW) == 0)
            record(LINK, after.st_ino, 0, 0, name, NULL, NULL, 0);
    });
    return result;
}
int link(const char *from, const char *to) { return linkat(AT_FDCWD, from, AT_FDCWD, to, 0); }

int mkdirat(int directory, const char *path, mode_t mode) {
    char full[PATH_MAX * 2];
    const char *name = resolve(directory, path, full, sizeof full);
    if (!name) return syscall(SYS_mkdirat, directory, path, mode);
    int result;
    LOCKED({
        result = syscall(SYS_mkdirat, directory, path, mode);
        struct stat after;
        if (result == 0 && fstatat(directory, path, &after, AT_SYMLINK_NOFOLLOW) == 0)
            record(MKDIR, after.st_ino, after.st_mode, 0, name, NULL, NULL, 0);
    });
    return result;
}
int mkdir(const char *path, mode_t mode) { return mkdirat(AT_FDCWD, path, mode); }
