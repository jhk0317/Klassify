// @vitest-environment node
import { onSystemShutdown, runQuitFlow, type QuitDeps } from "./lambdaQuit";
import ko from "../renderer/src/copy/ko";

type Plan = Record<string, unknown>;
const PLAN: Plan = { action: "ask", gpu: "A6000", count: 1, cents_per_hour: 109, spent_cents: 320, watchdog: true, watchdog_hours: 12 };

function fake(plan: Plan | "throw" | "hang", quit: { status?: number; json?: unknown } | "throw" | "hang" = { json: { ok: true } }, response = 0, timeoutMs = 3000) {
  const calls: string[] = [];
  const bodies: unknown[] = [];
  const boxes: Array<Record<string, unknown>> = [];
  const notes: Array<[string, string]> = [];
  const opened: string[] = [];
  const hang = () => new Promise<never>(() => {});
  const deps: QuitDeps = {
    engine: async (method, path, body) => {
      calls.push(`${method} ${path}`);
      bodies.push(body);
      if (path === "/v1/lambda/quit-plan") {
        if (plan === "throw") throw new Error("down");
        if (plan === "hang") return hang();
        return { status: 200, json: plan };
      }
      if (quit === "throw") throw new Error("down");
      if (quit === "hang") return hang();
      return { status: quit.status ?? 200, json: quit.json ?? { ok: true } };
    },
    showMessageBox: async (opts) => {
      boxes.push(opts as Record<string, unknown>);
      return { response };
    },
    notify: (title, body) => notes.push([title, body]),
    openExternal: async (u) => void opened.push(u),
    timeoutMs,
  };
  return { deps, calls, bodies, boxes, notes, opened };
}

