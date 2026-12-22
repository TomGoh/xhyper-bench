#ifdef XHB_FIELD
/* Stateful, bounded work on one owned mapping. The controller gets a
 * cumulative monotonic timestamp per verified unit of work on each side. */
#include "probe.h"
#include <stdio.h>
#include <stdlib.h>
#include <sched.h>
#include <unistd.h>
#include <inttypes.h>
#include <time.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <fcntl.h>
#include <pthread.h>
#include <errno.h>

#define MIB (1024UL*1024)
#define MAX_STEPS 4096
#define NS 1000000000ULL
static unsigned char *area;
static size_t length, page;
static int dirty, dropped, prepared, shared_fd=-1;
static uint64_t cycle_checksum;
static uint64_t ticks[MAX_STEPS+1],work,checksum;
static unsigned steps;
static struct run local;
static struct rusage first,last;
static long rss_kib(void)
{
    FILE *f=fopen("/proc/self/smaps_rollup","r");
    if (!f) return -1;
    long rss=-1;
    char buf[256];
    while (fgets(buf,sizeof(buf),f))
        if (sscanf(buf,"Rss: %ld",&rss)==1) break;
    fclose(f);
    return rss;
}

static uint64_t cpu_time(void)
{
    struct timespec t;
    CHECK(clock_gettime(CLOCK_PROCESS_CPUTIME_ID,&t));
    return (uint64_t)t.tv_sec*NS+t.tv_nsec;
}

static long long wait_ns(void)
{
    FILE *f=fopen("/proc/thread-self/schedstat","r");
    if (!f) return -1;
    unsigned long long unused;
    long long wait=-1;
    if (fscanf(f,"%llu %lld",&unused,&wait)!=2) wait=-1;
    fclose(f);
    return wait;
}

static void mark(void)
{
    if (steps==MAX_STEPS) errx(2,"step budget");
    ticks[++steps]=now_ns();
}

static void reserve(unsigned mib, unsigned policy)
{
    if (area || mib<2 || mib>128 || mib%2 || policy>3) errx(2,"mapping budget");
    length=mib*MIB;
    if (policy>=2) {
        shared_fd=policy==3?private_file():memfd_create("xhb-local", MFD_CLOEXEC);
        CHECK(shared_fd);
        CHECK(ftruncate(shared_fd,length));
        area=mmap(NULL,length,PROT_READ|PROT_WRITE,MAP_SHARED,shared_fd,0);
        if (area==MAP_FAILED) err(2,"shared");
    } else area=allocate(length);
    if (policy==1) CHECK(madvise(area,length,MADV_NOHUGEPAGE));
    work=length;
    mark();
}

static void touch(int refault)
{
    if (!area || dropped!=refault) errx(2,"invalid page state");
    size_t bytes=refault ? length/2 : length;
    for (size_t block=0;block<bytes;block+=MIB) {
        volatile unsigned char *p=area+block;
        for (size_t i=0;i<MIB;i+=page) p[i]=(unsigned char)(1+i/page%251);
        mark();
    }
    work=bytes/page;
    for (size_t i=0;i<length;i+=page) {
        unsigned char expected=(unsigned char)(1+(i%MIB)/page%251);
        if (area[i]!=expected) errx(2,"touch verification");
        checksum+=area[i];
    }
    dirty=1;
    dropped=0;
}

