from __future__ import annotations

import hashlib
import json
import time
from collections import defaultdict, deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph

from orchestrator.contracts import ArtifactRef, HandoffMessage, TaskRequest, TaskResult
from orchestrator.memory import ScopedMemoryStore
from orchestrator.verifier import CollisionRecord, VerifierGate

SandboxExecutor = Callable[[TaskRequest, list[HandoffMessage]], TaskResult]


@dataclass(frozen=True)
class RunSummary:
    run_id: str
    mode: Literal["parallel", "sequential"]
    total_tasks: int
    passed_tasks: int
    failed_tasks: int
    rejected_tasks: int
    collisions: list[CollisionRecord]
    compaction_events: int
    total_duration_ms: float
    results: list[TaskResult]


class GraphState(TypedDict):
    run_id: str
    mode: Literal["parallel", "sequential"]
    waves: list[list[TaskRequest]]
    wave_index: int
    handoffs_by_task: dict[str, list[HandoffMessage]]
    results: list[TaskResult]
    committed_scope_keys: dict[tuple[str, str], str]
    collisions: list[CollisionRecord]
    compaction_events: int


def compute_waves(tasks: list[TaskRequest]) -> list[list[TaskRequest]]:
    """Group tasks into topological execution waves (Kahn's algorithm)."""
    by_id = {t.task_id: t for t in tasks}
    if len(by_id) != len(tasks):
        raise ValueError("Duplicate task_id in work-graph")

    in_degree: dict[str, int] = {t.task_id: 0 for t in tasks}
    dependents: dict[str, list[str]] = defaultdict(list)

    for t in tasks:
        for dep in t.depends_on:
            if dep not in by_id:
                raise ValueError(f"Task '{t.task_id}' depends on unknown task '{dep}'")
            in_degree[t.task_id] += 1
            dependents[dep].append(t.task_id)

    queue: deque[str] = deque(sorted(tid for tid, deg in in_degree.items() if deg == 0))
    waves: list[list[TaskRequest]] = []
    visited = 0

    while queue:
        wave_ids = list(queue)
        queue.clear()
        waves.append([by_id[tid] for tid in wave_ids])
        visited += len(wave_ids)

        next_ready: list[str] = []
        for tid in wave_ids:
            for dep_id in dependents[tid]:
                in_degree[dep_id] -= 1
                if in_degree[dep_id] == 0:
                    next_ready.append(dep_id)
        for tid in sorted(next_ready):
            queue.append(tid)

    if visited != len(tasks):
        raise ValueError("Cycle detected in work-graph dependencies")

    return waves


def default_local_executor(task: TaskRequest, handoffs: list[HandoffMessage]) -> TaskResult:
    """Deterministic local task executor used when no Docker sandbox is attached."""
    start = time.perf_counter()
    if task.simulated_work_ms > 0:
        time.sleep(task.simulated_work_ms / 1000.0)

    merged_inputs = dict(task.inputs)
    for h in handoffs:
        merged_inputs[f"handoff:{h.from_agent}"] = h.context_slice

    output = {
        "task_id": task.task_id,
        "result": merged_inputs.get("expected_output", f"completed:{task.task_id}"),
        "handoff_count": len(handoffs),
        **{k: v for k, v in merged_inputs.items() if k != "expected_output"},
    }
    written_keys = {
        k: merged_inputs.get("write_value", f"val:{task.task_id}") for k in task.target_keys
    }

    digest = hashlib.sha256(json.dumps(output, sort_keys=True, default=str).encode()).hexdigest()
    artifact = ArtifactRef(
        artifact_id=f"art-{task.task_id}",
        uri_or_key=f"mem://{task.scope_id}/{task.agent_id}/{task.task_id}",
        sha256=digest,
        size_bytes=len(json.dumps(output, default=str)),
        produced_by=task.agent_id,
    )

    return TaskResult(
        task_id=task.task_id,
        run_id=task.run_id,
        parent_task_id=task.parent_task_id,
        scope_id=task.scope_id,
        idempotency_key=task.idempotency_key,
        agent_id=task.agent_id,
        status="succeeded",
        output=output,
        written_keys=written_keys,
        artifacts=[artifact],
        citations=[f"cite:{task.task_id}"],
        duration_ms=round((time.perf_counter() - start) * 1000.0, 3),
    )


