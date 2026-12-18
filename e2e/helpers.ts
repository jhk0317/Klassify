import { _electron as electron, type ElectronApplication, type Page } from "@playwright/test";
import { execFileSync, spawn, type ChildProcess } from "child_process";
import { chmodSync, mkdirSync, mkdtempSync, readFileSync, renameSync, writeFileSync } from "fs";
import { tmpdir } from "os";
import { join } from "path";

export const ROOT = join(__dirname, "..");
let fake: ChildProcess | undefined;
export let fakeUrl = "";

export async function startFake() {
  const child = spawn("python3", ["-m", "tests.fake_openai_server", "--port", "0"], { cwd: join(ROOT, "engine"), stdio: ["ignore", "pipe", "inherit"] });
  fake = child;
  const port = await new Promise<number>((resolve, reject) => {
    child.stdout!.once("data", (c: Buffer) => resolve(JSON.parse(c.toString().split("\n")[0]).port));
    child.once("exit", (code) => reject(new Error(`fake server exited ${code}`)));
  });
  fakeUrl = `http://127.0.0.1:${port}/v1`;
}

export function stopFake() {
  fake?.kill();
}

export type FakeDocker = "stopped" | "ready-no-images";

const NO_REGISTRY = "#3 [internal] load metadata for docker.io/library/ubuntu:24.04\n" +
  "#3 ERROR: failed to do request: Head \"https://registry-1.docker.io/v2/library/ubuntu/manifests/24.04\": " +
  "dial tcp: lookup registry-1.docker.io: no such host\n";

/** The fake docker's state (engine/tests/fake_docker.py). "ready-no-images": the daemon answers and holds no image, and
 *  every build prints a registry lookup failure after a few seconds and exits 1. */
const DOCKER_STATES: Record<FakeDocker, object> = {
  stopped: { down: true },
  "ready-no-images": { images: {}, build_log: NO_REGISTRY, build_seconds: 8, build_exit: { "": 1 } },
};

/** Writes a fake `docker` into dir and returns its path. The state path is baked into the script as well, because the
 *  engine hands docker only PATH, HOME and DOCKER_* (sandbox_docker.docker_env). */
function installFakeDocker(dir: string, kind: FakeDocker): { docker: string; state: string } {
  const state = join(dir, "docker-state.json");
  writeFileSync(state, JSON.stringify(DOCKER_STATES[kind]));
  const docker = join(dir, "docker");
  const quote = (s: string) => `'${s.replace(/'/g, `'\\''`)}'`;
  writeFileSync(docker, `#!/bin/sh\nexport FAKE_DOCKER_STATE=${quote(state)}\nexec python3 ${quote(join(ROOT, "engine", "tests", "fake_docker.py"))} "$@"\n`);
  chmodSync(docker, 0o755);
  return { docker, state };
}

export type FakeAgentDojo = "ok" | "network";

const PIP_NO_NETWORK = "WARNING: Retrying (Retry(total=4, connect=None, read=None, redirect=None, status=None)) after " +
  "connection broken by 'NewConnectionError('<pip._vendor.urllib3.connection.HTTPSConnection object at 0x104>: " +
  "Failed to establish a new connection: [Errno 8] nodename nor servname provided, or not known')': /simple/agentdojo/\n" +
  "ERROR: Could not find a version that satisfies the requirement agentdojo==0.1.35 (from versions: none)\n";

/** The fake AgentDojo Python's state (engine/tests/fake_agentdojo_python.py; the rest are its defaults). "ok" installs
 *  and runs every pair in 0.01 s; "network": pip prints a network failure and exits 1. */
const AGENTDOJO_STATES: Record<FakeAgentDojo, object> = {
  ok: { task_seconds: 0.01 },
  network: { task_seconds: 0.01, pip_log: PIP_NO_NETWORK, pip_exit: 1 },
};

const FAKE_AGENTDOJO = join(ROOT, "engine", "tests", "fake_agentdojo_python.py");
const INSTALL_FAKE_AGENTDOJO = [
  "import importlib.util, json, sys",
  "spec = importlib.util.spec_from_file_location('fake_agentdojo_python', sys.argv[1])",
  "fake = importlib.util.module_from_spec(spec)",
  "spec.loader.exec_module(fake)",
  "print(fake.install(sys.argv[2], json.loads(sys.argv[3])))",
].join("\n");

/** Writes the fake AgentDojo Python into dir with the fake's own install() (its state.json and an executable python3,
 *  whose `-m venv` makes the environment's Python the fake too) and returns both paths. No venv, pip or PyPI is
 *  reached. */
