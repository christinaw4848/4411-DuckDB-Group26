#
import argparse
import random
import sqlite3
import statistics
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import duckdb

BASE = Path(__file__).resolve().parent
SCHEMA = '''(record_id BIGINT, player_id VARCHAR, player_name VARCHAR,team VARCHAR, age INTEGER, market_value_eur DOUBLE, goals INTEGER)'''
COLUMNS = 'player_id, player_name, team, age, market_value_eur, goals'


def timed_query(db, query, runs):
    #run once to retrieve results to verify they are the same across both dbms
    expected = db.execute(query).fetchall()
    times = []
    for _ in range(runs):
        start = time.perf_counter()
        db.execute(query).fetchall()
        #elapsed time in seconds
        times.append((time.perf_counter() - start) * 1000)
    #median used because it's less affected by outliers
    return statistics.median(times), expected

def plan(db, engine, query):
    if engine == 'DuckDB':
        return '\n'.join(str(row[-1]) for row in db.execute('EXPLAIN ANALYZE '+query).fetchall())
    return '\n'.join(str(row[-1]) for row in db.execute('EXPLAIN QUERY PLAN '+query).fetchall())

#measures difference in time between 2 systems to retrieve from database
def compare(dbs, title, query, runs, plans):
    print('\n' + title + '\n' + query)
    results = []
    for engine, db in dbs.items():
        ms, rows = timed_query(db, query, runs)
        results.append(rows)
        print(f'{engine:8} {ms:10.4f} ms | result: {rows[:1]}')
        if plans:
            print(plan(db, engine, query))
    if results[0] != results[1]:
        raise RuntimeError('Query results differ')
    
#change database and measure time to do so
def change(dbs, sql):
    for engine, db in dbs.items():
        start = time.perf_counter()
        db.execute(sql)
        db.commit()
        print(f'{engine:8} {(time.perf_counter()-start)*1000:10.2f} ms | {sql}')

#create identical tables
def load(dbs, table, rows):
    for engine, db in dbs.items():
        db.execute(f'CREATE TABLE {table} {SCHEMA}')
        if engine == 'DuckDB':
            import csv
            import tempfile
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'rows.csv'
                with path.open('w', newline='', encoding='utf-8') as f:
                    csv.writer(f).writerows(rows)
                db.execute(f'COPY {table} FROM ? (HEADER false, NULLSTR \'\')', [str(path)])
        else:
            db.executemany(f'INSERT INTO {table} VALUES (?,?,?,?,?,?,?)', rows)
        db.commit()

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=BASE / 'soccer_database.duckdb')
    parser.add_argument('--scale', type=int, default=20)
    parser.add_argument('--runs', type=int, default=10)
    parser.add_argument('--no-plans', action='store_true')
    args = parser.parse_args()
    if args.scale < 1 or args.runs < 1:
        parser.error('scale and runs must be positive')
    with duckdb.connect(str(args.source), read_only=True) as source:
        original = source.execute(f'SELECT {COLUMNS} FROM players ORDER BY player_id, match_id').fetchall()
    if not original:
        raise ValueError('players table is empty')
    rows = [(i+1, *r) for i, r in enumerate(original * args.scale)]
    random.Random(42).shuffle(rows)
    sorted_rows = sorted(rows, key=lambda r: (r[5] is None, r[5] or 0, r[0]))
    print(f'DuckDB {duckdb.__version__}; SQLite {sqlite3.sqlite_version}; {len(rows):,} rows per table')
    print('Median warm-query latency; milliseconds; temporary on-disk databases')
    with TemporaryDirectory() as folder:
        with duckdb.connect(str(Path(folder)/'bench.duckdb')) as duck:
            sqlite = sqlite3.connect(Path(folder)/'bench.db')
            try:
                duck.execute('SET threads = 1')
                sqlite.execute('PRAGMA automatic_index = OFF')
                dbs = {'DuckDB': duck, 'SQLite': sqlite}
                load(dbs, 'players_random', rows)
                load(dbs, 'players_sorted', sorted_rows)
                for db in dbs.values():
                    db.execute('ANALYZE')
                #wrapper function for convenience
                def test(title, sql):
                    compare(dbs, title, sql, args.runs, not args.no_plans)
                print('\n=== 1. Min-max: physical ordering, no explicit indexes ===')
                ranges = [(1000000, 2000000), (1000000, 10000000), (1000000, 100000000)]
                for low, high in ranges:
                    for table in ('players_random', 'players_sorted'):
                        test(f'{table}: {low:,} to {high:,}', f'SELECT COUNT(*) FROM {table} WHERE market_value_eur BETWEEN {low} AND {high}')
                print('\n=== 2. Range indexes ===')
                change(dbs, 'CREATE INDEX idx_value ON players_random(market_value_eur)')
                for low, high in ranges:
                    test('Indexed range', f'SELECT COUNT(*) FROM players_random WHERE market_value_eur BETWEEN {low} AND {high}')
                change(dbs, 'DROP INDEX idx_value')
                print('\n=== 3. ART vs B-tree point lookup ===')
                point = f'SELECT player_name, goals FROM players_random WHERE record_id = {len(rows)//2 or 1}'
                test('Without index', point)
                change(dbs, 'CREATE INDEX idx_record ON players_random(record_id)')
                test('With index', point)
                change(dbs, 'DROP INDEX idx_record')
                player = str(original[0][0]).replace("'", "''")
                selective = f"SELECT COUNT(*) FROM players_random WHERE player_id = '{player}'"
                broad = "SELECT COUNT(*) FROM players_random WHERE team = 'Spain'"
                for col, sql in [('player_id', selective), ('team', broad)]:
                    test(f'{col}: without index', sql)
                    change(dbs, f'CREATE INDEX idx_selectivity ON players_random({col})')
                    test(f'{col}: with index', sql)
                    change(dbs, 'DROP INDEX idx_selectivity')
                print('\n=== 4. Composite index ===')
                composite = "SELECT COUNT(*) FROM players_random WHERE team = 'Spain' AND age BETWEEN 25 AND 28"
                test('Without index', composite)
                change(dbs, 'CREATE INDEX idx_composite ON players_random(team, age)')
                test('With composite index', composite)
                change(dbs, 'DROP INDEX idx_composite')
                print('\n=== 5. Expression index ===')
                expression = "SELECT COUNT(*) FROM players_random WHERE lower(player_id) = '" + player.lower() + "'"
                test('Without index', expression)
                change(dbs, 'CREATE INDEX idx_expression ON players_random(lower(player_id))')
                test('With expression index', expression)
                change(dbs, 'DROP INDEX idx_expression')
                print('\n=== 6. Bulk insertion, with and without index ===')
                for db in dbs.values():
                    db.execute(f'CREATE TABLE insert_source {SCHEMA}')
                    db.execute('INSERT INTO insert_source SELECT record_id + ' + str(len(rows)) + ', ' + COLUMNS + ' FROM players_random WHERE record_id <= 10000')
                    for table in ('insert_plain', 'insert_indexed'):
                        db.execute(f'CREATE TABLE {table} AS SELECT * FROM players_random')
                    db.execute('CREATE INDEX idx_insert ON insert_indexed(record_id)')
                    db.commit()
                for table in ('insert_plain', 'insert_indexed'):
                    change(dbs, f'INSERT INTO {table} SELECT * FROM insert_source')
            finally:
                sqlite.close()


if __name__ == '__main__':
    main()
