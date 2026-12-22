#ifdef XHB_FIELD
/* A short extra runnable thread on the responder CPU. It changes contention
 * as well as idle residency. This is not a governor or CPU idle switch. */
#include "probe.h"
#include <pthread.h>
#include <stdatomic.h>
#include <time.h>
#include <stdio.h>
#include <inttypes.h>
#include <sys/resource.h>
#include <sched.h>

static pthread_t worker;
static pthread_barrier_t gate;
static atomic_int finish;
static uint64_t helper_ns;
static unsigned requested;
static struct rusage begin[2], end[2];
static unsigned actual[2];

void ipc_usage(int side, int done)
{
    if (side == 1) task_point(1, done);
    CHECK(getrusage(RUSAGE_THREAD,done ? &end[side] : &begin[side]));
    if (done) actual[side]=sched_getcpu();
}

static void *runnable(void *arg)
{
    (void)arg;
    pin_cpu(requested);
    task_point(2,0);
    struct timespec a,b;
    CHECK(clock_gettime(CLOCK_THREAD_CPUTIME_ID,&a));
    uint64_t until=now_ns()+6000000000ULL;
    pthread_barrier_wait(&gate);
    while (!atomic_load_explicit(&finish,memory_order_relaxed) && now_ns()<until)
        for (int i=0;i<2048;i++) __asm__ volatile("" ::: "memory");
    CHECK(clock_gettime(CLOCK_THREAD_CPUTIME_ID,&b));
    task_point(2,1);
    helper_ns=(b.tv_sec-a.tv_sec)*1000000000ULL+b.tv_nsec-a.tv_nsec;
    return NULL;
}
void ipc_extra_begin(unsigned cpu,int active)
{
    requested=cpu;
    helper_ns=0;
    if (active) {
        atomic_store(&finish,0);
        if (pthread_barrier_init(&gate,NULL,2) || pthread_create(&worker,NULL,runnable,NULL))
            errx(2,"activity");
        pthread_barrier_wait(&gate);
    }
    ipc_usage(0,0);
}
void ipc_extra_end(int active)
{
    ipc_usage(0,1);
    if (active) {
        atomic_store(&finish,1);
        if (pthread_join(worker,NULL)) errx(2,"join");
        pthread_barrier_destroy(&gate);
    }
    printf(",\"helper_cpu_ns\":%" PRIu64 ",\"switches\":[",helper_ns);
    for (int i=0;i<2;i++)
        printf("%s[%u,%ld,%ld]",i?",":"",actual[i],end[i].ru_nvcsw-begin[i].ru_nvcsw,
            end[i].ru_nivcsw-begin[i].ru_nivcsw);
    printf("]");
}
#endif
