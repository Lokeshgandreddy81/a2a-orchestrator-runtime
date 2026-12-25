from __future__ import annotations

import pytest
from pydantic import ValidationError

from orchestrator.contracts import AgentCard, TaskRequest, TaskResult
from orchestrator.graph import WorkGraphOrchestrator, compute_waves
from orchestrator.main import TypeScriptRuntimeClient
from orchestrator.memory import CrossAgentWriteError, ScopedMemoryStore, compact_context
from orchestrator.verifier import VerifierGate


def _make_task(
    task_id: str,
    *,
    agent_id: str = "agent-a",
    scope_id: str = "scope-1",
    depends_on: list[str] | None = None,
    target_keys: list[str] | None = None,
    assertions: dict | None = None,
    simulated_work_ms: float = 0.0,
) -> TaskRequest:
    return TaskRequest(
        task_id=task_id,
        run_id="run-test",
        scope_id=scope_id,
        idempotency_key=f"idem-{task_id}",
        agent_id=agent_id,
        instruction=f"Execute {task_id}",
        depends_on=depends_on or [],
        target_keys=target_keys or [],
        assertions=assertions or {},
        simulated_work_ms=simulated_work_ms,
    )


def test_contracts_reject_extra_fields_and_self_dependency() -> None:
    with pytest.raises(ValidationError):
        AgentCard(agent_id="a1", name="Alpha", role="worker", unknown_field=True)  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        _make_task("t1", depends_on=["t1"])


def test_scoped_memory_blocks_cross_agent_writes_and_compacts() -> None:
    store = ScopedMemoryStore()
    store.write(
        scope_id="s1",
        caller_agent_id="agent-1",
        target_agent_id="agent-1",
        key="k1",
        value="hello",
    )
    assert store.read(scope_id="s1", agent_id="agent-1", key="k1") == "hello"

    with pytest.raises(CrossAgentWriteError):
        store.write(
            scope_id="s1",
            caller_agent_id="agent-2",
            target_agent_id="agent-1",
            key="k1",
            value="tamper",
        )

    big_context = {
        "summary": "Core summary",
        "citations": ["c1", "c2"],
        "noise_a": "x" * 400,
        "noise_b": "y" * 400,
    }
    compacted = compact_context(big_context, max_tokens=40)
    assert compacted.estimated_tokens <= 40
    assert "summary" in compacted.compacted
    assert len(compacted.dropped_keys) + len(compacted.truncated_keys) >= 1


def test_verifier_gate_detects_concurrent_write_collisions() -> None:
    gate = VerifierGate()
    r1 = TaskResult(
        task_id="t1",
        run_id="r1",
        scope_id="s1",
        idempotency_key="i1",
        agent_id="a1",
        status="succeeded",
        output={"ok": True},
        written_keys={"shared_doc": "v1"},
        citations=["c1"],
        duration_ms=1.0,
    )
    r2 = TaskResult(
        task_id="t2",
        run_id="r1",
        scope_id="s1",
        idempotency_key="i2",
        agent_id="a2",
        status="succeeded",
        output={"ok": True},
        written_keys={"shared_doc": "v2"},
        citations=["c2"],
        duration_ms=1.0,
    )
    outcome = gate.gate_wave([r1, r2], {"t1": {}, "t2": {}}, {})
    assert len(outcome.collisions) == 1
    assert len(outcome.accepted) == 1
    assert len(outcome.rejected) == 1
    assert outcome.rejected[0].status == "rejected"


def test_compute_waves_and_cycle_detection() -> None:
    t1 = _make_task("t1")
    t2 = _make_task("t2")
    t3 = _make_task("t3", depends_on=["t1", "t2"])
    waves = compute_waves([t1, t2, t3])
    assert [[t.task_id for t in w] for w in waves] == [["t1", "t2"], ["t3"]]

    c1 = _make_task("c1", depends_on=["c2"])
    c2 = _make_task("c2", depends_on=["c1"])
    with pytest.raises(ValueError, match="Cycle"):
        compute_waves([c1, c2])


def test_parallel_vs_sequential_execution_and_handoff_compaction() -> None:
    tasks = [
        _make_task("t1", agent_id="a1", simulated_work_ms=40.0),
        _make_task("t2", agent_id="a2", simulated_work_ms=40.0),
        _make_task("t3", agent_id="a3", simulated_work_ms=40.0),
        _make_task(
            "t4",
            agent_id="a4",
            depends_on=["t1", "t2", "t3"],
            assertions={
                "required_keys": ["result", "handoff_count"],
                "exact_matches": {"handoff_count": 3},
            },
        ),
    ]

    orch_par = WorkGraphOrchestrator()
    par = orch_par.run(tasks, mode="parallel")
    assert par.passed_tasks == 4
    assert par.rejected_tasks == 0
    assert par.compaction_events == 3

    orch_seq = WorkGraphOrchestrator()
    seq = orch_seq.run(tasks, mode="sequential")
    assert seq.passed_tasks == 4
    assert par.total_duration_ms < seq.total_duration_ms


def test_typescript_runtime_stdio_rpc_roundtrip() -> None:
    with TypeScriptRuntimeClient() as client:
        res = client.execute(
            {
                "taskId": "rpc-policy-check",
                "requestedNetwork": "bridge",
                "code": "print('should be blocked')",
            }
        )
    assert res["taskId"] == "rpc-policy-check"
    assert res["ok"] is False
    assert res["blocked"] is True
    assert "NETWORK_EGRESS_DENIED" in res["blockReason"]
