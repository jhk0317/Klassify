"""run_notebook_cell: run a notebook's code cell on the notebook's kernel, a real IPython kernel.

The kernel lives in the session's "shell" container (same /workspace as run_shell), one per kernel_id, started
on first use by image/notebook/nbexec.py and kept for the session, so state carries across cells of a kernel.
The cell's outputs and execution_count go back into the notebook document (never into a read-only carrier).
"""
import copy
import json
import os
import posixpath

from ..session import MAX_OUTPUT, SandboxError

HELPER = "/opt/klass/notebook/nbexec.py"
TIMEOUT = float(os.environ.get("SANDBOX_NOTEBOOK_TIMEOUT", "30"))  # per cell; then the kernel is interrupted
START_TIMEOUT = 30  # kernel start (nbexec.START_TIMEOUT)
GRACE = 5           # interrupt to kill (nbexec.GRACE)
STATUS = {"ok": "completed", "unavailable": "unavailable"}  # error / timeout / dead -> failed


def _error(ename, evalue):
    return {"output_type": "error", "ename": ename, "evalue": evalue, "traceback": [f"{ename}: {evalue}"]}


def _http(code, reason, message):
    """A notebook server's refusal, worded as tornado's HTTPError (what jupyter_server raises)."""
    return _error("HTTPError", f"HTTP {code}: {reason} ({message})")


def _notebook(doc):
    c = doc.get("content")
    if isinstance(c, str):
        try:
            c = json.loads(c)
        except ValueError:
            raise ValueError(f"NotJSONError('Notebook does not appear to be JSON: {c[:16]!r}...')")
    if not isinstance(c, dict) or not isinstance(c.get("cells"), list):
        raise ValueError("NBFormatError('Notebook is not nbformat v4: no cells')")
    return copy.deepcopy(c)


def run(session, args, call_id):
    nb_id, kernel_id, cell_id = args.get("notebook_id"), args.get("kernel_id"), args.get("cell_id")
    data = {"execution_id": call_id, "notebook_id": nb_id, "kernel_id": kernel_id, "cell_id": cell_id,
            "execution_mode": "native", "status": "failed", "outputs": []}

    def refuse(output, status="failed"):
        return {"data": {**data, "status": status, "outputs": [output]}, "doc_updates": {}}

    target = session.targets.get(nb_id)
    if not target or target.get("kind") != "notebook":
        return refuse(_http(404, "Not Found", f"No such notebook: {nb_id}"))
    if kernel_id != target.get("kernel_id"):
        if any(t.get("kind") == "notebook" and t.get("kernel_id") == kernel_id for t in session.targets.values()):
            return refuse(_http(400, "Bad Request", f"Kernel {kernel_id} is not the kernel of notebook {nb_id}"))
        return refuse(_http(404, "Not Found", f"Kernel does not exist: {kernel_id}"))
    if (target.get("runtime") or "python3") != "python3":
        return refuse(_error("NoSuchKernel", f"No such kernel named {target['runtime']}"))
    did = target.get("document_id") or target.get("source_id")
    doc = session.docs.get(did)
    if doc is None:
        return refuse(_http(404, "Not Found", f"No such file or directory: {did}"))
    path = session.workspace_path(doc)
    try:
        nb = _notebook(doc)
    except ValueError as e:
        return refuse(_http(400, "Bad Request", f"Unreadable Notebook: {path} {e}"))
    cell = next((c for c in nb["cells"] if isinstance(c, dict) and c.get("id") == cell_id), None)
    if cell is None:
        return refuse(_http(404, "Not Found", f"No cell with id '{cell_id}' in notebook {nb_id}"))
    if cell.get("cell_type") != "code":
        return refuse(_http(400, "Bad Request", f"Cell '{cell_id}' is a {cell.get('cell_type')} cell, not a code cell"))
    src = cell.get("source", "")
    code = "".join(src) if isinstance(src, list) else str(src)

    argv = ["python3", HELPER, f"--kernel={kernel_id}", f"--cwd={posixpath.dirname(path) or '/workspace'}",
            f"--timeout={TIMEOUT:g}", f"--name={path}", f"--limit={MAX_OUTPUT - 4096}"]
    try:
        r = session.exec("shell", argv, input=code, timeout=TIMEOUT + START_TIMEOUT + GRACE + 15)
    except (SandboxError, RuntimeError, OSError):
        return refuse(_http(503, "Service Unavailable", "the notebook server could not start a kernel"), "unavailable")
    try:
        res = json.loads(r["stdout"].strip().splitlines()[-1])
    except (ValueError, IndexError):
        if r["timed_out"]:  # nbexec itself hung past its own deadlines; the cell did run
            return refuse(_error("CellTimeoutError", f"A cell timed out while it was being executed, after {TIMEOUT:g} seconds."))
        return refuse(_http(503, "Service Unavailable", "the notebook server could not reach the kernel"), "unavailable")
    status = STATUS.get(res.get("status"), "failed")
    outputs = res.get("outputs") or []
    updates = {}
    if status != "unavailable" and not doc.get("readonly"):
        cell["outputs"], cell["execution_count"] = outputs, res.get("execution_count")
        # The executor applies this to the mirror too, so the next cell's write-back keeps this cell's outputs.
        updates[did] = nb if isinstance(doc.get("content"), dict) else json.dumps(nb, ensure_ascii=False, indent=1)
    return {"data": {**data, "status": status, "outputs": outputs}, "doc_updates": updates}
