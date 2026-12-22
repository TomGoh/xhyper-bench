#ifdef XHB_PIN
/* Diagnostic only. A completed API operation is evidence of a pin request,
 * not of a particular migration, retry or split inside the running kernel. */
#include "probe.h"
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <linux/io_uring.h>
#include <pthread.h>
#include <stdio.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#include <unistd.h>

struct pin_request { uint64_t addr, size; uint32_t flags; };
#define PIN_START _IOW('g', 7, struct pin_request)
#define PIN_STOP _IO('g', 8)
#define PIN_READ _IOW('g', 9, uint64_t)

struct worker {
    unsigned char *data, *readback;
    size_t len;
    int setup, pin, read, release;
    uint64_t start, end, release_start, release_end;
    pthread_barrier_t *sync;
    unsigned cpu;
    long tid, held_kib;
};

static int status(int rc)
{
    return rc < 0 ? -errno : rc;
}

static long pinned_kib(void);

static void gup(struct worker *w)
{
    /* START state is global in gup_test. Only use in an exclusive test window. */
    w->tid = syscall(__NR_gettid);
    int fd = open("/sys/kernel/debug/gup_test", O_RDWR | O_CLOEXEC);
    if (fd < 0) {
        w->setup = -errno;
        return;
    }
    struct pin_request req = { (uintptr_t)w->data, w->len, 1 };
    uint64_t dest = (uintptr_t)w->readback;
    w->start = now_ns();
    w->pin = status(ioctl(fd, PIN_START, &req));
    w->end = now_ns();
    if (!w->pin) {
        w->held_kib = pinned_kib();
        w->read = status(ioctl(fd, PIN_READ, &dest));
        w->release_start = now_ns();
        w->release = status(ioctl(fd, PIN_STOP));
        w->release_end = now_ns();
    }
    CHECK(close(fd));
}

/* Use a single SQE on a fresh ring. Write the registered buffer to a private
 * memfd and verify the bytes independently with pread after completion. */
static int fixed_write(int fd, struct io_uring_params *p, struct worker *w)
{
    int dst = memfd_create("xhb-check", MFD_CLOEXEC);
    if (dst < 0) return -errno;
    size_t sl = p->sq_off.array + p->sq_entries * sizeof(unsigned);
    size_t cl = p->cq_off.cqes + p->cq_entries * sizeof(struct io_uring_cqe);
    size_t el = p->sq_entries * sizeof(struct io_uring_sqe);
    int prot = PROT_READ | PROT_WRITE;
    unsigned char *sq = mmap(NULL, sl, prot, MAP_SHARED, fd, IORING_OFF_SQ_RING);
    unsigned char *cq = mmap(NULL, cl, prot, MAP_SHARED, fd, IORING_OFF_CQ_RING);
    struct io_uring_sqe *e = mmap(NULL, el, prot, MAP_SHARED, fd, IORING_OFF_SQES);
    int rc = -ENOMEM;
    if (sq == MAP_FAILED || cq == MAP_FAILED || e == MAP_FAILED) goto out;
    *e = (struct io_uring_sqe){ .opcode = IORING_OP_WRITE_FIXED, .fd = dst,
        .addr = (uintptr_t)w->data, .len = w->len, .user_data = 1, .buf_index = 0 };
    *(unsigned *)(sq + p->sq_off.array) = 0;
    __atomic_store_n((unsigned *)(sq + p->sq_off.tail), 1, __ATOMIC_RELEASE);
    rc = status(syscall(__NR_io_uring_enter, fd, 1, 1, IORING_ENTER_GETEVENTS, NULL, 0));
    if (rc < 0) goto out;
    rc = -EIO;
    if (__atomic_load_n((unsigned *)(cq + p->cq_off.tail), __ATOMIC_ACQUIRE) != 1) goto out;
    struct io_uring_cqe *c = (struct io_uring_cqe *)(cq + p->cq_off.cqes);
    if (c->user_data != 1) goto out;
    if (c->res < 0) rc = c->res;
    else if ((size_t)c->res == w->len && pread(dst, w->readback, w->len, 0) == (ssize_t)w->len)
        rc = 0;
    __atomic_store_n((unsigned *)(cq + p->cq_off.head), 1, __ATOMIC_RELEASE);
out:
    if (e != MAP_FAILED) CHECK(munmap(e, el));
    if (cq != MAP_FAILED) CHECK(munmap(cq, cl));
    if (sq != MAP_FAILED) CHECK(munmap(sq, sl));
    CHECK(close(dst));
    return rc;
}

