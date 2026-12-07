// What main does between the engine's ready line and showing the app: send the keys, then let the engine's workers
// start. A batch resumed after a restart must not call a model before it has its key.
import type { EngineHandle } from "./engine";

type Requester = Pick<EngineHandle, "request">;
interface Keys {
  names(): string[];
  get(name: string): string | undefined;
}

export async function prepareEngine(handle: Requester, secrets: Keys): Promise<void> {
  try {
    for (const name of secrets.names()) {
      await handle.request("PUT", `/v1/secrets/${name}`, { value: secrets.get(name) ?? null });
    }
  } finally {
    // Also when a push failed: the engine's batches carry on with the keys it has.
    const res = await handle.request("POST", "/v1/workers/start", {});
    if (res.status !== 200) throw new Error("workers_not_started");
  }
}
