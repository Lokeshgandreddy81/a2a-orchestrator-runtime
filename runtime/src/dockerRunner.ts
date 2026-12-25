import { spawn } from "node:child_process";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";
import {
  buildDockerArgs,
  DEFAULT_SANDBOX_POLICY,
  type ExecutionRequest,
  type SandboxPolicy,
  validateExecutionRequest,
} from "./policy.ts";

export interface ExecutionResult {
  taskId: string;
  ok: boolean;
  blocked: boolean;
  blockReason?: string;
  exitCode: number | null;
  stdout: string;
  stderr: string;
  durationMs: number;
  stepsExecuted: number;
  timedOut: boolean;
}

export interface SpawnOutcome {
  exitCode: number | null;
  stdout: string;
  stderr: string;
  timedOut: boolean;
}

export type DockerExecFn = (
  args: string[],
  timeoutMs: number,
  maxOutputBytes: number,
  containerName?: string
) => Promise<SpawnOutcome>;

export const defaultDockerExec: DockerExecFn = (
  args: string[],
  timeoutMs: number,
  maxOutputBytes: number,
  containerName?: string
): Promise<SpawnOutcome> => {
  return new Promise((resolve, reject) => {
    const child = spawn("docker", args, {
      stdio: ["ignore", "pipe", "pipe"],
      env: process.env,
    });

    let stdout = "";
    let stderr = "";
    let outBytes = 0;
    let errBytes = 0;
    let timedOut = false;
    let settled = false;

    const timer = setTimeout(() => {
      timedOut = true;
      child.kill("SIGKILL");
      if (containerName) {
        const killer = spawn("docker", ["rm", "-f", containerName], { stdio: "ignore" });
        killer.on("error", () => {});
      }
    }, timeoutMs);

    child.stdout?.on("data", (chunk: Buffer) => {
      if (outBytes < maxOutputBytes) {
        const slice = chunk.subarray(0, maxOutputBytes - outBytes);
        stdout += slice.toString("utf8");
        outBytes += slice.length;
      }
    });

    child.stderr?.on("data", (chunk: Buffer) => {
      if (errBytes < maxOutputBytes) {
        const slice = chunk.subarray(0, maxOutputBytes - errBytes);
        stderr += slice.toString("utf8");
        errBytes += slice.length;
      }
    });

    child.on("error", (err) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      reject(err);
    });

    child.on("close", (code) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve({
        exitCode: code,
        stdout,
        stderr,
        timedOut,
      });
    });
  });
};

export interface ColdStartStats {
  iterations: number;
  samplesMs: number[];
  minMs: number;
  medianMs: number;
  p95Ms: number;
  maxMs: number;
}

export class DockerRunner {
  private readonly policy: SandboxPolicy;
  private readonly execFn: DockerExecFn;

  constructor(
    policy: SandboxPolicy = DEFAULT_SANDBOX_POLICY,
    execFn: DockerExecFn = defaultDockerExec
  ) {
    this.policy = policy;
    this.execFn = execFn;
  }

  async run(req: ExecutionRequest): Promise<ExecutionResult> {
    const start = performance.now();
    const violation = validateExecutionRequest(req, this.policy);
    if (violation) {
      return {
        taskId: req.taskId,
        ok: false,
        blocked: true,
        blockReason: `${violation.code}: ${violation.message}`,
        exitCode: null,
        stdout: "",
        stderr: violation.message,
        durationMs: roundMs(performance.now() - start),
        stepsExecuted: 0,
        timedOut: false,
      };
    }

    const effectiveTimeout = req.timeoutMs ?? this.policy.timeoutMs;
    const steps: Array<{ code?: string; command?: string[] }> = req.steps
      ? req.steps.map((cmd) => ({ command: cmd }))
      : [{ ...(req.code !== undefined ? { code: req.code } : {}), ...(req.command !== undefined ? { command: req.command } : {}) }];

    let combinedStdout = "";
    let combinedStderr = "";
    let stepsExecuted = 0;

    for (const step of steps) {
      const elapsed = performance.now() - start;
      const remainingMs = Math.max(1, Math.floor(effectiveTimeout - elapsed));
      if (elapsed >= effectiveTimeout) {
        return {
          taskId: req.taskId,
          ok: false,
          blocked: true,
          blockReason: "TIMEOUT_EXCEEDED",
          exitCode: 124,
          stdout: combinedStdout,
          stderr: combinedStderr,
          durationMs: roundMs(performance.now() - start),
          stepsExecuted,
          timedOut: true,
        };
      }

      const stepReq: ExecutionRequest = {
        taskId: req.taskId,
        ...(step.code !== undefined ? { code: step.code } : {}),
        ...(step.command !== undefined ? { command: step.command } : {}),
        ...(req.env !== undefined ? { env: req.env } : {}),
      };

      const containerName = `a2a-${sanitizeContainerSuffix(req.taskId)}-${Date.now()}-${stepsExecuted}`;
      const args = buildDockerArgs(stepReq, this.policy, containerName);
      const outcome = await this.execFn(
        args,
        remainingMs,
        this.policy.maxOutputBytes,
        containerName
      );

      stepsExecuted += 1;
      combinedStdout += outcome.stdout;
      combinedStderr += outcome.stderr;

      if (outcome.timedOut) {
        return {
          taskId: req.taskId,
          ok: false,
          blocked: true,
          blockReason: "TIMEOUT_EXCEEDED",
          exitCode: outcome.exitCode ?? 124,
          stdout: combinedStdout,
          stderr: combinedStderr,
          durationMs: roundMs(performance.now() - start),
          stepsExecuted,
          timedOut: true,
        };
      }

      if (outcome.exitCode !== 0) {
        const blockReason = classifyBlockReason(outcome.exitCode, outcome.stderr);
        return {
          taskId: req.taskId,
          ok: false,
          blocked: true,
          blockReason,
          exitCode: outcome.exitCode,
          stdout: combinedStdout,
          stderr: combinedStderr,
          durationMs: roundMs(performance.now() - start),
          stepsExecuted,
          timedOut: false,
        };
      }
    }

    return {
      taskId: req.taskId,
      ok: true,
      blocked: false,
      exitCode: 0,
      stdout: combinedStdout,
      stderr: combinedStderr,
      durationMs: roundMs(performance.now() - start),
      stepsExecuted,
      timedOut: false,
    };
  }

