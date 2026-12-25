# a2a-orchestrator-runtime

Parallel multi-agent work-graph orchestrator (Python 3.11+, LangGraph, Pydantic v2) paired with a hardened rootless Docker execution runtime (TypeScript, Node.js 22+).

## Architecture

```mermaid
flowchart LR
    CLI["orchestrator/main.py"] --> Graph["LangGraph DAG (orchestrator/graph.py)"]
    Graph --> Contracts["Typed A2A Contracts (contracts.py)"]
    Graph --> Memory["Scoped Memory & Compaction (memory.py)"]
    Graph --> Verifier["Verifier Gates (verifier.py)"]
    CLI -->|Stdio JSON-RPC| Runner["TS Docker Runner (runtime/src/dockerRunner.ts)"]
    Runner --> Policy["Hard Caps & Policy (runtime/src/policy.ts)"]
    Policy --> Sandbox["Unprivileged Container (Dockerfile.sandbox)"]
```

## Components

- **Typed A2A Contracts (`orchestrator/contracts.py`)**: Strict Pydantic v2 models (`TaskRequest`, `AgentCard`, `HandoffMessage`, `ArtifactRef`, `TaskResult`) with `run_id`, `parent_task_id`, `scope_id`, `idempotency_key`, and `extra="forbid"`.
- **LangGraph Work-Graph (`orchestrator/graph.py`)**: Topological wave scheduler (`compute_waves`) executing identical task DAGs in `--mode parallel` and `--mode sequential`.
- **Scoped Memory & Compaction (`orchestrator/memory.py`)**: Isolated `(scope_id, agent_id)` namespaces preventing cross-agent writes (`CrossAgentWriteError`) plus deterministic token-budget compaction before handoffs.
- **Verifier Gates (`orchestrator/verifier.py`)**: Validates A2A payloads, detects concurrent/overwrite key collisions, and checks task assertions (`required_keys`, `exact_matches`, `require_citations`).
- **Rootless Docker Runtime (`runtime/src/dockerRunner.ts`, `runtime/src/policy.ts`)**: Spawns non-root (`10001:10001`) containers with `--read-only`, `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`, `--network=none`, `--cpus`, `--memory`, `--pids-limit`, `--ulimit`, `--tmpfs`, wall-clock timeout, and step caps over stdio JSON-RPC or HTTP.

## Measured Results

### Orchestrator 50-Task Suite (`benchmarks/results/orchestrator.json`)
Measured on macOS (`CPython 3.11.15`, `max_workers=8`, 5 iterations across 10 fan-out/fan-in DAGs = 50 tasks):

| Metric | Parallel | Sequential |
| --- | --- | --- |
| Tasks Passed | 50 / 50 | 50 / 50 |
| Write Collisions | 0 | 0 |
| Compaction Events | 40 | 40 |
| Median Latency | 257.87 ms | 1808.65 ms |
| p95 Latency | 267.93 ms | 1830.68 ms |
| **Speedup** | **7.01x** | 1.00x |

### Runtime 40-Probe Security & Cold-Start Suite (`benchmarks/security_40.jsonl`)
Run `make bench-runtime` with Docker (OrbStack, Docker Desktop, or Linux rootless Docker) running to generate `benchmarks/results/runtime.json` with live `A / 40` blocked probe counts and median cold-start latency.

## Quickstart

```bash
# 1. Python setup
uv venv --python 3.11 .venv
uv pip install --python .venv/bin/python -e ".[dev]"

# 2. TypeScript runtime setup
cd runtime && npm install && cd ..

# 3. Run all unit/integration tests and linters
make test
make lint

# 4. Run benchmarks
make bench-orchestrator   # writes benchmarks/results/orchestrator.json
make bench-runtime        # requires Docker daemon; writes benchmarks/results/runtime.json
```

## License

MIT
