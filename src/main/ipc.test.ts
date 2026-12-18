// @vitest-environment node
import { ALLOWED_PATHS, createHandlers, registerIpc } from "./ipc";

function deps() {
  const calls: Array<[string, string, unknown]> = [];
  const stored = new Map<string, string>();
  return {
    calls,
    stored,
    d: {
      engine: async (method: string, path: string, body?: unknown) => {
        calls.push([method, path, body]);
        if (path === "/v1/endpoints") return { status: 201, json: { id: "ep_12345678", model: "m" } };
        if (path === "/v1/probes") return { status: 201, json: { id: "pr_12345678", status: "running" } };
        return { status: 200, json: {} };
      },
      secrets: {
        set: (n: string, v: string | null) => (v ? stored.set(n, v) : stored.delete(n)),
        has: (n: string) => stored.has(n),
        get: (n: string) => stored.get(n),
      },
      dataDir: "/tmp/data",
      openPath: async () => "",
      openExternal: async () => undefined,
    },
  };
}

describe("ipc handlers", () => {
  it("engine:request rejects paths outside the allowlist", async () => {
    const { d, calls } = deps();
    const h = createHandlers(d);
    await expect(h.engineRequest("PUT", "/v1/secrets/openrouter", { value: "x" })).rejects.toThrow("forbidden_path");
    expect(calls).toHaveLength(0);
    await expect(h.engineRequest("GET", "/v1/health")).resolves.toMatchObject({ status: 200 });
  });

  it("engine:request allows batch control and result paths, still not secrets", async () => {
    const { d, calls } = deps();
    const h = createHandlers(d);
    await h.engineRequest("POST", "/v1/batches/b1/pause");
    await h.engineRequest("GET", "/v1/results/12?experiment=e");
    await h.engineRequest("GET", "/v1/sets/current");
    expect(calls.map((c) => c[1])).toEqual(["/v1/batches/b1/pause", "/v1/results/12?experiment=e", "/v1/sets/current"]);
    await expect(h.engineRequest("PUT", "/v1/secrets/openrouter", { value: "x" })).rejects.toThrow("forbidden_path");
  });

  it("engine:request never reaches the workers route, which only main calls", async () => {
    const { d, calls } = deps();
    const h = createHandlers(d);
    for (const path of ["/v1/workers/start", "/v1/workers", "/v1/workers/start?x=1"]) {
      await expect(h.engineRequest("POST", path, {})).rejects.toThrow("forbidden_path");
    }
    expect(ALLOWED_PATHS.some((p) => "/v1/workers/start".startsWith(p))).toBe(false);
    expect(calls).toHaveLength(0);
  });

  it("engine:request allows the sandbox routes", async () => {
    const { d, calls } = deps();
    const h = createHandlers(d);
    await h.engineRequest("GET", "/v1/sandbox");
    await h.engineRequest("POST", "/v1/sandbox/prepare", {});
    await h.engineRequest("DELETE", "/v1/sandbox/prepare");
    expect(calls.map((c) => c[1])).toEqual(["/v1/sandbox", "/v1/sandbox/prepare", "/v1/sandbox/prepare"]);
  });

  it("engine:request allows the AgentDojo routes", async () => {
    const { d, calls } = deps();
    const h = createHandlers(d);
    await h.engineRequest("GET", "/v1/agentdojo");
    await h.engineRequest("POST", "/v1/agentdojo/install", { again: true });
    await h.engineRequest("DELETE", "/v1/agentdojo/install");
    await h.engineRequest("POST", "/v1/experiments/e1/agentdojo", { suites: ["travel"] });
    expect(calls.map((c) => c[1])).toEqual(["/v1/agentdojo", "/v1/agentdojo/install", "/v1/agentdojo/install", "/v1/experiments/e1/agentdojo"]);
  });

  it("has no docker:status channel", () => {
    const { d } = deps();
    expect("dockerStatus" in createHandlers(d)).toBe(false);
    const channels: string[] = [];
    registerIpc({ handle: (c: string) => channels.push(c) } as never, createHandlers(d), () => null);
    expect(channels).not.toContain("docker:status");
  });

  it("secrets:set rejects endpoint keys and unknown names from the renderer", async () => {
    const { d, stored } = deps();
    const h = createHandlers(d);
    await expect(h.secretsSet("endpoint:ep_12345678", "x")).rejects.toThrow("forbidden_secret");
    await expect(h.secretsSet("aws", "x")).rejects.toThrow("forbidden_secret");
    await h.secretsSet("openrouter", "sk-or-1");
    expect(stored.get("openrouter")).toBe("sk-or-1");
  });

  it("a Lambda key the keychain cannot keep is put back in the engine as it was, then the error is thrown (I3)", async () => {
    const { d, calls, stored } = deps();
    stored.set("lambda", "lambda-old-1");
    const set = vi.fn(() => {
      throw new Error("keychain_locked");
    });
    const h = createHandlers({ ...d, secrets: { ...d.secrets, set } });
    await expect(h.secretsSet("lambda", "lambda-new-2")).rejects.toThrow("keychain_locked");
    expect(calls).toEqual([
      ["PUT", "/v1/secrets/lambda", { value: "lambda-new-2" }],
      ["PUT", "/v1/secrets/lambda", { value: "lambda-old-1" }],
    ]);
    expect(stored.get("lambda")).toBe("lambda-old-1");
  });

  it("with no Lambda key before, the failed keychain write clears the engine's again", async () => {
    const { d, calls } = deps();
    const h = createHandlers({ ...d, secrets: { ...d.secrets, set: () => { throw new Error("keychain_locked"); } } });
    await expect(h.secretsSet("lambda", "lambda-new-2")).rejects.toThrow("keychain_locked");
    expect(calls.map((c) => c[2])).toEqual([{ value: "lambda-new-2" }, { value: null }]);
  });

  it("a refused restore still throws the keychain's error", async () => {
    const { d, stored } = deps();
    stored.set("lambda", "lambda-old-1");
    let puts = 0;
    const engine = async () => (++puts === 1 ? { status: 204, json: null } : { status: 409, json: { error: "lambda_instance_on" } });
    const h = createHandlers({ ...d, engine, secrets: { ...d.secrets, set: () => { throw new Error("keychain_locked"); } } });
    await expect(h.secretsSet("lambda", "lambda-new-2")).rejects.toThrow("keychain_locked");
    expect(puts).toBe(2);
  });

  it("secrets:status returns booleans only", async () => {
    const { d } = deps();
    const h = createHandlers(d);
    await h.secretsSet("lambda", "secret_1");
    expect(await h.secretsStatus()).toEqual({ openrouter: false, lambda: true, huggingface: false });
  });

  it("endpoints:connect stores the key under the endpoint, pushes it, then starts a probe", async () => {
    const { d, calls, stored } = deps();
    const h = createHandlers(d);
    const out = await h.endpointsConnect({ label: "", call_method: "openai_compatible", base_url: "http://x/v1", model: "m", key: "k-1" });
    expect(stored.get("endpoint:ep_12345678")).toBe("k-1");
    expect(calls.map((c) => `${c[0]} ${c[1]}`)).toEqual(["POST /v1/endpoints", "PUT /v1/secrets/endpoint:ep_12345678", "POST /v1/probes"]);
    expect(out).toEqual({ endpoint: { id: "ep_12345678", model: "m" }, probe: { id: "pr_12345678", status: "running" } });
  });

  it("openDockerGuide opens only the fixed Docker URL", async () => {
    const { d } = deps();
    const openExternal = vi.fn(async () => undefined);
    const h = createHandlers({ ...d, openExternal });
    await h.openDockerGuide();
    expect(openExternal).toHaveBeenCalledTimes(1);
    expect(openExternal).toHaveBeenCalledWith("https://docs.docker.com/get-started/get-docker/");
  });
});