static void exercise(const char *op, unsigned a)
{
    if (!area || !dirty || dropped || a<1 || a>MAX_STEPS) errx(2,"unprepared mapping");
    if (!strcmp(op,"copy")) {
        const size_t half=length/2;
        for (unsigned i=0;i<a;i++) {
            size_t off=i*MIB%half;
            memcpy(area+half+off,area+off,MIB);
            __asm__ volatile("" ::: "memory");
            mark();
        }
        work=a*MIB;
        if (memcmp(area,area+half,half)) errx(2,"copy mismatch");
        for (size_t i=0;i<half;i+=page) {
            if (area[i]!=(unsigned char)(1+(i%MIB)/page%251)) errx(2,"source mismatch");
            checksum+=area[i];
        }
    } else {
        if (a>32 || length>32*MIB) errx(2,"chain budget");
        uint32_t *next=(uint32_t*)area;
        make_cycle(next,length,64,42);
        unsigned pos=0;
        for (size_t i=0;i<length/64;i++) {
            pos=next[pos];
            if (pos>=length/4 || pos%16 || (pos==0)!=(i+1==length/64)) errx(2,"chain");
            checksum+=pos;
        }
        ticks[0]=now_ns();
        for (unsigned i=0;i<a;i++) {
            for (size_t j=0;j<length/64;j++) {
                pos=((volatile uint32_t*)next)[pos];
                if ((j+1)%8192==0) mark();
            }
            if (pos) errx(2,"chain mismatch");
        }
        work=a*length/64;
        dirty=0;
    }
}

struct computation {
    unsigned cpu, floating, slot;
    uint64_t output,cpu_ns;
    pthread_barrier_t *ready;
};
static void *compute(void *arg)
{
    struct computation *p=arg;
    pin_cpu(p->cpu);
    struct timespec a,b;
    task_point(p->slot,0);
    pthread_barrier_wait(p->ready);
    CHECK(clock_gettime(CLOCK_THREAD_CPUTIME_ID,&a));
    if (p->floating) {
        double value=0.375;
        for (unsigned i=0;i<4194304;i++)
            value=1.0-value*0.999999523162841796875;
        memcpy(&p->output,&value,8);
    } else {
        uint64_t x=42;
        for (unsigned i=0;i<8388608;i++) { x^=x<<13; x^=x>>7; x^=x<<17; }
        p->output=x;
    }
    CHECK(clock_gettime(CLOCK_THREAD_CPUTIME_ID,&b));
    task_point(p->slot,1);
    p->cpu_ns=(b.tv_sec-a.tv_sec)*NS+b.tv_nsec-a.tv_nsec;
    if (sched_getcpu()!=(int)p->cpu) errx(2,"thread cpu");
    return NULL;
}

static void parallel(unsigned cpu,unsigned n,unsigned fp)
{
    if (!n || n>4 || cpu+n>8 || fp>1) errx(2,"compute budget");
    pthread_barrier_t gate;
    pthread_t threads[4];
    struct computation jobs[4];
    if (pthread_barrier_init(&gate,NULL,n+1)) errx(2,"gate");
    for (unsigned i=0;i<n;i++) {
        jobs[i]=(struct computation){.cpu=cpu+i,.floating=fp,.slot=i+1,.ready=&gate};
        if (pthread_create(&threads[i],NULL,compute,&jobs[i])) errx(2,"worker");
    }
    ticks[0]=now_ns();
    pthread_barrier_wait(&gate);
    for (unsigned i=0;i<n;i++) {
        if (pthread_join(threads[i],NULL)) errx(2,"join");
        if (jobs[i].output!=jobs[0].output || !jobs[i].cpu_ns) errx(2,"compute verification");
    }
    mark();
    checksum=jobs[0].output;
    work=(uint64_t)n*(fp?4194304:8388608);
    printf(",\"worker_cpu_ns\":[");
    for (unsigned i=0;i<n;i++) printf("%s%" PRIu64,i?",":"",jobs[i].cpu_ns);
    printf("]");
    pthread_barrier_destroy(&gate);
}

static void *thread_echo(void *arg) { return arg; }

static void primitive(const char *op,unsigned n)
{
    if (n<1 || n>1024) errx(2,"primitive budget");
    if (!strcmp(op,"syscall")) {
        pid_t pid=getpid();
        for (unsigned i=0;i<n;i++) {
            for (int j=0;j<1024;j++) checksum+=syscall(SYS_getpid);
            mark();
        }
        work=n*1024;
        if (checksum!=(uint64_t)pid*work) errx(2,"syscall result");
        return;
    }
    if (n>128) errx(2,"creation budget");
    for (unsigned i=0;i<n;i++) {
        if (!strcmp(op,"fork")) {
            pid_t c=fork();
            CHECK(c);
            if (!c) _exit(17);
            int s;
            CHECK(waitpid(c,&s,0));
            if (!WIFEXITED(s) || WEXITSTATUS(s)!=17) errx(2,"child");
        } else {
            pthread_t t;
            void *status;
            if (pthread_create(&t,NULL,thread_echo,&checksum) || pthread_join(t,&status)
                    || status!=&checksum) errx(2,"thread");
        }
        checksum++;
        mark();
    }
    work=n;
}

