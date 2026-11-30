/* Public local SELECT transport contract, shared with pg_duckdb. */
#ifndef PGDUCKDB_LOCAL_TYPES_H
#define PGDUCKDB_LOCAL_TYPES_H

#include "postgres.h"

#define PGDUCKDB_LOCAL_TYPES_SLOT "pg_duckdb.local_read_types"
#define PGDUCKDB_LOCAL_TYPES_VERSION 3U

typedef struct PgDuckdbLocalReadType {
	Oid oid;
	int32 typmod;
	Oid collation;
} PgDuckdbLocalReadType;

typedef enum PgDuckdbLocalTransportDirection {
	PGDUCKDB_TRANSPORT_BIND = 1,
	PGDUCKDB_TRANSPORT_COLUMN,
	PGDUCKDB_TRANSPORT_RESULT
} PgDuckdbLocalTransportDirection;

#define PGDUCKDB_TRANSPORT_LOSSLESS       (1U << 0)
#define PGDUCKDB_TRANSPORT_OID_TYPMOD     (1U << 1)
#define PGDUCKDB_TRANSPORT_NULL            (1U << 2)
#define PGDUCKDB_TRANSPORT_COLLATION       (1U << 3)
#define PGDUCKDB_TRANSPORT_TIMEZONE        (1U << 4)
#define PGDUCKDB_TRANSPORT_RANGE_OVERFLOW  (1U << 5)
#define PGDUCKDB_TRANSPORT_TEXT            (1U << 6)
#define PGDUCKDB_TRANSPORT_BINARY          (1U << 7)
#define PGDUCKDB_TRANSPORT_SQLSTATE        (1U << 8)
#define PGDUCKDB_TRANSPORT_DIRECT_FACTS    ((1U << 9) - 1)

#define PGDUCKDB_TRANSPORT_DIRECT_VALUE    (1U << 0)
#define PGDUCKDB_TRANSPORT_CHECK_DATUM     (1U << 1)
#define PGDUCKDB_TRANSPORT_SCAN_LAYOUT     (1U << 2)
#define PGDUCKDB_TRANSPORT_MATCH_ORIGIN    (1U << 3)
#define PGDUCKDB_TRANSPORT_RUNTIME_DECIMAL (1U << 4)
#define PGDUCKDB_TRANSPORT_COLUMN_DOMAIN   (1U << 5)

/*
 * These guarantees hold only when all requirements are discharged. Direct
 * value transport preserves the descriptor and leaves PostgreSQL in charge of
 * protocol I/O. Implicit coercions and collation- or timezone-dependent
 * computations require separate operation proofs.
 */
typedef struct PgDuckdbLocalTransportEvidence {
	PgDuckdbLocalReadType postgres_type;
	/* Canonical reverse mapping before reinstating the PostgreSQL descriptor. */
	Oid reverse_oid;
	int32 reverse_typmod;
	PgDuckdbLocalTransportDirection direction;
	uint32 facts;
	uint32 requirements;
} PgDuckdbLocalTransportEvidence;

typedef struct PgDuckdbLocalReadTypeCatalog {
	unsigned int version;
	unsigned int size;
	unsigned int postgres_version;
	unsigned int transport_revision;
	const char *provider_version;
	const char *engine_source_id;
	/*
	 * A prospective lookup with no allocations or side effects. For storage,
	 * the rule covers every legal stored value. For binding, the rule still
	 * requires checking the actual Datum. Neither establishes operator parity.
	 */
	bool (*supports_transport)(PgDuckdbLocalReadType type, bool storage);
	bool (*describe_transport)(PgDuckdbLocalReadType type, PgDuckdbLocalTransportDirection direction,
	                            PgDuckdbLocalTransportEvidence *evidence);
	const char *provider_build;
	const char *engine_build;
} PgDuckdbLocalReadTypeCatalog;

#endif
