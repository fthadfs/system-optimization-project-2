import argparse
import csv
import platform
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from itertools import accumulate
from pathlib import Path
from random import Random
from time import perf_counter_ns

from baseline import CREATE_RECENT_INDEX, INSERT_RATING, RECENT_RATINGS, SCHEMA


ORDER_SEED = 42


@dataclass
class Measurement:
    build_ns: int
    query_times_ns: list[int]
    results: list[list[tuple[int, int, int]]]
    plan: list[str]
'''
用两个新数据库分别计时。
有索引组和无索引组各导入一次数据。
有索引组建1次复合索引，记录从开始构建到事务提交的时间。
随后两组逐个传入用户ID，计时包含execute()执行SQL和fetchall()取回结果。
第1轮也计时，全程没有额外预热。
跑完后，脚本逐条核对两组返回的结果及顺序。
'''
def measure(db_path, ratings, requests, build_index):
    with closing(sqlite3.connect(db_path)) as db:
        db.execute(SCHEMA)
        with db:
            db.executemany(INSERT_RATING, ratings)

        build_ns = 0
        if build_index:
            started = perf_counter_ns()
            with db:
                db.execute("BEGIN")
                db.execute(CREATE_RECENT_INDEX)
            build_ns = perf_counter_ns() - started

        query_times_ns = []
        results = []
        for user in requests:
            parameters = (user,)
            started = perf_counter_ns()
            rows = db.execute(RECENT_RATINGS, parameters).fetchall()
            elapsed_ns = perf_counter_ns() - started
            query_times_ns.append(elapsed_ns)
            results.append(rows)

        # Read the query plan after timing so it cannot prepare the first query.
        plan = db.execute("EXPLAIN QUERY PLAN " + RECENT_RATINGS, (requests[0],)).fetchall()
        return Measurement(build_ns, query_times_ns, results, [row[3] for row in plan])


def main():
    parser = argparse.ArgumentParser(description="Compare cumulative recent-ratings query costs.")
    parser.add_argument("ratings_file", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True, help="Must be a new directory.")
    parser.add_argument("--index-first", action="store_true", help="Reverse the group order.")
    parser.add_argument("--passes", type=int, default=1, help="Number of shuffled passes over all users.")
    args = parser.parse_args()
    if args.passes < 1:
        parser.error("--passes must be at least 1.")

    with args.ratings_file.open(encoding="ascii", newline="") as source:
        ratings = [tuple(map(int, row)) for row in csv.reader(source, delimiter="\t")]
    if not ratings:
        parser.error("The ratings file is empty.")
    # Derive the request list from the input to avoid reading database pages before timing.
    users = sorted({row[0] for row in ratings})# 生成请求序列。脚本从评分数据里提取943个不同的用户ID
    generator = Random(ORDER_SEED)# 只创建一次，循环5次
    requests = []
    for _ in range(args.passes):
        generator.shuffle(users)# shuffle()打乱用户列表
        requests.extend(users)# extend()把这一轮的943个ID接到请求序列后面。最终得到4715条请求，有无索引组都用这份序。
    try:
        args.output_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        parser.error("Choose a new --output-dir to preserve existing results.")

    order = ("with-index", "primary-only") if args.index_first else ("primary-only", "with-index")
    measurements = {}
    for group in order:
        measurements[group] = measure(
            args.output_dir / f"{group}.sqlite3",
            ratings,
            requests,
            build_index=group == "with-index",
        )
    primary = measurements["primary-only"]
    indexed = measurements["with-index"]
    if primary.results != indexed.results:   # 脚本逐条核对两组返回的结果及顺序。
        raise RuntimeError("Query results differ between groups.")

    primary_totals = list(accumulate(primary.query_times_ns))# accumulate()依次求前1条、前2条……前4715条查询的耗时之和。复合索引组在每个累计值上加同一笔建索引耗时。
    indexed_totals = [indexed.build_ns + total for total in accumulate(indexed.query_times_ns)]
    savings = [before - after for before, after in zip(primary_totals, indexed_totals)]# 两组总耗时相减得到saved_total_ns，正数表示复合索引组总耗时更短。
    csv_path = args.output_dir / "requests.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow([
            "request", "user_id", "rows", "primary_query_ns", "indexed_query_ns",
            "primary_total_ns", "indexed_total_ns", "saved_total_ns",
        ])
        for i, user in enumerate(requests):
            writer.writerow([
                i + 1, user, len(primary.results[i]), primary.query_times_ns[i],
                indexed.query_times_ns[i], primary_totals[i], indexed_totals[i], savings[i],
            ])

    first_faster = next((i for i, saved in enumerate(savings, 1) if saved > 0), None)# 脚本分别记录首次领先的位置，以及从哪里起一直领先到测量结束。
    last_not_faster = max((i for i, saved in enumerate(savings, 1) if saved <= 0), default=0)
    faster_through_end = last_not_faster + 1 if last_not_faster < len(requests) else None
    summary = [
        f"Python: {platform.python_version()}",
        f"SQLite: {sqlite3.sqlite_version}",
        f"Group order: {' -> '.join(order)}",
        f"Ratings: {len(ratings)}",
        f"Unique user requests per group: {len(users)}",
        f"Total requests per group: {len(requests)}",
        f"Passes over all users: {args.passes}",
        f"User order seed: {ORDER_SEED}",
        "Import: executemany in one transaction for each group.",
        "Warm-up queries: 0",
        f"Index build and commit: {indexed.build_ns / 1_000_000:.6f} ms",
        f"Index build and commit (ns): {indexed.build_ns}",
        f"Query results match: yes ({sum(map(len, primary.results))} rows in order)",
        f"First indexed win including build: {first_faster or 'none'}",
        f"Indexed faster from this request count through the last measured count: "
        f"{faster_through_end or 'none'}",
        "Requests | Primary only (ms) | Build + indexed queries (ms) | Saved (ms)",
    ]
    completed_passes = range(len(users), len(requests) + 1, len(users))
    for count in sorted({1, 6, 100, *completed_passes}):
        if count <= len(requests):
            i = count - 1
            summary.append(
                f"{count:>8} | {primary_totals[i] / 1_000_000:>17.6f} | "
                f"{indexed_totals[i] / 1_000_000:>28.6f} | {savings[i] / 1_000_000:>10.6f}"
            )
    for group in order:
        summary.extend(f"{group} plan: {step}" for step in measurements[group].plan)
    summary.append(f"Per-request measurements: {csv_path}")

    output = "\n".join(summary)
    (args.output_dir / "summary.txt").write_text(output + "\n", encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
