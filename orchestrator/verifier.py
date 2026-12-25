from __future__ import annotations

from dataclasses import dataclass
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from orchestrator.contracts import TaskResult

ModelT = TypeVar("ModelT", bound=BaseModel)


@dataclass(frozen=True)
class CollisionRecord:
    scope_id: str
    key: str
    task_ids: tuple[str, ...]
    agent_ids: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class GateOutcome:
    accepted: list[TaskResult]
    rejected: list[TaskResult]
    collisions: list[CollisionRecord]


class VerifierGate:
    """Validates A2A schemas, detects write collisions, and enforces task assertions."""

    @staticmethod
    def verify_payload(
        model_cls: type[ModelT], payload: dict[str, Any]
    ) -> tuple[ModelT | None, str | None]:
        try:
            return model_cls.model_validate(payload), None
        except ValidationError as exc:
            return None, str(exc)

    @staticmethod
    def verify_assertions(result: TaskResult, assertions: dict[str, Any]) -> str | None:
        if result.status != "succeeded":
            return result.error or f"Task ended with status={result.status}"

        required_keys: list[str] = assertions.get("required_keys", [])
        for key in required_keys:
            if key not in result.output:
                return f"Missing required output key '{key}'"

        exact_matches: dict[str, Any] = assertions.get("exact_matches", {})
        for key, expected in exact_matches.items():
            actual = result.output.get(key)
            if actual != expected:
                return f"Assertion mismatch for '{key}': expected {expected!r}, got {actual!r}"

        if assertions.get("require_citations") and not result.citations:
            return "Expected at least one citation, got none"

        return None

    def gate_wave(
        self,
        results: list[TaskResult],
        assertions_by_task: dict[str, dict[str, Any]],
        committed_scope_keys: dict[tuple[str, str], str],
    ) -> GateOutcome:
        """Gate a wave of TaskResults for schema/assertion validity and write collisions."""
        # 1. Detect intra-wave concurrent writes to the same (scope_id, key)
        writers_in_wave: dict[tuple[str, str], list[TaskResult]] = {}
        for res in results:
            if res.status != "succeeded":
                continue
            for key in res.written_keys:
                writers_in_wave.setdefault((res.scope_id, key), []).append(res)

        collisions: list[CollisionRecord] = []
        collided_task_ids: set[str] = set()

        for (scope_id, key), writers in writers_in_wave.items():
            if len(writers) > 1:
                # Concurrent write in the same wave -> collision!
                # First writer in deterministic task_id order wins; others are rejected.
                ordered = sorted(writers, key=lambda r: r.task_id)
                for loser in ordered[1:]:
                    collided_task_ids.add(loser.task_id)
                collisions.append(
                    CollisionRecord(
                        scope_id=scope_id,
                        key=key,
                        task_ids=tuple(r.task_id for r in ordered),
                        agent_ids=tuple(r.agent_id for r in ordered),
                        reason=f"Concurrent write collision on '{key}' in scope '{scope_id}'",
                    )
                )
            elif (scope_id, key) in committed_scope_keys:
                owner_task = committed_scope_keys[(scope_id, key)]
                writer = writers[0]
                if owner_task != writer.task_id:
                    collided_task_ids.add(writer.task_id)
                    collisions.append(
                        CollisionRecord(
                            scope_id=scope_id,
                            key=key,
                            task_ids=(owner_task, writer.task_id),
                            agent_ids=(writer.agent_id,),
                            reason=(
                                f"Overwrite collision on '{key}' already owned by '{owner_task}'"
                            ),
                        )
                    )

        accepted: list[TaskResult] = []
        rejected: list[TaskResult] = []

        for res in results:
            if res.task_id in collided_task_ids:
                rejected.append(
                    res.model_copy(
                        update={
                            "status": "rejected",
                            "error": "Write collision detected by VerifierGate",
                        }
                    )
                )
                continue

            err = self.verify_assertions(res, assertions_by_task.get(res.task_id, {}))
            if err is not None:
                rejected.append(res.model_copy(update={"status": "rejected", "error": err}))
                continue

            for key in res.written_keys:
                committed_scope_keys[(res.scope_id, key)] = res.task_id
            accepted.append(res)

        return GateOutcome(accepted=accepted, rejected=rejected, collisions=collisions)
