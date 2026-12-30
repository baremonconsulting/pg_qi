#pragma once

#include "postgres.h"
#include "nodes/parsenodes.h"
#include "nodes/execnodes.h"
#include "pg_qi/pgduckdb_local_types.h"

#define PGDUCKDB_LOCAL_READ_PROBE_SLOT "pg_duckdb.local_read_probe"
#define PGDUCKDB_LOCAL_READ_PROBE_VERSION 5U
#define PGDUCKDB_LOCAL_READ_TRANSPORT_REVISION 2U
#define PGDUCKDB_LOCAL_READ_MAX_COLUMNS 64

typedef enum PgDuckdbLocalReadProbeStatus {
	PGDUCKDB_LOCAL_READ_CONTEXT,
	PGDUCKDB_LOCAL_READ_BINDING,
	PGDUCKDB_LOCAL_READ_PREPARE_DECLINED,
	PGDUCKDB_LOCAL_READ_DESCRIPTOR,
	PGDUCKDB_LOCAL_READ_UNPROVED_SELECT,
	PGDUCKDB_LOCAL_READ_RESOURCE_COMPLETION,
	PGDUCKDB_LOCAL_READ_SOURCE_COMPLETION,
	PGDUCKDB_LOCAL_READ_TIME,
	PGDUCKDB_LOCAL_READ_TIME_COMPLETION
} PgDuckdbLocalReadProbeStatus;

typedef struct PgDuckdbLocalReadProbeResult {
	PgDuckdbLocalReadProbeStatus status;
	unsigned int columns;
	Oid types[PGDUCKDB_LOCAL_READ_MAX_COLUMNS];
	int32 typmods[PGDUCKDB_LOCAL_READ_MAX_COLUMNS];
	bool no_shared_transaction;
	bool physical_plan;
	bool always_rebind;
	bool stopped_before_execution;
	unsigned int postgres_scans;
	bool scan_pushdown;
	Oid scanned_relation;
	unsigned int scan_initializations;
	bool committed;
	/* Adopt sets this for the exact plan. It describes transport only. */
	bool transport_attested;
	bool semantics_attested;
	bool scalar_result;
	unsigned int aggregates;
	unsigned int distinct_aggregates;
	PgDuckdbLocalReadType destination[PGDUCKDB_LOCAL_READ_MAX_COLUMNS];
} PgDuckdbLocalReadProbeResult;

typedef struct PgDuckdbLocalReadCursor PgDuckdbLocalReadCursor;
typedef bool (*PgDuckdbLocalReadVote)(const PgDuckdbLocalReadProbeResult *candidate, void *argument);

/*
 * Feasibility interface. Preview describes the local prepared statement.
 * Inspect records a physical plan before any scan can initialise.
 * Adopt requires a checked local read and the original statement snapshot.
 * Its vote runs synchronously. It may sample the clock with GetCurrentTimestamp
 * and otherwise must avoid PostgreSQL calls and errors.
 * NULL means a controlled decline before commitment.
 * PostgreSQL errors, interrupts and provider failures propagate. A returned
 * cursor owns the materialized result independently of PostgreSQL memory
 * contexts. Close is non-throwing and can run during abort cleanup.
 * The caller owns the bounded rewritten query and one typed Const per slot.
 */
typedef struct PgDuckdbLocalReadProbe {
	unsigned int version;
	void (*preview)(Query *bounded_query, const List *values, PgDuckdbLocalReadProbeResult *result);
	void (*inspect)(Query *bounded_query, const List *values, PgDuckdbLocalReadProbeResult *result);
	PgDuckdbLocalReadCursor *(*adopt)(Query *bounded_query, const List *values, Oid relation,
	                                 Snapshot snapshot, PgDuckdbLocalReadVote vote, void *argument,
	                                 PgDuckdbLocalReadProbeResult *result);
	bool (*next)(PgDuckdbLocalReadCursor *cursor, TupleTableSlot *slot);
	void (*close)(PgDuckdbLocalReadCursor *cursor);
	unsigned int interface_size;
	unsigned int receipt_size;
	const PgDuckdbLocalReadTypeCatalog *types;
} PgDuckdbLocalReadProbe;

extern void RegisterPgDuckdbLocalReadProbe(void);
