/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: Apache-2.0
 */

#include "paired.h"

#include <pqxx/pqxx>
#include <fstream>
#include <map>
#include <optional>
#include <string_view>

namespace benchmark {
namespace {

struct Type {
  unsigned oid;
  std::string schema;
  std::string name;
  char kind;
  char category;
  bool pseudo_element;
  unsigned fields;
};

struct Outcome {
  std::string phase;
  std::string sqlstate;
  pqxx::result rows;
  unsigned parameter_oid = 0;
};

const std::map<std::string_view, std::string> samples = {
    {"bool", "true"}, {"int2", "-32768"}, {"int4", "2147483647"},
    {"int8", "-9223372036854775808"}, {"float4", "NaN"}, {"float8", "-Infinity"},
    {"numeric", "123456789012345678901.2300"}, {"money", "12.34"},
    {"char", "q"}, {"name", "an identifier"}, {"text", "NULL\tcafé\n'\"\\\\"},
    {"_int8", "{1,NULL,-9223372036854775808}"}, {"_text", "{\"a,b\",NULL,\"NULL\"}"},
    {"_pq62_enum", "{alpha,NULL,beta}"},
    {"bpchar", "space "}, {"varchar", "café '\"\\\\"}, {"bytea", "\\x00ff5c"},
    {"date", "2026-11-27"}, {"time", "18:12:31.123456"},
    {"timetz", "18:12:31.123456+02"}, {"timestamp", "2026-11-27 18:12:31.123456"},
    {"timestamptz", "2026-11-27 18:12:31.123456+02"},
    {"interval", "3 months -2 days 01:23:45"}, {"bit", "1"}, {"varbit", "1011000"},
    {"uuid", "4ee702a3-3b1e-4d10-b719-d7a7aefc3191"},
    {"json", "{\"key\": [true, null]}"}, {"jsonb", "{\"key\": [true, null]}"},
    {"jsonpath", "$.key[0]"}, {"xml", "<book>paper &amp; ink</book>"},
    {"point", "(1,2)"}, {"line", "{1,-1,0}"}, {"lseg", "[(0,0),(3,4)]"},
    {"box", "(1,2),(3,4)"}, {"path", "[(1,2),(3,4)]"},
    {"polygon", "((0,0),(2,0),(1,2))"}, {"circle", "<(1,2),3>"},
    {"inet", "192.0.2.9/24"}, {"cidr", "2001:db8::/32"},
    {"macaddr", "08:00:2b:01:02:03"}, {"macaddr8", "08:00:2b:01:02:03:04:05"},
    {"tsvector", "'alpha':1 'beta':3"}, {"tsquery", "alpha & beta"},
    {"oid", "42"}, {"tid", "(0,1)"}, {"xid", "42"}, {"xid8", "8589934592"}, {"cid", "2"},
    {"refcursor", "pq62_cursor"}, {"pg_lsn", "16/B374D848"},
    {"pg_snapshot", "10:20:11,13"}, {"txid_snapshot", "10:20:11,13"},
    {"int2vector", "1 2 3"}, {"oidvector", "42 43"},
    {"int4range", "[1,4)"}, {"numrange", "[1.2,4.5)"}, {"int4multirange", "{[1,4),[6,7)}"},
    {"pq62_enum", "alpha"}, {"pq62_payload", "(42,\"commas, and spaces\")"},
    {"pq62_required", "7"}, {"pq62_positive", "7"}, {"character_data", "café"},
    {"cardinal_number", "7"}, {"sql_identifier", "pq62_name"},
    {"time_stamp", "2026-11-27 18:12:31.123456+00"}, {"yes_or_no", "YES"},
};

bool RestrictedInput(const std::string &name) {
  return name == "pg_node_tree" || name == "pg_ndistinct" ||
      name == "pg_dependencies" || name == "pg_mcv_list" ||
      name == "gtsvector" || name == "pg_brin_bloom_summary" ||
      name == "pg_brin_minmax_multi_summary";
}

std::optional<std::string> SampleFor(const Type &type, const std::string &user) {
  if (const auto it = samples.find(type.name); it != samples.end())
    return it->second;
  if (type.name == "aclitem")
    return user + "=r/" + user;
  if (type.name.compare(0, 3, "reg") == 0)
    return "1";
  if (RestrictedInput(type.name))
    return "42";
  if (type.kind == 'r')
    return "empty";
  if (type.kind == 'm' || type.category == 'A')
    return "{}";
  if (type.kind == 'c' && type.fields > 0)
    return "(" + std::string(type.fields - 1, ',') + ")";
  return std::nullopt;
}

std::string Qualified(pqxx::connection &conn, const Type &type) {
  return conn.quote_name(type.schema) + "." + conn.quote_name(type.name);
}

Outcome TestArm(pqxx::connection &conn, const std::string &qualified_type,
                const std::string &insert, const std::string &read,
                const std::optional<std::string> &sample, unsigned type_oid,
                bool bound) {
  const std::string select = "SELECT value FROM pq62_type_value WHERE id = ";
  std::string phase = bound ? "execute_bound_insert" : "parse_or_execute_literal_insert";
  try {
    pqxx::work tx(conn);
    if (bound) {
      if (sample)
        tx.exec_prepared0(insert, int64_t{1}, *sample);
      else
        tx.exec_prepared0(insert, int64_t{1}, static_cast<const char *>(nullptr));
    } else {
      const std::string value = sample ? tx.quote(*sample) : "NULL";
      tx.exec0("INSERT INTO pq62_type_value VALUES ('1'::bigint, CAST(" +
               value + " AS " + qualified_type + "))");
    }

    phase = bound ? "execute_bound_point_reads" : "execute_literal_point_reads";
    auto rows = bound ? tx.exec_prepared(read, int64_t{1})
                      : tx.exec(select + "'1'::bigint");
    const auto miss = bound ? tx.exec_prepared(read, int64_t{-1})
                            : tx.exec(select + "'-1'::bigint");
    if (rows.size() != 1 || rows.columns() != 1 || !miss.empty() ||
        miss.columns() != 1 || miss.column_type(0) != rows.column_type(0) ||
        rows[0][0].is_null() != !sample.has_value())
      throw std::runtime_error("Unexpected typed point-read result");
    unsigned parameter_oid = 0;
    if (bound) {
      phase = "verify_parameter_types";
      const auto params = tx.exec1(
          "SELECT parameter_types[1]::oid, parameter_types[2]::oid "
          "FROM pg_prepared_statements WHERE name = " + tx.quote(insert));
      parameter_oid = params[1].as<unsigned>();
      const auto key = tx.exec1(
          "SELECT parameter_types[1]::oid FROM pg_prepared_statements WHERE name = " +
          tx.quote(read))[0].as<unsigned>();
      if (params[0].as<unsigned>() != 20 || key != 20 || parameter_oid != type_oid)
        throw std::runtime_error("Server resolved unexpected parameter types");
    }
    tx.abort();
    return {phase, "", std::move(rows), parameter_oid};
  } catch (const pqxx::sql_error &error) {
    return {phase, error.sqlstate(), pqxx::result{}, 0};
  }
}

void CheckTypedValue(pqxx::connection &conn, std::ostream &out, const Type &type,
                     const std::string &qualified_type, const std::string &insert,
                     const std::string &read, std::string_view label,
                     const std::optional<std::string> &sample, std::string_view reject) {
  const auto prepared = TestArm(conn, qualified_type, insert, read, sample, type.oid, true);
  const auto literal = TestArm(conn, qualified_type, insert, read, sample, type.oid, false);
  out << qualified_type << '\t' << type.oid << '\t' << label << "\ttext\t";
  if (!prepared.sqlstate.empty() || !literal.sqlstate.empty()) {
    out << "rejected\t" << prepared.parameter_oid << "\t0\t0\t"
        << prepared.sqlstate << '\t' << literal.sqlstate << '\t'
        << prepared.phase << '\t' << literal.phase << "\t\n";
    const bool input_rejected = prepared.sqlstate == "0A000" || prepared.sqlstate == "22P02";
    const bool allowed = reject == "input" ? input_rejected
        : reject == "optional_xml" ? prepared.sqlstate == "0A000"
        : reject.empty() || prepared.sqlstate == reject;
    if (!allowed || prepared.sqlstate != literal.sqlstate)
      throw std::runtime_error("Unexpected typed input rejection for " + qualified_type);
    return;
  }
  if (!reject.empty() && reject != "optional_xml")
    throw std::runtime_error("Expected input rejection for " + qualified_type);
  const auto field = prepared.rows[0][0];
  const auto other = literal.rows[0][0];
  const auto result_oid = prepared.rows.column_type(0);
  if (result_oid != literal.rows.column_type(0) ||
      (type.kind != 'd' && result_oid != type.oid) ||
      field.is_null() != other.is_null() ||
      (!field.is_null() && std::string_view(field.view()) != std::string_view(other.view())))
    throw std::runtime_error("Typed bound and literal results differ for " + qualified_type);
  out << "pass\t" << prepared.parameter_oid << '\t' << result_oid << '\t'
      << (field.is_null() ? 0 : field.view().size()) << "\t\t\t\t\t"
      << (field.is_null() ? 'N' : 'X');
  constexpr std::string_view digits = "0123456789abcdef";
  if (!field.is_null()) {
    for (unsigned char byte : field.view())
      out << digits[byte >> 4] << digits[byte & 15];
  }
  out << '\n';
}

} // namespace

int VerifyPostgresTypes(const utils::Properties &props) {
  pqxx::connection conn(props["yugabytedb.string"]);
  std::ofstream out;
  out.exceptions(std::ios::badbit | std::ios::failbit);
  out.open(props["pgqi.type_probe"]);
  out << "type\tdeclared_oid\tcase\tbind_format\tstatus\tparameter_oid\tresult_oid\tbytes"
         "\tbound_sqlstate\tliteral_sqlstate\tbound_phase\tliteral_phase\tvalue_hex\n";

  pqxx::result inventory;
  std::string user;
  {
    pqxx::work tx(conn);
    tx.exec("SET TimeZone = 'UTC'; SET DateStyle = 'ISO, YMD'; SET IntervalStyle = 'postgres'; "
            "SET lc_monetary = 'C'; SET extra_float_digits = 3; SET bytea_output = 'hex'; "
            "SET standard_conforming_strings = on");
    std::ofstream settings(props["pgqi.type_probe"] + ".settings");
    for (const auto &row : tx.exec(
             "SELECT name, setting FROM pg_settings WHERE lower(name) IN "
             "('timezone','datestyle','intervalstyle','lc_monetary','extra_float_digits',"
             "'bytea_output','standard_conforming_strings','pg_qi.routing_mode',"
             "'duckdb.force_execution') ORDER BY name"))
      settings << row[0].c_str() << '\t' << row[1].c_str() << '\n';
    tx.exec("CREATE TEMP TABLE pq62_type_anchor (id bigint); "
            "CREATE TYPE pg_temp.pq62_enum AS ENUM ('alpha','beta'); "
            "CREATE TYPE pg_temp.pq62_payload AS (id integer, label text); "
            "CREATE DOMAIN pg_temp.pq62_required AS integer NOT NULL; "
            "CREATE DOMAIN pg_temp.pq62_positive AS integer CHECK (VALUE > 0)");
    user = tx.exec1("SELECT current_user")[0].as<std::string>();
    inventory = tx.exec(
        "SELECT t.oid, n.nspname, t.typname, t.typtype, t.typcategory,"
        "       coalesce(e.typtype = 'p', false), "
        "       (SELECT count(*) FROM pg_attribute a WHERE a.attrelid = t.typrelid "
        "        AND a.attnum > 0 AND NOT a.attisdropped) "
        "FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace "
        "LEFT JOIN pg_type e ON e.oid = t.typelem "
        "WHERE t.typisdefined AND n.nspname NOT LIKE 'pg_toast%' "
        "AND (n.nspname NOT LIKE 'pg_temp_%' OR n.oid = pg_my_temp_schema()) "
        "ORDER BY t.oid");
    tx.commit();
  }

  for (const auto &row : inventory) {
    const Type type{row[0].as<unsigned>(), row[1].as<std::string>(),
                    row[2].as<std::string>(), row[3].as<std::string>().at(0), row[4].as<std::string>().at(0),
                    row[5].as<bool>(), row[6].as<unsigned>()};
    const auto qualified = Qualified(conn, type);
    if (type.kind == 'p' || type.pseudo_element) {
      out << qualified << '\t' << type.oid << "\tstorage\t-\tpseudo_type\t0\t0\t0\t\t\t\t\t\n";
      continue;
    }

    try {
      pqxx::work tx(conn);
      tx.exec0("CREATE TEMP TABLE pq62_type_value (id bigint PRIMARY KEY, value " + qualified + ")");
      tx.commit();
    } catch (const pqxx::sql_error &error) {
      out << qualified << '\t' << type.oid << "\tstorage\t-\tcolumn_rejected\t0\t0\t0\t"
          << error.sqlstate() << "\t\tcreate_column\t\t\n";
      continue;
    }

    const auto suffix = std::to_string(type.oid);
    const auto insert = "type_insert_" + suffix;
    const auto read = "type_read_" + suffix;
    conn.prepare(insert, "INSERT INTO pq62_type_value VALUES ($1, CAST($2 AS " + qualified + "))");
    conn.prepare(read, "SELECT value FROM pq62_type_value WHERE id = $1");

    CheckTypedValue(conn, out, type, qualified, insert, read, "null", std::nullopt,
                    type.name == "pq62_required" ? "23502" : "");
    if (const auto sample = SampleFor(type, user)) {
      CheckTypedValue(conn, out, type, qualified, insert, read, "sample", sample,
                      RestrictedInput(type.name) ? "input" : type.name == "xml" ? "optional_xml" : "");
    } else {
      out << qualified << '\t' << type.oid << "\tsample\t-\tno_input_sample\t0\t0\t0\t\t\t\t\t\n";
    }
    if (type.name == "pq62_positive")
      CheckTypedValue(conn, out, type, qualified, insert, read, "check_control", "0", "23514");

    conn.unprepare(insert);
    conn.unprepare(read);
    pqxx::work tx(conn);
    tx.exec0("DROP TABLE pq62_type_value");
    tx.commit();
  }
  out.close();
  return 0;
}

} // namespace benchmark
