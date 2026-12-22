#ifdef XHB_FIELD
/* Optional counting only. No sampling, no global events and no changes to
 * system policy. Invalid, unavailable and multiplexed groups stay explicit. */
#include "probe.h"
#include <linux/perf_event.h>
#include <sys/ioctl.h>
#include <unistd.h>
#include <sys/syscall.h>
#include <stdio.h>
#include <stdlib.h>
#include <errno.h>
#include <inttypes.h>
#include <sched.h>

struct counters {
    int leader, followers[2], error;
    uint64_t start, end;
};
static struct counters self, other;

static int counter(int tid, unsigned index, int leader)
{
    struct perf_event_attr a={0};
    a.type=PERF_TYPE_HARDWARE;
    a.size=sizeof(a);
    const uint64_t events[]={PERF_COUNT_HW_CPU_CYCLES,PERF_COUNT_HW_INSTRUCTIONS,PERF_COUNT_HW_CACHE_MISSES};
    a.config=events[index];
    a.disabled=!index;
    a.read_format=PERF_FORMAT_GROUP|PERF_FORMAT_TOTAL_TIME_ENABLED|PERF_FORMAT_TOTAL_TIME_RUNNING;
    return syscall(SYS_perf_event_open,&a,tid,-1,leader,PERF_FLAG_FD_CLOEXEC);
}

static void open_group(struct counters *g,int tid)
{
    g->error=0;
    g->leader=counter(tid,0,-1);
    if (g->leader<0) { g->error=errno; return; }
    for (int i=0;i<2;i++) {
        g->followers[i]=counter(tid,i+1,g->leader);
        if (g->followers[i]<0) {
            g->error=errno;
            if (i) close(g->followers[0]);
            close(g->leader);
            return;
        }
    }
    if (ioctl(g->leader,PERF_EVENT_IOC_ENABLE,PERF_IOC_FLAG_GROUP)) {
        g->error=errno; close(g->followers[0]); close(g->followers[1]); close(g->leader);
    }
    g->start=now_ns();
}

static void finish(struct counters *g,const char *name)
{
    uint64_t data[6]={0};
    if (!g->error) {
        g->end=now_ns();
        if (ioctl(g->leader,PERF_EVENT_IOC_DISABLE,PERF_IOC_FLAG_GROUP) ||
                read(g->leader,data,sizeof(data))!=sizeof(data) || data[0]!=3 || data[2]==0)
            g->error=errno?errno:EIO;
        for (int i=0;i<2;i++) close(g->followers[i]);
        close(g->leader);
    }
    if (g->error) printf(",\"%s\":{\"errno\":%d}",name,g->error);
    else printf(",\"%s\":{\"enabled\":%" PRIu64 ",\"running\":%" PRIu64 ",\"cycles\":%" PRIu64
        ",\"instructions\":%" PRIu64 ",\"cache_misses\":%" PRIu64 ",\"start\":%" PRIu64 ",\"end\":%" PRIu64 "}",
        name,data[1],data[2],data[3],data[4],data[5],g->start,g->end);
}

void count_begin(void)
{
    const char *pid=getenv("XHB_VCPU_TID");
    if (pid && atoi(pid)>1) open_group(&other,atoi(pid));
    else other.error=ENODEV;
    open_group(&self,0);
}

void count_end(void)
{
    finish(&self,"pmu");
    finish(&other,"vcpu_pmu");
    printf(",\"actual_cpu\":%d",sched_getcpu());
}
#endif
