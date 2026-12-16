import type { KlassBridge } from "../../preload/bridge";

/** Install a window.klass whose methods are vi.fn()s; pass overrides for the ones a test drives. */
export function mockKlass(over: Partial<Record<keyof KlassBridge, unknown>> = {}) {
  const k = {
    api: vi.fn(async (_method: string, path: string) => ({
      status: 200,
      json: path === "/v1/health"
        ? { engine_version: "engine-test", set: { id: "klass-injection", version: "4.3.1" }, probe_version: "probe-1", python: "3.12.0" }
        : path === "/v1/sandbox"
          ? { docker: { state: "missing" } }
          : {},
    })),
    connectEndpoint: vi.fn(),
    setSecret: vi.fn(async () => undefined),
    secretStatus: vi.fn(async () => ({ openrouter: false, lambda: false, huggingface: false })),
    dataDir: vi.fn(async () => "/Users/me/Library/Application Support/Klassify/data"),
    openDataDir: vi.fn(async () => undefined),
    openDockerGuide: vi.fn(async () => undefined),
    getEngineState: vi.fn(async () => ({ state: "ready" })),
    onEngineState: vi.fn(() => () => undefined),
    ...over,
  };
  (window as unknown as { klass: unknown }).klass = k;
  return k;
}