function installFakeAgentDojo(dir: string, kind: FakeAgentDojo): { python: string; state: string } {
  mkdirSync(dir);
  const python = execFileSync("python3", ["-I", "-c", INSTALL_FAKE_AGENTDOJO, FAKE_AGENTDOJO, dir, JSON.stringify(AGENTDOJO_STATES[kind])],
    { encoding: "utf8" }).trim();
  return { python, state: join(dir, "state.json") };
}

/** Changes the fake AgentDojo Python's state for its next calls. The file is replaced by a rename, so a call that
 *  reads it meanwhile sees the old state or the new one, never a half-written file. */
export function editFakeAgentDojo(state: string, change: (st: Record<string, unknown>) => void) {
  const st = JSON.parse(readFileSync(state, "utf8"));
  change(st);
  const tmp = `${state}.e2e.tmp`;
  writeFileSync(tmp, JSON.stringify(st));
  renameSync(tmp, state);
}

export interface LambdaFakes { lambdaBase: string; hfBase: string; lambdaState: string }

/** The fake Lambda Cloud API and the fake Hugging Face Hub (engine/tests/fake_lambda_api.py, fake_hf.py), each on its own
 *  port, as startFake starts the fake model server. `lambdaState` is the Lambda fake's state file (editFakeState changes
 *  it); `lambdaCalls` and `hfCalls` are the files that hold one JSON line per request. */
export async function startLambdaFakes(): Promise<LambdaFakes & { lambdaCalls: string; hfCalls: string; stop: () => void }> {
  const dir = mkdtempSync(join(tmpdir(), "klass-e2e-fakes-"));
  const lambdaState = join(dir, "lambda-state.json");
  const hfState = join(dir, "hf-state.json");
  const lambdaCalls = join(dir, "lambda-calls.jsonl");
  const hfCalls = join(dir, "hf-calls.jsonl");
  writeFileSync(lambdaState, JSON.stringify({ calls_file: lambdaCalls }));
  writeFileSync(hfState, JSON.stringify({ calls_file: hfCalls }));
  const children: ChildProcess[] = [];
  const stop = () => children.forEach((c) => c.kill());
  const start = async (module: string, state: string) => {
    const child = spawn("python3", ["-m", module, "--state", state, "--port", "0"], { cwd: join(ROOT, "engine"), stdio: ["ignore", "pipe", "inherit"] });
    children.push(child);
    return new Promise<number>((resolve, reject) => {
      child.stdout!.once("data", (c: Buffer) => resolve(JSON.parse(c.toString().split("\n")[0]).port));
      child.once("exit", (code) => reject(new Error(`${module} exited ${code}`)));
    });
  };
  try {
    const lambdaPort = await start("tests.fake_lambda_api", lambdaState);
    const hfPort = await start("tests.fake_hf", hfState);
    return { lambdaBase: `http://127.0.0.1:${lambdaPort}/api/v1`, hfBase: `http://127.0.0.1:${hfPort}`, lambdaState, lambdaCalls, hfCalls, stop };
  } catch (e) {
    stop();
    throw e;
  }
}

/** Changes a fake's JSON state file (the Lambda fake's, the fake ssh's, the fake AgentDojo Python's). The file is
 *  replaced by a rename, so a request that reads it meanwhile sees the old state or the new one. */
export function editFakeState(state: string, change: (st: Record<string, any>) => void) {
  editFakeAgentDojo(state, change);
}

/** The lines of a fake's calls file, parsed. A missing file is no calls; a last line with no newline yet is one the fake
 *  is still writing, left for the next read. Any other failure (a whole line that does not parse, a read that fails) is
 *  thrown, never read as no calls. */
export function fakeCalls(file: string): Array<Record<string, any>> {
  let text: string;
  try {
    text = readFileSync(file, "utf8");
  } catch (e) {
    if ((e as NodeJS.ErrnoException).code === "ENOENT") return [];
    throw e;
  }
  const lines = text.split("\n");
  lines.pop(); // after the last newline: "" when the file ends with one, else a line still being written
  return lines.filter((l) => l.trim() !== "").map((l) => JSON.parse(l));
}

const FAKE_SSH = join(ROOT, "engine", "tests", "fake_ssh.py");
const INSTALL_FAKE_SSH = [
  "import importlib.util, json, sys",
  "spec = importlib.util.spec_from_file_location('fake_ssh', sys.argv[1])",
  "fake = importlib.util.module_from_spec(spec)",
  "spec.loader.exec_module(fake)",
  "print(fake.install(sys.argv[2], json.loads(sys.argv[3])))",
].join("\n");

/** Writes the fake `ssh` into dir with the fake's own install() (its state file and an executable wrapper with that state
 *  baked in, because the engine hands ssh only a few environment variables) and returns both paths. No ssh runs. */
function installFakeSsh(dir: string): { ssh: string; state: string } {
  mkdirSync(dir);
  const ssh = execFileSync("python3", ["-I", "-c", INSTALL_FAKE_SSH, FAKE_SSH, dir, "{}"], { encoding: "utf8" }).trim();
  return { ssh, state: join(dir, "ssh_state.json") };
}

