#include "probe.h"
#include <fcntl.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <unistd.h>

#ifdef XHB_VM
#include <linux/xhyper.h>
#endif

void vm_run(struct run *r, size_t page_size)
{
#ifndef XHB_VM
    (void)r;
    (void)page_size;
    errx(1, "requires a build with XHYPER_UAPI pointing at the Host UAPI");
#else
    int opening = is_case(r, "host.vm.open");
    int creating = is_case(r, "host.vm.create");
    int registering = is_case(r, "host.vm.memory-register");
    if (r->nargs != (registering ? 4U : 3U)) errx(1, "invalid VM arguments");
    size_t bytes = (size_t)r->args[3] * 1024;
    void *memory = NULL;
    if (registering) {
        if (!bytes || bytes % page_size || bytes > 128UL * 1024 * 1024)
            errx(1, "invalid registration size");
        memory = allocate(bytes);
        memset(memory, 0xa5, bytes);
    }
    struct xhyper_userspace_memory_region region = {
        .label = 1, .flags = XHYPER_MEM_ALLOW_READ | XHYPER_MEM_ALLOW_WRITE,
        .guest_phys_addr = 0x40000000, .memory_size = bytes,
        .userspace_addr = (uintptr_t)memory,
    };
    int dev = -1;
    if (!opening) {
        dev = open("/dev/xhyper", O_RDWR | O_CLOEXEC);
        CHECK(dev);
    }
    for (unsigned i = 0; i < r->args[1] + r->args[2]; i++) {
        uint64_t elapsed;
        if (opening) {
            uint64_t start = now_ns();
            int fd = open("/dev/xhyper", O_RDWR | O_CLOEXEC);
            elapsed = now_ns() - start;
            CHECK(fd);
            CHECK(close(fd));
        } else {
            uint64_t start = now_ns();
            int vm = ioctl(dev, XHYPER_CREATE_VM, 0UL);
            elapsed = now_ns() - start;
            CHECK(vm);
            if (registering) {
                start = now_ns();
                int rc = ioctl(vm, XHYPER_VM_SET_USER_MEM_REGION, &region);
                elapsed = now_ns() - start;
                CHECK(rc);
            }
            start = now_ns();
            int rc = close(vm);
            if (!creating && !registering) elapsed = now_ns() - start;
            CHECK(rc);
        }
        if (i >= r->args[1]) r->samples[i - r->args[1]][0] = elapsed;
    }
    if (dev >= 0) CHECK(close(dev));
    if (memory) CHECK(munmap(memory, bytes));
#endif
}
