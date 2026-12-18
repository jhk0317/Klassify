// The engine sidecar: a Python process running engine/klass_app on 127.0.0.1 with a per-launch bearer token.
import { execFile, spawn, type ChildProcessWithoutNullStreams } from "child_process";
import { randomBytes } from "crypto";
import http from "http";
import { withToolPaths } from "./docker";

export type EngineStartErrorKind = "python_missing" | "python_too_old" | "ready_timeout" | "exited" | "bundle_damaged";

export class EngineStartError extends Error {
  constructor(public kind: EngineStartErrorKind, public detail?: string) {
    super(kind);
  }
}

export interface EngineHandle {
  port: number;
  engineVersion: string;
  request(method: string, path: string, body?: unknown): Promise<{ status: number; json: unknown }>;
  stop(): Promise<void>;
  onExit(cb: (code: number | null, signal: NodeJS.Signals | null) => void): void;
}

export interface StartOptions {
  python: string;
  engineDir: string;
  dataDir: string;
  seedPath: string;
  readyTimeoutMs?: number;
  /** app.isPackaged: a packaged app takes no test overrides from the environment. */
  packaged?: boolean;
}

const MIN_PYTHON: [number, number] = [3, 9];
const STDERR_TAIL = 2000;

/** The engine's environment: ours, without the test-only OpenRouter address in a packaged app, so the user's key can
 *  go nowhere but OpenRouter. */
export function engineEnv(env: NodeJS.ProcessEnv, packaged: boolean): NodeJS.ProcessEnv {
  const out: NodeJS.ProcessEnv = { ...env, PATH: withToolPaths(env.PATH, env.HOME) }; // a Finder launch has no Docker or Homebrew dirs
  if (packaged) {
    delete out.KLASS_OPENROUTER_BASE_URL;
    // The engine always looks for docker with KLASS_DOCKER honoured (packaged=False); this is the only guard that keeps
    // a packaged app from running a docker binary the environment points at, as with the OpenRouter address above.
    delete out.KLASS_DOCKER;
    delete out.KLASS_AGENTDOJO_PYTHON; // likewise: no Python the environment names stands in for the one AgentDojo is installed with
    // Likewise the Lambda API, Hugging Face and ssh test hooks: a packaged app talks to the real ones only.
    delete out.KLASS_LAMBDA_BASE_URL;
    delete out.KLASS_HF_BASE_URL;
    delete out.KLASS_SSH;
    delete out.PYTHONHOME; // the bundled Python finds its own library
    out.PYTHONNOUSERSITE = "1"; // and nothing from the user's site-packages
  }
  return out;
}

export function resolvePython(env: NodeJS.ProcessEnv): string {
  return env.KLASS_PYTHON ?? "python3";
}

/** Runs with -B and the engine's environment: a Python that writes .pyc would change the signed bundle. */
function pythonVersion(python: string, env: NodeJS.ProcessEnv): Promise<[number, number]> {
  return new Promise((resolve, reject) => {
    execFile(python, ["-B", "-c", "import sys;print(tuple(sys.version_info[:2]))"], { timeout: 10000, env }, (err, stdout) => {
      if (err) {
        const code = (err as NodeJS.ErrnoException).code;
        return reject(new EngineStartError(code === "ENOENT" || code === "EACCES" ? "python_missing" : "exited", String(err.message)));
      }
      const m = /\((\d+),\s*(\d+)\)/.exec(stdout);
      if (!m) return reject(new EngineStartError("python_missing", stdout.trim()));
      resolve([Number(m[1]), Number(m[2])]);
    });
  });
}

