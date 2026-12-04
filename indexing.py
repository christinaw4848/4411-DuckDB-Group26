"""
Author: Jason
"""

import csv
import argparse
import random
import sqlite3
import statistics
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import duckdb

BASE = Path(__file__).resolve().parent
SCHEMA = """(record_id BIGINT, player_id VARCHAR, player_name VARCHAR,team VARCHAR, age INTEGER, market_value_eur DOUBLE, goals INTEGER)"""
COLUMNS = "player_id, player_name, team, age, market_value_eur, goals"


def timed_query(db, query, runs):
    # run once to retrieve results to verify they are the same across both dbms
    expected = db.execute(query).fetchall()
    times = []
    for _ in range(runs):
        start = time.perf_counter()
        db.execute(query).fetchall()
        # elapsed time in milliseconds
        times.append((time.perf_counter() - start) * 1000)
    # median used because it's less affected by outliers
    return statistics.median(times), expected


def plan(db, engine, query):
    if engine == "DuckDB":
        return "\n".join(
            str(row[-1]) for row in db.execute("EXPLAIN ANALYZE " + query).fetchall()
        )
    return "\n".join(
        str(row[-1]) for row in db.execute("EXPLAIN QUERY PLAN " + query).fetchall()
    )


# measures difference in time between 2 systems to retrieve from database
def compare(dbs, title, query, runs, plans):
    print("\n" + title + "\n" + query)
    results = []
    for engine, db in dbs.items():
        ms, rows = timed_query(db, query, runs)
        results.append(rows)
        print(f"{engine:8} median time {ms:10.4f} ms | result: {rows[:1]}")
        if plans:
            print(plan(db, engine, query))
    if results[0] != results[1]:
        raise RuntimeError("Query results differ")


# change database and measure time to do so
def change(dbs, sql):
    for engine, db in dbs.items():
        start = time.perf_counter()
        db.execute("BEGIN TRANSACTION")
        db.execute(sql)
        db.commit()
        print(f"{engine:8} {(time.perf_counter()-start)*1000:10.2f} ms | {sql}")


