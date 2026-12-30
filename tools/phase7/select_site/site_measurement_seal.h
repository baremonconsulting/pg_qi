/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 *
 * The measured site owns a bounded reference heap, not a mutable workload.
 * Its guard establishes the data and catalogue seal under an exclusive lock,
 * then retains session ShareLocks on the heap and pg_index across all reads
 * in this postmaster.
 */
#ifndef PG_QI_SITE_MEASUREMENT_SEAL_H
#define PG_QI_SITE_MEASUREMENT_SEAL_H

#include <dlfcn.h>

#include "access/twophase.h"
#include "access/visibilitymap.h"
#include "access/xlog.h"
#include "catalog/pg_am_d.h"
#include "catalog/pg_index_d.h"
#include "common/cryptohash.h"
#include "common/sha2.h"
#include "executor/spi.h"
#include "libpq/pqsignal.h"
#include "postmaster/bgworker.h"
#include "postmaster/interrupt.h"
#include "storage/bufmgr.h"
#include "storage/fd.h"
#include "storage/latch.h"
#include "storage/proc.h"
#include "utils/snapmgr.h"
#include "utils/wait_event.h"

#include "site-binding.h"

PGDLLEXPORT void qi_measured_seal_main(Datum arg);

static pg_atomic_uint32 *site_seal_ready;
static const Oid seal_guard_relations[] = {SITE_SEAL_RELATION, IndexRelationId};
static LOCKTAG seal_guard_tags[lengthof(seal_guard_relations)];
static int	seal_guard_count;

static bool
seal_is_ready(void)
{
	return site_seal_ready != NULL &&
		pg_atomic_read_membarrier_u32(site_seal_ready) == 1;
}

static void
seal_revoke(int code, Datum arg)
{
	if (site_seal_ready != NULL)
		pg_atomic_write_membarrier_u32(site_seal_ready, 0);
}

/* Session locks are not released by an idle worker's transaction cleanup. */
static void
seal_shutdown(int code, Datum arg)
{
	seal_revoke(code, arg);
	while (seal_guard_count > 0)
	{
		LOCKTAG    *tag = &seal_guard_tags[--seal_guard_count];

		if (LockHeldByMe(tag, ShareLock, false))
			LockRelease(tag, ShareLock, true);
	}
}

static void
seal_request(void)
{
	RequestAddinShmemSpace(MAXALIGN(sizeof(*site_seal_ready)));
}

/* The caller holds AddinShmemInitLock. */
static void
seal_initialize(void)
{
	bool		found;

	site_seal_ready = ShmemInitStruct("pg_qi measured seal",
									  sizeof(*site_seal_ready), &found);
	if (!found)
		pg_atomic_init_u32(site_seal_ready, 0);
}

static bool
seal_relation_matches(Relation table)
{
	return !RecoveryInProgress() && XLogIsNeeded() &&
		RelationNeedsWAL(table) && GetSystemIdentifier() == SITE_SEAL_SYSTEM_IDENTIFIER &&
		GetWALInsertionTimeLine() == SITE_SEAL_TIMELINE &&
		MyDatabaseId == SITE_SEAL_DATABASE &&
		RelationGetRelid(table) == SITE_SEAL_RELATION &&
		table->rd_locator.dbOid == SITE_SEAL_DATABASE &&
		table->rd_locator.spcOid == SITE_SEAL_TABLESPACE &&
		table->rd_locator.relNumber == SITE_SEAL_FILENUMBER &&
		table->rd_rel->relkind == RELKIND_RELATION &&
		table->rd_rel->relpersistence == RELPERSISTENCE_PERMANENT &&
		table->rd_rel->relam == HEAP_TABLE_AM_OID &&
		!table->rd_rel->relhasindex && !OidIsValid(table->rd_rel->reltoastrelid) &&
		BLCKSZ == SITE_SEAL_BLOCK_SIZE &&
		RelationGetNumberOfBlocks(table) == SITE_SEAL_BLOCKS;
}

