from __future__ import annotations

import json
import statistics
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from orchestrator.graph import WorkGraphOrchestrator
from orchestrator.main import load_tasks_jsonl


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, int(len(sorted_vals) * pct))
    return sorted_vals[idx]


def main() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    tasks_path = repo_root / "benchmarks" / "tasks_50.jsonl"
    results_path = repo_root / "benchmarks" / "results" / "orchestrator.json"

    tasks = load_tasks_jsonl(tasks_path)
    iterations = 5

    par_durations: list[float] = []
    seq_durations: list[float] = []
    last_par = None
    last_seq = None

    for i in range(iterations):
        par = WorkGraphOrchestrator(max_workers=8).run(
            tasks, mode="parallel", run_id=f"bench-par-{i}"
        )
        par_durations.append(par.total_duration_ms)
        last_par = par

        seq = WorkGraphOrchestrator(max_workers=8).run(
            tasks, mode="sequential", run_id=f"bench-seq-{i}"
        )
        seq_durations.append(seq.total_duration_ms)
        last_seq = seq

    assert last_par is not None and last_seq is not None

    par_sorted = sorted(par_durations)
    seq_sorted = sorted(seq_durations)
    par_median = round(statistics.median(par_sorted), 2)
    seq_median = round(statistics.median(seq_sorted), 2)
    par_p95 = round(_percentile(par_sorted, 0.95), 2)
    seq_p95 = round(_percentile(seq_sorted, 0.95), 2)
    speedup = round(seq_median / par_median, 2) if par_median > 0 else 0.0

    report = {
        "timestamp": datetime.now(UTC).isoformat(),
        "total_tasks": last_par.total_tasks,
        "iterations": iterations,
        "parallel": {
            "passed_tasks": last_par.passed_tasks,
            "failed_tasks": last_par.failed_tasks,
            "rejected_tasks": last_par.rejected_tasks,
            "collisions": len(last_par.collisions),
            "compaction_events": last_par.compaction_events,
            "median_ms": par_median,
            "p95_ms": par_p95,
            "samples_ms": par_durations,
        },
        "sequential": {
            "passed_tasks": last_seq.passed_tasks,
            "failed_tasks": last_seq.failed_tasks,
            "rejected_tasks": last_seq.rejected_tasks,
            "collisions": len(last_seq.collisions),
            "compaction_events": last_seq.compaction_events,
            "median_ms": seq_median,
            "p95_ms": seq_p95,
            "samples_ms": seq_durations,
        },
        "speedup_x": speedup,
    }

    results_path.parent.mkdir(parents=True, exist_ok=True)
    results_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
