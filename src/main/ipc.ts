// What the renderer may ask of main. Keys flow in (to the keychain and the engine), never back out.
import { randomBytes } from "crypto";
import type { IpcMain } from "electron";

export const ALLOWED_PATHS = ["/v1/health", "/v1/endpoints", "/v1/experiments", "/v1/probes", "/v1/models/list", "/v1/sets", "/v1/batches", "/v1/results", "/v1/sandbox", "/v1/agentdojo", "/v1/lambda"];
export const RENDERER_SECRETS = ["openrouter", "lambda", "huggingface"] as const;
const DOCKER_GUIDE_URL = "https://docs.docker.com/get-started/get-docker/";
const METHODS = new Set(["GET", "POST", "DELETE"]);

export type EngineCall = (method: string, path: string, body?: unknown) => Promise<{ status: number; json: unknown }>;

export interface Deps {
  engine: EngineCall;
  secrets: { set(n: string, v: string | null): unknown; has(n: string): boolean; get(n: string): string | undefined };
  dataDir: string;
  openPath(p: string): Promise<string>;
  openExternal(url: string): Promise<void>;
  /** Test seam for the one-second wait in lambdaStart. */
  sleep?(ms: number): Promise<void>;
}

export interface ConnectInput {
  label?: string;
  call_method: string;
  base_url?: string;
  model: string;
  key?: string;
}

export interface LambdaStartInput {
  repo: string;
  revision: string;
  max_model_len: number;
  tool_call_parser: string | null;
  parser_auto: boolean;
  reasoning_parser: string | null;
  instance_type: string;
  region: string;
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
    /** Makes the endpoint, keeps its vLLM key in the keychain (made here, once, never sent to the renderer), starts the
     *  serving. The key is in no return value and no message. */
    async lambdaStart(input: LambdaStartInput) {
      const { instance_type, region, ...model } = input;
      const endpoint = ok(await d.engine("POST", "/v1/lambda/endpoints", model)) as { id: string };
      const name = `endpoint:${endpoint.id}`;
      if (!d.secrets.has(name)) d.secrets.set(name, randomBytes(32).toString("hex"));
      ok(await d.engine("PUT", `/v1/secrets/${name}`, { value: d.secrets.get(name) }));
      const res = await d.engine("POST", "/v1/lambda/servings", { endpoint_id: endpoint.id, instance_type, region, purpose: "connect" });
      if (res.status === 409 && (res.json as { error?: string } | null)?.error === "serving_live") {
        let serving = (res.json as { serving?: unknown }).serving ?? null;
        if (serving === null) {
          // The engine is between reserving the launch and writing its row: look once more.
          await (d.sleep ?? ((ms) => new Promise<void>((r) => setTimeout(r, ms))))(1000);
          const status = ok(await d.engine("GET", "/v1/lambda")) as { servings?: Array<{ endpoint_id?: string }> };
          serving = status.servings?.find((s) => s.endpoint_id === endpoint.id) ?? null;
        }
        return { endpoint, serving };
      }
      return { endpoint, serving: ok(res) };
    },
    async secretsSet(name: string, value: string | null) {
      if (!(RENDERER_SECRETS as readonly string[]).includes(name)) throw new Error("forbidden_secret");
      if (name === "lambda") {
        // The engine may refuse (an instance is billing): then the keychain stays as it was. When the keychain fails
        // after the engine took the new key, the engine gets the old one back, so the two never disagree.
        const previous = d.secrets.get(name) ?? null;
        ok(await d.engine("PUT", `/v1/secrets/${name}`, { value: value || null }));
        try {
          d.secrets.set(name, value || null);
        } catch (e) {
          await d.engine("PUT", `/v1/secrets/${name}`, { value: previous }).catch(() => undefined);
          throw e;
        }
        return;
      }
      d.secrets.set(name, value || null);
      ok(await d.engine("PUT", `/v1/secrets/${name}`, { value: value || null }));
    },
    async secretsStatus() {
      return Object.fromEntries(RENDERER_SECRETS.map((n) => [n, d.secrets.has(n)])) as Record<(typeof RENDERER_SECRETS)[number], boolean>;
    },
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
  ipcMain.handle("lambda:start", (_e, input: LambdaStartInput) => h.lambdaStart(input));
  ipcMain.handle("secrets:set", (_e, name: string, value: string | null) => h.secretsSet(name, value));
  ipcMain.handle("secrets:status", () => h.secretsStatus());
  ipcMain.handle("app:dataDir", () => h.dataDir());
  ipcMain.handle("app:openDataDir", () => h.openDataDir());
  ipcMain.handle("app:openDockerGuide", () => h.openDockerGuide());
  ipcMain.handle("engine:getState", () => getState());
}
