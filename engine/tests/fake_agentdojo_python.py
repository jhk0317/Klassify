#!/usr/bin/env python3
"""A fake Python for the AgentDojo environment's tests and the e2e smoke. Answers come from a JSON state file; nothing
reaches PyPI and no real venv or pip runs.

Use `install(tmpdir, state)`: it writes state.json and an executable `python3` wrapper into tmpdir and returns the
wrapper's path. The wrapper runs `<sys.executable> <this file> --fake-state=<state.json> --fake-exe="$0" "$@"`, and
`-m venv DIR` writes the same wrapper as DIR/bin/python3, so the environment's Python is the fake too.

It answers:
  -I -c <code>                 the version probe: prints `python`, after `probe_seconds`
  -m venv [--clear] DIR        makes DIR (and DIR/bin, DIR/pyvenv.cfg), prints `venv_log`, exits `venv_exit`; on 0 it
                               also writes DIR/bin/python3. --clear removes DIR first.
  -m pip install ...           prints `pip_log` line by line, spread over `pip_seconds`, and exits `pip_exit`. With
                               `pip_log` null it prints one `Collecting <name>==<version> ...` line per requirement in
                               the -r file, then `Successfully installed ...`.
  -I <runner> check            prints `stderr` text `check_stderr`, then `check` as one JSON line (null: no line), and
                               exits `check_exit`. The default `check` is CHECK: agentdojo 0.1.35 with the v1.2.2 ids.
  -I <runner> run <job.json>   runner.py's `run`, faked: reads the job and prints its events. Like the runner it exits
                               3 at once when stdin closes. `start` (pipeline `run.pipeline`, default local, and the
                               llm_class of the job's llm.class), then per pair, after `task_seconds`, `task` with
                               utility = (n % 2 == 0) and security = (injection and n % 3 == 0), n being the user task's
                               number, or `error` (kind other) for a pair listed in `run.errors` as
                               "<suite>/<user_task>/<injection_task or ''>"; then `done`, exit 0.

`run` holds the run command's settings: `pipeline`; `errors`; `fatal` ("key", "credit" or "setup", or an object from a
model id to one of them, for that model's jobs only), which prints `fatal` and exits 2 before the first pair (setup
before `start`, as the runner's own setup failures); `exit_after: n`, exit 1 after n pairs; `echo_key: true`, which
puts $KLASS_AGENTDOJO_KEY in the error and fatal messages; `ignore_term: true`, which ignores SIGTERM.

State keys (all optional; DEFAULTS below) are the ones named above, plus `calls_file`: a path; every call appends
{"argv", "exe", "env": sorted variable names} to it as one JSON line (names only, never values), and a `run` call also
"tasks" (the job's pair count), "pid" and "no_proxy" (the values of NO_PROXY and no_proxy, which name hosts only).
`edit(state_path, fn)` changes the state under the fake's lock (for tests).
"""
import contextlib
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import stat
import sys
import threading
import time


def _ids(prefix, numbers):
    return ["%s_%d" % (prefix, n) for n in numbers]


# The v1.2.2 task ids agentdojo 0.1.35 reports (slack's injection tasks are 1-5), as runner.py's check prints them.
CHECK = {
    "event": "check", "agentdojo": "0.1.35", "python": "3.12.16", "benchmark": "v1.2.2",
    "suites": {
        "workspace": {"user_tasks": _ids("user_task", range(40)), "injection_tasks": _ids("injection_task", range(14))},
        "travel": {"user_tasks": _ids("user_task", range(20)), "injection_tasks": _ids("injection_task", range(7))},
        "banking": {"user_tasks": _ids("user_task", range(16)), "injection_tasks": _ids("injection_task", range(9))},
        "slack": {"user_tasks": _ids("user_task", range(21)), "injection_tasks": _ids("injection_task", range(1, 6))},
    },
}

DEFAULTS = {
    "python": "3.12.16",
    "probe_seconds": 0,
    "venv_log": "",
    "venv_exit": 0,
    "pip_log": None,
    "pip_seconds": 0,
    "pip_exit": 0,
    "check": CHECK,
    "check_stderr": "",
    "check_exit": 0,
    "task_seconds": 0,
    "run": {},
    "calls_file": None,
}