# create identical tables
def load(dbs, table, rows):
    with TemporaryDirectory() as folder:
        csv_path = Path(folder) / "data.csv"
        # write to temp CSV
        with open(csv_path, "w", newline="", encoding="utf-8") as file:
            writer = csv.writer(file)
            writer.writerows(rows)
        for engine, db in dbs.items():
            print(f"Loading {table} into {engine}...", flush=True)
            start = time.perf_counter()
            db.execute(f"CREATE TABLE {table} {SCHEMA}")
            if engine == "DuckDB":
                path = csv_path.as_posix().replace("'", "''")
                db.execute(f"COPY {table} FROM '{path}' " "(FORMAT CSV, HEADER FALSE)")
            else:
                db.execute("BEGIN TRANSACTION")
                db.executemany(f"INSERT INTO {table} VALUES (?,?,?,?,?,?,?)", rows)

            db.commit()

            elapsed = time.perf_counter() - start

            print(f"Completed in {elapsed:.2f} seconds", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, default=BASE / "soccer_database.duckdb")
    parser.add_argument("--scale", type=int, default=20)
    parser.add_argument("--runs", type=int, default=10)
    parser.add_argument("--no-plans", action="store_true")
    args = parser.parse_args()
    if args.scale < 1 or args.runs < 1:
        parser.error("scale and runs must be positive")
    with duckdb.connect(str(args.source), read_only=True) as source:
        original = source.execute(
            f"SELECT {COLUMNS} FROM players ORDER BY player_id, match_id"
        ).fetchall()
    if not original:
        raise ValueError("players table is empty")
    # scaled version of dataset, new identifier number created to account for duplicate original id numbers
    rows = [(i + 1, *r) for i, r in enumerate(original * args.scale)]
    # scramble with a fixed seed for reproducibility
    random.Random(42).shuffle(rows)
    # separate sorted version
    multi_rows = sorted(
        rows, key=lambda r: (r[5] is None, r[5] or 0, r[4] is None, r[4] or 0, r[0])
    )
    print(
        f"DuckDB {duckdb.__version__}; SQLite {sqlite3.sqlite_version}; {len(rows):,} rows per table"
    )
    with TemporaryDirectory() as folder:
        with duckdb.connect(str(Path(folder) / "bench.duckdb")) as duck:
            sqlite = sqlite3.connect(Path(folder) / "bench.db")
            try:
                # Restrict DuckDB to one thread
                duck.execute("SET threads = 1")
                sqlite.execute("PRAGMA automatic_index = OFF")
                dbs = {"DuckDB": duck, "SQLite": sqlite}
                load(dbs, "players_random", rows)
                load(dbs, "players_sorted", multi_rows)
                for db in dbs.values():
                    db.execute("ANALYZE")
                    db.commit()

                # wrapper function for convenience
                def test(title, sql):
                    compare(dbs, title, sql, args.runs, not args.no_plans)

                n = len(rows)

                def heading(title):
                    print("\n=== " + title + " ===")

                # test a query before and after using an index
                def indexed(title, query, definition):
                    test(title + ": baseline", query)
                    change(
                        dbs,
                        "CREATE INDEX idx_test ON players_random(" + definition + ")",
                    )
                    test(title + ": indexed", query)
                    change(dbs, "DROP INDEX idx_test")

                heading("1. Zonemaps and physical ordering")
                ranges = [(1000000, 2000000), (1000000, 10000000), (1000000, 100000000)]
                for low, high in ranges:
                    for table in ("players_random", "players_sorted"):
                        test(
                            f"{table}: {low:,} to {high:,}",
                            f"SELECT COUNT(*) FROM {table} WHERE market_value_eur BETWEEN {low} AND {high}",
                        )

                heading("2. Zonemaps on multiple columns")
                for predicate in (
                    "age BETWEEN 25 AND 28",
                    "market_value_eur BETWEEN 1000000 AND 10000000",
                    "age BETWEEN 25 AND 28 AND market_value_eur BETWEEN 1000000 AND 10000000",
                ):
                    for table in ("players_random", "players_sorted"):
                        test(table, f"SELECT COUNT(*) FROM {table} WHERE {predicate}")

                heading("3. Point lookup and equality selectivity")
                point = f"SELECT player_name, goals FROM players_random WHERE record_id = {max(1,n//2)}"
                indexed("point lookup", point, "record_id")
                for col in ("player_id", "team"):
                    frequencies = duck.execute(
                        f"SELECT {col}, COUNT(*) AS c FROM players_random WHERE {col} IS NOT NULL GROUP BY {col} ORDER BY c, {col}"
                    ).fetchall()
                    if not frequencies:
                        continue
                    for value, count in dict.fromkeys(
                        (frequencies[0], frequencies[-1])
                    ):
                        literal = "'" + str(value).replace("'", "''") + "'"
                        indexed(
                            f"{col}: {count/n:.4%} selectivity",
                            f"SELECT COUNT(*) FROM players_random WHERE {col} = {literal}",
                            col,
                        )

                heading("4. Range selectivity")
                queries = []
                for fraction in (0.0001, 0.001, 0.01, 0.1, 0.5):
                    k = max(1, int(n * fraction))
                    queries.append(
                        (
                            f"{k/n:.4%} of rows",
                            f"SELECT COUNT(*) FROM players_random WHERE record_id BETWEEN 1 AND {k}",
                        )
                    )
                for title, query in queries:
                    test(title + ": baseline", query)
                change(dbs, "CREATE INDEX idx_test ON players_random(record_id)")
                for title, query in queries:
                    test(title + ": indexed", query)
                change(dbs, "DROP INDEX idx_test")

                heading("5. Index scan")
                # eligible index
                indexed(
                    "Single-column",
                    f"SELECT player_name, goals FROM players_random WHERE record_id = {max(1, n//2)}",
                    "record_id",
                )
                team = duck.execute(
                    "SELECT team FROM players_random WHERE team IS NOT NULL GROUP BY team ORDER BY COUNT(*) DESC, team LIMIT 1"
                ).fetchone()
                # non eligible indexes
                if team:
                    literal = "'" + team[0].replace("'", "''") + "'"
                    indexed(
                        "Composite",
                        f"SELECT COUNT(*) FROM players_random WHERE team = {literal} AND age BETWEEN 25 AND 28",
                        "team, age",
                    )
                player = duck.execute(
                    "SELECT lower(player_id) FROM players_random WHERE player_id IS NOT NULL ORDER BY record_id LIMIT 1"
                ).fetchone()
                if player:
                    literal = "'" + player[0].replace("'", "''") + "'"
                    indexed(
                        "Expression",
                        f"SELECT COUNT(*) FROM players_random WHERE lower(player_id) = {literal}",
                        "lower(player_id)",
                    )

                heading("6. Covering indexes")
                query = f"SELECT player_name, goals FROM players_random WHERE record_id BETWEEN 1 AND {max(1,n//100)} ORDER BY record_id"
                test("Baseline", query)
                for definition in ("record_id", "record_id, player_name, goals"):
                    change(
                        dbs, f"CREATE INDEX idx_test ON players_random({definition})"
                    )
                    test(definition, query)
                    change(dbs, "DROP INDEX idx_test")

                heading("7. Automatic indexes and joins")
                for db in dbs.values():
                    db.execute(
                        f"CREATE TABLE lookup_ids AS SELECT record_id FROM players_random WHERE record_id <= {min(200,n)}"
                    )
                    db.commit()
                join = "SELECT COUNT(*) FROM lookup_ids l JOIN players_random p ON l.record_id = p.record_id"
                test("Automatic indexes OFF", join)
                sqlite.execute("PRAGMA automatic_index = ON")
                test("SQLite automatic indexes ON", join)
                duck.execute("CREATE INDEX idx_test ON players_random(record_id)")
                test("SQLite automatic index vs DuckDB explicit index", join)
                duck.execute("DROP INDEX idx_test")
                sqlite.execute("PRAGMA automatic_index = OFF")
                change(dbs, "CREATE INDEX idx_test ON players_random(record_id)")
                test("Explicit join index", join)
                change(dbs, "DROP INDEX idx_test")
                change(dbs, "DROP TABLE lookup_ids")

                heading("8. Index maintenance")
                k = min(10000, n)
                for db in dbs.values():
                    for table in ("write_plain", "write_indexed"):
                        db.execute(
                            f"CREATE TABLE {table} AS SELECT * FROM players_random"
                        )
                    db.commit()
                change(dbs, "CREATE INDEX idx_write ON write_indexed(record_id)")
                for table in ("write_plain", "write_indexed"):
                    change(
                        dbs,
                        f"INSERT INTO {table} SELECT record_id + {n}, {COLUMNS} FROM players_random WHERE record_id <= {k}",
                    )
                    change(
                        dbs,
                        f"UPDATE {table} SET record_id = record_id + {2*n} WHERE record_id > {n}",
                    )
                    change(dbs, f"DELETE FROM {table} WHERE record_id > {2*n}")
                    test("Final row count: " + table, f"SELECT COUNT(*) FROM {table}")
            finally:
                sqlite.close()


if __name__ == "__main__":
    main()
