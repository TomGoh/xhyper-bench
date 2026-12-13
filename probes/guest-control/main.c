// Primary-side lifecycle and load control for the Linux shell Guest.
// Build the same static binary into both initrds. No hypervisor instrumentation.
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/wait.h>
#include <sys/utsname.h>
#include <time.h>
#include <unistd.h>

#define MIB (1024U * 1024U)
#ifndef CROSVM
#define CROSVM "/sbin/crosvm"
#endif

static void require(bool ok, const char *step)
{
    if (!ok) {
        fprintf(stderr, "guest control failed at %s\n", step);
        exit(EXIT_FAILURE);
    }
}

static unsigned long long now_ns(void)
{
    struct timespec t;
    require(clock_gettime(CLOCK_MONOTONIC, &t) == 0, "clock");
    return t.tv_sec * 1000000000ULL + t.tv_nsec;
}

static unsigned int number(const char *text, unsigned int lo, unsigned int hi)
{
    char *end;
    unsigned long value = strtoul(text, &end, 10);
    require(end != text && !*end && value >= lo && value <= hi, "size");
    return (unsigned int)value;
}

// Guest: retain a private working set until forced poweroff. A process-local
// heartbeat advances independently of requests from the Primary.
static _Atomic unsigned long long progress;
static volatile unsigned char *memory;
static size_t bytes;
static volatile uint64_t sink;

static void *load(void *unused)
{
    (void)unused;
    uint64_t x = 42;
    size_t offset = 0;
    for (;;) {
        if (bytes) {
            for (size_t i = 0; i < 4096; i += 64)
                memory[offset + i]++;
            offset = (offset + 4096) % bytes;
        } else {
            for (int i = 0; i < 4096; i++)
                x = x * 6364136223846793005ULL + 1;
            sink = x;
        }
        atomic_fetch_add_explicit(&progress, 1, memory_order_relaxed);
    }
    return NULL;
}