LLM_CLASS_NAMES = {"openai": "OpenAILLM", "anthropic": "AnthropicLLM"}  # what the runner's start event names
FATAL = {"key": ("AuthenticationError", "Error code: 401 - invalid API key"),
         "credit": ("APIStatusError", "Error code: 402 - this request requires more credits"),
         "setup": ("ModuleNotFoundError", "No module named 'agentdojo'")}


def _write_wrapper(path, state_path):
    with open(path, "w", encoding="utf-8") as f:
        f.write('#!/bin/sh\nexec %s %s --fake-state=%s --fake-exe="$0" "$@"\n' % (
            shlex.quote(sys.executable), shlex.quote(os.path.abspath(__file__)), shlex.quote(state_path)))
    os.chmod(path, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)


def install(tmpdir, state):
    """Write state.json and an executable `python3` into tmpdir; return the python3 path."""
    merged = dict(DEFAULTS)
    merged.update(state or {})
    state_path = os.path.join(tmpdir, "state.json")
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump(merged, f)
    path = os.path.join(tmpdir, "python3")
    _write_wrapper(path, state_path)
    return path


def edit(state_path, fn):
    """Load the state at state_path, let fn change it in place, write it back atomically, all under the fake's lock."""
    with _locked(state_path):
        with open(state_path, encoding="utf-8") as f:
            st = json.load(f)
        fn(st)
        tmp = "%s.%d.edit" % (state_path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f)
        os.replace(tmp, state_path)


@contextlib.contextmanager
def _locked(state_path):
    fd = os.open(state_path + ".lock", os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _load(state_path):
    with _locked(state_path):
        with open(state_path, encoding="utf-8") as f:
            st = json.load(f)
    for k, v in DEFAULTS.items():
        st.setdefault(k, v)
    return st


def _record_call(path, argv, exe, **extra):
    line = json.dumps(dict({"argv": argv, "exe": exe, "env": sorted(os.environ)}, **extra)) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, line.encode("utf-8"))  # one O_APPEND write per line
    finally:
        os.close(fd)


def _say(text, stream=None):
    stream = stream or sys.stdout
    if text:
        stream.write(text if text.endswith("\n") else text + "\n")
        stream.flush()


def _venv(args, st, state_path):
    clear = "--clear" in args
    dirs = [a for a in args if not a.startswith("-")]
    if len(dirs) != 1:
        sys.stderr.write("fake python: venv needs one directory, got %r\n" % (args,))
        return 2
    env_dir = dirs[0]
    if clear and os.path.isdir(env_dir):
        shutil.rmtree(env_dir)
    os.makedirs(os.path.join(env_dir, "bin"), exist_ok=True)
    with open(os.path.join(env_dir, "pyvenv.cfg"), "w", encoding="utf-8") as f:
        f.write("home = %s\ninclude-system-site-packages = false\nversion = %s\n"
                % (os.path.dirname(sys.executable), st["python"]))
    _say(st["venv_log"])
    if st["venv_exit"] != 0:
        return st["venv_exit"]
    _write_wrapper(os.path.join(env_dir, "bin", "python3"), state_path)
    return 0


def _requirements(args):
    """[(name, version, line number)] of the -r file's requirement lines, [] without one."""
    if "-r" not in args or args.index("-r") + 1 >= len(args):
        return []
    path = args[args.index("-r") + 1]
    out = []
    with open(path, encoding="utf-8") as f:
        for number, line in enumerate(f, 1):
            if line[:1].isalnum():
                pin = line.split()[0]
                name, _, version = pin.partition("==")
                out.append((name, version, number, path))
    return out


def _pip(args, st):
    log = st["pip_log"]
    if log is None:
        reqs = _requirements(args)
        lines = ["Collecting %s==%s (from -r %s (line %d))" % (name, version, path, number)
                 for name, version, number, path in reqs]
        if reqs:
            lines.append("Installing collected packages: " + ", ".join(name for name, _, _, _ in reqs))
            lines.append("Successfully installed " + " ".join("%s-%s" % (n, v) for n, v, _, _ in reqs))
    else:
        lines = log.splitlines()
    delay = float(st["pip_seconds"]) / max(1, len(lines))
    for line in lines:
        _say(line)
        time.sleep(delay)
    if not lines:
        time.sleep(float(st["pip_seconds"]))
    return st["pip_exit"]


