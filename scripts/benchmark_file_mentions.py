"""Reproduce @file index/query timings: python -m scripts.benchmark_file_mentions."""
import argparse
import json
from pathlib import Path
from statistics import median
from time import perf_counter

from src.workspace_file_index import scan
from src.workspace_file_search import FileIndex


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=100_000)
    parser.add_argument("--root", type=Path, help="Also measure a real workspace scan without reading file contents")
    arguments = parser.parse_args()
    paths = [f"src/module_{number // 1000:03d}/feature_{number:06d}_service.py" for number in range(arguments.files)]
    start = perf_counter()
    index = FileIndex.build(paths)
    report = {"files": len(paths), "build_ms": round((perf_counter() - start) * 1000, 3), "queries": []}
    for query in ("", "s", "se", "service", "098765", "module_099/feature_099999", "missing_file"):
        times = []
        for _ in range(20):
            start = perf_counter()
            results = index.search(query, 30)
            times.append((perf_counter() - start) * 1000)
        report["queries"].append({"query": query, "median_ms": round(median(times), 3),
                                  "max_ms": round(max(times), 3), "results": len(results)})
    if arguments.root:
        start = perf_counter()
        snapshots, files, truncated = scan(arguments.root.resolve(), {})
        cold_ms = (perf_counter() - start) * 1000
        start = perf_counter()
        scan(arguments.root.resolve(), snapshots)
        report["workspace"] = {"files": len(files), "directories": len(snapshots), "truncated": truncated,
                               "scan_ms": round(cold_ms, 3), "unchanged_refresh_ms": round((perf_counter() - start) * 1000, 3)}
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
