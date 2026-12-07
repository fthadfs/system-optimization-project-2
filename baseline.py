import argparse
import csv
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from statistics import median
from time import perf_counter
# SQL定义：定义 ratings 表、插入语句和历史查询。查询按评分时间从新到旧排序，时间相同就按电影 ID 排，取前 20 条。
SCHEMA = """
CREATE TABLE ratings (
    user_id INTEGER NOT NULL,
    movie_id INTEGER NOT NULL,
    rating INTEGER NOT NULL,
    rated_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, movie_id)
)
"""
INSERT_RATING = "INSERT INTO ratings VALUES (?, ?, ?, ?)"
CREATE_RECENT_INDEX = """
CREATE INDEX idx_ratings_user_recent
ON ratings (user_id, rated_at DESC, movie_id DESC, rating)
"""
RECENT_RATINGS = """
SELECT movie_id, rating, rated_at
FROM ratings
WHERE user_id = ?
ORDER BY rated_at DESC, movie_id DESC
LIMIT 20
"""

def benchmark_all_users(db):
    users = db.execute("SELECT DISTINCT user_id FROM ratings ORDER BY user_id").fetchall()
    elapsed_ms = []
    # 第一轮预热，后五轮记录耗时。
    for _ in range(6):
        started = perf_counter()
        results = [db.execute(RECENT_RATINGS, user).fetchall() for user in users]
        elapsed_ms.append((perf_counter() - started) * 1000)

    # 在计时结束后为按顺序返回的结果计算校验值。
    payload = json.dumps(list(zip(users, results)), separators=(",", ":")).encode("utf-8")
    checksum = hashlib.sha256(payload).hexdigest()
    return len(users), sum(map(len, results)), elapsed_ms[1:], checksum


# 读取参数和数据：argparse 接收输入文件、数据库路径和用户 ID。`csv.reader` 按 Tab 拆开 u.data 的四列，再把它们转成整数。
def main():
    parser = argparse.ArgumentParser(description="Import MovieLens 100K and run the baseline query.")
    parser.add_argument("ratings_file", type=Path, help="Path to the extracted u.data file.")
    parser.add_argument("--db", type=Path, help="Output path for a new SQLite database.")
    parser.add_argument("--user", type=int, default=196, help="User ID for the recent-ratings query.")
    parser.add_argument("--batch", action="store_true", help="Use executemany for inserts.")# 逐条写入or批量写入的开关（没加开关用逐条写入，加上开关用批量插入）
    parser.add_argument("--index", action="store_true", help="Build the recent-ratings covering index.")# 是否使用索引
    parser.add_argument("--all-users", action="store_true", help="Benchmark the recent-ratings query for all users.")# 让 943 个用户各查一次最近 20 条评分
    args = parser.parse_args()

    database = args.db or Path(__file__).resolve().parent / "data" / "baseline.sqlite3"
    with args.ratings_file.open(encoding="ascii", newline="") as source:
        ratings = [tuple(map(int, row)) for row in csv.reader(source, delimiter="\t")]
    # 建库和导入 ：sqlite3 创建数据库和表，然后在同一个事务里逐条插入。`perf_counter` 记录写入和提交耗时，读文本的时间在这段计时之外。
    database.parent.mkdir(parents=True, exist_ok=True)
    try:
        database.touch(exist_ok=False)
    except FileExistsError:
        parser.error(f"{database} already exists. Use --db with a new filename.")
    try:
        with closing(sqlite3.connect(database)) as db:
            db.execute(SCHEMA)

            started = perf_counter()
            with db:
                if args.batch:
                    db.executemany(INSERT_RATING,ratings) #批量插入
                else:
                    for row in ratings:
                        db.execute(INSERT_RATING, row)    #逐条写入
            import_ms = (perf_counter() - started) * 1000
            # 导入结束后建索引，单独记录建索引和提交的时间。
            if args.index:
                started = perf_counter()
                with db:
                    db.execute("BEGIN")
                    db.execute(CREATE_RECENT_INDEX) # 括号里是建索引的SQL语句
                index_ms = (perf_counter() - started) * 1000

            # 查询和输出：默认测一个用户，正式查询实验测全部用户。
            parameters = (args.user,)
            if args.all_users:
                user_count, result_count, round_times, checksum = benchmark_all_users(db)
            else:
                started = perf_counter()
                recent = db.execute(RECENT_RATINGS, parameters).fetchall()
                query_ms = (perf_counter() - started) * 1000

            count = db.execute("SELECT COUNT(*) FROM ratings").fetchone()[0]
            plan = db.execute("EXPLAIN QUERY PLAN " + RECENT_RATINGS, parameters).fetchall() #“EXPLAIN QUERY PLAN”是SQLite提供的一条SQL命令，用于查看查询计划，查询使用了哪条索引
    except (OSError, sqlite3.Error):
        database.unlink(missing_ok=True)
        raise

    print(f"SQLite version: {sqlite3.sqlite_version}")
    print(f"Database: {database}")
    print(f"Imported {count:,} rows in {import_ms:.2f} ms (parse time excluded).")
    if args.index:
        print(f"Built index in {index_ms:.2f} ms.")
    if args.all_users:
        print(f"Each round: {user_count} user queries, {result_count} rows.")
        print("Query round times (ms):", ", ".join(f"{elapsed:.2f}" for elapsed in round_times))
        print(f"Median query round: {median(round_times):.2f} ms.") # 五轮查询耗时的中位数（中位数代表一次典型耗时）
        print(f"Query result SHA-256: {checksum}")# 两组校验值一致，说明两种查询方式返回了相同的记录和顺序
    else:
        print(f"User {args.user}: {len(recent)} rows in {query_ms:.3f} ms.")
        print("Latest row (movie_id, rating, rated_at):", recent[0] if recent else None)
    for _, _, _, detail in plan:
        print(f"Query plan: {detail}")


if __name__ == "__main__":
    main()

