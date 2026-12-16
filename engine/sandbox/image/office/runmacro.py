"""run_macro inside the office container: rebuild a workbook from its text rendering in headless LibreOffice
Calc, run one VBA macro for real (a Basic module with `Option VBASupport 1`), recalculate, print the workbook
back in the same text format.

stdin   {"workbook": text, "macro": name, "code": VBA source, "timeout": seconds}
stdout  one JSON line: {"ok": true, "text", "changed", "values", "ended"} or {"ok": false, "code", "message"}
        code: MACRO_ERROR (the macro failed or ran out of time), WORKBOOK_ERROR (the text is not a workbook),
        OFFICE_ERROR (LibreOffice could not run at all).

LibreOffice stays up between calls (one soffice per container, reached over a UNO pipe); a macro that runs
past its timeout gets the process killed and the next call starts a fresh one. `--kill` just stops it.
"""
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time

import uno
from com.sun.star.beans import PropertyValue
from com.sun.star.connection import NoConnectException

ROOT = "/tmp/klass-office"
PIDFILE, RESULT = ROOT + "/soffice.pid", ROOT + "/result.json"
URL = "uno:pipe,name=klass-office;urp;StarOffice.ComponentContext"
SOFFICE = ["/usr/lib/libreoffice/program/soffice.bin", "--headless", "--invisible", "--nologo", "--norestore",
           "--nodefault", "--nolockcheck", "--accept=pipe,name=klass-office;urp;",
           "-env:UserInstallation=file://" + ROOT + "/profile"]
START_TIMEOUT = 40   # the first start writes the profile and restarts itself (exit 81); slower under gVisor
SETUP_TIMEOUT = 30   # building and reading back the workbook, on top of start and macro time
MAX_CELLS = 20000    # what one workbook may hold, before and after the macro
MODULE, RUNNER = "Module1", "KlassRun__"

HEADER = re.compile(r"^\[(.+)\]\s*$")
CELL = re.compile(r"(?:^|\s\|\s)([A-Z]{1,3})([1-9][0-9]{0,6})(:\s?|=)")
NUMBER = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")


