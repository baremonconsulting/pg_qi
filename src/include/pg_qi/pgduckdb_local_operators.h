/* Public provider attestation for checked operation lowerings. */
#ifndef PGDUCKDB_LOCAL_OPERATORS_H
#define PGDUCKDB_LOCAL_OPERATORS_H

#include "postgres.h"

#define PGDUCKDB_LOCAL_OPERATOR_SLOT "pg_duckdb.local_operations.2"
#define PGDUCKDB_LOCAL_OPERATOR_VERSION 2U

typedef struct PgDuckdbLocalOperationModule {
	unsigned int version;
	unsigned int size;
	const struct PgDuckdbLocalOperationModule *next;
	const char *provider_build;
	const char *module_build;
	const char *attestation;
	/* Return the resolved PostgreSQL operator that uses the same pg_proc. */
	Oid (*canonical_operator)(Oid alias);
	/* Return a binary comparison operator implemented by this procedure. */
	Oid (*canonical_comparison)(Oid procedure);
} PgDuckdbLocalOperationModule;

#endif
