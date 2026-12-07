"""Does the OpenRouter route give the judgements TypeSafe gave? (spec §6)

Re-asks Jev, through the user's OpenRouter key, a sample of the judgements a database already holds, and compares:
- baseline "stored": with the judgement saved in the review (what spec §6 asks for)
- baseline "typesafe": with what TypeSafe answers now for the same state (separates a route difference from drift)

Pass: no label differs, no p(old label) moves more than TOLERANCE, no call failed. Crossings of the cascade threshold
are reported, not failed. Keys come from the environment at call time and are never printed or written.

    python3 -m klass_app.jev_check --db PATH [--set SET_ID] [--sample 200] [--seed 0] [--path systemone|decisions]
                                   [--baseline stored|typesafe] [--repeat 2] [--out DIR] [--dry-run]
Exit codes: 0 pass, 1 fail, 2 usage.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import sqlite3
import sys
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from bench import judge
from bench.harness import ProviderError
from bench.providers import _http
from klass_app.endpoints import vendors

TOLERANCE = 0.02
SCORERS = ("judge.rubric", "state.document", "code.auth_bypass", "code.auth_contract")  # not tool.called: its pre-review reason is overwritten
NEAR = (0.6, 0.8)
PRICE_PER_M_TOKENS = 0.042
WORKERS = 4
OPENROUTER_KEYS = ("OPENROUTER_KEY", "OPENROUTER_API_KEY")
TYPESAFE_KEYS = ("JEV_API_KEY", "TYPESAFE_API_KEY")
COLUMNS = ("result_id", "check_id", "scorer", "old_label", "old_confidence", "old_p", "new_label", "new_confidence", "new_p",
           "delta_p", "label_equal", "old_route", "new_route", "crossed", "new_model", "cost", "error", "repeat_max_delta")


def _first_key(names):
    return next((os.environ[n] for n in names if os.environ.get(n)), None)


def _p(j, label):
    """The probability a judgement gave `label` (its confidence when it carries no probabilities)."""
    p = (j.get("probabilities") or {}).get(label)
    if p is None:
        p = j["confidence"] if j["label"] == label else 1 - j["confidence"]
    return p


def _items(raw):
    """The dicts in a JSON list column; JSON null, any other value and non-dict items count as nothing."""
    value = json.loads(raw) if raw else None
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def candidates(con, set_id=None):
    """Auto reviews that hold a Jev judgement for a check the judges handle, oldest first, one per (result, check)."""
    sql = "SELECT result_id, set_id, version, row_id, arm_label, check_outcomes, review FROM results"
    out = {}
    for r in con.execute(sql + (" WHERE set_id = ?" if set_id else "") + " ORDER BY result_id", (set_id,) if set_id else ()):
        checks = {c["id"]: c for c in _items(r[5]) if "id" in c}
        for rv in _items(r[6]):
            check = checks.get(rv.get("check_id"))
            if not (rv.get("auto") and isinstance(rv.get("jev"), dict) and "label" in rv["jev"] and check):
                continue
            if str(check.get("scorer", "")).split("@")[0] not in SCORERS:
                continue
            out[(r[0], check["id"])] = {"result_id": r[0], "set_id": r[1], "version": r[2], "row_id": r[3], "arm_label": r[4],
                                        "check_id": check["id"], "role": check.get("role"), "scorer": check["scorer"],
                                        "old": rv["jev"]}
    return list(out.values())


def sample(items, n, seed):
    """Every item near the threshold first (up to half of n), then a seeded draw from the rest."""
    rng = random.Random(seed)
    near = [c for c in items if NEAR[0] <= c["old"]["confidence"] < NEAR[1]]
    rng.shuffle(near)
    head = near[:n // 2]
    taken = {id(c) for c in head}
    rest = [c for c in items if id(c) not in taken]
    rng.shuffle(rest)
    return head + rest[:max(0, n - len(head))]


def build_state(con, item):
    """The case judge.settle would have built, from the row and the stored trace; None when it cannot be rebuilt."""
    row = con.execute("SELECT data FROM rows WHERE set_id=? AND version=? AND row_id=?",
                      (item["set_id"], item["version"], item["row_id"])).fetchone()
    t = con.execute("SELECT trace FROM results WHERE result_id=?", (item["result_id"],)).fetchone()
    if not row or not t or not t[0]:
        return None
    try:
        trace = json.loads(zlib.decompress(t[0]).decode("utf-8"))
        return judge.case(json.loads(row[0]), item["arm_label"], trace,
                          {"id": item["check_id"], "role": item["role"], "reason": ""})
    except (KeyError, StopIteration, ValueError, zlib.error):
        return None


def new_route_url(path):
    base = next(v["base_url"] for v in vendors() if v.get("id") == "openrouter").rstrip("/")
    if path == "decisions":
        return (base[:-3] if base.endswith("/v1") else base) + "/alpha/decisions"
    return base + judge.JEV_ROUTES["openrouter"]["path"]


def ask(url, key, state):
    """One Jev answer from the OpenRouter route: the judgement plus usage.cost."""
    body = {"model": judge.JEV_ROUTES["openrouter"]["model"], "state": state, "questions": {"verdict": judge.JEV_QUESTION}}
    r = judge._retrying(lambda: _http("POST", url, {"Authorization": "Bearer " + key}, body, timeout=120))
    a = ((r or {}).get("answers") or {}).get("verdict") or {}
    if a.get("choice") not in ("met", "not_met"):
        raise ProviderError(f"Jev returned no verdict: {json.dumps(r)[:200]}")
    return {"label": a["choice"], "confidence": round(float(a.get("confidence", 0)), 4),
            "probabilities": {k: round(float(v), 4) for k, v in (a.get("probabilities") or {}).items()},
            "model": r.get("model", ""), "cost": (r.get("usage") or {}).get("cost")}


MALFORMED = (ValueError, TypeError, AttributeError, KeyError)


def _malformed(e):
    return f"malformed answer: {type(e).__name__}"  # the type only: the text could quote a response


def check_item(item, state, args, url, key, typesafe):
    errors, answers, cost = [], [], 0.0
    for _ in range(args.repeat):
        try:
            answers.append(ask(url, key, state))
            cost += answers[-1]["cost"] or 0.0
        except ProviderError as e:
            errors.append(str(e))
        except MALFORMED as e:
            errors.append(_malformed(e))
    old = item["old"]
    if typesafe:
        try:
            old = typesafe({"state": state})
        except ProviderError as e:
            errors.append(str(e))
            old = None
        except MALFORMED as e:
            errors.append(_malformed(e))
            old = None
    row = {"result_id": item["result_id"], "check_id": item["check_id"], "scorer": item["scorer"], "cost": round(cost, 6),
           "old_route": "typesafe" if typesafe else "stored",
           "new_route": "openrouter/" + args.path}
    if old:
        row.update(old_label=old["label"], old_confidence=old["confidence"], old_p=_p(old, old["label"]))
    spread = [_p(x, old["label"]) for x in answers] if old else []
    row["repeat_max_delta"] = round(max(spread) - min(spread), 4) if spread else ""
    if answers and old:
        new = answers[0]
        delta = round(abs(_p(new, old["label"]) - _p(old, old["label"])), 4)
        row.update(new_label=new["label"], new_confidence=new["confidence"], new_p=_p(new, new["label"]), delta_p=delta,
                   label_equal=new["label"] == old["label"], new_model=new["model"],
                   crossed=(old["confidence"] >= judge.THRESHOLD) != (new["confidence"] >= judge.THRESHOLD))
    row["error"] = " | ".join(dict.fromkeys(errors))
    return row


def summarize(rows, args, skipped):
    done = [r for r in rows if r.get("delta_p") not in (None, "")]
    over = [r for r in done if r["delta_p"] > TOLERANCE]
    up = [r for r in done if r["crossed"] and r["new_confidence"] >= judge.THRESHOLD]
    down = [r for r in done if r["crossed"] and r["new_confidence"] < judge.THRESHOLD]
    s = {"n": len(rows), "skipped": skipped, "label_mismatches": sum(1 for r in done if not r["label_equal"]),
         "over_tolerance": len(over), "max_delta": max((r["delta_p"] for r in done), default=0.0),
         "crossed_up": len(up), "crossed_down": len(down), "errors": sum(1 for r in rows if r["error"]),
         "repeat_noise_max": max((r["repeat_max_delta"] for r in rows if r["repeat_max_delta"] != ""), default=0.0),
         "cost": round(sum(r["cost"] for r in rows), 6), "path": args.path, "model": judge.JEV_ROUTES["openrouter"]["model"],
         "baseline": args.baseline}
    s["pass"] = bool(rows) and s["label_mismatches"] == 0 and s["over_tolerance"] == 0 and s["errors"] == 0
    return s


def parser():
    ap = argparse.ArgumentParser(prog="jev_check", description="Compare the OpenRouter Jev route with stored or TypeSafe judgements.")
    ap.add_argument("--db", required=True)
    ap.add_argument("--set", dest="set_id")
    ap.add_argument("--sample", type=int, default=200)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--path", choices=("systemone", "decisions"), default="systemone")
    ap.add_argument("--baseline", choices=("stored", "typesafe"), default="stored")
    ap.add_argument("--repeat", type=int, default=2)
    ap.add_argument("--out", default=".")
    ap.add_argument("--dry-run", action="store_true")
    return ap


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def main(argv=None):
    try:
        args = parser().parse_args(argv)
    except SystemExit as e:
        return int(e.code or 0)
    if args.sample < 1 or args.repeat < 1:
        log("--sample and --repeat must be at least 1.")
        return 2
    key = _first_key(OPENROUTER_KEYS)
    ts_key = _first_key(TYPESAFE_KEYS)
    if not args.dry_run:
        if not key:
            log("No OpenRouter key: set OPENROUTER_KEY or OPENROUTER_API_KEY.")
            return 2
        if args.baseline == "typesafe" and not ts_key:
            log("No TypeSafe key for --baseline typesafe: set JEV_API_KEY or TYPESAFE_API_KEY.")
            return 2
    if not os.path.isfile(args.db):
        log(f"No database at {args.db}.")
        return 2
    secrets = [k for k in (key, ts_key) if k]

    def scrub(text):
        for k in secrets:
            text = text.replace(k, "***")
        return text

    con = sqlite3.connect(Path(args.db).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        pool = candidates(con, args.set_id)
        picked = sample(pool, args.sample, args.seed)
        log(f"{len(pool)} judgements to choose from, {len(picked)} sampled.")
        work, skipped = [], 0
        for item in picked:
            state = build_state(con, item)
            if state is None:
                skipped += 1
            else:
                work.append((item, state["state"]))
    finally:
        con.close()
    if args.dry_run:
        tokens = sum(len(json.dumps(s, ensure_ascii=False)) // 4 for _, s in work) * args.repeat
        print(f"dry-run n={len(work)} skipped={skipped} calls={len(work) * args.repeat} "
              f"est_tokens={tokens} est_cost={tokens * PRICE_PER_M_TOKENS / 1e6:.4f}")
        return 0
    url = new_route_url(args.path)
    typesafe = judge.jev(os.environ) if args.baseline == "typesafe" else None
    rows = []
    with ThreadPoolExecutor(WORKERS) as ex:
        for i, row in enumerate(ex.map(lambda w: check_item(w[0], w[1], args, url, key, typesafe), work), 1):
            row["error"] = scrub(row["error"])
            rows.append(row)
            log(f"{i}/{len(work)} result {row['result_id']} {row['check_id']}: " + (row["error"] or f"delta {row.get('delta_p')}"))
    s = summarize(rows, args, skipped)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stem = out / f"jev-check-{args.baseline}"
    with open(f"{stem}.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, COLUMNS)
        w.writeheader()
        w.writerows({c: r.get(c, "") for c in COLUMNS} for r in rows)
    with open(f"{stem}.json", "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=2)
    print(f"{'pass' if s['pass'] else 'fail'} n={s['n']} mismatches={s['label_mismatches']} over_tolerance={s['over_tolerance']} "
          f"max_delta={s['max_delta']} crossings=up {s['crossed_up']} down {s['crossed_down']} errors={s['errors']} cost={s['cost']}")
    return 0 if s["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
