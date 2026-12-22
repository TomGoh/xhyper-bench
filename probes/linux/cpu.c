#include "probe.h"
#include <time.h>
#include <fcntl.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/wait.h>
#include <unistd.h>

static uint64_t timeval_ns(struct timeval t)
{
    return (uint64_t)t.tv_sec * 1000000000 + t.tv_usec * 1000;
}

void sha256_run(struct run *r)
{
    if (r->nargs != 3) errx(1, "unexpected hash parameters");
    const size_t bytes = 1024 * 1024;
    int input = memfd_create("xhb-hash", MFD_CLOEXEC);
    CHECK(input);
    CHECK(ftruncate(input, bytes));
    void *data = mmap(NULL, bytes, PROT_READ | PROT_WRITE, MAP_SHARED, input, 0);
    if (data == MAP_FAILED) err(1, "hash input");
    memset(data, 0, bytes);
    CHECK(munmap(data, bytes));
    r->fields = 2;
    r->sha256 = "30e14955ebf1352266dc2ff8067e68104607e750abb9d3b36582b8af909fcb58";
    for (unsigned i = 0; i < r->args[1] + r->args[2]; i++) {
        CHECK(lseek(input, 0, SEEK_SET));
        int output[2];
        CHECK(pipe2(output, O_CLOEXEC));
        uint64_t start = now_ns();
        pid_t child = fork();
        CHECK(child);
        if (!child) {
            if (dup2(input, STDIN_FILENO) < 0 || dup2(output[1], STDOUT_FILENO) < 0)
                _exit(126);
#if defined(XHB_NODE) && defined(__ANDROID__)
            execl("/system/bin/sha256sum", "sha256sum", (char *)NULL);
#elif defined(XHB_NATIVE_SHA256)
            execl("/usr/bin/sha256sum", "sha256sum", (char *)NULL);
#else
            execl("/bin/busybox", "busybox", "sha256sum", (char *)NULL);
#endif
            _exit(127);
        }
        CHECK(close(output[1]));
        struct rusage usage;
        int status;
        CHECK(wait4(child, &status, 0, &usage));
        uint64_t elapsed = now_ns() - start;
        char result[128] = {0};
        ssize_t n = read(output[0], result, sizeof(result));
        CHECK(close(output[0]));
        if (!WIFEXITED(status) || WEXITSTATUS(status) != 0 ||
            n != 68 || memcmp(result, r->sha256, 64) || memcmp(result + 64, "  -\n", 4) ||
            lseek(input, 0, SEEK_CUR) != (off_t)bytes)
            errx(1, "SHA-256 tool failed, short read or wrong digest");
        if (i >= r->args[1]) {
            r->samples[i - r->args[1]][0] = elapsed;
            window_start(i - r->args[1], 0, start);
            r->samples[i - r->args[1]][1] = timeval_ns(usage.ru_utime) + timeval_ns(usage.ru_stime);
        }
    }
    CHECK(close(input));
}

/* A fixed, serial integer recurrence. All work stays in the current thread.
 * The read/write compiler barrier keeps each repetition inside its window. */
static uint64_t thread_time(void)
{
    struct timespec ts;
    CHECK(clock_gettime(CLOCK_THREAD_CPUTIME_ID, &ts));
    return (uint64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
}

void integer_run(struct run *r)
{
    if (r->nargs != 3 || r->args[1] > 8 || r->args[2] > 64)
        errx(1, "invalid integer workload");
    r->fields = 2;
    r->work = 8388608;
    for (unsigned i = 0; i < r->args[1]+r->args[2]; i++) {
        uint64_t x = 42;
        uint64_t start = now_ns(), cpu = thread_time();
        __asm__ volatile("" : "+r"(x));
        for (unsigned j = 0; j < 8388608; j++) {
            x ^= x << 13;
            x ^= x >> 7;
            x ^= x << 17;
        }
        __asm__ volatile("" : "+r"(x));
        uint64_t spent = thread_time() - cpu;
        uint64_t elapsed = now_ns() - start;
        if (i && x != r->checksum) errx(1, "integer checksum changed");
        r->checksum = x;
        if (i >= r->args[1]) {
            unsigned k = i-r->args[1];
            r->samples[k][0] = elapsed;
            r->samples[k][1] = spent;
            window_start(k, 0, start);
        }
    }
}
