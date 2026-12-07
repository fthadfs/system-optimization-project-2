"""One-command reproduction of the three formal experiment series."""

import csv
import hashlib
import os
import platform
import re
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from statistics import mean, median


ROOT = Path(__file__).resolve().parent
DATA_HASH = "06416e597f82b7342361e41163890c81036900f418ad91315590814211dca490"
RESULT_HASH = "4d5098317ada0158eb4e7a33782ce1a413f0ffa689af4fdbe3e77b2cb5375c2c"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def read_number(pattern, text):
    match = re.search(pattern, text, re.MULTILINE)
    require(match is not None, f"Missing measurement: {pattern}")
    return float(match.group(1))


def check_plan(text, indexed):
    covering = "USING COVERING INDEX idx_ratings_user_recent" in text
    primary = "USING INDEX sqlite_autoindex_ratings_1" in text
    sorting = "USE TEMP B-TREE FOR ORDER BY" in text
    require((covering and not sorting) if indexed else (primary and sorting and not covering),
            "Unexpected query plan")


def run_experiments(output, ratings, journal):
    # 每次都用当前Python解释器调用原有的实验脚本，保存完整输出。
    def note(message):
        print(message, flush=True)
        journal.write(message + "\n")
        journal.flush()

    def run(script, arguments, log_path):
        command = [sys.executable, str(ROOT / script), *map(str, arguments)]
        note(f"RUN {subprocess.list2cmdline(command)}")
        result = subprocess.run(command, cwd=ROOT, capture_output=True,
                                encoding="utf-8", errors="strict",
                                env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        log_path.write_text(result.stdout + result.stderr, encoding="utf-8")
        require(result.returncode == 0, f"Script failed: {log_path}")
        note(f"OK  {log_path.relative_to(output)}")
        return result.stdout

    def baseline(folder, name, flags):
        log_path = folder / f"{name}.txt"
        result = run("baseline.py", [ratings, "--db", folder / f"{name}.sqlite3", *flags], log_path)
        require(re.search(r"^Imported 100,000 rows in ", result, re.MULTILINE),
                f"Unexpected import count: {log_path}")
        return result

    # 实验一：10对写入对照，奇数编号逐条先运行，偶数编号批量先运行。
    writes = output / "write"
    writes.mkdir()
    write_times = {"row": [], "batch": []}
    for pair in range(1, 11):
        order = ("row", "batch") if pair % 2 else ("batch", "row")
        for mode in order:
            flags = ["--batch"] if mode == "batch" else []
            result = baseline(writes, f"write-{mode}-{pair:02d}", flags)
            write_times[mode].append(read_number(r"^Imported 100,000 rows in ([\d.]+) ms", result))

    # 调用独立验证脚本，逐条比较20个数据库与原始文件。
    verification = run("verify_write.py", [ratings, "--db-dir", writes, "--pairs", 10],
                       writes / "verification.txt")
    require("All 20 databases match the 100000 source records." in verification,
            "Write verification did not confirm all 20 databases")

    # 实验二：4对整轮查询，前2对批量写入，后2对逐条写入。
    queries = output / "query"
    queries.mkdir()
    query_summary = []
    for pair in range(1, 5):
        order = (False, True) if pair % 2 else (True, False)
        times = {}
        for indexed in order:
            mode = "with-index" if indexed else "no-index"
            name = f"query-{mode}-{pair:02d}"
            flags = (["--batch"] if pair <= 2 else []) + ["--all-users"] + (["--index"] if indexed else [])
            result = baseline(queries, name, flags)
            require("Each round: 943 user queries, 18860 rows." in result, f"Wrong workload: {name}")
            require(f"Query result SHA-256: {RESULT_HASH}" in result, f"Wrong query result: {name}")
            check_plan(result, indexed)
            rounds = re.search(r"^Query round times \(ms\): (.+)$", result, re.MULTILINE)
            require(rounds is not None, f"Missing query rounds: {name}")
            samples = [float(val) for val in rounds.group(1).split(",")]
            require(len(samples) == 5, f"Wrong number of timed rounds: {name}")
            times[indexed] = read_number(r"^Median query round: ([\d.]+) ms", result)
            require(abs(median(samples) - times[indexed]) < 0.011, f"Wrong median: {name}")
            if indexed:
                build = read_number(r"^Built index in ([\d.]+) ms", result)
        primary = times[False]
        indexed = times[True]
        primary_bytes = (queries / f"query-no-index-{pair:02d}.sqlite3").stat().st_size
        indexed_bytes = (queries / f"query-with-index-{pair:02d}.sqlite3").stat().st_size
        query_summary.append((pair, "batch" if pair <= 2 else "row", primary, indexed, build,
                              primary_bytes, indexed_bytes))

    # 实验三：10对累计耗时对照，每组5轮，每轮943条请求，不额外预热。
    cumulative = output / "cumulative"
    cumulative.mkdir()
    cumulative_summary = []
    expected_users = None
    for pair in range(1, 11):
        folder = cumulative / f"{pair:02d}"
        flags = ["--index-first"] if pair % 2 == 0 else []
        run("benchmark_cumulative.py", [ratings, "--output-dir", folder, "--passes", 5, *flags],
            cumulative / f"pair-{pair:02d}.log")
        result = (folder / "summary.txt").read_text(encoding="utf-8")
        order = "with-index -> primary-only" if flags else "primary-only -> with-index"
        for line in (f"Group order: {order}", "Ratings: 100000", "Unique user requests per group: 943",
                     "Total requests per group: 4715", "Passes over all users: 5", "User order seed: 42",
                     "Warm-up queries: 0", "Query results match: yes (94300 rows in order)"):
            require(line in result.splitlines(), f"Unexpected cumulative setting/result: {folder}: {line}")
        check_plan("\n".join(line for line in result.splitlines() if line.startswith("primary-only plan:")), False)
        check_plan("\n".join(line for line in result.splitlines() if line.startswith("with-index plan:")), True)
        with (folder / "requests.csv").open(encoding="utf-8", newline="") as source:
            rows = list(csv.DictReader(source))
        require(len(rows) == 4715, f"Wrong request count: {folder}")
        require(all(int(row["request"]) == i and int(row["rows"]) == 20
                    for i, row in enumerate(rows, 1)), f"Invalid request record: {folder}")
        users = [row["user_id"] for row in rows]
        require(all(len(set(users[i:i+943])) == 943 for i in range(0, 4715, 943)),
                f"Wrong users per round: {folder}")
        if expected_users is None:
            expected_users = users
        require(users == expected_users, f"Request sequences differ: {folder}")
        build_ns = int(read_number(r"^Index build and commit \(ns\): (\d+)$", result))
        last = rows[-1]
        savings = [int(row["saved_total_ns"]) for row in rows]
        last_not_faster = max((i for i, value in enumerate(savings, 1) if value <= 0), default=0)
        sustained = str(last_not_faster + 1) if last_not_faster < len(savings) else "none"
        require(f"Indexed faster from this request count through the last measured count: {sustained}" in result,
                f"Wrong sustained lead: {folder}")
        cumulative_summary.append((pair, order, build_ns / 1e6, int(last["primary_total_ns"]) / 1e6,
                                   int(last["indexed_total_ns"]) / 1e6, savings[-1] / 1e6,
                                   savings[942] / 1e6, sustained))

    # 汇总来自本次新生成的日志，不要求新测量值与原报告数值完全相同。
    lines = ["All experiment configurations and correctness checks passed.", "", "1. Write (ms)"]
    lines.append("Pair | Row | Batch")
    for i, (row, batch) in enumerate(zip(write_times["row"], write_times["batch"]), 1):
        lines.append(f"{i:02d} | {row:.2f} | {batch:.2f}")
    row_median, batch_median = median(write_times["row"]), median(write_times["batch"])
    lines.extend([f"Median: row={row_median:.3f}, batch={batch_median:.3f}",
                  f"Mean: row={mean(write_times['row']):.2f}, batch={mean(write_times['batch']):.2f}",
                  f"Median time reduction: {100*(1-batch_median/row_median):.2f}%", "",
                  "2. All-user query (ms)",
                  "Pair | Import | Primary | Indexed | Build | Query reduction (%) | Primary bytes | Indexed bytes | Added bytes"])
    for pair, mode, primary, indexed, build, primary_bytes, indexed_bytes in query_summary:
        lines.append(f"{pair:02d} | {mode} | {primary:.2f} | {indexed:.2f} | {build:.2f} | {100*(1-indexed/primary):.2f}"
                     f" | {primary_bytes} | {indexed_bytes} | {indexed_bytes-primary_bytes}")
    lines.extend(["", "3. Cumulative query (ms)",
                  "Pair | Order | Build | Primary total | Indexed total incl. build | Saved at 4715 | Saved at 943 | Sustained lead"])
    for pair, order, build, primary, indexed, saved, saved_943, sustained in cumulative_summary:
        lines.append(f"{pair:02d} | {order} | {build:.6f} | {primary:.6f} | {indexed:.6f} | {saved:.6f} | {saved_943:.6f} | {sustained}")
    lines.append(f"Median time saved at 4715 requests: {median(row[5] for row in cumulative_summary):.6f} ms")
    for order in ("primary-only -> with-index", "with-index -> primary-only"):
        lines.append(f"Median time saved at 4715 requests ({order}): "
                     f"{median(row[5] for row in cumulative_summary if row[1] == order):.6f} ms")
    lines.append(f"Indexed wins at 943 requests: {sum(row[6] > 0 for row in cumulative_summary)}/10")
    lines.append(f"Indexed wins at 4715 requests: {sum(row[5] > 0 for row in cumulative_summary)}/10")
    (output / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    note("PASS: all 24 experiment pairs completed and correctness checks passed.")


def main():
    ratings = ROOT / "data" / "u.data"
    require(ratings.is_file(), f"Dataset not found: {ratings}")
    require(hashlib.sha256(ratings.read_bytes()).hexdigest() == DATA_HASH, "u.data SHA-256 mismatch")
    for script in ("baseline.py", "benchmark_cumulative.py", "verify_write.py"):
        require((ROOT / script).is_file(), f"Missing required script: {script}")
    # 每次创建独立的带时间戳目录，避免覆盖任何正式数据或之前的复现记录。
    output = ROOT / "data" / ("auto-repro-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    output.mkdir(exist_ok=False)
    print(f"Output: {output}", flush=True)
    with (output / "execution.log").open("w", encoding="utf-8") as journal:
        journal.write(f"Python: {platform.python_version()}\nSQLite: {sqlite3.sqlite_version}\n"
                      f"Platform: {platform.platform()}\nInterpreter: {sys.executable}\n"
                      f"Dataset SHA-256: {DATA_HASH}\nOutput: {output}\n")
        for script in ("run_all.py", "baseline.py", "benchmark_cumulative.py", "verify_write.py"):
            journal.write(f"{script} SHA-256: {hashlib.sha256((ROOT / script).read_bytes()).hexdigest()}\n")
        journal.flush()
        try:
            run_experiments(output, ratings, journal)
        except Exception as error:
            journal.write(f"FAIL: {error}\n")
            raise
    print(f"Summary: {output / 'summary.txt'}", flush=True)


if __name__ == "__main__":
    main()