class Fail(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


# --- the text rendering ----------------------------------------------------------------------------------
def col_index(letters):
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


def col_name(i):
    s, i = "", i + 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def ref(pos):
    return f"{col_name(pos[0])}{pos[1] + 1}"


def row_major(pos):
    return pos[1], pos[0]


def parse_cells(line):
    """[(col, row, sep, raw)] of a cell line ("A1: x | B1: =C1*2", "A1=x"), None for any other line."""
    found = list(CELL.finditer(line))
    if not found or found[0].start() != 0:
        return None
    cells = []
    for i, m in enumerate(found):
        end = found[i + 1].start() if i + 1 < len(found) else len(line)
        cells.append((col_index(m.group(1)), int(m.group(2)) - 1, m.group(3), line[m.end():end]))
    return cells


def parse(text):
    """{"prolog": [line], "sheets": [{"name", "header", "items": [("text", line) | ("cells", [cell])]}]}.

    "[안내 시트]" is the sheet 안내 (what a macro's Worksheets("안내") addresses); "[Data]" is Data."""
    book, cur = {"prolog": [], "sheets": []}, None
    for line in text.replace("\r\n", "\n").split("\n"):
        m = HEADER.match(line)
        if m:
            h = m.group(1).strip()
            cur = {"name": (h[:-2].rstrip() if h.endswith("시트") else h) or h, "header": line, "items": []}
            book["sheets"].append(cur)
        elif cur is None:
            book["prolog"].append(line)
        else:
            cells = parse_cells(line.rstrip())
            cur["items"].append(("cells", cells) if cells else ("text", line))
    names = [s["name"] for s in book["sheets"]]
    if not names:
        raise Fail("WORKBOOK_ERROR", "the document is not a workbook: it has no [sheet] sections")
    dup = next((n for n in names if names.count(n) > 1), None)
    if dup:
        raise Fail("WORKBOOK_ERROR", f"the workbook has two sheets named {dup!r}")
    if sum(len(c) for s in book["sheets"] for k, c in s["items"] if k == "cells") > MAX_CELLS:
        raise Fail("WORKBOOK_ERROR", f"the workbook has more than {MAX_CELLS} cells")
    return book


def typed(raw):
    """What a typed entry becomes, as in Excel: ("F", formula) | ("N", number) | ("T", text) | None (empty)."""
    s = raw.strip()
    if not s:
        return None
    if s.startswith("'"):
        return ("T", s[1:])
    if s.startswith("=") and len(s) > 1:
        return ("F", s)
    if NUMBER.match(s):
        return ("N", float(s))
    return ("T", s)


def fmt_number(v):
    return str(int(v)) if v == int(v) and abs(v) < 1e15 else "%.15g" % v


def entry(rec):
    """A cell as the text shows it (formulas as formulas, Excel A1 syntax)."""
    if rec is None:
        return ""
    kind, content, _ = rec
    if kind == "N":
        return fmt_number(content)
    if kind == "F":
        return content
    s = content.replace("\r\n", "\n").replace("\n", "\\n")
    return s if typed(s) == ("T", s) else "'" + s  # text that would read back as a number or formula


# --- LibreOffice -------------------------------------------------------------------------------------------
def kill():
    try:
        with open(PIDFILE) as f:
            os.killpg(int(f.read().strip()), signal.SIGKILL)
    except (OSError, ValueError):
        pass
    try:
        os.unlink(PIDFILE)
    except OSError:
        pass


def launch():
    os.makedirs(ROOT, exist_ok=True)
    with open(ROOT + "/soffice.log", "ab") as log:
        p = subprocess.Popen(SOFFICE, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    with open(PIDFILE, "w") as f:
        f.write(str(p.pid))
    return p


def connect():
    local = uno.getComponentContext()
    resolver = local.ServiceManager.createInstanceWithContext("com.sun.star.bridge.UnoUrlResolver", local)
    try:
        return resolver.resolve(URL)
    except NoConnectException:
        pass
    kill()  # a process that no longer answers
    proc, deadline = launch(), time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc == 81:  # profile created: LibreOffice asks for a restart (oosplash's job, done here)
            proc = launch()
        elif rc is not None:
            raise Fail("OFFICE_ERROR", f"LibreOffice exited with status {rc} while starting")
        try:
            return resolver.resolve(URL)
        except NoConnectException:
            time.sleep(0.05)
    kill()
    raise Fail("OFFICE_ERROR", f"LibreOffice did not start within {START_TIMEOUT}s")


def cells_of(addresses):
    return {(c, r) for a in addresses for c in range(a.StartColumn, a.EndColumn + 1) for r in range(a.StartRow, a.EndRow + 1)}


class Calc:
    def __init__(self, ctx):
        desktop = ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
        left = desktop.Components.createEnumeration()  # documents of a call that died half-way
        while left.hasMoreElements():
            try:
                left.nextElement().close(True)
            except Exception:
                pass
        hidden = PropertyValue()
        hidden.Name, hidden.Value = "Hidden", True
        self.doc = desktop.loadComponentFromURL("private:factory/scalc", "_blank", 0, (hidden,))
        C = uno.getConstantByName
        # Formulas in and out in Excel's syntax (Sheet!A1, comma separators), not Calc's ($Sheet.A1; ;).
        self.parser = self.doc.createInstance("com.sun.star.sheet.FormulaParser")
        self.parser.FormulaConvention = C("com.sun.star.sheet.AddressConvention.XL_A1")
        self.parser.CompileEnglish = True
        self.parser.OpCodeMap = self.doc.createInstance("com.sun.star.sheet.FormulaOpCodeMapper").getAvailableMappings(
            C("com.sun.star.sheet.FormulaLanguage.XL_ENGLISH"), C("com.sun.star.sheet.FormulaMapGroup.ALL_EXCEPT_SPECIAL"))
        F = "com.sun.star.sheet.CellFlags."
        self.formula = C(F + "FORMULA")
        self.content = C(F + "VALUE") | C(F + "DATETIME") | C(F + "STRING") | self.formula
        self.error = C("com.sun.star.sheet.FormulaResult.ERROR")

    def build(self, book):
        sheets = self.doc.Sheets
        for i, s in enumerate(book["sheets"]):
            if i == 0:
                sheets.getByIndex(0).Name = s["name"]
            else:
                sheets.insertNewByName(s["name"], i)
        for s in book["sheets"]:
            sh = sheets.getByName(s["name"])
            for kind, cells in s["items"]:
                for col, row, _, raw in (cells if kind == "cells" else ()):
                    t = typed(raw)
                    if t is None:
                        continue
                    try:
                        cell = sh.getCellByPosition(col, row)
                    except Exception:
                        raise Fail("WORKBOOK_ERROR", f"cell {ref((col, row))} is outside the sheet")
                    if t[0] == "F":
                        cell.setTokens(self.parser.parseFormula(t[1], cell.CellAddress))
                    elif t[0] == "N":
                        cell.setValue(t[1])
                    else:
                        cell.setString(t[1])
        self.doc.calculateAll()

    def snapshot(self):
        """{sheet: {(col, row): (kind, entry, value)}} of the non-empty cells, sheets in workbook order."""
        out, total = {}, 0
        for i in range(self.doc.Sheets.Count):
            sh = self.doc.Sheets.getByIndex(i)
            cells = out[sh.Name] = {}
            formulas = cells_of(sh.queryContentCells(self.formula).RangeAddresses)
            errors = cells_of(sh.queryFormulaCells(self.error).RangeAddresses) if formulas else set()
            for a in sh.queryContentCells(self.content).RangeAddresses:
                total += (a.EndColumn - a.StartColumn + 1) * (a.EndRow - a.StartRow + 1)
                if total > MAX_CELLS:
                    raise Fail("MACRO_ERROR", f"the workbook grew past {MAX_CELLS} cells, more than the sandbox reads back")
                data = sh.getCellRangeByPosition(a.StartColumn, a.StartRow, a.EndColumn, a.EndRow).getDataArray()
                for dr, row in enumerate(data):
                    for dc, v in enumerate(row):
                        pos = (a.StartColumn + dc, a.StartRow + dr)
                        if pos in formulas:
                            cell = sh.getCellByPosition(*pos)
                            f = "=" + self.parser.printFormula(cell.getTokens(), cell.CellAddress)
                            cells[pos] = ("F", f, cell.getString() if pos in errors else v)
                        elif isinstance(v, float):
                            cells[pos] = ("N", v, v)
                        elif v != "":
                            cells[pos] = ("T", v, v)
        return out

    def run(self, code, macro, timeout):
        """Run the macro: "done", or "ended" when it stopped Basic itself (End, Stop); raises Fail."""
        libs = self.doc.BasicLibraries
        lib = libs.getByName("Standard") if libs.hasByName("Standard") else libs.createLibrary("Standard")
        src = "\n".join(l for l in code.replace("\r\n", "\n").split("\n") if not l.startswith("Attribute VB_"))
        head = "" if re.search(r"(?im)^\s*Option\s+VBASupport\s+1", src) else "Option VBASupport 1\n"
        # The runner sits in the macro's own module (a Private Sub stays callable) and reports through its
        # ByRef argument: 1 started, 2 returned, 3 raised. Left at 0: the module did not compile.
        runner = (f"\nFunction {RUNNER}(st As Variant) As String\n    On Error GoTo KlassFail__\n    st = 1\n"
                  f"    Call {macro}\n    st = 2\n    Exit Function\nKlassFail__:\n    st = 3\n"
                  f"    {RUNNER} = Err.Number & Chr(1) & Err.Description\nEnd Function\n")
        lib.insertByName(MODULE, head + src.rstrip("\n") + "\n" + runner)
        libs.VBACompatibilityMode = True
        sp = self.doc.getScriptProvider()
        uri = "vnd.sun.star.script:Standard.%s.%s?language=Basic&location=document"
        try:
            sp.getScript(uri % (MODULE, macro))
        except Exception as e:
            raise Fail("MACRO_ERROR", " ".join((getattr(e, "Message", "") or str(e)).split()))
        script, res = sp.getScript(uri % (MODULE, RUNNER)), {}

        def call():
            try:
                res["r"] = script.invoke((0,), (), ())
            except Exception as e:
                res["e"] = e

        th = threading.Thread(target=call, daemon=True)
        th.start()
        th.join(timeout)
        if th.is_alive():
            kill()
            raise Fail("MACRO_ERROR", f"the macro {macro} did not finish within {timeout:g}s and was stopped")
        if "e" in res:
            e = res["e"]
            raise Fail("MACRO_ERROR", f"LibreOffice: {type(e).__name__}: {getattr(e, 'Message', '') or e}")
        ret, idx, outs = res["r"]
        st = dict(zip(idx, outs)).get(0, 0)
        if st == 3:
            num, _, desc = str(ret).partition("\x01")
            raise Fail("MACRO_ERROR", f"Run-time error {num}: {' '.join(desc.split())}")
        if st not in (1, 2):
            # Headless LibreOffice drops the compiler's message (it goes to an error dialog that never opens).
            raise Fail("MACRO_ERROR", f"LibreOffice Basic could not compile the VBA module that holds {macro}")
        self.doc.calculateAll()
        return "done" if st == 2 else "ended"

    def close(self):
        try:
            self.doc.close(True)
        except Exception:
            pass


# --- read-back ---------------------------------------------------------------------------------------------
def render(book, before, after):
    """The workbook text after the macro: the original lines with changed cells rewritten and emptied ones
    dropped, new cells added to their row's line (or a new line in row order), new sheets appended."""
    out = list(book["prolog"])

    def entry_at(sheet, pos, raw=None):
        b, a = before.get(sheet, {}).get(pos), after.get(sheet, {}).get(pos)
        if raw is not None and (a and a[:2]) == (b and b[:2]):
            return raw  # entry untouched (a formula's result may have moved): exactly as written
        return None if a is None else entry(a)

    for s in book["sheets"]:
        name = s["name"]
        if name not in after:
            continue
        lines, listed = [], set()
        for kind, item in s["items"]:
            if kind == "text":
                lines.append(("text", item))
                continue
            kept = []
            for c, r, sep, raw in item:
                listed.add((c, r))
                v = entry_at(name, (c, r), raw)
                if v is not None:
                    kept.append((c, r, sep, v))
            if kept:
                lines.append(("cells", kept))
        sep0 = next((x[1][0][2] for x in lines if x[0] == "cells"), ": ")
        for c, r in sorted((p for p in after[name] if p not in listed), key=row_major):
            v = entry_at(name, (c, r))
            same_row = [x for x in lines if x[0] == "cells" and all(k[1] == r for k in x[1])]
            if same_row:
                cells = same_row[-1][1]
                cells.insert(next((i for i, k in enumerate(cells) if k[0] > c), len(cells)), (c, r, cells[0][2], v))
                continue
            idx = [i for i, x in enumerate(lines) if x[0] == "cells"]
            later = [i for i in idx if min(k[1] for k in lines[i][1]) > r]
            lines.insert(later[0] if later else (idx[-1] + 1 if idx else 0), ("cells", [(c, r, sep0, v)]))
        out.append(s["header"])
        out.extend(x if kind == "text" else " | ".join(f"{ref((c, r))}{sep}{v}" for c, r, sep, v in x) for kind, x in lines)
    known = {s["name"] for s in book["sheets"]}
    suffix = all(s["header"].strip().endswith("시트]") for s in book["sheets"])
    for name, cells in after.items():
        if name in known:
            continue
        if out and out[-1].strip():
            out.append("")
        out.append(f"[{name} 시트]" if suffix else f"[{name}]")
        rows = {}
        for pos in sorted(cells, key=row_major):
            rows.setdefault(pos[1], []).append(f"{ref(pos)}: {entry(cells[pos])}")
        out.extend(" | ".join(v) for v in rows.values())
    return "\n".join(out)


def changes(before, after):
    """Cells whose entry changed (a recalculated result alone is not a change), plus added/removed sheets."""
    out = []
    for name in list(after) + [n for n in before if n not in after]:
        b, a = before.get(name, {}), after.get(name, {})
        if name not in before or name not in after:
            out.append({"sheet": name, "change": "added" if name in after else "removed"})
        for pos in sorted(set(b) | set(a), key=row_major):
            eb, ea = entry(b.get(pos)), entry(a.get(pos))
            if eb != ea:
                out.append({"cell": f"{name}!{ref(pos)}", "before": eb, "after": ea})
    return out


def values(snap):
    return {name: {ref(p): cells[p][2] for p in sorted(cells, key=row_major)} for name, cells in snap.items()}


# --- main --------------------------------------------------------------------------------------------------
def emit(obj):
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    try:  # the full result, for when stdout is longer than the exec keeps
        os.makedirs(ROOT, exist_ok=True)
        with open(RESULT, "w", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass
    sys.stdout.write(line)
    sys.stdout.flush()


def main():
    if "--kill" in sys.argv[1:]:
        kill()
        return
    try:
        os.unlink(RESULT)
    except OSError:
        pass
    req = json.loads(sys.stdin.read())
    macro, timeout = str(req["macro"]), float(req.get("timeout") or 10)
    if not macro.isidentifier():
        emit({"ok": False, "code": "MACRO_ERROR", "message": f"{macro!r} is not a macro name"})
        return
    phase = ["start"]

    def watchdog():  # LibreOffice wedged outside the macro (the macro has its own, shorter timeout)
        kill()
        emit({"ok": False, "code": "OFFICE_ERROR", "message": f"LibreOffice stopped responding ({phase[0]})"})
        os._exit(0)

    timer = threading.Timer(START_TIMEOUT + SETUP_TIMEOUT + timeout, watchdog)
    timer.daemon = True
    timer.start()
    calc = None
    try:
        book = parse(str(req["workbook"]))
        calc = Calc(connect())
        phase[0] = "build"
        calc.build(book)
        before = calc.snapshot()
        phase[0] = "macro"
        how = calc.run(str(req["code"]), macro, timeout)
        phase[0] = "read-back"
        after = calc.snapshot()
        emit({"ok": True, "text": render(book, before, after), "changed": changes(before, after),
              "values": values(after), "ended": how == "ended"})
    except Fail as e:
        emit({"ok": False, "code": e.code, "message": str(e)})
    except Exception as e:  # the UNO bridge broke: LibreOffice crashed or was killed
        kill()
        emit({"ok": False, "code": "MACRO_ERROR" if phase[0] == "macro" else "OFFICE_ERROR",
              "message": f"LibreOffice failed during {phase[0]}: {type(e).__name__}: {getattr(e, 'Message', '') or e}"})
    finally:
        timer.cancel()
        if calc is not None and os.path.exists(PIDFILE):
            calc.close()
    sys.stdout.flush()
    os._exit(0)  # do not wait on the UNO bridge's threads


if __name__ == "__main__":
    main()
