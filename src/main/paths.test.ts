// @vitest-environment node
import { join } from "path";
import { runtimePaths } from "./paths";

const base = { appPath: "/app/Contents/Resources/app.asar", resourcesPath: "/app/Contents/Resources", userData: "/u", env: {} as NodeJS.ProcessEnv };

describe("runtimePaths", () => {
  it("packaged paths come from the bundle and ignore KLASS_PYTHON and KLASS_SEED_PATH", () => {
    const p = runtimePaths({ ...base, packaged: true, platform: "darwin", env: { KLASS_PYTHON: "/x/py", KLASS_SEED_PATH: "/x/seed.db" } });
    expect(p).toEqual({
      engineDir: "/app/Contents/Resources/engine",
      python: "/app/Contents/Resources/python/bin/python3",
      seedPath: "/app/Contents/Resources/engine/data/bench-4.3.1.db.zip",
      dataDir: join("/u", "data"),
    });
  });

  it("packaged keeps KLASS_DATA_DIR", () => {
    expect(runtimePaths({ ...base, packaged: true, platform: "darwin", env: { KLASS_DATA_DIR: "/t/data" } }).dataDir).toBe("/t/data");
  });

  it("dev paths honour KLASS_PYTHON and KLASS_SEED_PATH", () => {
    const p = runtimePaths({ ...base, packaged: false, platform: "darwin", env: { KLASS_PYTHON: "/x/py", KLASS_SEED_PATH: "/x/seed.db" } });
    expect(p.python).toBe("/x/py");
    expect(p.seedPath).toBe("/x/seed.db");
    expect(p.engineDir).toBe(join(base.appPath, "engine"));
    const d = runtimePaths({ ...base, packaged: false, platform: "darwin" });
    expect(d.python).toBe("python3");
    expect(d.seedPath).toBe(join(base.appPath, "engine", "data", "bench-4.3.1.db"));
  });

  it("packaged Windows Python is python.exe", () => {
    expect(runtimePaths({ ...base, packaged: true, platform: "win32" }).python).toBe(join(base.resourcesPath, "python", "python.exe"));
  });
});
