"""
Author: Christina

Compares the performance of DuckDB and SQLite optimization for a set of TPC-H queries. 
The script generates the TPC-H dataset, runs the queries on both databases, and collects performance metrics such as execution time, CPU time, peak memory usage, temporary disk usage, and intermediate rows processed. 
The results are printed to the console and saved to a JSON file for further analysis.
"""

import duckdb
import sqlite3
import time
import os
import tempfile
import json
import sys

RESULTS_FILE = "case_study_performance_results.json"


def initialize_databases():
    db = duckdb.connect("soccer_database.duckdb")
    db.execute("INSTALL AND LOAD tpch;")
    db.execute("""DROP TABLE IF EXISTS customer;
        DROP TABLE IF EXISTS lineitem;
        DROP TABLE IF EXISTS nation;
        DROP TABLE IF EXISTS orders;
        DROP TABLE IF EXISTS part;
        DROP TABLE IF EXISTS partsupp;
        DROP TABLE IF EXISTS region;
        DROP TABLE IF EXISTS supplier;""")
    db.execute("CALL dbgen(sf = 0.5);")  # ~500MB of data

    # Copy the generated TPC-H tables to a SQLite database for comparison
    tpch_tables = [
        "part",
        "supplier",
        "partsupp",
        "customer",
        "orders",
        "lineitem",
        "nation",
        "region",
    ]
    sqlite_db = sqlite3.connect("tpch_sf1.db")

    for table in tpch_tables:
        df = db.execute(f"SELECT * FROM {table}").df()
        df.to_sql(table, sqlite_db, if_exists="replace", index=False)

    #     # Create indexes on the SQLite database
    #     sqlite_db.executescript("""

    #     CREATE UNIQUE INDEX idx_region_pk ON region (r_regionkey);
    #     CREATE UNIQUE INDEX idx_nation_pk ON nation (n_nationkey);
    #     CREATE UNIQUE INDEX idx_supplier_pk ON supplier (s_suppkey);
    #     CREATE UNIQUE INDEX idx_customer_pk ON customer (c_custkey);
    #     CREATE UNIQUE INDEX idx_part_pk ON part (p_partkey);
    #     CREATE UNIQUE INDEX idx_partsupp_pk ON partsupp (ps_partkey, ps_suppkey);
    #     CREATE UNIQUE INDEX idx_orders_pk ON orders (o_orderkey);
    #     CREATE UNIQUE INDEX idx_lineitem_pk ON lineitem (l_orderkey, l_linenumber);
    #     CREATE INDEX idx_nation_regionkey ON nation (n_regionkey);
    #     CREATE INDEX idx_supplier_nationkey ON supplier (s_nationkey);
    #     CREATE INDEX idx_customer_nationkey ON customer (c_nationkey);
    #     CREATE INDEX idx_lineitem_orderkey ON lineitem(l_orderkey);
    #     CREATE INDEX idx_lineitem_partkey ON lineitem(l_partkey);
    #     CREATE INDEX idx_lineitem_suppkey ON lineitem(l_suppkey);
    #     CREATE INDEX idx_orders_custkey ON orders(o_custkey);
    #     CREATE INDEX idx_partsupp_partkey ON partsupp(ps_partkey);
    #     CREATE INDEX idx_partsupp_suppkey ON partsupp(ps_suppkey);
    #     ANALYZE;
    # """)
    return db, sqlite_db


def get_metric(node, key_names, agg="max"):
    values = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key.lower() in key_names and isinstance(value, (int, float)):
                values.append(value)
            elif isinstance(value, (dict, list)):
                subvalue = get_metric(value, key_names, agg)
                if subvalue is not None:
                    values.append(subvalue)
    elif isinstance(node, list):
        for item in node:
            subvalue = get_metric(item, key_names, agg)
            if subvalue is not None:
                values.append(subvalue)

    if not values:
        return None
    return sum(values) if agg == "sum" else max(values)


def print_plan(plan):
    encoding = sys.stdout.encoding
    if encoding is None:
        print(plan)
    else:
        print(plan.encode(encoding, errors="backslashreplace").decode(encoding))