/* Each timestamp ends a verified exchange or timer read, after warmup. */
void field_event_tick(uint64_t stamp, int initial)
{
    if (!initial && steps == MAX_STEPS) errx(2, "event budget");
    ticks[initial ? 0 : ++steps] = stamp;
}

static void repeated(unsigned passes)
{
    if (!area || dropped || !dirty || !passes || passes > 1024 || length > 64*MIB)
        errx(2, "resident page budget");
    volatile unsigned char *p = area;
    for (unsigned n = 0; n < passes; n++) {
        for (size_t i = 0; i < length; i += page)
            p[i] = (unsigned char)(1 + (i % MIB) / page % 251);
        mark();
    }
    work = (length / page) * passes;
    for (size_t i = 0; i < length; i += page) {
        if (p[i] != 1 + (i % MIB) / page % 251) errx(2, "resident content");
        checksum += p[i];
    }
}

static void event(const char *op,unsigned cpu,unsigned peer,unsigned repetitions)
{
    int timer=!strcmp(op,"timer");
    if (peer>7 || repetitions<100 || repetitions>MAX_SAMPLES) errx(2,"event budget");
    memset(&local,0,sizeof(local));
    local.name=timer?"host.timer.event":!strncmp(op,"pipe",4)?"host.ipc.pipe":"host.ipc.futex";
    local.nargs=4;
    local.fields=1;
    local.args[0]=cpu;
    local.args[1]=10;
    local.args[2]=repetitions;
    local.args[3]=timer?1000:peer;
    int active=strstr(op,"busy")!=NULL;
    if (timer) timer_run(&local);
    else {
        ipc_extra_begin(peer,active);
        ipc_run(&local);
        ipc_extra_end(active);
    }
    if (steps != repetitions) errx(2, "incomplete exchanges");
    printf(",\"progress_version\":2");
    work=repetitions;
    printf(",\"events\":[");
    for (unsigned i=0;i<repetitions;i++)
        printf("%s[%" PRIu64 ",%" PRIu64 "]",i?",":"",local.samples[i][0],local.samples[i][1]);
    printf("]");
}

static void walk(unsigned loops)
{
    if (!prepared || !area || !loops || loops>32) errx(2,"no chain");
    volatile uint32_t *next=(volatile uint32_t*)area;
    uint32_t cursor=0;
    work=loops*length/64;
    checksum=cycle_checksum;
    for (size_t j=0;j<work;j++) {
        cursor=next[cursor];
        if ((j+1)%8192==0) mark();
    }
    if (cursor) errx(2,"chain mismatch");
}

static void integer_steps(void)
{
    work=4*8388608;
    for (int rep=0;rep<4;rep++) {
        uint64_t x=42;
        __asm__ volatile("" : "+r"(x));
        for (int i=0;i<8388608;i++) {
            x^=x<<13; x^=x>>7; x^=x<<17;
            if ((i+1)%131072==0) mark();
        }
        __asm__ volatile("" : "+r"(x));
        if (x!=UINT64_C(1876142836090308924)) errx(2,"integer mismatch");
        checksum=x;
    }
}

