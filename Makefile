# Network File System: naming server, storage server and client.
#   make           build bin/naming, bin/storage, bin/client
#   make asan      the same with AddressSanitizer + UndefinedBehaviorSanitizer (into bin-asan/)
#   make test      end-to-end test: real servers and clients on localhost
#   WERROR=1       treat warnings as errors (CI)
CC      ?= cc
CFLAGS  ?= -O2 -g
override CFLAGS += -std=gnu11 -Wall -Wextra
# Paths and messages are cut to the fixed buffer size on purpose (snprintf/strncpy), so these two
# "may be truncated" warnings are expected; everything else must stay warning-free (CI uses -Werror).
ifeq ($(findstring clang,$(shell $(CC) --version 2>/dev/null)),)
override CFLAGS += -Wno-format-truncation -Wno-stringop-truncation
endif
ifdef WERROR
override CFLAGS += -Werror
endif
LDLIBS  += -lpthread
BIN     ?= bin
PROGS   := naming storage client

all: $(addprefix $(BIN)/,$(PROGS))

$(BIN)/%: src/%.c $(wildcard src/*.h) | $(BIN)
	$(CC) $(CFLAGS) -Isrc -o $@ $< $(filter-out src/naming.c src/storage.c src/client.c,$(wildcard src/*.c)) $(LDLIBS)

$(BIN):
	mkdir -p $@

asan:
	$(MAKE) BIN=bin-asan CFLAGS="-O1 -g -fno-omit-frame-pointer -fsanitize=address,undefined"

test: all
	python3 tests/e2e.py --bin $(BIN)

test-asan: asan
	python3 tests/e2e.py --bin bin-asan

clean:
	rm -rf bin bin-asan

.PHONY: all asan test test-asan clean