# Measure query performance and available resource metrics for one database.
def performance_analysis(sql: str, connection, db_type: str, runs: int = 10) -> dict:
    if db_type == "DuckDB":
        connection.execute("SET threads = 1")
        plan = connection.execute(f"EXPLAIN ANALYZE {sql}").fetchall()[0][1]
    elif db_type == "SQLite":
        plan_rows = connection.execute(f"EXPLAIN QUERY PLAN {sql}").fetchall()
        plan = "\n".join(" | ".join(str(value) for value in row) for row in plan_rows)
    else:
        raise ValueError(f"Unsupported database db_type: {db_type}")

    connection.execute(sql).fetchall()  # Warm-up run
    start = time.perf_counter()
    cpu_start = time.process_time()

    for _ in range(runs):
        connection.execute(sql).fetchall()
    avg_cpu_ms = ((time.process_time() - cpu_start) / runs) * 1000
    avg_ms = ((time.perf_counter() - start) / runs) * 1000

    peak_mem = None
    temp_disk = None
    intermediate_rows = None
    if db_type == "DuckDB":
        fd, profile_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        try:
            connection.execute("PRAGMA enable_profiling = 'json';")
            connection.execute("PRAGMA profiling_mode = 'detailed';")
            connection.execute(f"PRAGMA profiling_output = '{profile_path}';")
            connection.execute(sql).fetchall()
            connection.execute("PRAGMA disable_profiling;")

            with open(profile_path, "r") as profile_file:
                raw_prof = json.load(profile_file)
        finally:
            connection.execute("PRAGMA disable_profiling;")
            if os.path.exists(profile_path):
                os.remove(profile_path)

        peak_mem = get_metric(
            raw_prof,
            {"system_peak_buffer_memory", "total_memory_allocated", "peak_memory"},
        )
        temp_disk = get_metric(
            raw_prof,
            {"system_peak_temp_dir_size", "temp_dir_size"},
        )
        intermediate_rows = get_metric(raw_prof, {"intermediate_rows"}, agg="sum")

    return {
        "plan": plan,
        "ms": avg_ms,
        "cpu_ms": avg_cpu_ms,
        "peak_mem_mb": peak_mem / (1024 * 1024) if peak_mem is not None else None,
        "temp_disk_mb": temp_disk / (1024 * 1024) if temp_disk is not None else None,
        "intermediate_rows": (
            int(intermediate_rows) if intermediate_rows is not None else None
        ),
    }


def print_results(title: str, sql: str, duckdb_connection, sqlite_connection):
    print("=" * 50)
    print(f"Test: {title}")

    duckdb_stats = performance_analysis(sql, duckdb_connection, "DuckDB")
    sqlite_stats = performance_analysis(sql, sqlite_connection, "SQLite")

    def format_metric(value, suffix=""):
        return f"{value:.2f}{suffix}" if value is not None else "N/A"

    def format_rows(value):
        return f"{value:,.0f}" if value is not None else "N/A"

    print(f"{'Metric':<24} | {'DuckDB':>15} | {'SQLite':>15}")
    print("-" * 50)
    print(
        f"{'Average latency (ms)':<24} | "
        f"{format_metric(duckdb_stats['ms']):>15} | "
        f"{format_metric(sqlite_stats['ms']):>15}"
    )
    print(
        f"{'Average CPU time (ms)':<24} | "
        f"{format_metric(duckdb_stats['cpu_ms']):>15} | "
        f"{format_metric(sqlite_stats['cpu_ms']):>15}"
    )
    print(
        f"{'Peak memory (MB)':<24} | "
        f"{format_metric(duckdb_stats['peak_mem_mb']):>15} | "
        f"{format_metric(sqlite_stats['peak_mem_mb']):>15}"
    )
    print(
        f"{'Temp disk spill (MB)':<24} | "
        f"{format_metric(duckdb_stats['temp_disk_mb']):>15} | "
        f"{format_metric(sqlite_stats['temp_disk_mb']):>15}"
    )
    print(
        f"{'Intermediate rows':<24} | "
        f"{format_rows(duckdb_stats['intermediate_rows']):>15} | "
        f"{format_rows(sqlite_stats['intermediate_rows']):>15}"
    )
    print("\n[DuckDB plan]")
    print_plan(duckdb_stats["plan"])
    print("\n[SQLite plan]")
    print_plan(sqlite_stats["plan"])

    return {
        "DuckDB": {key: value for key, value in duckdb_stats.items() if key != "plan"},
        "SQLite": {key: value for key, value in sqlite_stats.items() if key != "plan"},
    }


def main():
    db, sqlite_db = initialize_databases()
    try:
        query_rows = db.execute("""
            FROM tpch_queries()
            WHERE query_nr IN (2, 11, 16)
            ORDER BY query_nr
        """).fetchall()
        queries = {f"Q{query_nr}": sql for query_nr, sql in query_rows}

        results = {}
        for name, sql in queries.items():
            results[name] = print_results(name, sql, db, sqlite_db)
            with open(RESULTS_FILE, "w", encoding="utf-8") as results_file:
                json.dump(results, results_file, indent=2)
    finally:
        db.close()
        sqlite_db.close()

    print(f"Metrics saved to {RESULTS_FILE}")


if __name__ == "__main__":
    main()
