.PHONY: test lint bench-orchestrator bench-runtime bench

test:
	.venv/bin/pytest -v
	cd runtime && npm run typecheck && npm test

lint:
	.venv/bin/ruff check orchestrator tests benchmarks

bench-orchestrator:
	.venv/bin/python benchmarks/run_orchestrator_bench.py

bench-runtime:
	cd runtime && npm run bench

bench: bench-orchestrator bench-runtime
