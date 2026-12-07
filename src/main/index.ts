import { app, BrowserWindow, ipcMain, safeStorage, shell } from "electron";
import { dirname, join } from "path";
import { prepareEngine } from "./bootstrap";
import { dockerStatus } from "./docker";
import { EngineStartError, startEngine, type EngineHandle } from "./engine";
import { runtimePaths } from "./paths";
import { createHandlers, registerIpc } from "./ipc";
import { SecretStore } from "./secrets";

type EngineState = { state: "starting" | "ready" | "restarting" | "failed"; detail?: string; kind?: string };

const RESTART_LIMIT = 3;
const RESTART_WINDOW_MS = 60_000;

const { dataDir, engineDir, python, seedPath } = runtimePaths({
  packaged: app.isPackaged,
  platform: process.platform,
  appPath: app.getAppPath(),
  resourcesPath: process.resourcesPath,
  userData: app.getPath("userData"),
  env: process.env,
});
// Next to the data dir, so a test run with its own KLASS_DATA_DIR never sees the user's real keys.
const secrets = new SecretStore(join(dirname(dataDir), "secrets.json"), safeStorage);

let win: BrowserWindow | null = null;
let engine: EngineHandle | null = null;
let state: EngineState = { state: "starting" };
let restarts: number[] = [];
let quitting = false;

function setState(next: EngineState): void {
  state = next;
  win?.webContents.send("engine:state", state);
}

async function boot(): Promise<void> {
  try {
    const handle = await startEngine({ python, engineDir, dataDir, seedPath, packaged: app.isPackaged });
    await prepareEngine(handle, secrets); // the keys first, then the workers: see bootstrap.ts
    handle.onExit(() => {
      if (engine === handle) engine = null;
      if (quitting) return;
      const now = Date.now();
      restarts = restarts.filter((t) => now - t < RESTART_WINDOW_MS);
      if (restarts.length >= RESTART_LIMIT) {
        setState({ state: "failed", detail: "엔진이 1분 안에 세 번 멈췄습니다." });
        return;
      }
      restarts.push(now);
      setState({ state: "restarting" });
      void boot();
    });
    engine = handle;
    setState({ state: "ready" });
  } catch (e) {
    const err = e instanceof EngineStartError ? e : new EngineStartError("exited", String(e));
    setState({ state: "failed", kind: err.kind, detail: err.detail });
  }
}

function createWindow(): BrowserWindow {
  const w = new BrowserWindow({
    width: 1280,
    height: 860,
    minWidth: 1024,
    minHeight: 680,
    title: "Klassify",
    show: false,
    webPreferences: {
      preload: join(__dirname, "../preload/index.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });
  w.once("ready-to-show", () => w.show());
  // The renderer never opens other windows or navigates away from the app.
  w.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  w.webContents.on("will-navigate", (e) => e.preventDefault());
  if (process.env.ELECTRON_RENDERER_URL) {
    w.loadURL(process.env.ELECTRON_RENDERER_URL);
  } else {
    w.loadFile(join(__dirname, "../renderer/index.html"));
  }
  return w;
}

app.whenReady().then(() => {
  const handlers = createHandlers({
    engine: (method, path, body) => {
      if (!engine) return Promise.reject(new Error("engine_not_ready"));
      return engine.request(method, path, body);
    },
    secrets,
    dockerStatus,
    dataDir,
    openPath: (p) => shell.openPath(p),
    openExternal: (u) => shell.openExternal(u),
  });
  registerIpc(ipcMain, handlers, () => state);
  win = createWindow();
  void boot();
  app.on("activate", () => {
    if (BrowserWindow.getAllWindows().length === 0) win = createWindow();
  });
});

app.on("before-quit", () => {
  quitting = true;
  void engine?.stop();
});

app.on("window-all-closed", () => {
  if (process.platform !== "darwin") app.quit();
});
