"""
Author: Zhantore

"""

import os
import sqlite3
import time

import duckdb

CSV = "data/fifa_world_cup_2026_player_performance.csv"
COPIES = 10

os.makedirs("demo_output", exist_ok=True)


def new_file(path):
    """Delete the file if it already exists, so every run starts fresh."""
    if os.path.exists(path):
        os.remove(path)
    return path


def size_mb(path):
    return os.path.getsize(path) / 1024 / 1024


def time_ms(con, sql, runs=5):
    """Average time of a query in milliseconds (after one warm-up run)."""
    con.execute(sql).fetchall()
    start = time.perf_counter()
    for _ in range(runs):
        con.execute(sql).fetchall()
    return (time.perf_counter() - start) / runs * 1000


for name, order in [("sorted", "match_date"), ("shuffled", "random()")]:
    con = duckdb.connect(new_file(f"demo_output/{name}.duckdb"))
    con.execute(
        f"CREATE TABLE players AS SELECT p.* FROM read_csv('{CSV}') p, range({COPIES}) ORDER BY {order}"
    ).fetchall()
    con.close()

lite = sqlite3.connect(new_file("demo_output/rows.db"))
lite.execute("ATTACH 'soccer_database.db' AS src")
lite.execute(
    f"CREATE TABLE players AS WITH RECURSIVE copies(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM copies WHERE n < {COPIES}) SELECT p.* FROM src.players p, copies"
)
lite.commit()

duck = duckdb.connect("demo_output/sorted.duckdb")
rows = duck.execute("SELECT count(*) FROM players").fetchall()[0][0]
print(f"Both databases hold the same {rows:,} rows")

# Storage layout
print("\n1. STORAGE LAYOUT")
duck.sql(
    "SELECT count(DISTINCT row_group_id) AS row_groups, count(DISTINCT column_name) AS columns FROM pragma_storage_info('players')"
).show()
print(
    "Inside row group 0, every column is stored in its own segment (first 8 columns):"
)
duck.sql(
    "SELECT column_name, segment_type, compression FROM pragma_storage_info('players') WHERE row_group_id = 0 AND segment_type <> 'VALIDITY' LIMIT 8"
).show()

# Compression
print("\n2. COMPRESSION")
print("Compression method DuckDB chose, and how many columns use it:")
duck.sql(
    "SELECT compression, count(DISTINCT column_name) AS columns FROM pragma_storage_info('players') WHERE segment_type <> 'VALIDITY' GROUP BY compression ORDER BY columns DESC"
).show()
duck.execute("COPY players TO 'demo_output/players.csv' (HEADER)").fetchall()
duck.close()
print("Size of the same data:")
print(f"  CSV file:          {size_mb('demo_output/players.csv'):6.1f} MB")
print(f"  DuckDB (columns):  {size_mb('demo_output/sorted.duckdb'):6.1f} MB")
print(f"  SQLite (rows):     {size_mb('demo_output/rows.db'):6.1f} MB")

# Data ordering
print("\n3. DATA ORDERING")
for name in ["sorted", "shuffled"]:
    con = duckdb.connect(f"demo_output/{name}.duckdb", read_only=True)
    print(
        f"{name}: {size_mb(f'demo_output/{name}.duckdb'):.1f} MB. Min/max of match_date stored for the first row groups:"
    )
    con.sql(
        "SELECT row_group_id, stats FROM pragma_storage_info('players') WHERE column_name = 'match_date' AND segment_type <> 'VALIDITY' QUALIFY row_number() OVER (PARTITION BY row_group_id ORDER BY segment_id) = 1 ORDER BY row_group_id LIMIT 3"
    ).show()
    con.close()

# Reading needed column
print("\n4. READING ONLY THE NEEDED COLUMN")
print(
    "Same query, SELECT avg(goals), on a 1-column table vs. the full 75-column table:"
)
duck = duckdb.connect("demo_output/sorted.duckdb")
duck.execute("CREATE TABLE goals_only AS SELECT goals FROM players").fetchall()
lite.execute("CREATE TABLE goals_only AS SELECT goals FROM players")
lite.commit()

for name, con in [("DuckDB", duck), ("SQLite", lite)]:
    narrow = time_ms(con, "SELECT avg(goals) FROM goals_only")
    wide = time_ms(con, "SELECT avg(goals) FROM players")
    print(
        f"  {name}: 1 column {narrow:6.1f} ms | 75 columns {wide:6.1f} ms | {wide / narrow:.1f}x slower"
    )

duck.close()
lite.close()