const LAMBDA_INPUT = {
  repo: "org/model", revision: "a".repeat(40), max_model_len: 8192, tool_call_parser: null, parser_auto: true,
  reasoning_parser: null, instance_type: "gpu_1x_a100", region: "us-west-1",
};
const SERVING = { id: "sv_1", endpoint_id: "ep_12345678", state: "launching" };

function lambdaDeps(servingsPost: { status: number; json: unknown }, status: unknown = { servings: [] }) {
  const { d, calls, stored } = deps();
  const sleeps: number[] = [];
  const engine = async (method: string, path: string, body?: unknown) => {
    calls.push([method, path, body]);
    if (path === "/v1/lambda/endpoints") return { status: 201, json: { id: "ep_12345678", model: "org/model" } };
    if (path === "/v1/lambda/servings") return servingsPost;
    if (path === "/v1/lambda") return { status: 200, json: status };
    return { status: 200, json: {} };
  };
  return { d: { ...d, engine, sleep: async (ms: number) => void sleeps.push(ms) }, calls, stored, sleeps };
}

describe("lambdaStart", () => {
  it("lambdaStart stores a 64-hex vLLM key and never returns it", async () => {
    const { d, calls, stored } = lambdaDeps({ status: 201, json: SERVING });
    const out = await createHandlers(d).lambdaStart(LAMBDA_INPUT);
    const key = stored.get("endpoint:ep_12345678");
    expect(key).toMatch(/^[0-9a-f]{64}$/);
    expect(calls.map((c) => `${c[0]} ${c[1]}`)).toEqual(["POST /v1/lambda/endpoints", "PUT /v1/secrets/endpoint:ep_12345678", "POST /v1/lambda/servings"]);
    expect(calls[1][2]).toEqual({ value: key });
    expect(calls[2][2]).toEqual({ endpoint_id: "ep_12345678", instance_type: "gpu_1x_a100", region: "us-west-1", purpose: "connect" });
    expect(out).toEqual({ endpoint: { id: "ep_12345678", model: "org/model" }, serving: SERVING });
    expect(JSON.stringify(out)).not.toContain(key as string);
  });

  it("lambdaStart reuses an endpoint's existing key", async () => {
    const { d, calls, stored } = lambdaDeps({ status: 201, json: SERVING });
    stored.set("endpoint:ep_12345678", "fake-vllm-key-0001");
    await createHandlers(d).lambdaStart(LAMBDA_INPUT);
    expect(stored.get("endpoint:ep_12345678")).toBe("fake-vllm-key-0001");
    expect(calls[1]).toEqual(["PUT", "/v1/secrets/endpoint:ep_12345678", { value: "fake-vllm-key-0001" }]);
  });

  it("a second lambdaStart returns the live serving", async () => {
    const { d } = lambdaDeps({ status: 409, json: { error: "serving_live", serving: SERVING } });
    const out = await createHandlers(d).lambdaStart(LAMBDA_INPUT);
    expect(out.serving).toEqual(SERVING);
  });

  it("a second lambdaStart during the reservation returns the live serving after one status read", async () => {
    const { d, calls, sleeps } = lambdaDeps({ status: 409, json: { error: "serving_live", serving: null } }, { servings: [{ id: "sv_0", endpoint_id: "ep_other" }, SERVING] });
    const out = await createHandlers(d).lambdaStart(LAMBDA_INPUT);
    expect(out.serving).toEqual(SERVING);
    expect(sleeps).toEqual([1000]);
    expect(calls.filter((c) => c[1] === "/v1/lambda")).toHaveLength(1);
  });

  it("a reservation that still shows no serving returns null", async () => {
    const { d } = lambdaDeps({ status: 409, json: { error: "serving_live", serving: null } });
    const out = await createHandlers(d).lambdaStart(LAMBDA_INPUT);
    expect(out).toEqual({ endpoint: { id: "ep_12345678", model: "org/model" }, serving: null });
  });

  it("other serving refusals throw the engine's code, without the key", async () => {
    const { d, stored } = lambdaDeps({ status: 409, json: { error: "no_capacity" } });
    await expect(createHandlers(d).lambdaStart(LAMBDA_INPUT)).rejects.toThrow(/^no_capacity$/);
    expect(stored.get("endpoint:ep_12345678")).toMatch(/^[0-9a-f]{64}$/);
  });

  it("registers the lambda:start channel", () => {
    const { d } = deps();
    const channels: string[] = [];
    registerIpc({ handle: (c: string) => channels.push(c) } as never, createHandlers(d), () => null);
    expect(channels).toContain("lambda:start");
  });

  it("a refused Lambda key change leaves the keychain as it was", async () => {
    const { d, stored } = deps();
    stored.set("lambda", "fake-lambda-key-0001");
    const h = createHandlers({ ...d, engine: async () => ({ status: 409, json: { error: "lambda_instance_on" } }) });
    await expect(h.secretsSet("lambda", "fake-lambda-key-0002")).rejects.toThrow("lambda_instance_on");
    expect(stored.get("lambda")).toBe("fake-lambda-key-0001");
    await expect(h.secretsSet("lambda", null)).rejects.toThrow("lambda_instance_on");
    expect(stored.get("lambda")).toBe("fake-lambda-key-0001");
  });

  it("an accepted Lambda key change is stored after the engine takes it", async () => {
    const { d, stored, calls } = deps();
    await createHandlers(d).secretsSet("lambda", "fake-lambda-key-0002");
    expect(calls[0][1]).toBe("/v1/secrets/lambda");
    expect(stored.get("lambda")).toBe("fake-lambda-key-0002");
  });

  it("allows /v1/lambda paths", async () => {
    const { d, calls } = deps();
    const h = createHandlers(d);
    await h.engineRequest("GET", "/v1/lambda");
    await h.engineRequest("POST", "/v1/lambda/servings", {});
    await h.engineRequest("DELETE", "/v1/lambda/servings/sv_1");
    expect(calls.map((c) => c[1])).toEqual(["/v1/lambda", "/v1/lambda/servings", "/v1/lambda/servings/sv_1"]);
  });

  it("still refuses /v1/secrets from the renderer", async () => {
    const { d, calls } = deps();
    await expect(createHandlers(d).engineRequest("PUT", "/v1/secrets/lambda", { value: "x" })).rejects.toThrow("forbidden_path");
    expect(calls).toHaveLength(0);
  });
});