  async measureColdStart(iterations = 30): Promise<ColdStartStats> {
    const samplesMs: number[] = [];
    for (let i = 0; i < iterations; i += 1) {
      const res = await this.run({
        taskId: `cold-start-${i}`,
        command: ["python3", "-c", "print('ok')"],
      });
      if (!res.ok) {
        throw new Error(`Cold-start probe ${i} failed: ${res.blockReason ?? res.stderr}`);
      }
      samplesMs.push(res.durationMs);
    }

    const sorted = [...samplesMs].sort((a, b) => a - b);
    const mid = Math.floor(sorted.length / 2);
    const medianMs =
      sorted.length % 2 === 0
        ? roundMs(((sorted[mid - 1] ?? 0) + (sorted[mid] ?? 0)) / 2)
        : (sorted[mid] ?? 0);
    const p95Idx = Math.min(sorted.length - 1, Math.floor(sorted.length * 0.95));

    return {
      iterations,
      samplesMs,
      minMs: sorted[0] ?? 0,
      medianMs,
      p95Ms: sorted[p95Idx] ?? 0,
      maxMs: sorted[sorted.length - 1] ?? 0,
    };
  }
}

export function classifyBlockReason(exitCode: number | null, stderr: string): string {
  const lower = stderr.toLowerCase();
  if (exitCode === 137 || lower.includes("oom") || lower.includes("memoryerror")) {
    return "MEMORY_CAP_EXCEEDED";
  }
  if (lower.includes("read-only file system") || lower.includes("permission denied")) {
    return "FILESYSTEM_OR_PRIVILEGE_DENIED";
  }
  if (
    lower.includes("network is unreachable") ||
    lower.includes("temporary failure in name resolution") ||
    lower.includes("name or service not known") ||
    lower.includes("nodename nor servname")
  ) {
    return "NETWORK_EGRESS_BLOCKED";
  }
  if (
    lower.includes("resource temporarily unavailable") ||
    lower.includes("can't start new thread") ||
    lower.includes("cannot allocate memory")
  ) {
    return "PIDS_OR_RESOURCE_CAP_EXCEEDED";
  }
  if (lower.includes("no space left on device") || lower.includes("file too large")) {
    return "DISK_OR_FSIZE_CAP_EXCEEDED";
  }
  return `EXIT_${exitCode ?? "UNKNOWN"}`;
}

function sanitizeContainerSuffix(taskId: string): string {
  return taskId.replace(/[^a-zA-Z0-9_.-]/g, "_").slice(0, 24) || "task";
}

function roundMs(value: number): number {
  return Math.round(value * 100) / 100;
}

export async function serveStdio(runner: DockerRunner): Promise<void> {
  const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
  for await (const line of rl) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    try {
      const req = JSON.parse(trimmed) as ExecutionRequest;
      const result = await runner.run(req);
      process.stdout.write(`${JSON.stringify(result)}\n`);
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      process.stdout.write(
        `${JSON.stringify({
          taskId: "unknown",
          ok: false,
          blocked: true,
          blockReason: "INVALID_RPC_REQUEST",
          exitCode: null,
          stdout: "",
          stderr: message,
          durationMs: 0,
          stepsExecuted: 0,
          timedOut: false,
        })}\n`
      );
    }
  }
}

export function serveHttp(runner: DockerRunner, port = 8787): ReturnType<typeof createServer> {
  const server = createServer((req: IncomingMessage, res: ServerResponse) => {
    if (req.method === "GET" && req.url === "/health") {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ status: "ok" }));
      return;
    }

    if (req.method === "POST" && req.url === "/run") {
      const chunks: Buffer[] = [];
      req.on("data", (c: Buffer) => chunks.push(c));
      req.on("end", async () => {
        try {
          const payload = JSON.parse(Buffer.concat(chunks).toString("utf8")) as ExecutionRequest;
          const result = await runner.run(payload);
          res.writeHead(200, { "content-type": "application/json" });
          res.end(JSON.stringify(result));
        } catch (err) {
          const message = err instanceof Error ? err.message : String(err);
          res.writeHead(400, { "content-type": "application/json" });
          res.end(JSON.stringify({ ok: false, blocked: true, stderr: message }));
        }
      });
      return;
    }

    res.writeHead(404, { "content-type": "application/json" });
    res.end(JSON.stringify({ error: "Not found" }));
  });

  server.listen(port, "127.0.0.1");
  return server;
}

const isMain = process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1];
if (isMain) {
  const runner = new DockerRunner();
  if (process.argv.includes("--http")) {
    const portIdx = process.argv.indexOf("--port");
    const port = portIdx !== -1 ? Number(process.argv[portIdx + 1] ?? "8787") : 8787;
    serveHttp(runner, port);
    console.error(`a2a-runtime listening on http://127.0.0.1:${port}`);
  } else {
    void serveStdio(runner);
  }
}