static bool
seal_frozen(Relation table)
{
	BlockNumber visible;
	BlockNumber frozen;

	visibilitymap_count(table, &visible, &frozen);
	return visible == SITE_SEAL_BLOCKS && frozen == SITE_SEAL_BLOCKS;
}

static bool
seal_catalog_matches(void)
{
	bool		matches = false;

	if (SPI_connect() != SPI_OK_CONNECT)
		return false;
	if (SPI_execute(site_seal_catalog_query, true, 0) == SPI_OK_SELECT &&
		SPI_processed == 1 && SPI_tuptable->tupdesc->natts == 1)
	{
		char	   *actual = SPI_getvalue(SPI_tuptable->vals[0],
										  SPI_tuptable->tupdesc, 1);

		matches = actual != NULL && strcmp(actual, SITE_SEAL_CATALOG) == 0;
		if (actual != NULL)
			pfree(actual);
	}
	if (SPI_finish() != SPI_OK_FINISH)
		elog(ERROR, "could not finish the measured seal catalogue check");
	return matches;
}

/* AccessExclusiveLock prevents new dirties while the main fork is flushed. */
static bool
seal_heap_matches(Relation table)
{
	pg_cryptohash_ctx *hash = NULL;
	uint8		digest[PG_SHA256_DIGEST_LENGTH];
	uint8	   *buffer = NULL;
	const Size	chunk_size = 64 * 1024;
	struct stat status;
	uint64		bytes = 0;
	ssize_t		count;
	int			fd;
	bool		matches = false;

	FlushRelationBuffers(table);
#if PG_VERSION_NUM >= 180000
	{
		RelPathStr	path = relpathperm(table->rd_locator, MAIN_FORKNUM);

		fd = OpenTransientFile(path.str, O_RDONLY | PG_BINARY);
	}
#else
	{
		char	   *path = relpathperm(table->rd_locator, MAIN_FORKNUM);

		fd = OpenTransientFile(path, O_RDONLY | PG_BINARY);
		pfree(path);
	}
#endif
	if (fd < 0)
		return false;
	if (fstat(fd, &status) != 0 || !S_ISREG(status.st_mode) ||
		status.st_size <= 0 || (uint64) status.st_size != SITE_SEAL_HEAP_BYTES ||
		status.st_size >= (off_t) RELSEG_SIZE * BLCKSZ)
		goto done;
	hash = pg_cryptohash_create(PG_SHA256);
	if (hash == NULL || pg_cryptohash_init(hash) != 0)
		goto done;
	buffer = palloc(chunk_size);
	for (;;)
	{
		CHECK_FOR_INTERRUPTS();
		count = read(fd, buffer, chunk_size);
		if (count < 0 && errno == EINTR)
			continue;
		if (count < 0)
			goto done;
		if (count == 0)
			break;
		if ((uint64) count > SITE_SEAL_HEAP_BYTES - bytes ||
			pg_cryptohash_update(hash, buffer, count) != 0)
			goto done;
		bytes += count;
	}
	matches = bytes == SITE_SEAL_HEAP_BYTES &&
		pg_cryptohash_final(hash, digest, sizeof(digest)) == 0 &&
		memcmp(digest, site_seal_heap_digest, sizeof(digest)) == 0;

done:
	if (buffer != NULL)
		pfree(buffer);
	if (hash != NULL)
		pg_cryptohash_free(hash);
	if (CloseTransientFile(fd) != 0)
		matches = false;
	return matches;
}

static void
seal_unavailable(const char *reason)
{
	elog(LOG, "pg_qi measured seal unavailable: %s", reason);
	proc_exit(0);
}

/*
 * Only this worker can publish readiness. It never rearms within a postmaster.
 * During installation the data and planner inputs must still equal the seal;
 * before publication every regular client that could have planned earlier
 * must have disconnected. CountDBConnections excludes background workers.
 */
