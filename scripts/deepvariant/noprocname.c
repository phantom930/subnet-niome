/* Preload shim for the DeepVariant -gpu rootfs used as a chroot in an unprivileged container.
 *
 * Such a container cannot mount procfs, so the chroot's /proc is a static snapshot and
 * /proc/self/task/<tid>/comm never exists. libcuda names its helper threads by writing that file and treats
 * the failure as fatal: cuInit returns CUDA_ERROR_OPERATING_SYSTEM (304) and TensorFlow sees no GPU.
 * Thread names are cosmetic, so opens of exactly that path go to /dev/null; every other path is untouched.
 *
 * Built inside the rootfs by gpu_rootfs_prep.sh; finetune_dv.py --gpu sets LD_PRELOAD to it. Training only.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#include <sys/types.h>

static const char *fix(const char *p) {
    if (p && strncmp(p, "/proc/self/task/", 16) == 0) {
        const char *s = strrchr(p, '/');
        if (s && strcmp(s, "/comm") == 0) return "/dev/null";
    }
    if (p && strncmp(p, "/proc/thread-self/comm", 22) == 0) return "/dev/null";
    return p;
}

int pthread_setname_np(pthread_t t, const char *n) { (void)t; (void)n; return 0; }

#define MODE_ARG(flags) mode_t mode = 0; if ((flags) & O_CREAT) { va_list ap; va_start(ap, flags); mode = va_arg(ap, int); va_end(ap); }

int open(const char *p, int flags, ...) {
    static int (*real)(const char *, int, ...); if (!real) real = dlsym(RTLD_NEXT, "open");
    MODE_ARG(flags) return real(fix(p), flags, mode);
}
int open64(const char *p, int flags, ...) {
    static int (*real)(const char *, int, ...); if (!real) real = dlsym(RTLD_NEXT, "open64");
    MODE_ARG(flags) return real(fix(p), flags, mode);
}
int openat(int d, const char *p, int flags, ...) {
    static int (*real)(int, const char *, int, ...); if (!real) real = dlsym(RTLD_NEXT, "openat");
    MODE_ARG(flags) return real(d, fix(p), flags, mode);
}
int openat64(int d, const char *p, int flags, ...) {
    static int (*real)(int, const char *, int, ...); if (!real) real = dlsym(RTLD_NEXT, "openat64");
    MODE_ARG(flags) return real(d, fix(p), flags, mode);
}
FILE *fopen(const char *p, const char *m) {
    static FILE *(*real)(const char *, const char *); if (!real) real = dlsym(RTLD_NEXT, "fopen");
    return real(fix(p), m);
}
FILE *fopen64(const char *p, const char *m) {
    static FILE *(*real)(const char *, const char *); if (!real) real = dlsym(RTLD_NEXT, "fopen64");
    return real(fix(p), m);
}
