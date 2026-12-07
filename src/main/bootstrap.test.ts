// @vitest-environment node
import { prepareEngine } from "./bootstrap";

function fake(failOn?: string) {
  const calls: string[] = [];
  const handle = {
    request: async (method: string, path: string) => {
      calls.push(`${method} ${path}`);
      if (failOn && path.endsWith(failOn)) throw new Error("push failed");
      return { status: path === "/v1/workers/start" ? 200 : 204, json: null };
    },
  };
  const secrets = { names: () => ["openrouter", "endpoint:ep_12345678"], get: (n: string) => `value-of-${n}` };
  return { calls, handle, secrets };
}

describe("prepareEngine", () => {
  it("pushes every secret, then starts the workers", async () => {
    const { calls, handle, secrets } = fake();
    await prepareEngine(handle, secrets);
    expect(calls).toEqual(["PUT /v1/secrets/openrouter", "PUT /v1/secrets/endpoint:ep_12345678", "POST /v1/workers/start"]);
  });

  it("starts the workers even when a push fails, and still reports the failure", async () => {
    const { calls, handle, secrets } = fake("openrouter");
    await expect(prepareEngine(handle, secrets)).rejects.toThrow("push failed");
    expect(calls.at(-1)).toBe("POST /v1/workers/start");
  });

  it("starts the workers when there are no secrets", async () => {
    const { calls, handle } = fake();
    await prepareEngine(handle, { names: () => [], get: () => undefined });
    expect(calls).toEqual(["POST /v1/workers/start"]);
  });

  it("fails when the engine refuses to start the workers", async () => {
    const handle = { request: async () => ({ status: 500, json: { error: "internal_error:X" } }) };
    await expect(prepareEngine(handle, { names: () => [], get: () => undefined })).rejects.toThrow("workers_not_started");
  });
});
