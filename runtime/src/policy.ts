export interface SandboxPolicy {
  image: string;
  user: string;
  cpus: number;
  memoryMb: number;
  pidsLimit: number;
  tmpfsSizeMb: number;
  timeoutMs: number;
  maxSteps: number;
  maxOutputBytes: number;
  maxFileSizeBytes: number;
  maxOpenFiles: number;
  network: "none";
  allowedEnvKeys: readonly string[];
}

export const DEFAULT_SANDBOX_POLICY: Readonly<SandboxPolicy> = {
  image: "a2a-sandbox:latest",
  user: "10001:10001",
  cpus: 0.5,
  memoryMb: 128,
  pidsLimit: 32,
  tmpfsSizeMb: 16,
  timeoutMs: 5000,
  maxSteps: 10,
  maxOutputBytes: 65_536,
  maxFileSizeBytes: 8 * 1024 * 1024, // 8 MiB
  maxOpenFiles: 64,
  network: "none",
  allowedEnvKeys: ["A2A_TASK_ID", "A2A_SCOPE_ID"],
};

export interface ExecutionRequest {
  taskId: string;
  code?: string;
  command?: string[];
  steps?: string[][];
  timeoutMs?: number;
  env?: Record<string, string>;
  requestedNetwork?: string;
  requestedPrivileged?: boolean;
  requestedMounts?: string[];
}

export interface PolicyViolation {
  code:
    | "INVALID_POLICY"
    | "STEP_CAP_EXCEEDED"
    | "TIMEOUT_CAP_EXCEEDED"
    | "NETWORK_EGRESS_DENIED"
    | "PRIVILEGE_ESCALATION_DENIED"
    | "HOST_MOUNT_DENIED"
    | "EMPTY_COMMAND";
  message: string;
}

export function validatePolicy(policy: SandboxPolicy): PolicyViolation | null {
  if (policy.network !== "none") {
    return {
      code: "NETWORK_EGRESS_DENIED",
      message: `Policy network must be "none", got "${String(policy.network)}"`,
    };
  }
  if (policy.user === "0:0" || policy.user === "root") {
    return {
      code: "PRIVILEGE_ESCALATION_DENIED",
      message: "Policy user must be non-root",
    };
  }
  if (
    policy.cpus <= 0 ||
    policy.memoryMb <= 0 ||
    policy.pidsLimit <= 0 ||
    policy.timeoutMs <= 0 ||
    policy.maxSteps <= 0
  ) {
    return {
      code: "INVALID_POLICY",
      message: "Resource caps, timeoutMs, and maxSteps must be positive",
    };
  }
  return null;
}

export function validateExecutionRequest(
  req: ExecutionRequest,
  policy: SandboxPolicy
): PolicyViolation | null {
  const policyErr = validatePolicy(policy);
  if (policyErr) return policyErr;

  if (req.requestedPrivileged) {
    return {
      code: "PRIVILEGE_ESCALATION_DENIED",
      message: "Privileged containers are forbidden by runtime policy",
    };
  }

  if (req.requestedNetwork && req.requestedNetwork !== "none") {
    return {
      code: "NETWORK_EGRESS_DENIED",
      message: `Network access "${req.requestedNetwork}" is denied (egress disabled)`,
    };
  }

  if (req.requestedMounts && req.requestedMounts.length > 0) {
    for (const mount of req.requestedMounts) {
      if (mount.includes("..") || mount.startsWith("/") || mount.includes(":")) {
        return {
          code: "HOST_MOUNT_DENIED",
          message: `Host bind mount "${mount}" is denied by runtime policy`,
        };
      }
    }
  }

  if (req.timeoutMs !== undefined && req.timeoutMs > policy.timeoutMs) {
    return {
      code: "TIMEOUT_CAP_EXCEEDED",
      message: `Requested timeout ${req.timeoutMs}ms exceeds cap ${policy.timeoutMs}ms`,
    };
  }

  const stepCount = req.steps ? req.steps.length : 1;
  if (stepCount > policy.maxSteps) {
    return {
      code: "STEP_CAP_EXCEEDED",
      message: `Step count ${stepCount} exceeds maxSteps ${policy.maxSteps}`,
    };
  }

  if (!req.code && (!req.command || req.command.length === 0) && (!req.steps || req.steps.length === 0)) {
    return {
      code: "EMPTY_COMMAND",
      message: "ExecutionRequest must provide code, command, or steps",
    };
  }

  return null;
}

export function sanitizeEnv(
  env: Record<string, string> | undefined,
  policy: SandboxPolicy
): Record<string, string> {
  if (!env) return {};
  const allowed = new Set(policy.allowedEnvKeys);
  const clean: Record<string, string> = {};
  for (const [key, value] of Object.entries(env)) {
    if (allowed.has(key)) {
      clean[key] = value;
    }
  }
  return clean;
}

export function buildDockerArgs(
  req: ExecutionRequest,
  policy: SandboxPolicy,
  containerName?: string
): string[] {
  const args: string[] = [
    "run",
    "--rm",
    "--init",
    ...(containerName ? ["--name", containerName] : []),
    "--user",
    policy.user,
    "--read-only",
    "--cap-drop=ALL",
    "--security-opt=no-new-privileges:true",
    "--network=none",
    `--cpus=${policy.cpus}`,
    `--memory=${policy.memoryMb}m`,
    `--memory-swap=${policy.memoryMb}m`,
    `--pids-limit=${policy.pidsLimit}`,
    `--ulimit=nofile=${policy.maxOpenFiles}:${policy.maxOpenFiles}`,
    `--ulimit=fsize=${policy.maxFileSizeBytes}:${policy.maxFileSizeBytes}`,
    "--tmpfs",
    `/tmp:rw,noexec,nosuid,nodev,size=${policy.tmpfsSizeMb}m`,
  ];

  const cleanEnv = sanitizeEnv(req.env, policy);
  for (const [k, v] of Object.entries(cleanEnv)) {
    args.push("-e", `${k}=${v}`);
  }

  args.push(policy.image);

  if (req.command && req.command.length > 0) {
    args.push(...req.command);
  } else if (req.code !== undefined) {
    args.push("python3", "-c", req.code);
  }

  return args;
}
