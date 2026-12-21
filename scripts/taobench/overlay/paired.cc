/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: Apache-2.0
 */

#include "paired.h"
#include "yugabytedb.h"

#include <algorithm>
#include <array>
#include <chrono>
#include <cmath>
#include <fstream>
#include <future>
#include <iomanip>
#include <limits>
#include <map>
#include <sstream>
#include <memory>
#include <sys/resource.h>
#include <unistd.h>
#include <libpq-fe.h>

namespace benchmark {
namespace {

using Clock = std::chrono::steady_clock;
using OperationList = std::vector<DB::DB_Operation>;

constexpr size_t max_workers = 32;
constexpr size_t max_requests = 2'400'000;
constexpr size_t max_operations = 8'000'000;
constexpr size_t max_transaction = 500;

struct Trace {
  size_t warmup;
  size_t measured;
  std::vector<std::vector<GeneratedRequest>> streams;
};

struct Sample {
  double micros;
  Status status;
  size_t kind;
};

struct Batch {
  std::vector<Sample> samples;
  Clock::time_point finished;
};

constexpr std::array<const char *, 4> kinds = {
    "single_read", "single_write", "read_transaction", "write_transaction"};

std::ofstream Output(const std::string &path) {
  std::ofstream out;
  out.exceptions(std::ios::badbit | std::ios::failbit);
  out.open(path);
  return out;
}

size_t ReadCount(const utils::Properties &props, const std::string &name,
                 size_t limit = max_requests) {
  const std::string value = props.GetProperty(name);
  size_t end = 0;
  const auto count = std::stoull(value, &end);
  if (end != value.size() || count > limit)
    throw std::runtime_error("Invalid count for " + name);
  return count;
}

void CheckShape(size_t workers, size_t warmup, size_t measured) {
  if (workers == 0 || workers > max_workers || measured == 0 ||
      warmup > max_requests || measured > max_requests ||
      warmup + measured > max_requests / workers)
    throw std::runtime_error("Invalid trace counts");
}

void WriteOperation(std::ostream &out, const DB::DB_Operation &operation) {
  const auto &key = operation.key;
  const bool edge = operation.table == DataTable::Edges;
  out << (edge ? 'E' : 'O') << ' ' << static_cast<int>(operation.operation)
      << ' ' << key.at(0).value << ' ' << (edge ? key.at(1).value : 0)
      << ' ' << (edge ? key.at(2).value : 0) << ' ' << operation.time_and_value.timestamp
      << ' ' << std::quoted(operation.time_and_value.value) << '\n';
}

void WriteRequest(std::ostream &out, const GeneratedRequest &request, size_t &operation_count) {
  if (const auto *single = std::get_if<DB::DB_Operation>(&request)) {
    out << "S 1\n";
    WriteOperation(out, *single);
    ++operation_count;
    return;
  }
  const auto &group = std::get<GeneratedTransaction>(request);
  out << (group.read_only ? 'R' : 'W') << ' ' << group.operations.size() << '\n';
  for (const auto &operation : group.operations)
    WriteOperation(out, operation);
  operation_count += group.operations.size();
}

DB::DB_Operation ReadOperation(std::istream &in, char kind) {
  char table;
  int op;
  int64_t id, id2, type, timestamp;
  std::string value;
  if (!(in >> table >> op >> id >> id2 >> type >> timestamp >> std::quoted(value)) ||
      (table != 'O' && table != 'E') || type < 0 || type > 3 || value.size() > 150)
    throw std::runtime_error("Invalid trace operation");

  const auto operation = static_cast<Operation>(op);
  if ((operation != Operation::READ && operation != Operation::INSERT &&
       operation != Operation::UPDATE && operation != Operation::DELETE) ||
      (kind == 'R' && operation != Operation::READ) ||
      (kind == 'W' && operation == Operation::READ))
    throw std::runtime_error("Invalid trace statement type");

  DB::TimestampValue payload(timestamp, value);
  if (table == 'O')
    return {DataTable::Objects, {{"id", id}}, payload, operation};
  return {DataTable::Edges, {{"id1", id}, {"id2", id2}, {"type", type}}, payload, operation};
}

Trace ReadTrace(const std::string &path) {
  std::ifstream in(path);
  std::string header;
  size_t workers, warmup, measured;
  if (!(in >> header >> workers >> warmup >> measured) || header != "PQ62-TAOBENCH-2")
    throw std::runtime_error("Invalid trace header");
  CheckShape(workers, warmup, measured);
  Trace trace{warmup, measured, std::vector<std::vector<GeneratedRequest>>(workers)};
  size_t operation_count = 0;
  for (auto &stream : trace.streams)
    stream.reserve(warmup + measured);
  for (size_t i = 0; i < warmup + measured; ++i) {
    for (auto &stream : trace.streams) {
      char kind;
      size_t count;
      if (!(in >> kind >> count) || (kind != 'S' && kind != 'R' && kind != 'W') ||
          count == 0 || count > max_transaction || (kind == 'S' && count != 1) ||
          count > max_operations - operation_count)
        throw std::runtime_error("Invalid trace request");
      operation_count += count;
      if (kind == 'S') {
        stream.emplace_back(ReadOperation(in, kind));
      } else {
        OperationList operations;
        operations.reserve(count);
        for (size_t n = 0; n < count; ++n)
          operations.push_back(ReadOperation(in, kind));
        stream.emplace_back(GeneratedTransaction{std::move(operations), kind == 'R'});
      }
    }
  }
  in >> std::ws;
  if (!in.eof() || in.bad())
    throw std::runtime_error("Unexpected data after trace");
  return trace;
}

size_t RequestKind(const GeneratedRequest &request) {
  if (const auto *single = std::get_if<DB::DB_Operation>(&request))
    return single->operation == Operation::READ ? 0 : 1;
  return std::get<GeneratedTransaction>(request).read_only ? 2 : 3;
}

Sample TimedRequest(YugabyteDB &session, const GeneratedRequest &request) {
  const auto start = Clock::now();
  std::vector<DB::TimestampValue> result;
  const auto status = ExecuteGeneratedRequest(session, request, result);
  const auto elapsed = std::chrono::duration<double, std::micro>(Clock::now() - start);
  return {elapsed.count(), status, RequestKind(request)};
}

std::vector<Batch> RunBatch(const Trace &trace,
                            const std::vector<std::unique_ptr<YugabyteDB>> &sessions,
                            size_t first, size_t count, bool serial, double &seconds) {
  if (serial) {
    std::vector<Batch> batches(sessions.size());
    for (auto &batch : batches)
      batch.samples.reserve(count);
    const auto start = Clock::now();
    for (size_t i = first; i < first + count; ++i) {
      for (size_t worker = 0; worker < sessions.size(); ++worker)
        batches[worker].samples.push_back(TimedRequest(*sessions[worker], trace.streams[worker][i]));
    }
    seconds = std::chrono::duration<double>(Clock::now() - start).count();
    return batches;
  }
  std::vector<std::future<Batch>> futures;
  futures.reserve(sessions.size());
  std::promise<void> release;
  const auto ready = release.get_future().share();
  std::vector<std::future<void>> started;
  started.reserve(sessions.size());
  for (size_t worker = 0; worker < sessions.size(); ++worker) {
    std::promise<void> allocated;
    started.push_back(allocated.get_future());
    futures.push_back(std::async(std::launch::async,
        [&, worker, ready, allocated = std::move(allocated)]() mutable {
      Batch batch;
      batch.samples.reserve(count);
      allocated.set_value();
      ready.get();
      for (size_t i = first; i < first + count; ++i)
        batch.samples.push_back(TimedRequest(*sessions[worker], trace.streams[worker][i]));
      batch.finished = Clock::now();
      return batch;
    }));
  }
  for (auto &worker : started)
    worker.get();
  const auto start = Clock::now();
  release.set_value();
  auto finish = start;
  std::vector<Batch> batches;
  batches.reserve(futures.size());
  for (auto &future : futures) {
    auto batch = future.get();
    finish = std::max(finish, batch.finished);
    batches.push_back(std::move(batch));
  }
  seconds = std::chrono::duration<double>(finish - start).count();
  return batches;
}

const char *StatusName(Status status) {
  switch (status) {
    case Status::kOK: return "ok";
    case Status::kNotFound: return "not_found";
    case Status::kError: return "error";
    case Status::kNotImplemented: return "not_implemented";
    case Status::kContentionError: return "contention_error";
  }
  throw std::runtime_error("Unknown adapter status");
}

void WriteStatuses(std::ostream &out, std::string_view phase, const std::vector<Batch> &batches) {
  for (size_t worker = 0; worker < batches.size(); ++worker) {
    size_t sequence = 0;
    for (const auto &sample : batches[worker].samples) {
      out << phase << '\t' << worker << '\t' << sequence++ << '\t'
          << kinds[sample.kind] << '\t' << StatusName(sample.status) << '\n';
    }
  }
}

void WriteMetrics(std::ostream &out, const std::vector<Batch> &batches, double seconds) {
  out << "kind\tseconds\tattempted\tok\tmiss\tother_error\tok_per_second\tp50_us\tp95_us\tp99_us"
         "\tadapter_error\tnot_implemented\tcontention_error\n";
  for (size_t kind = 0; kind <= kinds.size(); ++kind) {
    std::map<Status, size_t> outcomes;
    std::vector<double> good;
    for (const auto &batch : batches) {
      for (const auto &sample : batch.samples) {
        if (kind != kinds.size() && kind != sample.kind)
          continue;
        ++outcomes[sample.status];
        if (sample.status == Status::kOK)
          good.push_back(sample.micros);
      }
    }
    const auto misses = outcomes[Status::kNotFound];
    const auto adapter_errors = outcomes[Status::kError];
    const auto unimplemented = outcomes[Status::kNotImplemented];
    const auto contention = outcomes[Status::kContentionError];
    const auto errors = adapter_errors + unimplemented + contention;
    std::sort(good.begin(), good.end());
    const auto percentile = [&good](double quantile) {
      return good.empty() ? std::numeric_limits<double>::quiet_NaN()
                          : good.at(size_t(std::ceil(quantile * good.size())) - 1);
    };
    out << (kind == kinds.size() ? "all" : kinds[kind]) << '\t' << seconds << '\t'
        << good.size() + misses + errors << '\t' << good.size() << '\t' << misses
        << '\t' << errors << '\t' << good.size() / seconds
        << '\t' << percentile(0.50) << '\t' << percentile(0.95)
        << '\t' << percentile(0.99) << '\t' << adapter_errors
        << '\t' << unimplemented << '\t' << contention << '\n';
  }
}

void WritePlanCache(std::ostream &out,
                    const std::vector<std::unique_ptr<YugabyteDB>> &sessions,
                    bool literal) {
  out << "worker\tname\tparameter_types\tcustom_plans\tgeneric_plans\n";
  for (size_t worker = 0; worker < sessions.size(); ++worker) {
    for (const auto &row : sessions[worker]->PreparedReads()) {
      const bool edge = row[0].as<std::string>() == "read_edge";
      const std::string types = edge ? "{bigint,bigint,smallint}" : "{bigint}";
      if (row[1].as<std::string>() != types)
        throw std::runtime_error("Unexpected prepared read parameter types");
      if (literal && (row[2].as<long>() != 0 || row[3].as<long>() != 0))
        throw std::runtime_error("A named prepared read ran in the literal arm");
      out << worker;
      for (const auto &field : row)
        out << '\t' << field.c_str();
      out << '\n';
    }
  }
}

std::array<uint64_t, 2> BackendTicks(int pid) {
  std::ifstream src("/proc/" + std::to_string(pid) + "/stat");
  std::string line;
  std::getline(src, line);
  const auto close = line.rfind(')');
  if (close == std::string::npos)
    throw std::runtime_error("Cannot read PostgreSQL backend resource counters");
  std::istringstream fields(line.substr(close + 1));
  std::string unused;
  for (int field = 3; field < 14; ++field)
    fields >> unused;
  std::array<uint64_t, 2> ticks{};
  if (!(fields >> ticks[0] >> ticks[1]))
    throw std::runtime_error("Invalid PostgreSQL backend resource counters");
  return ticks;
}

std::vector<std::array<uint64_t, 2>> SampleBackends(
    const std::vector<std::unique_ptr<YugabyteDB>> &sessions) {
  std::vector<std::array<uint64_t, 2>> ticks;
  for (const auto &session : sessions)
    ticks.push_back(BackendTicks(session->BackendPid()));
  return ticks;
}

double CpuSeconds(const timeval &t) {
  return t.tv_sec + t.tv_usec / 1e6;
}

std::string ProcessHighWater(int pid) {
  std::ifstream src("/proc/" + std::to_string(pid) + "/status");
  for (std::string line; std::getline(src, line);) {
    if (line.rfind("VmHWM:", 0) == 0) {
      std::istringstream measurement(line.substr(6));
      std::string kib, unit;
      if (measurement >> kib >> unit && unit == "kB")
        return kib;
      break;
    }
  }
  throw std::runtime_error("Cannot record PostgreSQL backend memory high water");
}

} // namespace

void CaptureRequests(const utils::Properties &props, TraceGeneratorWorkload &workload, int workers) {
  const auto warmup = ReadCount(props, "pgqi.warmup_requests");
  const auto measured = ReadCount(props, "pgqi.requests");
  CheckShape(workers, warmup, measured);
  const auto expected = ReadCount(props, "pgqi.edges", 165'000'000);
  if (expected == 0 || size_t(workload.GetNumLoadedEdges()) != expected)
    throw std::runtime_error("The imported key pool does not match the loaded edges");
  auto out = Output(props["pgqi.capture"]);
  out << "PQ62-TAOBENCH-2 " << workers << ' ' << warmup << ' ' << measured << '\n';
  size_t operation_count = 0;
  // Timestamp values are drawn in request order across workers.
  for (size_t i = 0; i < warmup + measured; ++i) {
    for (int worker = 0; worker < workers; ++worker) {
      WriteRequest(out, workload.NextRequest(), operation_count);
      if (operation_count > max_operations)
        throw std::runtime_error("The trace exceeds the operation limit");
    }
  }
  out.close();
}

int ReplayRequests(utils::Properties &props) {
  auto trace = ReadTrace(props["pgqi.replay"]);
  const auto outdir = props["pgqi.output"];
  const bool audit = props.GetProperty("pgqi.audit", "false") == "true";
  const bool audit_routes = props.GetProperty("pgqi.audit_routes", "false") == "true";
  const bool serial = props.GetProperty("pgqi.serial", "false") == "true";
  std::vector<std::unique_ptr<YugabyteDB>> sessions;
  std::vector<std::unique_ptr<std::ofstream>> audits;
  for (size_t worker = 0; worker < trace.streams.size(); ++worker) {
    auto session = std::make_unique<YugabyteDB>();
    session->SetProps(&props);
    session->Init();
    if (audit) {
      auto path = outdir + "/read-audit-" + std::to_string(worker) + ".tsv";
      audits.push_back(std::make_unique<std::ofstream>(Output(path)));
      session->SetReadAudit(*audits.back(), audit_routes);
    }
    sessions.push_back(std::move(session));
  }

  const bool literal = props.GetProperty("pgqi.read_mode") == "literal";
  auto initial_cache = Output(outdir + "/plan-cache-start.tsv");
  WritePlanCache(initial_cache, sessions, literal);
  initial_cache.close();

  double seconds;
  const auto warmup = RunBatch(trace, sessions, 0, trace.warmup, serial, seconds);
  const auto backend_before = SampleBackends(sessions);
  const auto wall_begin = std::chrono::system_clock::now();
  rusage initial{}, final{};
  if (getrusage(RUSAGE_SELF, &initial) != 0)
    throw std::runtime_error("Cannot record client resource usage");
  const auto measurement = RunBatch(trace, sessions, trace.warmup, trace.measured, serial, seconds);
  if (getrusage(RUSAGE_SELF, &final) != 0)
    throw std::runtime_error("Cannot record client resource usage");

  const auto wall_end = std::chrono::system_clock::now();
  const auto backend_after = SampleBackends(sessions);
  const auto unix_time = [](auto point) {
    return std::chrono::duration<double>(point.time_since_epoch()).count();
  };
  auto interval = Output(outdir + "/measurement-epoch.tsv");
  interval << "start_epoch_seconds\tend_epoch_seconds\n" << std::fixed
           << unix_time(wall_begin) << '\t' << unix_time(wall_end) << '\n';
  interval.close();
  auto backend_cpu = Output(outdir + "/backend-cpu.tsv");
  backend_cpu << "worker\tpid\tuser_seconds\tsystem_seconds\tpeak_rss_kib\n";
  const double ticks_per_second = sysconf(_SC_CLK_TCK);
  if (ticks_per_second <= 0)
    throw std::runtime_error("Cannot convert process clock ticks");
  for (size_t i = 0; i < sessions.size(); ++i) {
    backend_cpu << i << '\t' << sessions[i]->BackendPid() << '\t'
                << (backend_after[i][0] - backend_before[i][0]) / ticks_per_second << '\t'
                << (backend_after[i][1] - backend_before[i][1]) / ticks_per_second << '\t'
                << ProcessHighWater(sessions[i]->BackendPid()) << '\n';
  }
  backend_cpu.close();
  auto libpq = Output(outdir + "/libpq-version.txt");
  libpq << PQlibVersion() << '\n';
  libpq.close();
  auto counts = Output(outdir + "/metrics.tsv");
  WriteMetrics(counts, measurement, seconds);
  counts.close();
  auto cache = Output(outdir + "/plan-cache.tsv");
  WritePlanCache(cache, sessions, literal);
  cache.close();
  auto cpu = Output(outdir + "/client-resources.tsv");
  cpu << "user_seconds\tsystem_seconds\tpeak_rss_kib\n"
      << CpuSeconds(final.ru_utime) - CpuSeconds(initial.ru_utime) << '\t'
      << CpuSeconds(final.ru_stime) - CpuSeconds(initial.ru_stime) << '\t'
      << final.ru_maxrss << '\n';
  cpu.close();
  auto statuses = Output(outdir + "/statuses.tsv");
  WriteStatuses(statuses, "warmup", warmup);
  WriteStatuses(statuses, "measurement", measurement);
  statuses.close();
  for (auto &log : audits)
    log->close();
  return 0;
}

} // namespace benchmark
