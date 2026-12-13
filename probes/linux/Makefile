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
	$(RM) xhb-probe
