from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any


class CrossAgentWriteError(PermissionError):
    """Raised when an agent attempts to write outside its own (scope_id, agent_id) namespace."""


@dataclass(frozen=True)
class CompactionResult:
    compacted: dict[str, Any]
    estimated_tokens: int
    dropped_keys: list[str]
    truncated_keys: list[str]


def estimate_tokens(value: Any) -> int:
    """Deterministic token estimator (~4 chars per token)."""
    serialized = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
    return max(1, (len(serialized) + 3) // 4)


def compact_context(
    context: dict[str, Any],
    max_tokens: int,
    priority_keys: tuple[str, ...] = ("summary", "citations", "artifacts"),
) -> CompactionResult:
    """Deterministically compact a context dict to fit within max_tokens."""
    if max_tokens <= 0:
        return CompactionResult(
            compacted={},
            estimated_tokens=0,
            dropped_keys=sorted(context.keys()),
            truncated_keys=[],
        )

    ordered_keys: list[str] = [k for k in priority_keys if k in context]
    ordered_keys.extend(sorted(k for k in context if k not in priority_keys))

    compacted: dict[str, Any] = {}
    dropped_keys: list[str] = []
    truncated_keys: list[str] = []
    used_tokens = 2  # outer braces overhead

    for key in ordered_keys:
        val = context[key]
        entry_tokens = estimate_tokens({key: val})
        if used_tokens + entry_tokens <= max_tokens:
            compacted[key] = val
            used_tokens += entry_tokens
            continue

        remaining = max_tokens - used_tokens
        if isinstance(val, str) and remaining >= 12:
            max_chars = max(8, (remaining - 6) * 4)
            compacted[key] = val[:max_chars] + "..."
            truncated_keys.append(key)
            used_tokens += estimate_tokens({key: compacted[key]})
        else:
            dropped_keys.append(key)

    return CompactionResult(
        compacted=compacted,
        estimated_tokens=estimate_tokens(compacted) if compacted else 0,
        dropped_keys=dropped_keys,
        truncated_keys=truncated_keys,
    )


class ScopedMemoryStore:
    """Isolated per-(scope_id, agent_id) key-value store with zero cross-agent writes."""

    def __init__(self) -> None:
        self._namespaces: dict[tuple[str, str], dict[str, Any]] = {}

    def write(
        self,
        *,
        scope_id: str,
        caller_agent_id: str,
        target_agent_id: str,
        key: str,
        value: Any,
    ) -> None:
        if caller_agent_id != target_agent_id:
            raise CrossAgentWriteError(
                f"Agent '{caller_agent_id}' cannot write to '{target_agent_id}' "
                f"namespace in scope '{scope_id}' (key='{key}')"
            )
        ns = self._namespaces.setdefault((scope_id, target_agent_id), {})
        ns[key] = value

    def read(self, *, scope_id: str, agent_id: str, key: str, default: Any = None) -> Any:
        return self._namespaces.get((scope_id, agent_id), {}).get(key, default)

    def snapshot(self, *, scope_id: str, agent_id: str) -> dict[str, Any]:
        return dict(self._namespaces.get((scope_id, agent_id), {}))

    def compact_for_handoff(
        self,
        *,
        scope_id: str,
        agent_id: str,
        max_tokens: int,
    ) -> CompactionResult:
        return compact_context(self.snapshot(scope_id=scope_id, agent_id=agent_id), max_tokens)