/** What launch() installed into a data root, kept there so a relaunch with `root` reuses it. */
interface Installed { docker: string; dockerState: string; agentdojoPython: string; agentdojoState: string; ssh: string; sshState: string }

/** `app.evaluate` that makes the quit dialog answer `response` at once (0 keep, 1 terminate, 2 cancel). main shows it
 *  through `dialog.showMessageBox` at call time, so the stub is seen. `quitDialogAsks` says how often it was shown. */
export async function stubQuitDialog(app: ElectronApplication, response: number) {
  await app.evaluate(({ dialog }, r) => {
    (globalThis as any).__quitDialogAsks = 0;
    dialog.showMessageBox = (async () => {
      (globalThis as any).__quitDialogAsks++;
      return { response: r, checkboxChecked: false };
    }) as never;
  }, response);
}

export const quitDialogAsks = (app: ElectronApplication) => app.evaluate(() => (globalThis as any).__quitDialogAsks as number);

/** Starts the app with a temp data dir. `openrouterBase` points the model and judge calls at the fake server. The
 *  engine always gets a fake docker (default: its daemon is stopped), so no test reaches a real Docker daemon whatever
 *  the shell's Docker context; DOCKER_HOST points at no socket in case the fake were ever skipped. It always gets the
 *  fake AgentDojo Python as well (default "ok"), so no test makes a real venv or reaches PyPI; `agentdojoState` is
 *  that fake's state file, for editFakeAgentDojo. It always gets a fake `ssh` (KLASS_SSH; `sshState` is its state file,
 *  for editFakeState), and the Lambda and Hugging Face hooks point at `lambda`'s fakes, or at a closed port when the
 *  option is absent, so no test reaches Lambda, Hugging Face or a real ssh. `root` reuses a data root (and the fakes
 *  installed in it) for a relaunch after a close; `docker` and `agentdojo` then do not apply. */
export async function launch(opts: { openrouterBase?: boolean; docker?: FakeDocker; agentdojo?: FakeAgentDojo; lambda?: LambdaFakes; root?: string } = {}): Promise<{
  app: ElectronApplication; page: Page; agentdojoState: string; sshState: string; root: string;
}> {
  const root = opts.root ?? mkdtempSync(join(tmpdir(), "klass-e2e-"));
  const installedFile = join(root, "e2e-installed.json");
  let fakes: Installed;
  if (opts.root) {
    fakes = JSON.parse(readFileSync(installedFile, "utf8"));
  } else {
    const docker = installFakeDocker(root, opts.docker ?? "stopped");
    const agentdojo = installFakeAgentDojo(join(root, "agentdojo-python"), opts.agentdojo ?? "ok");
    const ssh = installFakeSsh(join(root, "ssh-fake"));
    fakes = { docker: docker.docker, dockerState: docker.state, agentdojoPython: agentdojo.python, agentdojoState: agentdojo.state, ssh: ssh.ssh, sshState: ssh.state };
    writeFileSync(installedFile, JSON.stringify(fakes));
  }
  const env: Record<string, string | undefined> = {
    ...process.env, KLASS_DATA_DIR: join(root, "data"), KLASS_PYTHON: "python3",
    KLASS_DOCKER: fakes.docker, FAKE_DOCKER_STATE: fakes.dockerState, DOCKER_HOST: "unix:///nonexistent/klassify-e2e.sock",
    KLASS_AGENTDOJO_PYTHON: fakes.agentdojoPython,
    KLASS_SSH: fakes.ssh,
    KLASS_LAMBDA_BASE_URL: opts.lambda?.lambdaBase ?? "http://127.0.0.1:9/api/v1",
    KLASS_HF_BASE_URL: opts.lambda?.hfBase ?? "http://127.0.0.1:9",
  };
  delete env.ELECTRON_RENDERER_URL;
  delete env.DOCKER_CONTEXT;
  if (opts.openrouterBase) env.KLASS_OPENROUTER_BASE_URL = fakeUrl;
  const app = await electron.launch({ args: ["."], cwd: ROOT, env: env as Record<string, string> });
  const page = await app.firstWindow();
  return { app, page, agentdojoState: fakes.agentdojoState, sshState: fakes.sshState, root };
}

export async function newExperimentWithModel(page: Page, model: string) {
  await page.getByRole("button", { name: "새 실험" }).click();
  await page.getByLabel("실험 이름").fill("e2e 실험");
  await page.getByRole("button", { name: "만들기" }).click();
  await page.getByLabel("주소").fill(fakeUrl);
  await page.getByLabel("모델 이름").fill(model);
  await page.getByRole("button", { name: "확인하고 추가" }).click();
}
