#include "probe.h"
#include <errno.h>
#include <linux/futex.h>
#include <pthread.h>
#include <stdatomic.h>
#include <sys/syscall.h>
#include <sys/timerfd.h>
#include <unistd.h>

struct peer {
    unsigned cpu, rounds;
    int request[2], reply[2];
    int pipe;
    _Atomic uint32_t token;
};

static void receive(struct peer *p, int fd, uint32_t expected)
{
    if (p->pipe) {
        uint32_t token;
        if (read(fd, &token, sizeof(token)) != sizeof(token) || token != expected)
            errx(1, "invalid pipe token");
        return;
    }
    for (;;) {
        uint32_t current = atomic_load_explicit(&p->token, memory_order_acquire);
        if (current == expected) return;
        if (current + 1 != expected) errx(1, "invalid futex sequence");
        if (syscall(SYS_futex, &p->token, FUTEX_WAIT_PRIVATE, current, NULL, NULL, 0) < 0 &&
            errno != EINTR && errno != EAGAIN)
            err(1, "futex wait");
    }
}

static void send_token(struct peer *p, int fd, uint32_t token)
{
    if (p->pipe) {
        if (write(fd, &token, sizeof(token)) != sizeof(token))
            errx(1, "cannot send pipe token");
    } else {
        atomic_store_explicit(&p->token, token, memory_order_release);
        CHECK(syscall(SYS_futex, &p->token, FUTEX_WAKE_PRIVATE, 1, NULL, NULL, 0));
    }
}

static void *responder(void *arg)
{
    struct peer *p = arg;
    pin_cpu(p->cpu);
#ifdef XHB_FIELD
    ipc_usage(1,0);
#endif
    send_token(p, p->reply[1], 1);
    for (unsigned n = 1; n <= p->rounds; n++) {
        receive(p, p->request[0], 2 * n);
        send_token(p, p->reply[1], 2 * n + 1);
    }
#ifdef XHB_FIELD
    ipc_usage(1,1);
#endif
    return NULL;
}

void ipc_run(struct run *r)
{
    if (r->nargs != 4) errx(1, "expected peer_cpu");
    struct peer p = {.cpu = r->args[3], .rounds = r->args[1] + r->args[2],
                     .pipe = is_case(r, "host.ipc.pipe")};
    if (p.pipe) {
        CHECK(pipe(p.request));
        CHECK(pipe(p.reply));
    }
    pthread_t thread;
    if (pthread_create(&thread, NULL, responder, &p)) errx(1, "cannot create responder");
    receive(&p, p.reply[0], 1);
    for (unsigned n = 1; n <= p.rounds; n++) {
        uint64_t start = now_ns();
#ifdef XHB_FIELD
        if (n == r->args[1] + 1) field_event_tick(start, 1);
#endif
        send_token(&p, p.request[1], 2 * n);
        receive(&p, p.reply[0], 2 * n + 1);
        uint64_t elapsed = now_ns() - start;
#ifdef XHB_FIELD
        if (n > r->args[1]) field_event_tick(start + elapsed, 0);
#endif
        if (n > r->args[1]) r->samples[n - 1 - r->args[1]][0] = elapsed;
    }
    if (pthread_join(thread, NULL)) errx(1, "cannot join responder");
    if (p.pipe)
        for (unsigned i = 0; i < 2; i++) {
            CHECK(close(p.request[i]));
            CHECK(close(p.reply[i]));
        }
}

static struct timespec timespec_ns(uint64_t n)
{
    return (struct timespec){.tv_sec = n / 1000000000, .tv_nsec = n % 1000000000};
}

void timer_run(struct run *r)
{
    if (r->nargs != 4 || r->args[3] < 100 || r->args[3] > 10000)
        errx(1, "invalid interval_us");
    int fd = timerfd_create(CLOCK_MONOTONIC, TFD_CLOEXEC);
    CHECK(fd);
    uint64_t period = r->args[3] * 1000ULL;
    uint64_t deadline = now_ns() + period;
    struct itimerspec spec = {.it_interval = timespec_ns(period), .it_value = timespec_ns(deadline)};
    CHECK(timerfd_settime(fd, TFD_TIMER_ABSTIME, &spec, NULL));
    r->fields = 2;
    for (unsigned i = 0; i < r->args[1] + r->args[2]; i++) {
        uint64_t count;
        if (read(fd, &count, sizeof(count)) != sizeof(count) || !count)
            errx(1, "cannot read timerfd");
        uint64_t actual = now_ns();
        if (actual < deadline) errx(1, "early timer expiry");
        if (i >= r->args[1]) {
            r->samples[i - r->args[1]][0] = actual - deadline;
            r->samples[i - r->args[1]][1] = count - 1;
        }
#ifdef XHB_FIELD
        if (i + 1 >= r->args[1]) field_event_tick(actual, i + 1 == r->args[1]);
#endif
        deadline += count * period;
    }
    CHECK(close(fd));
}