void
qi_measured_seal_main(Datum arg)
{
	Relation	table;
	TimestampTz deadline;

	pqsignal(SIGTERM, SignalHandlerForShutdownRequest);
	BackgroundWorkerUnblockSignals();
	if (GetSystemIdentifier() != SITE_SEAL_SYSTEM_IDENTIFIER)
		seal_unavailable("different cluster identity");
	BackgroundWorkerInitializeConnectionByOid(SITE_SEAL_DATABASE, InvalidOid, 0);
	/* Run before ShutdownPostgres releases the guard's session lock. */
	before_shmem_exit(seal_shutdown, (Datum) 0);
	if (site_seal_ready == NULL || RecoveryInProgress() || max_prepared_xacts != 0 ||
		GetCurrentTimestamp() >= SITE_EXPIRES_AT)
		seal_unavailable("server outside the sealed measurement scope");

	StartTransactionCommand();
	if (!ConditionalLockRelationOid(SITE_SEAL_RELATION, AccessExclusiveLock))
		seal_unavailable("relation busy during proof");

	/*
	 * Regular CREATE INDEX takes ShareLock on the heap, but must write
	 * pg_index.
	 */
	if (!ConditionalLockRelationOid(IndexRelationId, ShareLock))
		seal_unavailable("index catalogue busy during proof");
	table = try_relation_open(SITE_SEAL_RELATION, NoLock);
	if (!RelationIsValid(table) || !seal_relation_matches(table))
		seal_unavailable("relation identity or size changed");
	PushActiveSnapshot(GetTransactionSnapshot());
	/* These GUC assignments can consult catalogue privileges. */
	SetConfigOption("search_path", "pg_catalog", PGC_USERSET, PGC_S_SESSION);
	SetConfigOption("pg_qi.routing_mode", "off", PGC_USERSET, PGC_S_SESSION);
	if (!seal_catalog_matches())
		seal_unavailable("catalogue statistics or definition changed");
	if (!seal_frozen(table) || !seal_heap_matches(table))
		seal_unavailable("heap does not match the frozen data seal");
	PopActiveSnapshot();

	/*
	 * Preserve continuous lock coverage while leaving no transaction
	 * snapshot.
	 */
	for (int i = 0; i < lengthof(seal_guard_relations); i++)
	{
		LOCKTAG    *tag = &seal_guard_tags[i];

		SET_LOCKTAG_RELATION(*tag, MyDatabaseId, seal_guard_relations[i]);
		if (LockAcquire(tag, ShareLock, true, true) == LOCKACQUIRE_NOT_AVAIL)
			seal_unavailable("could not retain the measurement locks");
		seal_guard_count++;
	}
	relation_close(table, NoLock);
	CommitTransactionCommand();

	deadline = TimestampTzPlusMilliseconds(GetCurrentTimestamp(), 10000);
	while (CountDBConnections(InvalidOid) != 0)
	{
		if (ShutdownRequestPending || GetCurrentTimestamp() >= deadline)
			seal_unavailable("pre-existing client plans cannot be excluded");
		(void) WaitLatch(MyLatch, WL_LATCH_SET | WL_TIMEOUT | WL_EXIT_ON_PM_DEATH,
						 100L, PG_WAIT_EXTENSION);
		ResetLatch(MyLatch);
		CHECK_FOR_INTERRUPTS();
	}
	if (ShutdownRequestPending || GetCurrentTimestamp() >= SITE_EXPIRES_AT)
		seal_unavailable("seal expired or stopped before publication");

	PG_TRY();
	{
		pg_atomic_write_membarrier_u32(site_seal_ready, 1);
		elog(LOG, "pg_qi measured seal ready: %s", SITE_SEAL_ID);
		while (!ShutdownRequestPending && GetCurrentTimestamp() < SITE_EXPIRES_AT)
		{
			(void) WaitLatch(MyLatch, WL_LATCH_SET | WL_TIMEOUT | WL_EXIT_ON_PM_DEATH,
							 1000L, PG_WAIT_EXTENSION);
			ResetLatch(MyLatch);
			CHECK_FOR_INTERRUPTS();
		}
	}
	PG_FINALLY();
	{
		seal_revoke(0, (Datum) 0);
	}
	PG_END_TRY();
	seal_shutdown(0, (Datum) 0);
	proc_exit(0);
}