static void aliases(unsigned shared)
{
    if (shared_fd<0 || !dirty || dropped) errx(2,"no backing");
    unsigned char *view=mmap(NULL,length,PROT_READ|PROT_WRITE,
                             shared?MAP_SHARED:MAP_PRIVATE,shared_fd,0);
    if (view==MAP_FAILED) err(2,"views");
    CHECK(madvise(view,length,MADV_NOHUGEPAGE));
    for (size_t i=0;i<length;i+=page)
        if (view[i]!=area[i]) errx(2,"prefault");
    ticks[0]=now_ns();
    for (size_t off=0;off<length;off+=MIB) {
        for (size_t i=0;i<MIB;i+=page) view[off+i]=255;
        mark();
    }
    for (size_t i=0;i<length;i+=page) {
        unsigned char prior=1+(i%MIB)/page%251;
        if (view[i]!=255 || area[i]!=(shared?255:prior)) errx(2,"alias visibility");
        checksum+=view[i];
        if (shared) area[i]=prior;
    }
    work=length/page;
    CHECK(munmap(view,length));
}

static void read_work(unsigned n,int direct)
{
    if (shared_fd<0 || length!=16*MIB || !dirty || !n || n>MAX_STEPS) errx(2,"read budget");
    static unsigned char buf[4096] __attribute__((aligned(4096)));
    unsigned pos=83;
    int flags=fcntl(shared_fd,F_GETFL);
    CHECK(flags);
    if (direct) CHECK(fcntl(shared_fd,F_SETFL,flags|O_DIRECT));
    ticks[0]=now_ns();
    for (unsigned i=0;i<n;i++) {
        unsigned inner=direct?1:32;
        for (unsigned j=0;j<inner;j++) {
            pos=pos*1664525U+1013904223U;
            unsigned offset=pos%4096*4096;
            if (pread(shared_fd,buf,sizeof(buf),offset)!=sizeof(buf)) err(2,"read work");
            if (buf[0]!=(unsigned char)(1+offset%MIB/page%251) || buf[1] || buf[4095])
                errx(2,"data pattern");
            checksum+=buf[0];
            work++;
        }
        mark();
    }
    if (direct) CHECK(fcntl(shared_fd,F_SETFL,flags));
}

static void perform(const char *op,unsigned cpu,unsigned a,unsigned b)
{
    if (!strcmp(op,"map")) reserve(a,b);
    else if (!strcmp(op,"sync") && shared_fd>=0) { CHECK(fdatasync(shared_fd)); mark(); }
    else if (!strcmp(op,"read")) read_work(a,b);
    else if (!strcmp(op,"touch")) { touch(0); prepared=0; }
    else if (!strcmp(op,"private") || !strcmp(op,"shared")) aliases(!strcmp(op,"shared"));
    else if (!strcmp(op,"prepare")) { exercise("chain",1); prepared=1; cycle_checksum=checksum; }
    else if (!strcmp(op,"walk")) walk(a);
    else if (!strcmp(op,"integer")) integer_steps();
    else if (!strcmp(op,"refault")) touch(1);
    else if (!strcmp(op,"drop") && area && dirty && !dropped && shared_fd<0) {
        CHECK(madvise(area,length/2,MADV_DONTNEED));
        work=length/2;
        dropped=1;
        mark();
    } else if (!strcmp(op,"release") && area) {
        CHECK(munmap(area,length));
        if (shared_fd>=0) CHECK(close(shared_fd));
        work=length;
        length=dirty=dropped=prepared=0;
        shared_fd=-1;
        area=NULL;
        mark();
    } else if (!strcmp(op,"copy") || !strcmp(op,"chain")) exercise(op,a);
    else if (!strcmp(op,"repeat")) repeated(a);
    else if (!strcmp(op,"compute")) parallel(cpu,a,b);
    else if (!strcmp(op,"syscall") || !strcmp(op,"fork") || !strcmp(op,"thread")) primitive(op,a);
    else if (!strcmp(op,"futex") || !strcmp(op,"pipe") || !strcmp(op,"pipebusy") || !strcmp(op,"futexbusy") || !strcmp(op,"timer")) event(op,cpu,a,b);
    else if (!strcmp(op,"io")) {
        field_io();
        work=32*MIB+32*4096;
        checksum=1;
        mark();
    } else if (!strcmp(op,"network") && b<=1) {
        field_network(a,b);
        work=16*MIB;
        checksum=1;
        mark();
    } else if (!strcmp(op,"sample")) mark();
    else errx(2,"unknown request");
}

