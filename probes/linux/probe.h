/* Linux user-space benchmark protocol v1. */
#pragma once
#include <err.h>
#include <stdint.h>
#include <string.h>

enum { MAX_SAMPLES = 4096, MAX_ARGS = 5, MAX_FIELDS = 3 };
struct run {
    const char *name;
    unsigned args[MAX_ARGS]; /* cpu, warmup, repetitions, case parameters */
    unsigned nargs, fields;
    uint64_t samples[MAX_SAMPLES][MAX_FIELDS];
    uint64_t work, checksum;
    const char *sha256;
#ifdef XHB_NODE
    uint64_t *durations;
    uint64_t faults[MAX_SAMPLES][2];
#endif
};

#define CHECK(call) do { if ((call) < 0) err(1, "%s", #call); } while (0)
static inline int is_case(const struct run *r, const char *name)
{
    return strcmp(r->name, name) == 0;
}

uint64_t now_ns(void);
void pin_cpu(unsigned cpu);
void *allocate(size_t bytes);
void memory_run(struct run *r, size_t page_size);
void ipc_run(struct run *r);
void timer_run(struct run *r);
void vm_run(struct run *r, size_t page_size);
void sha256_run(struct run *r);
void integer_run(struct run *r);

#ifdef XHB_NODE
#ifdef XHB_PIN
void migrate_run(struct run *r, long page_size);
void pin_run(struct run *r, long page_size);
#endif
void node_pinned(void);
void node_batch(int *argc, char ***argv);
void node_open(int *argc, char ***argv);
void node_close(const struct run *r);
void window_start(unsigned i, unsigned field, uint64_t start);
#else
#define window_start(i, field, start) ((void)0)
#endif
#ifdef XHB_FIELD
int private_file(void);
void field_io(void);
void field_network(unsigned port, int server);
void task_point(unsigned slot, int done);
void task_emit(unsigned count);
void field_event_tick(uint64_t stamp, int initial);
void ipc_usage(int side, int done);
void ipc_extra_begin(unsigned cpu,int active);
void ipc_extra_end(int active);
void count_begin(void);
void count_end(void);
int field_run(unsigned seconds);
void make_cycle(uint32_t *next, size_t bytes, unsigned stride, uint32_t seed);
#endif