static void
seal_register(void)
{
	BackgroundWorker worker = {0};
	Dl_info		info;

	if (!process_shared_preload_libraries_in_progress ||
		dladdr((void *) qi_measured_seal_main, &info) == 0 ||
		info.dli_fname == NULL || strlen(info.dli_fname) >= sizeof(worker.bgw_library_name))
	{
		elog(LOG, "pg_qi measured seal unavailable: worker library identity");
		return;
	}
	strlcpy(worker.bgw_name, "pg_qi measured seal", sizeof(worker.bgw_name));
	strlcpy(worker.bgw_type, "pg_qi measured seal", sizeof(worker.bgw_type));
	strlcpy(worker.bgw_library_name, info.dli_fname, sizeof(worker.bgw_library_name));
	strlcpy(worker.bgw_function_name, "qi_measured_seal_main", sizeof(worker.bgw_function_name));
	worker.bgw_flags = BGWORKER_SHMEM_ACCESS | BGWORKER_BACKEND_DATABASE_CONNECTION;
	worker.bgw_start_time = BgWorkerStart_RecoveryFinished;
	worker.bgw_restart_time = BGW_NEVER_RESTART;
	RegisterBackgroundWorker(&worker);
}

static QiStatsConfidenceState
site_relation_confidence(Relation table)
{
#ifndef SITE_COLLECTING
#ifdef SITE_FITTED_SEAL_ID
	if (strcmp(SITE_FITTED_SEAL_ID, SITE_SEAL_ID) != 0)
		return QI_STATS_CONFIDENCE_UNKNOWN;
#else
	/* Older fitted windows have no independent seal identity. */
	return QI_STATS_CONFIDENCE_UNKNOWN;
#endif
#endif
	if (!seal_is_ready() || !XactReadOnly || !MyProc->isRegularBackend ||
		!seal_relation_matches(table))
		return QI_STATS_CONFIDENCE_UNKNOWN;
	return QI_STATS_CONFIDENCE_PROVEN;
}

/* Preserve any ShareLocks acquired by an earlier statement. */
static void
seal_release_read_locks(bool *acquired)
{
	for (int i = lengthof(seal_guard_relations) - 1; i >= 0; i--)
		if (acquired[i])
		{
			UnlockRelationOid(seal_guard_relations[i], ShareLock);
			acquired[i] = false;
		}
}

/*
 * Before capacity acquisition and provider planning, overlap the worker's
 * ShareLocks with transaction-owned locks and check the relation and
 * visibility map. Once a lease is acquired, the locks survive to transaction
 * end even if a later vote refuses, protecting a positively attested scan
 * after guard exit. Release only this reservation's new locks on an
 * unsuccessful proof or a lost capacity race.
 */
static bool
seal_protect_read(bool *acquired)
{
	Relation	table;
	bool		valid = false;

	if (!seal_is_ready())
		return false;
	for (int i = 0; i < lengthof(seal_guard_relations); i++)
	{
		LOCKTAG		tag;
		Oid			relid = seal_guard_relations[i];

		SET_LOCKTAG_RELATION(tag, MyDatabaseId, relid);
		if (LockHeldByMe(&tag, ShareLock, false))
			continue;
		if (!ConditionalLockRelationOid(relid, ShareLock))
			goto done;
		acquired[i] = true;
	}
	table = RelationIdGetRelation(SITE_SEAL_RELATION);
	if (RelationIsValid(table))
	{
		valid = seal_is_ready() && seal_relation_matches(table) && seal_frozen(table);
		RelationClose(table);
	}

done:
	if (!valid)
		seal_release_read_locks(acquired);
	return valid;
}

#endif							/* PG_QI_SITE_MEASUREMENT_SEAL_H */
