#include "probe.h"
#include <sys/mman.h>

static void mapping(struct run *r, size_t bytes, size_t page_size)
{
    const unsigned warmup = r->args[1];
    r->fields = is_case(r, "host.memory.mapping") ? 3 : 1;
    for (unsigned i = 0; i < warmup + r->args[2]; i++) {
        uint64_t begin = now_ns();
        unsigned char *p = allocate(bytes);
        volatile unsigned char *pages = p;
        uint64_t mapped = now_ns();
        for (size_t j = 0; j < bytes; j += page_size) pages[j] = 0xa5;
        uint64_t touched = now_ns();
        for (size_t j = 0; j < bytes; j += page_size)
            if (pages[j] != 0xa5) errx(1, "touch check failed");
        uint64_t verified = now_ns();
        CHECK(munmap(p, bytes));
        uint64_t unmapped = now_ns();
        if (i >= warmup) {
            uint64_t *sample = r->samples[i - warmup];
            sample[0] = touched - mapped;
            sample[1] = mapped - begin;
            sample[2] = unmapped - verified;
            window_start(i - warmup, 0, mapped);
            window_start(i - warmup, 1, begin);
            window_start(i - warmup, 2, verified);
        }
    }
}

/* Build one cycle, inserting each new node after a seeded predecessor. */
static void make_cycle(uint32_t *next, size_t bytes, unsigned stride, uint32_t seed)
{
    const unsigned step = stride / sizeof(*next);
    next[0] = 0;
    for (unsigned i = 1; i < bytes / stride; i++) {
        unsigned previous = i - 1;
        if (seed) {
            seed ^= seed << 13;
            seed ^= seed >> 17;
            seed ^= seed << 5;
            previous = ((uint64_t)seed * i) >> 32;
        }
        next[i * step] = next[previous * step];
        next[previous * step] = i * step;
    }
}

#ifdef XHB_NODE
/* A homogeneous batch of untouched anonymous mappings. Keep all mappings live
 * until the end of the timed batch. No page faults, frees or sleeps are added
 * to extend short windows. The gaps between timestamps include loop overhead. */
static void mmap_batch(struct run *r, size_t bytes)
{
    unsigned warm = r->args[1], repeats = r->args[2], n = r->args[4];
    if (r->nargs != 5 || n < 2 || n > 4096 || repeats > 64 || warm > 8 ||
        (uint64_t)n * bytes > (64ULL << 30) || sizeof(void *) < 8)
        errx(1, "invalid batch limits");
    void **maps = allocate(n * sizeof(*maps));
    uint64_t *ticks = allocate((n + 1) * sizeof(*ticks));
    r->durations = allocate(repeats * n * sizeof(*ticks));
    memset(maps, 0, n * sizeof(*maps));
    memset(ticks, 0, (n + 1) * sizeof(*ticks));
    for (unsigned i = 0; i < warm + repeats; i++) {
        ticks[0] = now_ns();
        for (unsigned j = 0; j < n; j++) {
            maps[j] = mmap(NULL, bytes, PROT_READ | PROT_WRITE,
                           MAP_ANONYMOUS | MAP_PRIVATE | MAP_NORESERVE, -1, 0);
            if (maps[j] == MAP_FAILED) err(1, "batch mmap");
            ticks[j + 1] = now_ns();
        }
        if (i >= warm) {
            window_start(i - warm, 0, ticks[0]);
            r->samples[i - warm][0] = ticks[n] - ticks[0];
            for (unsigned j = 0; j < n; j++)
                r->durations[(i - warm) * n + j] = ticks[j + 1] - ticks[j];
        }
        for (unsigned j = 0; j < n; j++) CHECK(munmap(maps[j], bytes));
    }
    CHECK(munmap(ticks, (n + 1) * sizeof(*ticks)));
    CHECK(munmap(maps, n * sizeof(*maps)));
}
#endif

void memory_run(struct run *r, size_t page_size)
{
    if (r->args[3] < 64 || r->args[3] > 131072)
        errx(1, "size_kib outside 64..131072");
    size_t bytes = r->args[3] * 1024UL;
#ifdef XHB_NODE
    if (is_case(r, "host.memory.mmap-batch")) {
        if (bytes % page_size) errx(1, "unaligned mapping");
        mmap_batch(r, bytes);
        return;
    }
#endif
    if (is_case(r, "host.memory.mapping") || is_case(r, "host.memory.first-touch")) {
        if (r->nargs != 4 || bytes % page_size) errx(1, "invalid mapping size");
        mapping(r, bytes, page_size);
        return;
    }

    int random = is_case(r, "host.memory.random");
    unsigned stride = random ? 64 : r->args[4];
    if (r->nargs != 5 || !r->args[4] ||
        (stride != 64 && stride != 4096 && stride != 65536 && stride != 2097152) ||
        bytes % stride || bytes / stride < 16)
        errx(1, "invalid chain parameters");
    uint32_t *next = allocate(bytes);
    make_cycle(next, bytes, stride, random ? r->args[4] : 0);
    const size_t nodes = bytes / stride;
    size_t accesses = nodes * ((65536 + nodes - 1) / nodes);
    unsigned cursor = 0;
    for (size_t i = 0; i < nodes; i++) {
        cursor = next[cursor];
        if (cursor >= bytes / sizeof(*next) || (cursor == 0) != (i + 1 == nodes))
            errx(1, "broken cycle");
    }
    /* One dependent load per access. Traverse only whole cycles. */
    const volatile uint32_t *chain = next;
    for (unsigned i = 0; i < r->args[1] + r->args[2]; i++) {
        uint64_t start = now_ns();
        for (size_t j = 0; j < accesses; j++) cursor = chain[cursor];
        uint64_t elapsed = now_ns() - start;
        if (cursor) errx(1, "walk did not reach origin");
        if (i >= r->args[1]) {
            r->samples[i - r->args[1]][0] = elapsed;
            window_start(i - r->args[1], 0, start);
        }
    }
    CHECK(munmap(next, bytes));
}