function request(port: number, token: string, method: string, path: string, body?: unknown) {
  return new Promise<{ status: number; json: unknown }>((resolve, reject) => {
    const data = body === undefined ? undefined : Buffer.from(JSON.stringify(body), "utf8");
    const req = http.request(
      {
        host: "127.0.0.1", port, method, path,
        headers: {
          Authorization: `Bearer ${token}`,
          ...(data ? { "Content-Type": "application/json", "Content-Length": String(data.length) } : {}),
        },
      },
      (res) => {
        const chunks: Buffer[] = [];
        res.on("data", (c) => chunks.push(c));
        res.on("end", () => {
          const raw = Buffer.concat(chunks).toString("utf8");
          try {
            resolve({ status: res.statusCode ?? 0, json: raw ? JSON.parse(raw) : null });
          } catch (e) {
            reject(e);
          }
        });
      },
    );
    req.on("error", reject);
    if (data) req.write(data);
    req.end();
  });
}

export async function startEngine(opts: StartOptions): Promise<EngineHandle> {
  const packaged = opts.packaged ?? false;
  // A packaged app has its own Python: any trouble with it means the bundle is damaged, not that the user lacks Python.
  let version: [number, number];
  try {
    version = await pythonVersion(opts.python, { ...engineEnv(process.env, packaged), PYTHONDONTWRITEBYTECODE: "1" });
  } catch (e) {
    if (packaged && e instanceof EngineStartError) throw new EngineStartError("bundle_damaged", e.detail);
    throw e;
  }
  const [major, minor] = version;
  if (major < MIN_PYTHON[0] || (major === MIN_PYTHON[0] && minor < MIN_PYTHON[1])) {
    throw new EngineStartError(packaged ? "bundle_damaged" : "python_too_old", `${major}.${minor}`);
  }
  const token = randomBytes(32).toString("hex");
  const child: ChildProcessWithoutNullStreams = spawn(
    opts.python,
    ["-u", "-m", "klass_app", "--data-dir", opts.dataDir, "--seed", opts.seedPath],
    {
      cwd: opts.engineDir,
      env: { ...engineEnv(process.env, packaged), KLASS_ENGINE_TOKEN: token, PYTHONPATH: opts.engineDir, PYTHONDONTWRITEBYTECODE: "1" },
      stdio: ["pipe", "pipe", "pipe"],
    },
  );
  let stderr = "";
  child.stderr.on("data", (c: Buffer) => {
    stderr = (stderr + c.toString("utf8")).slice(-STDERR_TAIL);
  });
  const exited = new Promise<void>((resolve) => child.once("exit", () => resolve()));

  const ready = await new Promise<{ port: number; engine_version: string }>((resolve, reject) => {
    let buf = "";
    const timer = setTimeout(() => {
      child.kill("SIGKILL");
      reject(new EngineStartError("ready_timeout", stderr));
    }, opts.readyTimeoutMs ?? 30000);
    const onData = (c: Buffer) => {
      buf += c.toString("utf8");
      const nl = buf.indexOf("\n");
      if (nl < 0) return;
      try {
        const line = JSON.parse(buf.slice(0, nl));
        if (line.event === "ready") {
          clearTimeout(timer);
          child.stdout.off("data", onData);
          resolve(line);
        }
      } catch {
        // not the ready line: keep reading
        buf = buf.slice(nl + 1);
      }
    };
    child.stdout.on("data", onData);
    child.once("exit", (code) => {
      clearTimeout(timer);
      // Status 3 is the engine's "the packed seed is damaged".
      reject(new EngineStartError(packaged && code === 3 ? "bundle_damaged" : "exited", stderr || `exit code ${code}`));
    });
    child.once("error", (e) => {
      clearTimeout(timer);
      reject(new EngineStartError(packaged ? "bundle_damaged" : "python_missing", String(e)));
    });
  });

  return {
    port: ready.port,
    engineVersion: ready.engine_version,
    request: (method, path, body) => request(ready.port, token, method, path, body),
    onExit: (cb) => child.on("exit", cb),
    stop: async () => {
      if (child.exitCode !== null || child.signalCode !== null) return;
      child.stdin.end(); // the engine exits on stdin EOF
      const timer = setTimeout(() => child.kill("SIGKILL"), 3000);
      await exited;
      clearTimeout(timer);
    },
  };
}
