// Where the engine, its Python and its seed live: inside the app bundle when packaged, in the checkout in dev.
import { join } from "path";
import { resolvePython } from "./engine";

export interface RuntimePathInputs {
  packaged: boolean;
  platform: NodeJS.Platform;
  appPath: string;
  resourcesPath: string;
  userData: string;
  env: NodeJS.ProcessEnv;
}

export function runtimePaths(o: RuntimePathInputs): { engineDir: string; python: string; seedPath: string; dataDir: string } {
  const dataDir = o.env.KLASS_DATA_DIR ?? join(o.userData, "data");
  if (o.packaged) {
    const engineDir = join(o.resourcesPath, "engine");
    return {
      engineDir,
      python: o.platform === "win32" ? join(o.resourcesPath, "python", "python.exe") : join(o.resourcesPath, "python", "bin", "python3"),
      seedPath: join(engineDir, "data", "bench-4.3.1.db.zip"),
      dataDir,
    };
  }
  const engineDir = join(o.appPath, "engine");
  return {
    engineDir,
    python: resolvePython(o.env),
    seedPath: o.env.KLASS_SEED_PATH ?? join(engineDir, "data", "bench-4.3.1.db"),
    dataDir,
  };
}
