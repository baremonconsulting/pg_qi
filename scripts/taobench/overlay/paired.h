/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: Apache-2.0
 */
#pragma once

#include "workload.h"

namespace benchmark {

void CaptureRequests(const utils::Properties &props, TraceGeneratorWorkload &workload, int workers);
int ReplayRequests(utils::Properties &props);
int VerifyPostgresTypes(const utils::Properties &props);

}
