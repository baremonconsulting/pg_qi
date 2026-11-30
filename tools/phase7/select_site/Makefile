MODULES = qi_measured_site
PG_CPPFLAGS += -I./include -I.
PG_CFLAGS += -Werror
PGXS := $(shell $(PG_CONFIG) --pgxs)
include $(PGXS)