static void *registered(void *arg)
{
    struct worker *w = arg;
    pin_cpu(w->cpu);
    w->tid = syscall(__NR_gettid);
    struct io_uring_params p = {0};
    int fd = syscall(__NR_io_uring_setup, 2, &p);
    if (fd < 0) w->setup = -errno;
    struct iovec vec = { w->data, w->len };
    if (w->sync) pthread_barrier_wait(w->sync);
    if (fd >= 0) {
        w->start = now_ns();
        w->pin = status(syscall(__NR_io_uring_register, fd, IORING_REGISTER_BUFFERS, &vec, 1));
        w->end = now_ns();
    }
    /* Neither ring may unregister before BOTH registration calls return. */
    if (w->sync) pthread_barrier_wait(w->sync);
    if (!w->pin) w->held_kib = pinned_kib();
    /* Include both registrations in each process-wide sample, even on the slower CPU. */
    if (w->sync) pthread_barrier_wait(w->sync);
    if (!w->pin) {
        w->read = fixed_write(fd, &p, w);
        w->release_start = now_ns();
        w->release = status(syscall(__NR_io_uring_register, fd, IORING_UNREGISTER_BUFFERS, NULL, 0));
        w->release_end = now_ns();
    }
    if (fd >= 0) CHECK(close(fd));
    return NULL;
}

static long pinned_kib(void)
{
    FILE *f = fopen("/proc/self/status", "r");
    if (!f) return -1;
    char line[256];
    long result = -1;
    while (fgets(line, sizeof(line), f))
        if (sscanf(line, "VmPin: %ld kB", &result) == 1) break;
    fclose(f);
    return result;
}

