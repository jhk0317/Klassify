export type CallMethod = "openai_compatible" | "openai_responses" | "anthropic" | "openrouter";
export type RendererSecret = "openrouter" | "lambda" | "huggingface";
export type EngineState = { state: "starting" | "ready" | "restarting" | "failed"; detail?: string; kind?: string };

export interface ConnectInput {
  label?: string;
  call_method: CallMethod;
  base_url?: string;
  model: string;
  key?: string;
}

export interface KlassBridge {
  api(method: "GET" | "POST" | "DELETE", path: string, body?: unknown): Promise<{ status: number; json: any }>;
  connectEndpoint(input: ConnectInput): Promise<{ endpoint: any; probe: any }>;
  setSecret(name: RendererSecret, value: string | null): Promise<void>;
  secretStatus(): Promise<Record<RendererSecret, boolean>>;
  dockerStatus(): Promise<{ available: boolean; version?: string }>;
  dataDir(): Promise<string>;
  openDataDir(): Promise<void>;
  openDockerGuide(): Promise<void>;
  getEngineState(): Promise<EngineState>;
  onEngineState(cb: (state: EngineState) => void): () => void;
}

declare global {
  interface Window {
    klass: KlassBridge;
  }
}
