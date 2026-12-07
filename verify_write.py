import argparse
import csv
import sqlite3
from contextlib import closing
from pathlib import Path


SELECT_RATINGS = """
SELECT user_id, movie_id, rating, rated_at
FROM ratings
ORDER BY user_id, movie_id
"""


def read_source(path):
    with path.open(encoding="ascii", newline="") as source:
        ratings = [tuple(map(int, row)) for row in csv.reader(source, delimiter="\t")]
    if not ratings:
        raise ValueError("The ratings file is empty.")
    # 排序后可在相同位置逐条比较四个字段。
    return sorted(ratings)


def verify_database(path, expected):
    # 只读打开已有数据库，避免修改实验数据或意外创建空库。
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        actual = db.execute(SELECT_RATINGS).fetchall()

    if actual != expected:
        raise RuntimeError(
            f"{path.name}: rating contents differ from the source "
            f"({len(actual)} database rows, {len(expected)} source rows)."
        )
    print(f"PASS {path.name}: {len(actual)} rows match u.data")


def main():
    parser = argparse.ArgumentParser(description="Verify write benchmark databases against the rating file.")
    parser.add_argument("ratings_file", type=Path, help="Path to the original u.data file.")
    parser.add_argument("--db-dir", type=Path, required=True, help="Directory containing the write-row and write-batch databases.")
    parser.add_argument("--pairs", type=int, default=10, help="Number of paired write experiments (default: 10).")
    args = parser.parse_args()
    if args.pairs < 1:
        parser.error("--pairs must be at least 1.")

    expected = read_source(args.ratings_file)
    for pair in range(1, args.pairs + 1):
        verify_database(args.db_dir / f"write-row-{pair:02}.sqlite3", expected)
        verify_database(args.db_dir / f"write-batch-{pair:02}.sqlite3", expected)

    print(f"All {2 * args.pairs} databases match the {len(expected)} source records.")


if __name__ == "__main__":
    main()

