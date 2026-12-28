/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: Apache-2.0
 *
 * Functional fixture only. seal_measured_fixture.sh independently verifies
 * the deterministic heap after its committed load and VACUUM FREEZE, ANALYZE.
 * The test owns the isolated server, disables autovacuum and excludes heap
 * writes concurrent with the proof and vote. It never vacuums, reseals or
 * restores the heap from a copy during the fixture's lifetime. This matters
 * because visibilitymap_count
 * is approximate under concurrent writes. The binding only establishes the
 * controlled functional fixture, never a mutable workload or fitted window.
 */
#ifndef PG_QI_SITE_FIXTURE_STATS_H
#define PG_QI_SITE_FIXTURE_STATS_H

#include "access/visibilitymap.h"
#include "access/xlog.h"
#include "catalog/pg_am_d.h"
#include "storage/bufmgr.h"
#include "fixture-binding.h"

static QiStatsConfidenceState
site_relation_confidence(Relation table)
{
    BlockNumber visible;
    BlockNumber frozen;

    if (!XactReadOnly || RecoveryInProgress() || !XLogIsNeeded() ||
        !RelationNeedsWAL(table) || GetSystemIdentifier() != SITE_FIXTURE_SYSTEM_ID ||
        GetWALInsertionTimeLine() != SITE_FIXTURE_TIMELINE ||
        RelationGetRelid(table) != SITE_FIXTURE_RELATION ||
        table->rd_locator.dbOid != SITE_FIXTURE_DATABASE ||
        table->rd_locator.spcOid != SITE_FIXTURE_TABLESPACE ||
        table->rd_locator.relNumber != SITE_FIXTURE_FILENUMBER ||
        table->rd_rel->relkind != RELKIND_RELATION ||
        table->rd_rel->relpersistence != RELPERSISTENCE_PERMANENT ||
        table->rd_rel->relam != HEAP_TABLE_AM_OID ||
        table->rd_rel->relfrozenxid != SITE_FIXTURE_FROZEN_XID ||
        table->rd_rel->relminmxid != SITE_FIXTURE_MIN_MXID ||
        RelationGetNumberOfBlocks(table) != SITE_FIXTURE_BLOCKS)
        return QI_STATS_CONFIDENCE_UNKNOWN;

    /* An ordinary heap write clears all-frozen visibility in this sealed fixture. */
    visibilitymap_count(table, &visible, &frozen);
    if (visible != SITE_FIXTURE_BLOCKS || frozen != SITE_FIXTURE_BLOCKS)
        return QI_STATS_CONFIDENCE_UNKNOWN;
    return QI_STATS_CONFIDENCE_PROVEN;
}

#endif /* PG_QI_SITE_FIXTURE_STATS_H */
