#ifdef XHB_NODE
/* One foreground probe or one resident peer per stream. No persistent state.
 * The controller journals the PID and boot before GO. EOF and alarm bound
 * orphan lifetime. Only measured iterations publish a window, never warmup. */
#include "probe.h"
#include <inttypes.h>
#include <poll.h>
#include <sched.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

static uint64_t starts[MAX_SAMPLES][MAX_FIELDS];
static const char *token;
static int first_cpu;
static long first_moves;

static long migrations(void)
{
    FILE *f = fopen("/proc/thread-self/sched", "r");
    if (!f) return -1;
    char line[256];
    long count = -1;
    while (fgets(line, sizeof(line), f))
        if (sscanf(line, "se.nr_migrations : %ld", &count) == 1) break;
    fclose(f);
    return count;
}

void node_pinned(void)
{
    first_cpu = sched_getcpu();
    first_moves = migrations();
}


void window_start(unsigned i, unsigned field, uint64_t start)
{
    starts[i][field] = start;
}

static void command(const char *expected)
{
    char line[32];
    for (;;) {
        if (!fgets(line, sizeof(line), stdin)) errx(1, "controller disconnected");
        if (!strcmp(line, expected)) return;
        if (strcmp(line, "PING\n")) errx(1, "unexpected command");
        printf("PONG %" PRIu64 "\n", now_ns());
        if (fflush(stdout)) err(1, "clock reply");
    }
}

static unsigned decimal(const char *s, unsigned max)
{
    if (!*s || strlen(s) > 9 || strspn(s, "0123456789") != strlen(s))
        errx(1, "expected number");
    unsigned value = (unsigned)strtoul(s, NULL, 10);
    if (value > max) errx(1, "parameter out of range");
    return value;
}

static void peer(const char *mode, const char *cpu, const char *size)
{
    int busy = !strcmp(mode, "memory");
    pin_cpu(decimal(cpu, 1023));
    node_pinned();
    unsigned mib = decimal(size, 128);
    if (!mib) errx(1, "zero peer working set");
    size_t bytes = (size_t)mib << 20;
    unsigned char *src = allocate(bytes), *dst = allocate(bytes);
    for (size_t i = 0; i < bytes; i++) src[i] = (unsigned char)(i ^ (i >> 13));
    memcpy(dst, src, bytes);
    /* Keep progress in memory until STOP so backpressure never paces the load. */
    enum { LIMIT = 300000, CHUNK = 65536 };
    uint64_t *events = allocate(LIMIT * sizeof(*events));
    unsigned n = 0;
    uint64_t copies = 0, start = now_ns(), last = start;
    printf("READY %" PRIu64 "\n", start);
    fflush(stdout);
    if (busy) {
        struct pollfd input = {.fd = STDIN_FILENO, .events = POLLIN};
        for (;;) {
            size_t pos = (copies * CHUNK) % bytes;
            /* Change each pass. A volatile read makes every chunk observable. */
            src[pos]++;
            memcpy(dst + pos, src + pos, CHUNK);
            if (((volatile unsigned char *)dst)[pos] != src[pos]) errx(1, "copy failed");
            copies++;
            uint64_t t = now_ns();
            if (t - last < 100000) continue;
            if (n == LIMIT) errx(1, "progress buffer full");
            events[n++] = last = t;
            int pending = poll(&input, 1, 0);
            CHECK(pending);
            if (pending) break;
        }
    }
    command("STOP\n");
    uint64_t end = now_ns();
    if (memcmp(src, dst, bytes)) errx(1, "readback failed");
    printf("{\"mode\":\"%s\",\"cpu\":%s,\"mib\":%u,\"start\":%" PRIu64
           ",\"end\":%" PRIu64 ",\"copies\":%" PRIu64 ",\"events\":[",
           mode, cpu, mib, start, end, copies);
    for (unsigned i = 0; i < n; i++) printf("%s%" PRIu64, i ? "," : "", events[i]);
    puts("]}");
    fflush(stdout);
    command("QUIT\n");
    printf("DONE %s %d %d %ld %ld\n", token, first_cpu, sched_getcpu(), first_moves, migrations());
    exit(0);
}

