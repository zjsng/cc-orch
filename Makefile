# cc-orch: zero-dependency build (a C compiler and libc).
VERSION := 0.1.0
PREFIX  ?= $(HOME)/.local
BINDIR  ?= $(PREFIX)/bin
PYTHON  ?= python3

SRC  := src/cc-orch.c
OS   := $(shell uname -s)
WARN := -std=gnu11 -Wall -Wextra -Werror
DEFS := -DVERSION='"$(VERSION)"'

ifeq ($(OS),Darwin)
  # Segments are padded to 16 KB. Moving the constants into __DATA's unused space saves a whole page of __TEXT.
  OPT     := -Oz
  LDSIZE  := -Wl,-dead_strip,-x,-S,-no_data_const,-rename_section,__TEXT,__cstring,__DATA,__cstring,-rename_section,__TEXT,__const,__DATA,__rodata
  LDLIBS  :=
else
  OPT     := -Os -ffunction-sections -fdata-sections
  LDSIZE  := -s -Wl,--gc-sections
  LDLIBS  := -lm
endif

SAN := -O1 -g -fno-omit-frame-pointer -fsanitize=address,undefined -fno-sanitize-recover=all

.PHONY: all debug san test test-san install uninstall clean

all: cc-orch

# Build to a temp file, then rename: running hosts keep the old binary instead of crashing on a rewritten one.
cc-orch: $(SRC) Makefile
	$(CC) $(WARN) $(OPT) $(DEFS) $(CFLAGS) $(LDSIZE) $(LDFLAGS) -o $@.tmp $(SRC) $(LDLIBS)
	mv -f $@.tmp $@

debug: cc-orch-debug
cc-orch-debug: $(SRC) Makefile
	$(CC) $(WARN) -O0 -g $(DEFS) $(CFLAGS) $(LDFLAGS) -o $@.tmp $(SRC) $(LDLIBS)
	mv -f $@.tmp $@

san: cc-orch-san
cc-orch-san: $(SRC) Makefile
	$(CC) $(WARN) $(SAN) $(DEFS) $(CFLAGS) $(LDFLAGS) -o $@.tmp $(SRC) $(LDLIBS)
	mv -f $@.tmp $@

test: cc-orch
	CC_ORCH=$(CURDIR)/cc-orch $(PYTHON) tests/test_cc_orch.py

test-san: cc-orch-san
	CC_ORCH=$(CURDIR)/cc-orch-san $(PYTHON) tests/test_cc_orch.py

install: cc-orch
	mkdir -p $(DESTDIR)$(BINDIR)
	cp cc-orch $(DESTDIR)$(BINDIR)/.cc-orch.tmp
	chmod 755 $(DESTDIR)$(BINDIR)/.cc-orch.tmp
	mv -f $(DESTDIR)$(BINDIR)/.cc-orch.tmp $(DESTDIR)$(BINDIR)/cc-orch

uninstall:
	rm -f $(DESTDIR)$(BINDIR)/cc-orch

clean:
	rm -rf cc-orch cc-orch-debug cc-orch-san *.tmp *.dSYM *.o tests/__pycache__