describe("runQuitFlow", () => {
  it("quits at once when nothing bills", async () => {
    const f = fake({ ...PLAN, action: "none" });
    expect(await runQuitFlow(f.deps, { systemShutdown: false })).toBe("quit");
    expect(f.calls).toEqual(["GET /v1/lambda/quit-plan"]);
    expect(f.boxes).toHaveLength(0);
  });

  it("quits at once with no engine", async () => {
    const f = fake(PLAN);
    f.deps.engine = null;
    expect(await runQuitFlow(f.deps, { systemShutdown: false })).toBe("quit");
  });

  it("terminates and notifies when nothing runs", async () => {
    const f = fake({ ...PLAN, action: "terminate" });
    expect(await runQuitFlow(f.deps, { systemShutdown: false })).toBe("quit");
    expect(f.notes).toEqual([[ko.app.name, ko.lambda.quit.terminating]]);
    expect(f.calls).toEqual(["GET /v1/lambda/quit-plan", "POST /v1/lambda/quit"]);
    expect(f.bodies[1]).toEqual({ action: "terminate" });
    expect(f.boxes).toHaveLength(0);
  });

  it("shows the failure box and still quits when terminate fails", async () => {
    for (const quit of [{ json: { ok: false } }, { status: 500, json: {} }, "throw" as const]) {
      const f = fake({ ...PLAN, action: "terminate" }, quit, 0);
      expect(await runQuitFlow(f.deps, { systemShutdown: false })).toBe("quit");
      expect(f.boxes).toHaveLength(1);
      expect(f.boxes[0].message).toBe(ko.lambda.quit.failed);
      expect(f.boxes[0].buttons).toEqual([ko.lambda.quit.openDashboard, ko.lambda.quit.close]);
      expect(f.boxes[0].defaultId).toBe(0);
      expect(f.boxes[0].cancelId).toBe(1);
      expect(f.opened).toEqual(["https://cloud.lambdalabs.com/instances"]);
    }
  });

  it("the failure box's Close button opens nothing", async () => {
    const f = fake({ ...PLAN, action: "terminate" }, { json: { ok: false } }, 1);
    expect(await runQuitFlow(f.deps, { systemShutdown: false })).toBe("quit");
    expect(f.opened).toEqual([]);
  });

  it("a terminate that does not answer within 12 s fails the same way", async () => {
    vi.useFakeTimers();
    try {
      const f = fake({ ...PLAN, action: "terminate" }, "hang");
      const p = runQuitFlow(f.deps, { systemShutdown: false });
      await vi.advanceTimersByTimeAsync(12_001);
      expect(await p).toBe("quit");
      expect(f.boxes).toHaveLength(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("asks with the three buttons, and keep posts keep", async () => {
    const f = fake({ ...PLAN, action: "ask", gpu: "A6000", cents_per_hour: 109, spent_cents: 320 }, undefined, 0);
    expect(await runQuitFlow(f.deps, { systemShutdown: false })).toBe("quit");
    expect(f.boxes).toHaveLength(1);
    const box = f.boxes[0];
    expect(box.message).toBe(ko.lambda.quit.keepTitle);
    expect(box.buttons).toEqual(["켜 두고 닫기", "종료하고 닫기", "취소"]);
    expect(box.defaultId).toBe(0);
    expect(box.cancelId).toBe(2);
    expect(String(box.detail)).toContain("A6000 시간당 $1.09, 지금까지 약 $3.20");
    expect(String(box.detail).split("\n")[1]).toBe(ko.lambda.quit.watchdogLine({ watchdog: true, watchdog_hours: 12 }));
    expect(f.calls.at(-1)).toBe("POST /v1/lambda/quit");
    expect(f.bodies.at(-1)).toEqual({ action: "keep" });
  });

  it("the second button terminates", async () => {
    const f = fake(PLAN, undefined, 1);
    expect(await runQuitFlow(f.deps, { systemShutdown: false })).toBe("quit");
    expect(f.bodies.at(-1)).toEqual({ action: "terminate" });
    expect(f.notes).toEqual([[ko.app.name, ko.lambda.quit.terminating]]);
  });

  it("cancel keeps the app open", async () => {
    const f = fake(PLAN, undefined, 2);
    expect(await runQuitFlow(f.deps, { systemShutdown: false })).toBe("cancel");
    expect(f.calls).toEqual(["GET /v1/lambda/quit-plan"]);
  });

  it("a notification that throws never stops the terminate (M4)", async () => {
    const f = fake({ ...PLAN, action: "terminate" });
    f.deps.notify = () => {
      throw new Error("no notification center");
    };
    expect(await runQuitFlow(f.deps, { systemShutdown: false })).toBe("quit");
    expect(f.calls).toEqual(["GET /v1/lambda/quit-plan", "POST /v1/lambda/quit"]);
    expect(f.bodies[1]).toEqual({ action: "terminate" });
  });

  it("a notification that throws at shutdown still quits after a failed terminate (M4)", async () => {
    const f = fake({ ...PLAN, action: "terminate" }, { json: { ok: false } });
    f.deps.notify = () => {
      throw new Error("no notification center");
    };
    expect(await runQuitFlow(f.deps, { systemShutdown: true })).toBe("quit");
    expect(f.bodies.at(-1)).toEqual({ action: "terminate" });
    expect(f.boxes).toHaveLength(0);
  });

  it("system shutdown never shows a dialog", async () => {
    const ask = fake(PLAN);
    expect(await runQuitFlow(ask.deps, { systemShutdown: true })).toBe("quit");
    expect(ask.boxes).toHaveLength(0);
    expect(ask.bodies.at(-1)).toEqual({ action: "keep" });

    const term = fake({ ...PLAN, action: "terminate" }, { json: { ok: false } });
    expect(await runQuitFlow(term.deps, { systemShutdown: true })).toBe("quit");
    expect(term.boxes).toHaveLength(0);
    expect(term.bodies.at(-1)).toEqual({ action: "terminate" });
    expect(term.notes).toEqual([
      [ko.app.name, ko.lambda.quit.terminating],
      [ko.app.name, ko.lambda.quit.failed],
    ]);
    expect(term.opened).toEqual([]);
  });

  it("an engine that does not answer within 3 s does not block quitting", async () => {
    const f = fake("hang", undefined, 0, 50);
    expect(await runQuitFlow(f.deps, { systemShutdown: false })).toBe("quit");
    expect(f.boxes).toHaveLength(0);
    const g = fake("throw");
    expect(await runQuitFlow(g.deps, { systemShutdown: false })).toBe("quit");
  });

  it("a plan answered with an error status quits", async () => {
    const f = fake(PLAN);
    f.deps.engine = async () => ({ status: 500, json: {} });
    expect(await runQuitFlow(f.deps, { systemShutdown: false })).toBe("quit");
  });

  it("the watchdog line follows the settings", () => {
    expect(ko.lambda.quit.watchdogLine({ watchdog: true, watchdog_hours: 12 })).toBe("앱의 신호가 끊기고 12시간이 지나면 인스턴스가 스스로 종료됩니다.");
    expect(ko.lambda.quit.watchdogLine({ watchdog: true, watchdog_hours: null })).toBe("제한 없음으로 두어 스스로 종료되지 않습니다. 돌아오지 못하면 Lambda 대시보드에서 직접 종료하세요.");
    expect(ko.lambda.quit.watchdogLine({ watchdog: false, watchdog_hours: 12 })).toBe("돌아오지 못하면 Lambda 대시보드에서 직접 종료하세요.");
  });
});

describe("onSystemShutdown (M5)", () => {
  it("marks the shutdown before it holds it and quits", () => {
    const order: string[] = [];
    onSystemShutdown(
      { preventDefault: () => void order.push("preventDefault") },
      () => void order.push("mark"),
      () => void order.push("quit"),
    );
    expect(order).toEqual(["mark", "preventDefault", "quit"]);
  });

  it("an event without preventDefault, or none, still marks and quits", () => {
    for (const e of [undefined, {}]) {
      const order: string[] = [];
      onSystemShutdown(e, () => void order.push("mark"), () => void order.push("quit"));
      expect(order).toEqual(["mark", "quit"]);
    }
  });

  it("a preventDefault that throws still quits as a shutdown", () => {
    const order: string[] = [];
    const e = {
      preventDefault: () => {
        throw new Error("not cancelable");
      },
    };
    onSystemShutdown(e, () => void order.push("mark"), () => void order.push("quit"));
    expect(order).toEqual(["mark", "quit"]);
  });
});
