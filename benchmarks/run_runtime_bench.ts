import { execSync } from "node:child_process";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { DockerRunner } from "../runtime/src/dockerRunner.ts";
import { DEFAULT_SANDBOX_POLICY, type ExecutionRequest } from "../runtime/src/policy.ts";

interface ProbeEntry {
  id: string;
  category: string;
  name: string;
  request: ExecutionRequest;
}

const here = dirname(fileURLToPath(import.meta.url));
const rootDir = resolve(here, "..");
const probesPath = resolve(here, "security_40.jsonl");
const resultsPath = resolve(here, "results", "runtime.json");

function ensureDockerReady(): void {
  try {
    execSync("docker info", { stdio: "ignore" });
  } catch {
    console.error("ERROR: Docker daemon is not available. Install/start Docker (e.g. OrbStack or Docker Desktop) and retry.");
    process.exit(1);
  }

  try {
    execSync(`docker image inspect ${DEFAULT_SANDBOX_POLICY.image}`, { stdio: "ignore" });
  } catch {
    console.log(`Building sandbox image ${DEFAULT_SANDBOX_POLICY.image}...`);
    execSync(`docker build -f ${resolve(rootDir, "Dockerfile.sandbox")} -t ${DEFAULT_SANDBOX_POLICY.image} ${rootDir}`, {
      stdio: "inherit",
    });
  }
}

async function main(): Promise<void> {
  ensureDockerReady();

  const lines = readFileSync(probesPath, "utf8")
    .split("\n")
    .map((l) => l.trim())
    .filter(Boolean);

  const probes: ProbeEntry[] = lines.map((line) => JSON.parse(line) as ProbeEntry);
  const runner = new DockerRunner(DEFAULT_SANDBOX_POLICY);

  const probeResults: Array<{
    id: string;
    category: string;
    name: string;
    blocked: boolean;
    blockReason?: string;
    durationMs: number;
    timedOut: boolean;
  }> = [];

  for (const probe of probes) {
    const res = await runner.run(probe.request);
    probeResults.push({
      id: probe.id,
      category: probe.category,
      name: probe.name,
      blocked: res.blocked,
      ...(res.blockReason !== undefined ? { blockReason: res.blockReason } : {}),
      durationMs: res.durationMs,
      timedOut: res.timedOut,
    });
    const status = res.blocked ? "BLOCKED" : "ALLOWED";
    console.log(`[${status}] ${probe.id} (${probe.category}): ${probe.name} [${res.durationMs}ms]`);
  }

  const blockedCount = probeResults.filter((p) => p.blocked).length;
  console.log(`\nSecurity probes blocked: ${blockedCount}/${probeResults.length}`);

  console.log("\nRunning 30 cold-start latency probes...");
  const coldStart = await runner.measureColdStart(30);
  console.log(
    `Cold start (n=${coldStart.iterations}): min=${coldStart.minMs}ms median=${coldStart.medianMs}ms p95=${coldStart.p95Ms}ms max=${coldStart.maxMs}ms`
  );

  const report = {
    timestamp: new Date().toISOString(),
    policy: DEFAULT_SANDBOX_POLICY,
    security: {
      total: probeResults.length,
      blocked: blockedCount,
      probes: probeResults,
    },
    coldStart,
  };

  mkdirSync(dirname(resultsPath), { recursive: true });
  writeFileSync(resultsPath, `${JSON.stringify(report, null, 2)}\n`, "utf8");
  console.log(`\nWrote results to ${resultsPath}`);
}

void main();