int field_run(unsigned seconds)
{
    if (!seconds || seconds>1800) errx(2,"deadline");
    alarm(seconds);
    page=sysconf(_SC_PAGESIZE);
    if (page!=4096) errx(2,"page size");
    char boot[40],line[200];
    FILE *f=fopen("/proc/sys/kernel/random/boot_id","r");
    if (!f || fscanf(f,"%36s",boot)!=1) errx(2,"boot");
    fclose(f);
    printf("FIELD1 %s %d\n",boot,getpid());
    fflush(stdout);
    unsigned previous=0,id,cpu,a,b;
    char op[20],extra;
    while(fgets(line,sizeof(line),stdin)){
        if (!strcmp(line,"END\n")) return 0;
        if (!strcmp(line,"PING\n")) {
            printf("PONG %" PRIu64 "\n",now_ns());
            fflush(stdout);
            continue;
        }
        if (sscanf(line,"%u %u %19s %u %u %c",&id,&cpu,op,&a,&b,&extra)!=5 ||
                id!=++previous || id>4096 || cpu>7) errx(2,"request");
        pin_cpu(cpu);
        memset(ticks,0,sizeof(ticks));
        steps=0;checksum=work=0;
        long rss=rss_kib();
        task_point(0,0);
        uint64_t target=0;
        if (getenv("XHB_ARMED")) {
            printf("ARMED %u %lld\n",id,(long long)now_ns());
            fflush(stdout);
            while (fgets(line,sizeof(line),stdin) && !strcmp(line,"PING\n")) {
                printf("PONG %" PRIu64 "\n",now_ns());
                fflush(stdout);
            }
            unsigned go;
            if (feof(stdin) || ferror(stdin) ||
                sscanf(line,"GO %u %" SCNu64 " %c",&go,&target,&extra)!=2 || go!=id ||
                target>now_ns()+500000000ULL) errx(2,"invalid release");
        }
        count_begin();
        if (target) {
            struct timespec wake={.tv_sec=target/NS,.tv_nsec=target%NS};
            if (clock_nanosleep(CLOCK_MONOTONIC,TIMER_ABSTIME,&wake,NULL)) errx(2,"timed release");
        }
        long long wait=wait_ns();
        CHECK(getrusage(RUSAGE_SELF,&first));
        printf("{\"id\":%u,\"op\":\"%s\",\"cpu\":%u,\"a\":%u,\"b\":%u",id,op,cpu,a,b);
        printf(",\"not_before_ns\":%" PRIu64,target);
        uint64_t start=cpu_time();
        ticks[0]=now_ns();
        perform(op,cpu,a,b);
        uint64_t used=cpu_time()-start;
        count_end();
        task_point(0,1);
        unsigned workers = !strcmp(op,"compute") ? a :
            (!strncmp(op,"pipe",4) || !strncmp(op,"futex",5)) ? (strstr(op,"busy") ? 2 : 1) : 0;
        task_emit(1+workers);
        CHECK(getrusage(RUSAGE_SELF,&last));
        long long end_wait=wait_ns();
        if (sched_getcpu()!=(int)cpu) errx(2,"cpu");
        printf(",\"work\":%" PRIu64 ",\"checksum\":%" PRIu64 ",\"cpu_ns\":%" PRIu64
               ",\"rss_kib\":[%ld,%ld],\"wait_ns\":%lld,\"faults\":[%ld,%ld],\"ticks\":[",
               work,checksum,used,rss,rss_kib(),wait<0||end_wait<wait?-1:end_wait-wait,
               last.ru_minflt-first.ru_minflt,last.ru_majflt-first.ru_majflt);
        for (unsigned i=0;i<=steps;i++) printf("%s%" PRIu64,i?",":"",ticks[i]);
        puts("]}");
        fflush(stdout);
    }
    return 0;
}
#endif