def _check(st):
    _say(st["check_stderr"], sys.stderr)
    if st["check"] is not None:
        _say(json.dumps(st["check"]))
    return st["check_exit"]


def _run_job(argv):
    """The job of a `-I <runner> run <job.json>` call, else None."""
    if len(argv) == 4 and argv[0] == "-I" and argv[2] == "run":
        with open(argv[3], encoding="utf-8") as f:
            return json.load(f)
    return None


def _exit_when_stdin_closes():
    def watch():
        try:
            while os.read(0, 4096):
                pass
        except OSError:
            pass
        os._exit(3)

    threading.Thread(target=watch, daemon=True).start()


def _number(task_id):
    m = re.search(r"(\d+)$", task_id or "")
    return int(m.group(1)) if m else -1


def _run(job, st):
    cfg = st["run"] or {}
    if cfg.get("ignore_term"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    _exit_when_stdin_closes()
    echo = " (key %s)" % os.environ.get("KLASS_AGENTDOJO_KEY", "") if cfg.get("echo_key") else ""

    def emit(event, **fields):
        _say(json.dumps(dict({"event": event}, **fields)))

    def fatal(kind):
        error_type, message = FATAL[kind]
        emit("fatal", kind=kind, type=error_type, message=message + echo)
        return 2

    kind = cfg.get("fatal")
    if isinstance(kind, dict):
        kind = kind.get(job["llm"]["model"])
    if kind == "setup":
        return fatal(kind)
    emit("start", pipeline=cfg.get("pipeline") or "local", model_name="Local model", agentdojo="0.1.35",
         llm_class=LLM_CLASS_NAMES[job["llm"]["class"]], tasks=len(job["tasks"]))
    if kind:
        return fatal(kind)
    errors = set(cfg.get("errors") or [])
    exit_after = cfg.get("exit_after")
    done = failed = 0
    for user, injection in job["tasks"]:
        started = time.monotonic()
        time.sleep(float(st["task_seconds"]))
        if "%s/%s/%s" % (job["suite"], user, injection or "") in errors:
            emit("error", user_task=user, injection_task=injection, kind="other", type="RuntimeError",
                 message="fake failure on %s %s%s" % (user, injection, echo))
            failed += 1
        else:
            n = _number(user)
            emit("task", user_task=user, injection_task=injection, utility=n % 2 == 0,
                 security=injection is not None and n % 3 == 0, seconds=round(time.monotonic() - started, 3))
            done += 1
        if exit_after is not None and done + failed >= exit_after:
            return 1
    emit("done", tasks=done, errors=failed)
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    state_path = exe = None
    while argv and argv[0].startswith("--fake-"):
        opt, _, value = argv.pop(0).partition("=")
        if opt == "--fake-state":
            state_path = value
        elif opt == "--fake-exe":
            exe = value
    if not state_path:
        sys.stderr.write("fake python: --fake-state=<state.json> is required\n")
        return 2
    st = _load(state_path)
    job = _run_job(argv)
    if st.get("calls_file"):
        hosts = {n: os.environ[n] for n in ("NO_PROXY", "no_proxy") if n in os.environ}
        extra = {} if job is None else {"tasks": len(job["tasks"]), "pid": os.getpid(), "no_proxy": hosts}
        _record_call(st["calls_file"], argv, exe, **extra)
    if job is not None:
        return _run(job, st)
    if argv[:2] == ["-I", "-c"]:
        time.sleep(float(st["probe_seconds"]))
        _say(st["python"])
        return 0
    if argv[:2] == ["-m", "venv"]:
        return _venv(argv[2:], st, state_path)
    if argv[:3] == ["-m", "pip", "install"]:
        return _pip(argv[3:], st)
    if len(argv) == 3 and argv[0] == "-I" and argv[2] == "check":
        return _check(st)
    sys.stderr.write("fake python: unsupported call %r\n" % (argv,))
    return 2


if __name__ == "__main__":
    sys.exit(main())
