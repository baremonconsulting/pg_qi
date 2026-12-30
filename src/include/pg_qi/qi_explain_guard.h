/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#ifndef PG_QI_QI_EXPLAIN_GUARD_H
#define PG_QI_QI_EXPLAIN_GUARD_H

#include "postgres.h"

#include "executor/execdesc.h"

extern void qi_explain_guard_executor_started(QueryDesc *query_desc);

#endif /* PG_QI_QI_EXPLAIN_GUARD_H */
