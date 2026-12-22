#include "probe.h"
#include <inttypes.h>
#include <sched.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

static uint64_t ns(struct timespec t)
{
    return (uint64_t)t.tv_sec * 1000000000 + t.tv_nsec;
}

uint64_t now_ns(void)
{
    struct timespec t;
    CHECK(clock_gettime(CLOCK_MONOTONIC, &t));
    return ns(t);
}

void pin_cpu(unsigned cpu)
{
    cpu_set_t mask;
    CPU_ZERO(&mask);
    if (cpu >= CPU_SETSIZE) errx(1, "CPU index out of range");
    CPU_SET(cpu, &mask);
    CHECK(sched_setaffinity(0, sizeof(mask), &mask));
    CHECK(sched_getaffinity(0, sizeof(mask), &mask));
    if (CPU_COUNT(&mask) != 1 || !CPU_ISSET(cpu, &mask))
        errx(1, "affinity mismatch");
}

void *allocate(size_t bytes)
{
    void *p = mmap(NULL, bytes, PROT_READ | PROT_WRITE,
                   MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (p == MAP_FAILED) err(1, "mmap");
    return p;
}

static unsigned number(const char *s)
{
    if (!*s || strspn(s, "0123456789") != strlen(s) || strlen(s) > 10)
        errx(1, "expected decimal parameter");
    unsigned long long value = strtoull(s, NULL, 10);
    if (value > UINT32_MAX) errx(1, "parameter exceeds uint32");
    return value;
}

static void publish(const struct run *r, long page_size, uint64_t resolution,
                    uint64_t clock_pair, uint64_t empty)
{
    printf("{\"version\":1,\"case\":\"%s\",\"args\":[", r->name);
    for (unsigned i = 0; i < r->nargs; i++)
        printf("%s%u", i ? "," : "", r->args[i]);
    printf("],\"page_size\":%ld,\"resolution_ns\":%" PRIu64
           ",\"clock_pair_ns\":%" PRIu64 ",\"empty_ns\":%" PRIu64
           ",\"completed\":%u,\"samples\":[", page_size, resolution,
           clock_pair, empty, r->args[2]);
    for (unsigned i = 0; i < r->args[2]; i++) {
        printf("%s[", i ? "," : "");
        for (unsigned j = 0; j < r->fields; j++)
            printf("%s%" PRIu64, j ? "," : "", r->samples[i][j]);
        printf("]");
    }
    printf("]");
#ifdef XHB_NODE
    if (is_case(r, "host.memory.first-touch") || is_case(r, "host.memory.first-touch-base")) {
        printf(",\"faults\":[");
        for (unsigned i = 0; i < r->args[2]; i++)
            printf("%s[%" PRIu64 ",%" PRIu64 "]", i ? "," : "", r->faults[i][0], r->faults[i][1]);
        printf("],\"page_policy\":\"%s\"", is_case(r, "host.memory.first-touch-base") ? "nohugepage" : "default");
    }
    if (r->durations) {
        printf(",\"durations_ns\":[");
        for (unsigned i = 0; i < r->args[2]; i++) {
            printf("%s[", i ? "," : "");
            for (unsigned j = 0; j < r->args[4]; j++)
                printf("%s%" PRIu64, j ? "," : "", r->durations[i * r->args[4] + j]);
            printf("]");
        }
        printf("]");
        CHECK(munmap(r->durations, r->args[2] * r->args[4] * sizeof(uint64_t)));
    }
#endif
    if (is_case(r, "host.cpu.integer"))
        printf(",\"work\":%" PRIu64 ",\"checksum\":%" PRIu64, r->work, r->checksum);
    else if (r->work)
        printf(",\"work\":%" PRIu64 ",\"checksum\":%" PRIu64
               ",\"page_policy\":\"nohugepage\",\"verified\":true", r->work, r->checksum);
    if (r->sha256) printf(",\"sha256\":\"%s\"", r->sha256);
    puts("}");
    if (fflush(stdout) || ferror(stdout)) errx(1, "incomplete probe output");
}

int main(int argc, char **argv)
{
#ifdef XHB_FIELD
    if (argc == 3 && !strcmp(argv[1], "--field")) return field_run(number(argv[2]));
#endif
#ifdef XHB_NODE
    node_batch(&argc, &argv);
    node_open(&argc, &argv);
#endif
    if (argc < 5 || argc > MAX_ARGS + 2)
        errx(1, "usage: xhb-probe CASE CPU WARMUP REPETITIONS [ARGS...]");
    struct run r = {.name = argv[1], .nargs = argc - 2, .fields = 1};
    for (unsigned i = 0; i < r.nargs; i++) r.args[i] = number(argv[i + 2]);
    if (r.args[1] > 1024 || !r.args[2] || r.args[2] > MAX_SAMPLES)
        errx(1, "invalid warmup or repetitions");
    pin_cpu(r.args[0]);
#ifdef XHB_NODE
    node_pinned();
#endif
    long page_size = sysconf(_SC_PAGESIZE);
    if (page_size < 1) errx(1, "page size unavailable");
    struct timespec resolution;
    CHECK(clock_getres(CLOCK_MONOTONIC, &resolution));

    /* Export calibration separately. Never subtract a noisy small interval. */
    uint64_t start = now_ns();
    for (unsigned i = 0; i < 1000; i++) {
        now_ns();
        now_ns();
    }
    uint64_t clock_pair = (now_ns() - start) / 1000;
    start = now_ns();
    for (unsigned i = 0; i < 1000; i++) __asm__ volatile("" ::: "memory");
    uint64_t empty = now_ns() - start;

#ifdef XHB_PIN
    if (is_case(&r, "host.memory.move-pages")) {
        migrate_run(&r, page_size);
        node_close(&r);
        return 0;
    }
    if (is_case(&r, "host.memory.pin-longterm") || is_case(&r, "host.memory.memfd-concurrent") ||
        is_case(&r, "host.memory.uring-fixed")) {
        pin_run(&r, page_size);
        node_close(&r);
        return 0;
    }
#endif
    if (is_case(&r, "host.cpu.fixed")) sha256_run(&r);
    else if (is_case(&r, "host.cpu.integer")) integer_run(&r);
    else if (is_case(&r, "host.timer.event")) timer_run(&r);
    else if (is_case(&r, "host.ipc.pipe") || is_case(&r, "host.ipc.futex")) ipc_run(&r);
#ifdef XHB_NODE
    else if (is_case(&r, "host.memory.mmap-batch") || is_case(&r, "host.memory.first-touch-base"))
        memory_run(&r, page_size);
#endif
    else if (is_case(&r, "host.memory.copy") || is_case(&r, "host.memory.dependent") ||
             is_case(&r, "host.memory.cow") || is_case(&r, "host.memory.shared") ||
             is_case(&r, "host.memory.refault") ||
             is_case(&r, "host.memory.first-touch") || is_case(&r, "host.memory.mapping") ||
             is_case(&r, "host.memory.random") || is_case(&r, "host.memory.page-stride"))
        memory_run(&r, page_size);
    else if (is_case(&r, "host.vm.open") || is_case(&r, "host.vm.create") ||
             is_case(&r, "host.vm.close") || is_case(&r, "host.vm.memory-register"))
        vm_run(&r, page_size);
    else errx(1, "unknown workload");
    if (sched_getcpu() != (int)r.args[0]) errx(1, "CPU changed");
    publish(&r, page_size, ns(resolution), clock_pair, empty);
#ifdef XHB_NODE
    node_close(&r);
#endif
    return 0;
}