static void guest(const char *mode, unsigned int touch, const char *token)
{
    char boot[40];
    FILE *id = fopen("/proc/sys/kernel/random/boot_id", "r");
    require(id && fscanf(id, "%36s", boot) == 1, "Guest boot id");
    fclose(id);
    require(sysconf(_SC_NPROCESSORS_ONLN) == 2, "Guest online CPUs");
    struct utsname uts;
    require(uname(&uts) == 0, "Guest release");
    printf("\nXBG %s READY %s %s\n", token, boot, uts.release);
    bytes = touch * MIB;
    if (bytes) {
        long page = sysconf(_SC_PAGESIZE);
        require(page > 0 && bytes % page == 0, "page size");
        memory = mmap(NULL, bytes, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        require(memory != MAP_FAILED, "mapping");
        for (size_t i = 0; i < bytes; i += page)
            memory[i] = (unsigned char)(1 + (i / page) % 251);
        for (size_t i = 0; i < bytes; i += page)
            require(memory[i] == 1 + (i / page) % 251, "memory readback");
    }
    if (!strcmp(mode, "cpu") || !strcmp(mode, "memory")) {
        pthread_t thread;
        require(pthread_create(&thread, NULL, load, NULL) == 0, "load thread");
        while (!atomic_load(&progress))
            sched_yield();
    }
    printf("XBG %s LOADED %s %zu\n", token, mode, bytes);
    char line[48];
    while (fgets(line, sizeof(line), stdin)) {
        if (!strcmp(line, "poweroff\n")) {
            printf("\nXBG %s POWEROFF %s\n", token, boot);
            execl("/sbin/poweroff", "poweroff", "-f", (char *)NULL);
            require(false, "poweroff");
        }
        if (!strcmp(line, "sample\n"))
            printf("\nXBG %s SAMPLE %llu\n", token, atomic_load(&progress));
    }
    require(false, "Guest console disconnected");
}

// Primary: retain the child PID for waitpid, consume the complete serial log,
// and timestamp milestones on a single clock in the parent process.
struct instance {
    pid_t pid;
    FILE *in, *out;
    unsigned long long start, ready;
    char boot[40], token[48], release[65];
    unsigned int seq;
};

static unsigned int sequence;
static const char *stream;

// fd 9 is independent from the command result. A unique command nonce
// associates the live observations with the corresponding serial transaction.
static void endpoint(const struct instance *vm, const char *stage,
                     unsigned long long timestamp, unsigned long long value)
{
    if (!stream)
        return;
    require(dprintf(9, "\nXHB_STAGE %s %u %d %s %llu %s %s %llu\n",
                    stream, vm->seq, vm->pid, stage, timestamp,
                    vm->boot[0] ? vm->boot : "-", vm->release[0] ? vm->release : "-", value) > 0,
            "emit endpoint");
}

static char *receive(struct instance *vm, const char *kind)
{
    static char line[4096];
    char prefix[96];
    snprintf(prefix, sizeof(prefix), "XBG %s %s ", vm->token, kind);
    while (fgets(line, sizeof(line), vm->out)) {
#ifdef XHB_GUEST_DEBUG
        dprintf(9, "VMM> %s", line);
#endif
        require(strchr(line, '\n') != NULL, "truncated Guest record");
        line[strcspn(line, "\r\n")] = 0;
        if (!strcmp(line, "XHYPER_D42_SHELL_READY") && !strcmp(kind, "SHELL"))
            return line;
        if (!strncmp(line, prefix, strlen(prefix)))
            return line + strlen(prefix);
    }
    int status;
    require(waitpid(vm->pid, &status, 0) == vm->pid, "early VMM wait");
    endpoint(vm, "EARLY_EXIT", now_ns(), (unsigned int)status);
    require(false, "missing Guest response");
    return NULL;
}

static void send_line(struct instance *vm, const char *line)
{
#ifdef XHB_GUEST_DEBUG
    dprintf(9, "VMM< %s\n", line);
#endif
    require(fprintf(vm->in, "%s\n", line) > 0 && fflush(vm->in) == 0, "Guest write");
}

static struct instance start(const char *mode, const char *mem, unsigned int touch)
{
    struct instance vm = {.seq = ++sequence};
    int in[2], out[2];
    require(pipe2(in, O_CLOEXEC) == 0 && pipe2(out, O_CLOEXEC) == 0, "pipe");
    snprintf(vm.token, sizeof(vm.token), "%llx", now_ns());
    vm.start = now_ns();
    vm.pid = fork();
    require(vm.pid >= 0, "fork");
    if (!vm.pid) {
        if (dup2(in[0], STDIN_FILENO) < 0 || dup2(out[1], STDOUT_FILENO) < 0 ||
            dup2(out[1], STDERR_FILENO) < 0)
            _exit(126);
        execl(CROSVM, "crosvm", "run", "--hypervisor=xhyper", "--disable-sandbox",
              "--mem", mem, "--cpus", "2", "--initrd", "/guest/initrd-shell.img",
              // Klinux builds with zero runtime 8250 ports. crosvm supplies ttyS0.
              "-p", "quiet 8250.nr_uarts=4 initcall_blacklist=arm_dmi_init", "/guest/Image", (char *)NULL);
        _exit(127);
    }
    close(in[0]);
    close(out[1]);
    vm.in = fdopen(in[1], "w");
    vm.out = fdopen(out[0], "r");
    require(vm.in && vm.out, "console streams");
    endpoint(&vm, "CREATE", vm.start, 0);
    receive(&vm, "SHELL");
    endpoint(&vm, "SHELL", now_ns(), 0);
    char cmd[160];
    snprintf(cmd, sizeof(cmd), "exec /sbin/bench-guest-control guest %s %u %s", mode, touch, vm.token);
    send_line(&vm, cmd);
    endpoint(&vm, "REQUEST_SENT", now_ns(), 0);
    char *boot = receive(&vm, "READY");
    vm.ready = now_ns();
    char extra;
    require(sscanf(boot, "%36s %64s%c", vm.boot, vm.release, &extra) == 2 &&
            strlen(vm.boot) == 36, "boot response");
    endpoint(&vm, "READY", vm.ready, 0);
    snprintf(cmd, sizeof(cmd), "%s %u", mode, touch * MIB);
    require(!strcmp(receive(&vm, "LOADED"), cmd), "Guest load");
    endpoint(&vm, "LOADED", now_ns(), touch * MIB);
    return vm;
}

static unsigned long long sample(struct instance *vm)
{
    send_line(vm, "sample");
    char *value = receive(vm, "SAMPLE");
    char *end;
    errno = 0;
    unsigned long long n = strtoull(value, &end, 10);
    require(end != value && !*end && !errno && *value != '-', "heartbeat");
    return n;
}

static void stop(struct instance *vm)
{
    unsigned long long request = now_ns();
    send_line(vm, "poweroff");
    unsigned long long sent = now_ns();
    endpoint(vm, "POWER_REQUEST", request, 0);
    endpoint(vm, "POWER_SENT", sent, 0);
    require(!strcmp(receive(vm, "POWEROFF"), vm->boot), "Guest poweroff acknowledgement");
    endpoint(vm, "POWER_ACK", now_ns(), 0);
    char buffer[4096];
    size_t n;
    while ((n = fread(buffer, 1, sizeof(buffer), vm->out))) {
#ifdef XHB_GUEST_DEBUG
        require(write(9, buffer, n) == (ssize_t)n, "diagnostic console");
#endif
    }
    require(feof(vm->out), "Guest output");
    int status;
    require(waitpid(vm->pid, &status, 0) == vm->pid, "wait VMM");
    unsigned long long exit_time = now_ns();
    endpoint(vm, "EXIT", exit_time, (unsigned int)status);
    printf("XHB_VM %d %s %llu %llu %llu %llu %d\n", vm->pid, vm->boot,
           vm->start, vm->ready, request, exit_time, status);
    require(WIFEXITED(status) && WEXITSTATUS(status) == 0, "VMM exit");
    fclose(vm->in);
    fclose(vm->out);
}

struct overlap {
    struct instance vm;
    const char *mode, *mem;
    unsigned int touch, cycles;
    pid_t child;
    unsigned int samples;
    unsigned long long before, after, first_ns, last_ns;
    bool stalled;
};

// Probe the same, unreaped child without consuming its status. The main
// thread reaps promptly, even while the observer is blocked in Guest boot.
static bool running(pid_t pid)
{
    siginfo_t info = {0};
    if (waitid(P_PID, pid, &info, WNOHANG | WEXITED | WNOWAIT) < 0) {
        require(errno == ECHILD, "inspect workload");
        return false;
    }
    return info.si_pid == 0;
}

static void *observe(void *arg)
{
    struct overlap *o = arg;
    if (!strcmp(o->mode, "cycle")) {
        while (running(o->child)) {
            stop(&o->vm);
            o->vm = start(o->mode, o->mem, o->touch);
            if (running(o->child))
                o->cycles++;
        }
    } else {
        // CPU and memory counter increments come from the independent load
        // thread. Keep the samples local until the Host measurement finishes.
        bool absent = !strcmp(o->mode, "absent");
        bool active = !absent && strcmp(o->mode, "idle");
        while (running(o->child)) {
            unsigned long long sent = now_ns();
            unsigned long long count = absent ? 0 : sample(&o->vm);
            unsigned long long received = now_ns();
            if (!running(o->child))
                break;
            if (!o->samples) {
                o->before = count;
                o->first_ns = sent;
            } else if (active && (count <= o->after || count - o->after < 2)) {
                o->stalled = true;
            }
            o->after = count;
            o->last_ns = received;
            printf("XHB_SAMPLE %u %llu %llu %llu\n", ++o->samples, sent, received, count);
            // Short warm samples make progress visible in small workloads.
            usleep(o->samples < 3 ? 100000 : 500000);
        }
    }
    return NULL;
}

static void benchmark(const char *mode, const char *mem, unsigned int touch, char **cmd)
{
    bool absent = !strcmp(mode, "absent");
    struct instance vm = {0};
    if (!absent)
        vm = start(mode, mem, touch);
    bool cycling = !strcmp(mode, "cycle");
    if (cycling) {
        stop(&vm);
        vm = start(mode, mem, touch);
    }
    FILE *output = tmpfile();
    require(output != NULL, "temporary result");
    int launched[2];
    require(pipe2(launched, O_CLOEXEC) == 0, "exec gate");
    unsigned long long begin = now_ns();
    pid_t child = fork();
    require(child >= 0, "fork workload");
    if (!child) {
        if (dup2(fileno(output), STDOUT_FILENO) < 0 || dup2(fileno(output), STDERR_FILENO) < 0)
            _exit(126);
        execvp(*cmd, cmd);
        _exit(127);
    }

    close(launched[1]);
    char unused;
    require(read(launched[0], &unused, 1) == 0, "workload exec");
    close(launched[0]);
    struct overlap o = {.vm = vm, .mode = mode, .mem = mem, .touch = touch, .child = child};
    pthread_t observer;
    require(pthread_create(&observer, NULL, observe, &o) == 0, "observer thread");
    int status;
    require(waitpid(child, &status, 0) == child, "wait workload");
    unsigned long long finish = now_ns();
    require(pthread_join(observer, NULL) == 0, "join observer");
    if (!absent)
        stop(&o.vm);
    printf("XHB_LOAD %s %llu %llu %llu %llu %u %u %llu %llu\n", mode, begin, finish,
           o.before, o.after, o.cycles, touch * MIB, o.first_ns, o.last_ns);
    require(WIFEXITED(status) && WEXITSTATUS(status) == 0, "workload exit");
    if (cycling)
        require(o.cycles > 0, "workload too short for cycles");
    if (!strcmp(mode, "cpu") || !strcmp(mode, "memory"))
        require(o.before > 0 && o.samples >= 3 && !o.stalled, "missing sustained Guest progress");
    puts("XHB_WORKLOAD_OUTPUT");
    rewind(output);
    char buf[4096];
    size_t n;
    while ((n = fread(buf, 1, sizeof(buf), output)))
        require(fwrite(buf, 1, n, stdout) == n, "result write");
    require(feof(output), "result read");
    fclose(output);
}

int main(int argc, char **argv)
{
    if (argc > 1 && !strcmp(argv[1], "guest"))
        setvbuf(stdout, NULL, _IOLBF, 0);
    else
        fcntl(9, F_SETFD, FD_CLOEXEC);
    stream = getenv("XHB_PROGRESS");
    signal(SIGPIPE, SIG_IGN);
    if (argc == 5 && !strcmp(argv[1], "guest")) {
        guest(argv[2], number(argv[3], 0, 128), argv[4]);
        return EXIT_FAILURE;
    }
    require(argc >= 4, "arguments");
    const char *mode = argv[1];
    unsigned int mem = number(argv[2], 128, 1024);
    unsigned int touch = number(argv[3], 0, 128);
    require(touch < mem, "Guest memory");
    if (!strcmp(mode, "lifecycle")) {
        struct instance vm = start(mode, argv[2], touch);
        stop(&vm);
        vm = start(mode, argv[2], touch);
        stop(&vm);
    } else {
        require(argc >= 5 && (!strcmp(mode, "absent") || !strcmp(mode, "cpu") || !strcmp(mode, "memory") ||
                              !strcmp(mode, "idle") || !strcmp(mode, "cycle")), "load mode");
        benchmark(mode, argv[2], touch, argv + 4);
    }
}
