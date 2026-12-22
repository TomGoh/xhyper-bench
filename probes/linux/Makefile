CFLAGS ?= -O2
LDFLAGS ?= -static
SOURCES := main.c memory.c events.c cpu.c vm.c
ifneq ($(XHYPER_UAPI),)
CPPFLAGS += -DXHB_VM -idirafter $(XHYPER_UAPI)
endif

.PHONY: all clean FORCE
all: xhb-probe

# Always rebuild when changing toolchains or the Host UAPI.
xhb-probe: $(SOURCES) probe.h FORCE
	$(CC) $(CPPFLAGS) -D_GNU_SOURCE $(CFLAGS) -std=gnu11 -Wall -Wextra -Werror \
		$(SOURCES) -o $@ $(LDFLAGS) -pthread

clean:
	$(RM) xhb-probe xhb-node xhb-field

# 双端测量单独构建，普通探针保持原有的命令行及回执格式。
xhb-node: $(SOURCES) node.c pin.c probe.h FORCE
	$(CC) $(CPPFLAGS) -DXHB_NODE -DXHB_PIN -D_GNU_SOURCE $(CFLAGS) -std=gnu11 -Wall -Wextra -Werror \
		$(SOURCES) node.c pin.c -o $@ $(LDFLAGS) -pthread

# Fixed operations over a private stdio connection. No shell command channel.
xhb-field: $(SOURCES) field.c field_io.c field_perf.c field_activity.c field_threads.c probe.h FORCE
	$(CC) $(CPPFLAGS) -DXHB_FIELD -D_GNU_SOURCE $(CFLAGS) -ffp-contract=off -std=gnu11 -Wall -Wextra -Werror \
		$(SOURCES) field.c field_io.c field_perf.c field_activity.c field_threads.c -o $@ $(LDFLAGS) -pthread