void node_open(int *argc, char ***argv)
{
    if (*argc < 5) errx(1, "expected operation, mode and parameters");
    token = (*argv)[1];
    if (strlen(token) != 64 || strspn(token, "0123456789abcdef") != 64)
        errx(1, "invalid operation binding");
    alarm(150);
    setvbuf(stdin, NULL, _IONBF, 0);
    FILE *f = fopen("/proc/sys/kernel/random/boot_id", "r");
    char boot[37];
    if (!f || fscanf(f, "%36[0-9a-f-]", boot) != 1) errx(1, "no boot identity");
    fclose(f);
    printf("HELLO2 %s %s %ld\n", token, boot, (long)getpid());
    fflush(stdout);
    command("GO\n");
    const char *mode = (*argv)[2];
    if (*argc == 5 && (!strcmp(mode, "memory") || !strcmp(mode, "idle")))
        peer(mode, (*argv)[3], (*argv)[4]);
    if (strcmp(mode, "measure")) errx(1, "unknown mode");
    *argc -= 2;
    *argv += 2;
}

void node_close(const struct run *r)
{
    unsigned fields = is_case(r, "host.memory.mapping") ? 3 : 1;
    printf("[");
    for (unsigned i = 0; i < r->args[2]; i++) {
        printf("%s[", i ? "," : "");
        for (unsigned j = 0; j < fields; j++)
            printf("%s%" PRIu64, j ? "," : "", starts[i][j]);
        printf("]");
    }
    puts("]");
    fflush(stdout);
    command("QUIT\n");
    printf("DONE %s %d %d %ld %ld\n", token, first_cpu, sched_getcpu(), first_moves, migrations());
}
#endif

#ifdef XHB_NODE
/* Optional, bounded serial batch on one already-open stdio connection.
 * No shell or executable selection. Only public calibration workloads.
 * Child owns the stream until its exit. An ambiguous request ends the batch. */
#include <sys/wait.h>
#include <time.h>

void node_batch(int *argc, char ***argv)
{
    if (*argc != 3 || strcmp((*argv)[1], "--batch")) return;
    unsigned seconds = decimal((*argv)[2], 7200);
    if (!seconds) errx(1, "empty batch");
    alarm(seconds);
    static char line[512], *args[MAX_ARGS+5];
    args[0] = (*argv)[0];
    printf("BATCH2 %ld\n", (long)getpid());
    fflush(stdout);
    for (unsigned count = 0; count < 1024; count++) {
        size_t n = 0;
        while (n + 1 < sizeof(line)) {
            ssize_t got = read(STDIN_FILENO, line+n, 1);
            if (!got && !n) exit(0);
            if (got != 1 || !line[n]) errx(1, "truncated request");
            if (line[n++] == '\n') break;
        }
        if (!n || line[n-1] != '\n') errx(1, "oversized request");
        line[n-1] = 0;
        if (!strcmp(line, "END")) exit(0);
        int len = 1;
        for (char *p = strtok(line, " "); p; p = strtok(NULL, " ")) {
            if (len >= MAX_ARGS+4) errx(1, "too many arguments");
            args[len++] = p;
        }
        args[len] = NULL;
        if (len < 5 || (strcmp(args[2], "idle") && strcmp(args[2], "memory") &&
                (strcmp(args[2], "measure") ||
                 (strcmp(args[3], "host.cpu.integer") && strcmp(args[3], "host.memory.first-touch") &&
                  strcmp(args[3], "host.memory.first-touch-base") &&
                  strcmp(args[3], "host.memory.copy") && strcmp(args[3], "host.memory.dependent")))))
            errx(1, "unsupported batch workload");
        pid_t child = fork();
        CHECK(child);
        if (!child) {
            *argc = len;
            *argv = args;
            return;
        }
        int status;
        CHECK(waitpid(child, &status, 0));
        if (!WIFEXITED(status) || WEXITSTATUS(status)) errx(1, "failed request");
        printf("EXIT2 %s\n", args[1]);
        fflush(stdout);
    }
    exit(0);
}
#endif
