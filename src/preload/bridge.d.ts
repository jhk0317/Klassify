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

export interface KlassBridge {
  api(method: "GET" | "POST" | "DELETE", path: string, body?: unknown): Promise<{ status: number; json: any }>;
  connectEndpoint(input: ConnectInput): Promise<{ endpoint: any; probe: any }>;
  lambdaStart(input: LambdaStartInput): Promise<{ endpoint: any; serving: any }>;
  setSecret(name: RendererSecret, value: string | null): Promise<void>;
  secretStatus(): Promise<Record<RendererSecret, boolean>>;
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
