#ifdef XHB_FIELD
/* Per-task evidence. Read the task itself before it exits. Missing optional
 * counters stay negative. cgroup strings are filtered to scheduling classes. */
#include "probe.h"
#include <stdio.h>
#include <sched.h>
#include <unistd.h>
#include <sys/syscall.h>
#include <time.h>

struct task_point {
    long tid, cpu, weight, moves, policy;
    unsigned mask;
    long long runtime, wait, cpu_ns;
    char group[96];
};
static struct task_point points[6][2];

void task_point(unsigned slot, int done)
{
    struct task_point *p = &points[slot][done];
    cpu_set_t mask;
    struct timespec ts;
    char line[512];
    long v;
    FILE *f;
    if (done) CHECK(clock_gettime(CLOCK_THREAD_CPUTIME_ID, &ts));
    p->tid = syscall(SYS_gettid);
    p->cpu = sched_getcpu();
    p->policy = sched_getscheduler(0);
    p->moves = p->weight = p->runtime = p->wait = -1;
    CHECK(sched_getaffinity(0, sizeof(mask), &mask));
    if (p->cpu < 0 || p->cpu > 7 || CPU_COUNT(&mask) != 1 || !CPU_ISSET(p->cpu, &mask))
        errx(2, "ambiguous participant");
    p->mask = 1U << p->cpu;
    f = fopen("/proc/thread-self/schedstat", "r");
    if (f) {
        if (fscanf(f, "%lld %lld", &p->runtime, &p->wait) != 2)
            p->runtime = p->wait = -1;
        fclose(f);
    }
    f = fopen("/proc/thread-self/sched", "r");
    if (f) {
        while (fgets(line, sizeof(line), f)) {
            if (sscanf(line, "se.nr_migrations : %ld", &v) == 1) p->moves = v;
            if (sscanf(line, "se.load.weight : %ld", &v) == 1) p->weight = v;
        }
        fclose(f);
    }
    strcpy(p->group, "unknown");
    f = fopen("/proc/thread-self/cgroup", "r");
    if (f) {
        while (fgets(line, sizeof(line), f)) {
            char *g = strstr(line, ":cpu:");
            if (!g) g = strstr(line, ":cpu,cpuacct:");
            if (!g && !strncmp(line,"0::",3) && !strcmp(p->group, "unknown")) g = line;
            if (g) {
                char *path = strchr(g, '/');
                if (!path) continue;
                size_t n = strspn(path, "/_.-abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789");
                if (n && n < sizeof(p->group) && path[n] == '\n') {
                    memcpy(p->group, path, n);
                    p->group[n] = 0;
                }
            }
        }
        fclose(f);
    }
    if (!done) CHECK(clock_gettime(CLOCK_THREAD_CPUTIME_ID, &ts));
    p->cpu_ns = (long long)ts.tv_sec * 1000000000 + ts.tv_nsec;
}

void task_emit(unsigned count)
{
    printf(",\"participants\":[");
    for (unsigned i = 0; i < count; i++) {
        struct task_point *p = points[i], *q = p + 1;
        if (p->tid != q->tid || p->cpu != q->cpu || p->mask != q->mask ||
            p->policy != q->policy || strcmp(p->group, q->group))
            errx(2, "task placement changed");
        printf("%s{\"tid\":%ld,\"cpu\":%ld,\"mask\":%u,\"policy\":%ld,"
               "\"weight\":%ld,\"group\":\"%s\",\"cpu_ns\":%lld,"
               "\"schedstat\":[[%lld,%lld,%ld],[%lld,%lld,%ld]]}",
               i ? "," : "", p->tid, p->cpu, p->mask, p->policy, p->weight,
               p->group, q->cpu_ns - p->cpu_ns, p->runtime, p->wait, p->moves,
               q->runtime, q->wait, q->moves);
    }
    printf("]");
}
#endif
