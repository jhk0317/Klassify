// @vitest-environment node
import { chmodSync, mkdtempSync, readFileSync, writeFileSync } from "fs";
import { tmpdir } from "os";
import { join } from "path";
import { EngineStartError, engineEnv, resolvePython, startEngine, type EngineHandle } from "./engine";

const FIX = join(__dirname, "test-fixtures");
const opts = (over: Partial<Parameters<typeof startEngine>[0]> = {}) => ({
  python: resolvePython(process.env),
  engineDir: join(FIX, "fake_engine"),
  dataDir: mkdtempSync(join(tmpdir(), "klass-data-")),
  seedPath: "/nonexistent/seed.db",
  readyTimeoutMs: 15000,
  ...over,
});

describe("startEngine", () => {
  let handle: EngineHandle | undefined;
  afterEach(async () => {
    await handle?.stop();
    handle = undefined;
  });

  it("resolves with port and version", async () => {
    handle = await startEngine(opts());
    expect(handle.port).toBeGreaterThan(0);
    expect(handle.engineVersion).toBe("engine-fake");
  });

  it("request sends bearer token", async () => {
    handle = await startEngine(opts());
    const res = await handle.request("GET", "/v1/health");
    expect(res.status).toBe(200);
    expect((res.json as { auth: string }).auth).toMatch(/^Bearer [0-9a-f]{64}$/);
  });

  it("stop ends the process", async () => {
    handle = await startEngine(opts());
    let exited = false;
    handle.onExit(() => (exited = true));
    await handle.stop();
    handle = undefined;
    expect(exited).toBe(true);
  });

  it("rejects python_missing", async () => {
    await expect(startEngine(opts({ python: "/nonexistent/python3" }))).rejects.toMatchObject({ kind: "python_missing" });
  });

  it("a packaged app reports bundle_damaged when its Python is missing", async () => {
    await expect(startEngine(opts({ python: "/nonexistent/python3", packaged: true }))).rejects.toMatchObject({ kind: "bundle_damaged" });
    await expect(startEngine(opts({ python: "/nonexistent/python3", packaged: false }))).rejects.toMatchObject({ kind: "python_missing" });
  });

  it("a packaged app reports bundle_damaged when the engine exits with status 3", async () => {
    const was = process.env.KLASS_FAKE_EXIT;
    process.env.KLASS_FAKE_EXIT = "3";
    try {
      await expect(startEngine(opts({ packaged: true }))).rejects.toMatchObject({ kind: "bundle_damaged" });
      await expect(startEngine(opts({ packaged: false }))).rejects.toMatchObject({ kind: "exited" });
    } finally {
      if (was === undefined) delete process.env.KLASS_FAKE_EXIT;
      else process.env.KLASS_FAKE_EXIT = was;
    }
  });

  it("rejects python_too_old", async () => {
    await expect(startEngine(opts({ python: join(FIX, "old_python.sh") }))).rejects.toMatchObject({ kind: "python_too_old" });
  });

  it("rejects exited with stderr detail", async () => {
    const err = await startEngine(opts({ engineDir: join(FIX, "crash_engine") })).catch((e) => e);
    expect(err).toBeInstanceOf(EngineStartError);
    expect(err.kind).toBe("exited");
    expect(err.detail).toContain("seed database is missing");
  });
});

