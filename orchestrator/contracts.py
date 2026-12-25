from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class StrictA2AModel(BaseModel):
    """Base model enforcing strict field boundaries on all A2A contracts."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ArtifactRef(StrictA2AModel):
    artifact_id: str = Field(min_length=1)
    uri_or_key: str = Field(min_length=1)
    media_type: str = Field(default="application/json", min_length=1)
    sha256: str = Field(min_length=8)
    size_bytes: int = Field(ge=0)
    produced_by: str = Field(min_length=1)


class AgentCard(StrictA2AModel):
    agent_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    role: str = Field(min_length=1)
    capabilities: list[str] = Field(default_factory=list)
    max_concurrency: int = Field(default=1, ge=1, le=32)
    token_budget: int = Field(default=512, ge=32)


class TaskRequest(StrictA2AModel):
    task_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    parent_task_id: str | None = None
    scope_id: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)
    instruction: str = Field(min_length=1)
    inputs: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[str] = Field(default_factory=list)
    target_keys: list[str] = Field(default_factory=list)
    assertions: dict[str, Any] = Field(default_factory=dict)
    sandbox_code: str | None = None
    simulated_work_ms: float = Field(default=0.0, ge=0.0, le=5000.0)

    @field_validator("depends_on")
    @classmethod
    def no_self_dependency(cls, v: list[str], info: Any) -> list[str]:
        task_id = info.data.get("task_id")
        if task_id and task_id in v:
            raise ValueError(f"Task {task_id} cannot depend on itself")
        return v


class HandoffMessage(StrictA2AModel):
    handoff_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    parent_task_id: str = Field(min_length=1)
    scope_id: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    from_agent: str = Field(min_length=1)
    to_agent: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    compacted_tokens: int = Field(ge=0)
    artifacts: list[ArtifactRef] = Field(default_factory=list)
    context_slice: dict[str, Any] = Field(default_factory=dict)


class TaskResult(StrictA2AModel):
    task_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    parent_task_id: str | None = None
    scope_id: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)
    status: Literal["succeeded", "failed", "rejected"]
    output: dict[str, Any] = Field(default_factory=dict)
    written_keys: dict[str, Any] = Field(default_factory=dict)
    artifacts: list[ArtifactRef] = Field(default_factory=list)
    citations: list[str] = Field(default_factory=list)
    duration_ms: float = Field(ge=0.0)
    error: str | None = None
