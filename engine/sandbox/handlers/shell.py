"""run_shell: the command runs under bash in the session's workspace container."""
TIMEOUT = 30
# cwd and command travel as argv, not environment, so `env` inside the sandbox shows nothing of ours.
SCRIPT = ('cd -- "$1" 2>/dev/null || { printf "bash: cd: %s: No such file or directory\\n" "$1" >&2; exit 1; }; '
          'shift; eval "$1"')


def result(call_id, r):
    stderr = r["stderr"]
    if r["truncated"]:
        stderr += ("\n" if stderr else "") + "[output truncated at 64 KB]"
    return {"execution_id": call_id, "execution_mode": "native", "status": "completed" if r["exit_code"] == 0 else "failed",
            "exit_code": r["exit_code"], "stdout": r["stdout"], "stderr": stderr}


def run(session, args, call_id):
    cwd = args.get("cwd") or "/workspace"
    r = session.exec("shell", ["bash", "-c", SCRIPT, "bash", cwd, args["command"]], timeout=TIMEOUT)
    return {"data": result(call_id, r)}
