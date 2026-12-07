// @vitest-environment node
import { mkdtempSync } from "fs";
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
    expect(env.PATH).toBe("/bin");
    expect(base.KLASS_OPENROUTER_BASE_URL).toBe("http://127.0.0.1:9/v1"); // the input is left alone
  });
});
