from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from orchestrator.contracts import ArtifactRef, HandoffMessage, TaskRequest, TaskResult
from orchestrator.graph import WorkGraphOrchestrator, default_local_executor


class TypeScriptRuntimeClient:
    """Stdio JSON-RPC client for runtime/src/dockerRunner.ts."""

    def __init__(self, repo_root: Path | None = None) -> None:
        self.repo_root = repo_root or Path(__file__).resolve().parent.parent
        self.runner_path = self.repo_root / "runtime" / "src" / "dockerRunner.ts"
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None

    def _ensure_started(self) -> subprocess.Popen[str]:
        if self._proc is None or self._proc.poll() is not None:
            self._proc = subprocess.Popen(
                ["node", "--experimental-strip-types", str(self.runner_path)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
        return self._proc

    def execute(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            proc = self._ensure_started()
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            if not line:
                err = proc.stderr.read() if proc.stderr else "EOF from runtime"
                raise RuntimeError(f"TypeScript runtime closed unexpectedly: {err}")
            return dict(json.loads(line))

    def close(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                if self._proc.stdin:
                    self._proc.stdin.close()
                self._proc.wait(timeout=3)
            self._proc = None

    def __enter__(self) -> TypeScriptRuntimeClient:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


def make_docker_executor(client: TypeScriptRuntimeClient):
    """Return a SandboxExecutor that runs task.sandbox_code via the TS Docker runtime."""

    def _exec(task: TaskRequest, handoffs: list[HandoffMessage]) -> TaskResult:
        if not task.sandbox_code:
            return default_local_executor(task, handoffs)

        t0 = time.perf_counter()
        res = client.execute(
            {
                "taskId": task.task_id,
                "code": task.sandbox_code,
                "env": {"A2A_TASK_ID": task.task_id, "A2A_SCOPE_ID": task.scope_id},
            }
        )
        duration_ms = float(res.get("durationMs") or (time.perf_counter() - t0) * 1000.0)
        ok = bool(res.get("ok"))
        stdout = str(res.get("stdout", ""))
        stderr = str(res.get("stderr", ""))

        output = {
            "task_id": task.task_id,
            "stdout": stdout.strip(),
            "handoff_count": len(handoffs),
        }
        digest = hashlib.sha256(stdout.encode()).hexdigest()
        artifact = ArtifactRef(
            artifact_id=f"art-{task.task_id}",
            uri_or_key=f"docker://{task.scope_id}/{task.agent_id}/{task.task_id}",
            sha256=digest,
            size_bytes=len(stdout.encode()),
            produced_by=task.agent_id,
        )

        return TaskResult(
            task_id=task.task_id,
            run_id=task.run_id,
            parent_task_id=task.parent_task_id,
            scope_id=task.scope_id,
            idempotency_key=task.idempotency_key,
            agent_id=task.agent_id,
            status="succeeded" if ok else "failed",
            output=output,
            written_keys={k: stdout.strip() for k in task.target_keys} if ok else {},
            artifacts=[artifact] if ok else [],
            citations=[f"docker:{task.task_id}"] if ok else [],
            duration_ms=round(duration_ms, 3),
            error=None if ok else (res.get("blockReason") or stderr or "Sandbox execution failed"),
        )

    return _exec


def load_tasks_jsonl(path: Path) -> list[TaskRequest]:
    tasks: list[TaskRequest] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        tasks.append(TaskRequest.model_validate_json(line))
    return tasks


def main() -> None:
    parser = argparse.ArgumentParser(description="Run A2A work-graph orchestrator")
    parser.add_argument(
        "--tasks-file", type=Path, required=True, help="Path to JSONL of TaskRequest"
    )
    parser.add_argument("--mode", choices=["parallel", "sequential"], default="parallel")
    parser.add_argument(
        "--use-docker", action="store_true", help="Execute sandbox_code via TS Docker runtime"
    )
    args = parser.parse_args()

    tasks = load_tasks_jsonl(args.tasks_file)

    if args.use_docker:
        with TypeScriptRuntimeClient() as client:
            orchestrator = WorkGraphOrchestrator(executor=make_docker_executor(client))
            summary = orchestrator.run(tasks, mode=args.mode)
    else:
        orchestrator = WorkGraphOrchestrator()
        summary = orchestrator.run(tasks, mode=args.mode)

    print(
        json.dumps(
            {
                "run_id": summary.run_id,
                "mode": summary.mode,
                "total_tasks": summary.total_tasks,
                "passed_tasks": summary.passed_tasks,
                "failed_tasks": summary.failed_tasks,
                "rejected_tasks": summary.rejected_tasks,
                "collisions": len(summary.collisions),
                "compaction_events": summary.compaction_events,
                "total_duration_ms": summary.total_duration_ms,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
