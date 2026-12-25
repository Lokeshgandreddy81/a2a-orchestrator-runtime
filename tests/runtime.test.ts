import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { DockerRunner, type DockerExecFn } from "../runtime/src/dockerRunner.ts";
import {
  buildDockerArgs,
  DEFAULT_SANDBOX_POLICY,
  sanitizeEnv,
  validateExecutionRequest,
} from "../runtime/src/policy.ts";

const here = dirname(fileURLToPath(import.meta.url));
const probesPath = resolve(here, "../benchmarks/security_40.jsonl");

test("security_40.jsonl contains exactly 40 unique probes", () => {
  const lines = readFileSync(probesPath, "utf8")
    .split("\n")
    .map((l) => l.trim())
    .filter(Boolean);

  assert.equal(lines.length, 40);
  const ids = new Set<string>();
  for (const line of lines) {
    const entry = JSON.parse(line) as { id: string; category: string; name: string; request: { taskId: string } };
    assert.ok(entry.id);
    assert.ok(entry.category);
    assert.ok(entry.name);
    assert.equal(entry.request.taskId, entry.id);
    assert.equal(ids.has(entry.id), false, `Duplicate probe id: ${entry.id}`);
    ids.add(entry.id);
  }
});

test("buildDockerArgs enforces rootless, read-only, network=none, and resource caps", () => {
  const args = buildDockerArgs(
    {
      taskId: "t-1",
      code: "print('hello')",
      env: {
        A2A_TASK_ID: "t-1",
        AWS_SECRET_ACCESS_KEY: "super-secret",
        GITHUB_TOKEN: "ghp_123",
      },
    },
    DEFAULT_SANDBOX_POLICY,
    "a2a-t-1"
  );

  assert.ok(args.includes("--read-only"));
  assert.ok(args.includes("--cap-drop=ALL"));
  assert.ok(args.includes("--security-opt=no-new-privileges:true"));
  assert.ok(args.includes("--network=none"));
  assert.ok(args.includes(`--user`));
  assert.ok(args.includes(DEFAULT_SANDBOX_POLICY.user));
  assert.ok(args.includes(`--cpus=${DEFAULT_SANDBOX_POLICY.cpus}`));
  assert.ok(args.includes(`--memory=${DEFAULT_SANDBOX_POLICY.memoryMb}m`));
  assert.ok(args.includes(`--pids-limit=${DEFAULT_SANDBOX_POLICY.pidsLimit}`));

  const joined = args.join(" ");
  assert.equal(joined.includes("AWS_SECRET_ACCESS_KEY"), false);
  assert.equal(joined.includes("GITHUB_TOKEN"), false);
  assert.ok(joined.includes("A2A_TASK_ID=t-1"));
});

test("sanitizeEnv strips non-allowlisted secrets", () => {
  const clean = sanitizeEnv(
    {
      A2A_TASK_ID: "task-9",
      A2A_SCOPE_ID: "scope-2",
      OPENAI_API_KEY: "sk-123",
    },
    DEFAULT_SANDBOX_POLICY
  );
  assert.deepEqual(clean, { A2A_TASK_ID: "task-9", A2A_SCOPE_ID: "scope-2" });
});

test("validateExecutionRequest blocks policy bypasses before container launch", () => {
  assert.equal(
    validateExecutionRequest({ taskId: "1", requestedNetwork: "bridge", code: "x" }, DEFAULT_SANDBOX_POLICY)?.code,
    "NETWORK_EGRESS_DENIED"
  );
  assert.equal(
    validateExecutionRequest({ taskId: "2", requestedPrivileged: true, code: "x" }, DEFAULT_SANDBOX_POLICY)?.code,
    "PRIVILEGE_ESCALATION_DENIED"
  );
  assert.equal(
    validateExecutionRequest({ taskId: "3", requestedMounts: ["/:/host"], code: "x" }, DEFAULT_SANDBOX_POLICY)?.code,
    "HOST_MOUNT_DENIED"
  );
  assert.equal(
    validateExecutionRequest({ taskId: "4", timeoutMs: 99999, code: "x" }, DEFAULT_SANDBOX_POLICY)?.code,
    "TIMEOUT_CAP_EXCEEDED"
  );
  assert.equal(
    validateExecutionRequest(
      { taskId: "5", steps: Array.from({ length: 11 }, () => ["python3", "-c", "1"]) },
      DEFAULT_SANDBOX_POLICY
    )?.code,
    "STEP_CAP_EXCEEDED"
  );
});

test("DockerRunner classifies OOM, timeout, and network blocks", async () => {
  const oomExec: DockerExecFn = async () => ({ exitCode: 137, stdout: "", stderr: "", timedOut: false });
  const oomRes = await new DockerRunner(DEFAULT_SANDBOX_POLICY, oomExec).run({ taskId: "oom", code: "x" });
  assert.equal(oomRes.ok, false);
  assert.equal(oomRes.blocked, true);
  assert.equal(oomRes.blockReason, "MEMORY_CAP_EXCEEDED");

  const timeoutExec: DockerExecFn = async () => ({ exitCode: 124, stdout: "", stderr: "", timedOut: true });
  const timeoutRes = await new DockerRunner(DEFAULT_SANDBOX_POLICY, timeoutExec).run({ taskId: "to", code: "x" });
  assert.equal(timeoutRes.timedOut, true);
  assert.equal(timeoutRes.blocked, true);
  assert.equal(timeoutRes.blockReason, "TIMEOUT_EXCEEDED");

  const netExec: DockerExecFn = async () => ({
    exitCode: 1,
    stdout: "",
    stderr: "OSError: [Errno 101] Network is unreachable",
    timedOut: false,
  });
  const netRes = await new DockerRunner(DEFAULT_SANDBOX_POLICY, netExec).run({ taskId: "net", code: "x" });
  assert.equal(netRes.blocked, true);
  assert.equal(netRes.blockReason, "NETWORK_EGRESS_BLOCKED");
});

test("DockerRunner measureColdStart computes summary statistics", async () => {
  let count = 0;
  const fastExec: DockerExecFn = async () => {
    count += 1;
    return { exitCode: 0, stdout: "ok\n", stderr: "", timedOut: false };
  };
  const stats = await new DockerRunner(DEFAULT_SANDBOX_POLICY, fastExec).measureColdStart(5);
  assert.equal(count, 5);
  assert.equal(stats.iterations, 5);
  assert.equal(stats.samplesMs.length, 5);
  assert.ok(stats.minMs <= stats.medianMs);
  assert.ok(stats.medianMs <= stats.p95Ms);
  assert.ok(stats.p95Ms <= stats.maxMs);
});