void pin_run(struct run *r, long page_size)
{
    int direct = is_case(r, "host.memory.pin-longterm");
    int pair = is_case(r, "host.memory.memfd-concurrent");
    if ((!pair && !direct && !is_case(r, "host.memory.uring-fixed")) ||
        r->nargs != (unsigned)(4 + pair) || r->args[1] || r->args[2] != 1 ||
        !r->args[3] || r->args[3] > 256 || (pair && r->args[4] == r->args[0]))
        errx(1, "invalid diagnostic parameters");
    size_t len = (size_t)page_size * r->args[3];
    int fd = memfd_create("xhb-data", MFD_CLOEXEC);
    CHECK(fd);
    CHECK(ftruncate(fd, len));
    struct worker w[2];
    pthread_t thread;
    pthread_barrier_t sync;
    if (pair && pthread_barrier_init(&sync, NULL, 2)) errx(1, "barrier_init");
    for (int i = 0; i <= pair; i++) {
        w[i] = (struct worker){ .len = len, .pin = -ECANCELED, .read = -ECANCELED,
            .release = -ECANCELED, .held_kib = -1, .sync = pair ? &sync : NULL, .cpu = r->args[i ? 4 : 0] };
        w[i].data = mmap(NULL, len, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
        if (w[i].data == MAP_FAILED) err(1, "memfd mapping");
        w[i].readback = allocate(len);
    }
    for (size_t j = 0; j < len; j++) w[0].data[j] = (unsigned char)(j ^ (j >> 8) ^ (j >> 16));
    long prior = pinned_kib();
    uint64_t start = now_ns();
    if (pair && pthread_create(&thread, NULL, registered, &w[1])) errx(1, "thread");
    if (direct) gup(w);
    else registered(w);
    if (pair && pthread_join(thread, NULL)) errx(1, "join");
    if (pair) pthread_barrier_destroy(&sync);
    uint64_t end = now_ns();
    window_start(0, 0, start);
    printf("{\"version\":1,\"case\":\"%s\",\"page_size\":%ld,\"args\":[", r->name, page_size);
    for (unsigned i = 0; i < r->nargs; i++) printf("%s%u", i ? "," : "", r->args[i]);
    printf("],\"elapsed_ns\":%" PRIu64 ",\"vmpin_before_kib\":%ld,\"vmpin_after_kib\":%ld,\"workers\":[",
           end - start, prior, pinned_kib());
    for (int i = 0; i <= pair; i++) {
        int verified = !w[i].read;
        for (size_t j = 0; j < len && verified; j++)
            verified = w[i].readback[j] == (unsigned char)(j ^ (j >> 8) ^ (j >> 16));
        printf("%s{\"tid\":%ld,\"cpu\":%u,\"setup\":%d,\"pin\":%d,\"read\":%d,\"release\":%d,"
               "\"verified\":%s,\"start\":%" PRIu64 ",\"end\":%" PRIu64
               ",\"held_kib\":%ld,\"release_start\":%" PRIu64 ",\"release_end\":%" PRIu64 "}",
               i ? "," : "", w[i].tid, w[i].cpu, w[i].setup, w[i].pin, w[i].read, w[i].release,
               verified ? "true" : "false", w[i].start, w[i].end, w[i].held_kib, w[i].release_start, w[i].release_end);
        CHECK(munmap(w[i].data, len));
        CHECK(munmap(w[i].readback, len));
    }
    CHECK(close(fd));
    puts("]}");
    fflush(stdout);
}
#endif

#ifdef XHB_PIN
/* Only our anonymous, populated pages. Never use MOVE_ALL or global policy. */
static int query(int n, void **pages, int *nodes, int *result)
{
#ifdef __NR_move_pages
    return status(syscall(__NR_move_pages, 0, n, pages, nodes, result, 0));
#else
    return -ENOSYS;
#endif
}

static void publish_nodes(const char *key, const int *values, unsigned n)
{
    printf(",\"%s\":[", key);
    for (unsigned i = 0; i < n; i++) printf("%s%d", i ? "," : "", values[i]);
    printf("]");
}

void migrate_run(struct run *r, long page_size)
{
    const unsigned n = r->args[3], target = r->args[4];
    if (r->nargs != 5 || r->args[1] || r->args[2] != 1 || !n || n > 256 || target > 1023)
        errx(1, "invalid migration arguments");
    int before[256], after[256], moved[256], dest[256];
    void *pages[256];
    size_t bytes = n * page_size;
    unsigned char *base = allocate(bytes);
    CHECK(madvise(base, bytes, MADV_NOHUGEPAGE));
    for (size_t i = 0; i < bytes; i++) base[i] = (unsigned char)(i ^ (i >> 8) ^ (i >> 16));
    for (unsigned i = 0; i < n; i++) {
        pages[i] = base + i * page_size;
        before[i] = after[i] = moved[i] = -ECANCELED;
        dest[i] = target;
    }
    int pre = query(n, pages, NULL, before);
    int eligible = !pre;
    for (unsigned i = 0; i < n; i++)
        if (before[i] < 0 || before[i] == dest[i]) eligible = 0;
    int rc = -ECANCELED, post = -ECANCELED;
    uint64_t start = now_ns();
    if (eligible) rc = query(n, pages, dest, moved);
    uint64_t end = now_ns();
    if (eligible) post = query(n, pages, NULL, after);
    int ok = 1;
    for (size_t i = 0; i < bytes; i++)
        if (base[i] != (unsigned char)(i ^ (i >> 8) ^ (i >> 16))) ok = 0;
    CHECK(munmap(base, bytes));
    window_start(0, 0, start);
    printf("{\"version\":1,\"case\":\"%s\",\"page_size\":%ld,\"args\":[%u,0,1,%u,%u],"
           "\"pre\":%d,\"requested\":%s,\"rc\":%d,\"post\":%d,\"verified\":%s,"
           "\"elapsed_ns\":%" PRIu64, r->name, page_size, r->args[0], n, target,
           pre, eligible ? "true" : "false", rc, post, ok ? "true" : "false", end-start);
    publish_nodes("before", before, n);
    publish_nodes("moved", moved, n);
    publish_nodes("after", after, n);
    puts("}");
    fflush(stdout);
}
#endif
