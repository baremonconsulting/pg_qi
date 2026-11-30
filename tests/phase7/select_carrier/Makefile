MODULES = pg_qi_select_carrier_lab
PG_CPPFLAGS += -I../../../src/include
PG_CFLAGS += -Werror

ifneq ($(PG_DUCKDB_SOURCE),)
PG_CPPFLAGS += -DPG_QI_LAB_PREVIEW=1 -I$(PG_DUCKDB_SOURCE)/include
endif

PG_CONFIG ?= pg_config
PGXS := $(shell $(PG_CONFIG) --pgxs)
include $(PGXS)