describe("engineEnv", () => {
  const base = { PATH: "/bin", KLASS_OPENROUTER_BASE_URL: "http://127.0.0.1:9/v1", KLASS_DATA_DIR: "/d" };

  it("keeps the test override in an unpackaged build", () => {
    expect(engineEnv(base, false).KLASS_OPENROUTER_BASE_URL).toBe("http://127.0.0.1:9/v1");
  });

  it("drops it in a packaged build, so the user's key can only go to OpenRouter", () => {
    const env = engineEnv(base, true);
    expect("KLASS_OPENROUTER_BASE_URL" in env).toBe(false);
    expect(env.PATH?.startsWith("/bin:")).toBe(true);
    expect(base.KLASS_OPENROUTER_BASE_URL).toBe("http://127.0.0.1:9/v1"); // the input is left alone
  });

  it("adds the tool directories to PATH and passes the Docker settings through", () => {
    const env = engineEnv({ ...base, HOME: "/Users/me", DOCKER_CONTEXT: "colima", DOCKER_HOST: "unix:///x.sock" }, true);
    const dirs = (env.PATH ?? "").split(":");
    expect(dirs[0]).toBe("/bin");
    for (const d of ["/opt/homebrew/bin", "/usr/local/bin", "/Users/me/.docker/bin"]) expect(dirs).toContain(d);
    expect([env.DOCKER_CONTEXT, env.DOCKER_HOST, env.HOME]).toEqual(["colima", "unix:///x.sock", "/Users/me"]);
  });

  it("drops KLASS_DOCKER in a packaged build and keeps it unpackaged", () => {
    const withDocker = { ...base, KLASS_DOCKER: "/tmp/evil/docker" };
    expect("KLASS_DOCKER" in engineEnv(withDocker, true)).toBe(false);
    expect(engineEnv(withDocker, false).KLASS_DOCKER).toBe("/tmp/evil/docker");
  });

  it("drops KLASS_AGENTDOJO_PYTHON in a packaged build and keeps it unpackaged", () => {
    const withPy = { ...base, KLASS_AGENTDOJO_PYTHON: "/tmp/evil/python3" };
    expect("KLASS_AGENTDOJO_PYTHON" in engineEnv(withPy, true)).toBe(false);
    expect(engineEnv(withPy, false).KLASS_AGENTDOJO_PYTHON).toBe("/tmp/evil/python3");
  });

  it("drops the Lambda, HF and ssh overrides when packaged", () => {
    const hooks = { KLASS_LAMBDA_BASE_URL: "http://x/api", KLASS_HF_BASE_URL: "http://y", KLASS_SSH: "/tmp/evil/ssh" };
    const out = engineEnv({ ...base, ...hooks }, true);
    for (const k of Object.keys(hooks)) expect(k in out).toBe(false);
  });

  it("keeps them unpackaged", () => {
    const hooks = { KLASS_LAMBDA_BASE_URL: "http://x/api", KLASS_HF_BASE_URL: "http://y", KLASS_SSH: "/tmp/evil/ssh" };
    expect(engineEnv({ ...base, ...hooks }, false)).toMatchObject(hooks);
  });

  it("engineEnv for a packaged app sets PYTHONNOUSERSITE and drops PYTHONHOME", () => {
    const env = engineEnv({ ...base, PYTHONHOME: "/elsewhere" }, true);
    expect(env.PYTHONNOUSERSITE).toBe("1");
    expect("PYTHONHOME" in env).toBe(false);
    const dev = engineEnv({ ...base, PYTHONHOME: "/elsewhere" }, false);
    expect(dev.PYTHONHOME).toBe("/elsewhere");
    expect("PYTHONNOUSERSITE" in dev).toBe(false);
  });
});

describe("the bundle stays unchanged", () => {
  // A fake Python that records its argv and the env it sees, then runs the real python3.
  function recorder() {
    const dir = mkdtempSync(join(tmpdir(), "klass-rec-"));
    const log = join(dir, "calls.log");
    const py = join(dir, "python3");
    writeFileSync(
      py,
      `#!/bin/sh\n{ echo "ARGV $*"; echo "BYTECODE=$PYTHONDONTWRITEBYTECODE"; echo "HOME_SET=\${PYTHONHOME:-unset}"; echo "--"; } >> "${log}"\nexec python3 "$@"\n`,
    );
    chmodSync(py, 0o755);
    return { py, calls: () => readFileSync(log, "utf8").split("--\n").filter(Boolean) };
  }

  for (const packaged of [false, true]) {
    it(`the version check and the engine both run with -B / PYTHONDONTWRITEBYTECODE=1 (packaged=${packaged})`, async () => {
      const was = process.env.PYTHONHOME;
      delete process.env.PYTHONHOME;
      const r = recorder();
      const handle = await startEngine(opts({ python: r.py, packaged }));
      try {
        const [check, engine] = r.calls();
        expect(check).toMatch(/^ARGV -B -c /);
        expect(check).toContain("BYTECODE=1");
        expect(engine).toContain("BYTECODE=1");
      } finally {
        await handle.stop();
        if (was !== undefined) process.env.PYTHONHOME = was;
      }
    });
  }

  it("a packaged app drops PYTHONHOME for the version check too", async () => {
    const was = process.env.PYTHONHOME;
    process.env.PYTHONHOME = "/elsewhere";
    const r = recorder();
    try {
      // the fake runs the real python3 with PYTHONHOME unset by the recorder's own exec only if it was dropped
      const h = await startEngine(opts({ python: r.py, packaged: true }));
      await h.stop();
      expect(r.calls()[0]).toContain("HOME_SET=unset");
    } finally {
      if (was === undefined) delete process.env.PYTHONHOME;
      else process.env.PYTHONHOME = was;
    }
  });
});