class WorkGraphOrchestrator:
    """LangGraph DAG orchestrator supporting parallel fan-out/fan-in and sequential baseline."""

    def __init__(
        self,
        memory: ScopedMemoryStore | None = None,
        verifier: VerifierGate | None = None,
        executor: SandboxExecutor | None = None,
        max_workers: int = 8,
        handoff_token_budget: int = 256,
    ) -> None:
        self.memory = memory or ScopedMemoryStore()
        self.verifier = verifier or VerifierGate()
        self.executor = executor or default_local_executor
        self.max_workers = max_workers
        self.handoff_token_budget = handoff_token_budget

    def run(
        self,
        tasks: list[TaskRequest],
        *,
        mode: Literal["parallel", "sequential"] = "parallel",
        run_id: str | None = None,
    ) -> RunSummary:
        if not tasks:
            return RunSummary(
                run_id=run_id or "empty-run",
                mode=mode,
                total_tasks=0,
                passed_tasks=0,
                failed_tasks=0,
                rejected_tasks=0,
                collisions=[],
                compaction_events=0,
                total_duration_ms=0.0,
                results=[],
            )

        effective_run_id = run_id or tasks[0].run_id
        waves = compute_waves(tasks)
        assertions_by_task = {t.task_id: t.assertions for t in tasks}
        dependents_by_task: dict[str, list[TaskRequest]] = defaultdict(list)
        for t in tasks:
            for dep in t.depends_on:
                dependents_by_task[dep].append(t)

        t0 = time.perf_counter()

        def execute_wave_node(state: GraphState) -> dict[str, Any]:
            wave = state["waves"][state["wave_index"]]
            handoffs_map = state["handoffs_by_task"]

            if state["mode"] == "parallel" and len(wave) > 1:
                with ThreadPoolExecutor(max_workers=min(self.max_workers, len(wave))) as pool:
                    futures = [
                        pool.submit(self.executor, task, handoffs_map.get(task.task_id, []))
                        for task in wave
                    ]
                    wave_results = [f.result() for f in futures]
            else:
                wave_results = [
                    self.executor(task, handoffs_map.get(task.task_id, [])) for task in wave
                ]

            committed = dict(state["committed_scope_keys"])
            gate = self.verifier.gate_wave(wave_results, assertions_by_task, committed)

            new_handoffs = {k: list(v) for k, v in handoffs_map.items()}
            compaction_events = state["compaction_events"]

            for res in gate.accepted:
                self.memory.write(
                    scope_id=res.scope_id,
                    caller_agent_id=res.agent_id,
                    target_agent_id=res.agent_id,
                    key=res.task_id,
                    value={"summary": res.output, "citations": res.citations},
                )
                downstream = dependents_by_task.get(res.task_id, [])
                if downstream:
                    compacted = self.memory.compact_for_handoff(
                        scope_id=res.scope_id,
                        agent_id=res.agent_id,
                        max_tokens=self.handoff_token_budget,
                    )
                    compaction_events += 1
                    for child in downstream:
                        msg = HandoffMessage(
                            handoff_id=f"ho-{res.task_id}-to-{child.task_id}",
                            run_id=effective_run_id,
                            parent_task_id=res.task_id,
                            scope_id=res.scope_id,
                            idempotency_key=f"{res.idempotency_key}:{child.task_id}",
                            from_agent=res.agent_id,
                            to_agent=child.agent_id,
                            summary=f"Handoff from {res.task_id}",
                            compacted_tokens=compacted.estimated_tokens,
                            artifacts=res.artifacts,
                            context_slice=compacted.compacted,
                        )
                        new_handoffs.setdefault(child.task_id, []).append(msg)

            all_results = list(state["results"]) + gate.accepted + gate.rejected
            all_collisions = list(state["collisions"]) + gate.collisions

            return {
                "wave_index": state["wave_index"] + 1,
                "handoffs_by_task": new_handoffs,
                "results": all_results,
                "committed_scope_keys": committed,
                "collisions": all_collisions,
                "compaction_events": compaction_events,
            }

        def should_continue(state: GraphState) -> str:
            return "execute_wave" if state["wave_index"] < len(state["waves"]) else END

        builder: StateGraph[GraphState] = StateGraph(GraphState)
        builder.add_node("execute_wave", execute_wave_node)
        builder.add_edge(START, "execute_wave")
        builder.add_conditional_edges(
            "execute_wave", should_continue, {"execute_wave": "execute_wave", END: END}
        )
        app = builder.compile()

        final_state = app.invoke(
            {
                "run_id": effective_run_id,
                "mode": mode,
                "waves": waves,
                "wave_index": 0,
                "handoffs_by_task": {},
                "results": [],
                "committed_scope_keys": {},
                "collisions": [],
                "compaction_events": 0,
            }
        )

        total_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        results: list[TaskResult] = final_state["results"]
        passed = sum(1 for r in results if r.status == "succeeded")
        failed = sum(1 for r in results if r.status == "failed")
        rejected = sum(1 for r in results if r.status == "rejected")

        return RunSummary(
            run_id=effective_run_id,
            mode=mode,
            total_tasks=len(tasks),
            passed_tasks=passed,
            failed_tasks=failed,
            rejected_tasks=rejected,
            collisions=final_state["collisions"],
            compaction_events=final_state["compaction_events"],
            total_duration_ms=total_ms,
            results=results,
        )
