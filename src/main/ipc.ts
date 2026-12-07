// What the renderer may ask of main. Keys flow in (to the keychain and the engine), never back out.
import type { IpcMain } from "electron";

export const ALLOWED_PATHS = ["/v1/health", "/v1/endpoints", "/v1/experiments", "/v1/probes", "/v1/models/list", "/v1/sets", "/v1/batches", "/v1/results"];
export const RENDERER_SECRETS = ["openrouter", "lambda", "huggingface"] as const;
const DOCKER_GUIDE_URL = "https://docs.docker.com/get-started/get-docker/";
const METHODS = new Set(["GET", "POST", "DELETE"]);

type EngineCall = (method: string, path: string, body?: unknown) => Promise<{ status: number; json: unknown }>;

export interface Deps {
  engine: EngineCall;
  secrets: { set(n: string, v: string | null): unknown; has(n: string): boolean; get(n: string): string | undefined };
  dockerStatus(): Promise<{ available: boolean; version?: string }>;
  dataDir: string;
  openPath(p: string): Promise<string>;
  openExternal(url: string): Promise<void>;
}

export interface ConnectInput {
  label?: string;
  call_method: string;
  base_url?: string;
  model: string;
  key?: string;
}

function allowed(method: string, path: string): boolean {
  if (!METHODS.has(method) || path.includes("..")) return false;
  const bare = path.split("?")[0];
  return ALLOWED_PATHS.some((p) => bare === p || bare.startsWith(`${p}/`));
}

function ok(res: { status: number; json: unknown }): unknown {
  if (res.status >= 200 && res.status < 300) return res.json;
  const code = (res.json as { error?: string } | null)?.error;
  throw new Error(code ?? `engine_${res.status}`);
}

export function createHandlers(d: Deps) {
  return {
    async engineRequest(method: string, path: string, body?: unknown) {
      if (!allowed(method, path)) throw new Error("forbidden_path");
      return d.engine(method, path, body);
    },
    async endpointsConnect(input: ConnectInput) {
      const endpoint = ok(await d.engine("POST", "/v1/endpoints", {
        label: input.label || input.model, call_method: input.call_method, base_url: input.base_url ?? "", model: input.model,
      })) as { id: string };
      if (input.key) {
        d.secrets.set(`endpoint:${endpoint.id}`, input.key);
        ok(await d.engine("PUT", `/v1/secrets/endpoint:${endpoint.id}`, { value: input.key }));
      }
      const probe = ok(await d.engine("POST", "/v1/probes", { endpoint_id: endpoint.id }));
      return { endpoint, probe };
    },
    async secretsSet(name: string, value: string | null) {
      if (!(RENDERER_SECRETS as readonly string[]).includes(name)) throw new Error("forbidden_secret");
      d.secrets.set(name, value || null);
      ok(await d.engine("PUT", `/v1/secrets/${name}`, { value: value || null }));
    },
    async secretsStatus() {
      return Object.fromEntries(RENDERER_SECRETS.map((n) => [n, d.secrets.has(n)])) as Record<(typeof RENDERER_SECRETS)[number], boolean>;
    },
    dockerStatus: () => d.dockerStatus(),
    async dataDir() {
      return d.dataDir;
    },
    async openDataDir() {
      await d.openPath(d.dataDir);
    },
    async openDockerGuide() {
      await d.openExternal(DOCKER_GUIDE_URL);
    },
  };
}

export type Handlers = ReturnType<typeof createHandlers>;

export function registerIpc(ipcMain: IpcMain, h: Handlers, getState: () => unknown): void {
  ipcMain.handle("engine:request", (_e, method: string, path: string, body?: unknown) => h.engineRequest(method, path, body));
  ipcMain.handle("endpoints:connect", (_e, input: ConnectInput) => h.endpointsConnect(input));
  ipcMain.handle("secrets:set", (_e, name: string, value: string | null) => h.secretsSet(name, value));
  ipcMain.handle("secrets:status", () => h.secretsStatus());
  ipcMain.handle("docker:status", () => h.dockerStatus());
  ipcMain.handle("app:dataDir", () => h.dataDir());
  ipcMain.handle("app:openDataDir", () => h.openDataDir());
  ipcMain.handle("app:openDockerGuide", () => h.openDockerGuide());
  ipcMain.handle("engine:getState", () => getState());
}
