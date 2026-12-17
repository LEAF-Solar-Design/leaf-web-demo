#!/usr/bin/env python3
"""Compare Studio-emulator probe receipts with real-AutoCAD probe receipts (program cad-parity-20261216, slice P2).

P1 (run_emulator_probes.py) and P2 (run_autocad_probes.py) replay the same sequences.json and write one receipt per
(probe, event) in the same shape. This script diffs the two sets so "it worked in Studio but not in AutoCAD"
becomes a diff with a rule id on it (rules: program cad-parity-20261216, contracts/RULES.md).

    python compare_probes.py compare --studio <dir> --autocad <dir> --out <report.json> [--sequences FILE]
    python compare_probes.py --self-test

Normalization, both sides alike:
- handles are ignored; layer names compare case-insensitively;
- a point with no z equals the same point at z = 0 ([x, y] == [x, y, 0]); a missing POINT `z` reads as 0;
- a closed polyline whose last vertex repeats its first drops the repeat;
- entities sort by type, then geometry; numbers compare with a 1e-6 tolerance.

Each event gets one verdict:
- `match`: same entities and the same status;
- `diff`: names the first differing entity (changed, missing in AutoCAD, or extra in AutoCAD) or the status, and the
  rule the event exercises: run L1; args L2 (not armed), L4 (armed) or L5 (after toggle_stop); toggle_start and
  click L3; toggle_stop L5; undo L8;
- `unknown`: a receipt is missing, or either side has status `driver_error`. Never counted as a match.

It prints a short table, writes the report, and exits 0 only if every event matches; 1 otherwise; 2 on usage or
unreadable input. --self-test builds its fixtures in a temporary directory and runs offline.
Python 3.11, standard library only.
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SEQUENCES = HERE / "sequences.json"
TOLERANCE = 1e-6
SCHEMA = "leaf.cad-parity.compare/v1"
GEOMETRY_KEYS = ("center", "radius", "vertices", "closed", "z")


class InputError(Exception):
    """A receipt directory or sequences file cannot be read."""


# ---- normalization --------------------------------------------------------------------------------------------

def _num(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _point(p) -> list | None:
    if not isinstance(p, list) or len(p) < 2 or not all(_num(v) for v in p[:3]):
        return None
    return [float(p[0]), float(p[1]), float(p[2]) if len(p) > 2 else 0.0]


def normalize_entity(ent: dict) -> dict:
    """The comparable form of one receipt entity (handles and unknown keys dropped)."""
    out: dict = {"type": str(ent.get("type", "")).upper(), "layer": str(ent.get("layer") or "").upper()}
    if "center" in ent:
        out["center"] = _point(ent["center"])
    if "radius" in ent:
        out["radius"] = float(ent["radius"]) if _num(ent["radius"]) else None
    if isinstance(ent.get("vertices"), list):
        vertices = [_point(v) for v in ent["vertices"]]
        closed = bool(ent.get("closed"))
        if closed and len(vertices) > 2 and _same_point(vertices[0], vertices[-1]):
            vertices = vertices[:-1]
        out["vertices"] = vertices
    out["closed"] = bool(ent.get("closed"))
    if out["type"] == "POINT" or "z" in ent:
        out["z"] = float(ent["z"]) if _num(ent.get("z")) else 0.0
    return out


def _same_point(a, b) -> bool:
    return a is not None and b is not None and all(abs(x - y) <= TOLERANCE for x, y in zip(a, b))


def _sort_key(ent: dict) -> tuple:
    def rounded(value):
        if isinstance(value, list):
            return tuple(rounded(v) for v in value)
        if _num(value):
            return round(value, 6) + 0.0
        return value if value is not None else ()
    return (ent["type"], ent["layer"]) + tuple((key, rounded(ent.get(key))) for key in GEOMETRY_KEYS)


def normalize_entities(entities) -> list[dict]:
    rows = [normalize_entity(e) for e in entities or [] if isinstance(e, dict)]
    return sorted(rows, key=lambda e: repr(_sort_key(e)))


def _equal(a, b) -> bool:
    if _num(a) and _num(b):
        return abs(a - b) <= TOLERANCE
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_equal(x, y) for x, y in zip(a, b))
    return a == b


def differing_fields(a: dict, b: dict) -> list[str]:
    keys = ["type", "layer"] + [k for k in GEOMETRY_KEYS if k in a or k in b]
    return [k for k in keys if not _equal(a.get(k), b.get(k))]


def first_entity_diff(studio: list[dict], autocad: list[dict]) -> dict | None:
    """Match equal entities; the first unmatched one (sorted order) is the reported difference."""
    remaining = list(autocad)
    unmatched_studio = []
    for ent in studio:
        hit = next((i for i, other in enumerate(remaining) if not differing_fields(ent, other)), None)
        if hit is None:
            unmatched_studio.append(ent)
        else:
            remaining.pop(hit)
    if not unmatched_studio and not remaining:
        return None
    # A same-type pair left on both sides is one changed entity, not one missing plus one extra.
    for ent in unmatched_studio:
        other = next((o for o in remaining if o["type"] == ent["type"]), None)
        if other is not None:
            return {"kind": "changed", "type": ent["type"], "fields": differing_fields(ent, other),
                    "studio": ent, "autocad": other}
    if unmatched_studio:
        ent = unmatched_studio[0]
        return {"kind": "missing_in_autocad", "type": ent["type"], "studio": ent, "autocad": None}
    ent = remaining[0]
    return {"kind": "extra_in_autocad", "type": ent["type"], "studio": None, "autocad": ent}


# ---- rules ----------------------------------------------------------------------------------------------------

def event_rules(events: list) -> list[str]:
    """The rule each event exercises, from the event and the toggle state the sequence has reached."""
    rules = []
    armed = stopped = False
    for ev in events:
        op = ev.get("op") if isinstance(ev, dict) else None
        if op == "run":
            rules.append("L1")
            stopped = False
        elif op == "args":
            rules.append("L4" if armed else "L5" if stopped else "L2")
        elif op == "toggle_start":
            rules.append("L3")
            armed, stopped = True, False
        elif op == "click":
            rules.append("L3")
        elif op == "toggle_stop":
            rules.append("L5")
            armed, stopped = False, True
        elif op == "undo":
            rules.append("L8")
        else:
            rules.append("?")
    return rules


# ---- receipts -------------------------------------------------------------------------------------------------

def load_receipts(root: Path, probe: str) -> dict[int, dict]:
    """event_index -> receipt from <root>/<probe>/NN-<op>.json (or receipts.json when no per-event files)."""
    folder = root / probe
    found: dict[int, dict] = {}
    if not folder.is_dir():
        return found
    files = sorted(p for p in folder.glob("*.json") if p.name[:2].isdigit() and p.name[2:3] == "-")
    try:
        if files:
            docs = [json.loads(p.read_text(encoding="utf-8")) for p in files]
        elif (folder / "receipts.json").is_file():
            docs = json.loads((folder / "receipts.json").read_text(encoding="utf-8"))
        else:
            docs = []
    except (OSError, ValueError) as ex:
        raise InputError(f"{folder}: unreadable receipt: {ex}") from ex
    for doc in docs if isinstance(docs, list) else []:
        if isinstance(doc, dict) and isinstance(doc.get("event_index"), int):
            found[doc["event_index"]] = doc
    return found


def probe_list(sequences: dict | None, studio: Path, autocad: Path) -> list[tuple[str, list]]:
    if sequences and isinstance(sequences.get("probes"), list):
        return [(s["probe"], s.get("events") or []) for s in sequences["probes"]
                if isinstance(s, dict) and isinstance(s.get("probe"), str)]
    names = sorted({p.name for root in (studio, autocad) if root.is_dir() for p in root.iterdir()
                    if p.is_dir() and not p.name.startswith(("_", "."))})
    out = []
    for name in names:
        receipts = load_receipts(studio, name) or load_receipts(autocad, name)
        out.append((name, [receipts[i].get("event") or {} for i in sorted(receipts)]))
    return out


# ---- compare --------------------------------------------------------------------------------------------------

def compare_event(probe: str, index: int, event: dict, rule: str, studio: dict | None, autocad: dict | None) -> dict:
    verdict = {"probe": probe, "event_index": index, "op": (event or {}).get("op"), "rule": rule}
    missing = [side for side, doc in (("studio", studio), ("autocad", autocad)) if doc is None]
    if missing:
        return {**verdict, "verdict": "unknown", "reason": "no receipt from " + " and ".join(missing)}
    errors = [side for side, doc in (("studio", studio), ("autocad", autocad)) if doc.get("status") == "driver_error"]
    if errors:
        reasons = "; ".join(f"{side}: {(studio if side == 'studio' else autocad).get('message', '')}"[:300]
                            for side in errors)
        return {**verdict, "verdict": "unknown", "reason": "driver_error (" + reasons + ")"}
    diff = first_entity_diff(normalize_entities(studio.get("entities")), normalize_entities(autocad.get("entities")))
    if diff is not None:
        return {**verdict, "verdict": "diff", "first_diff": diff,
                "status": {"studio": studio.get("status"), "autocad": autocad.get("status")}}
    if studio.get("status") != autocad.get("status"):
        return {**verdict, "verdict": "diff",
                "first_diff": {"kind": "status", "studio": studio.get("status"), "autocad": autocad.get("status"),
                               "code": {"studio": studio.get("code"), "autocad": autocad.get("code")}}}
    return {**verdict, "verdict": "match"}


def compare(studio: Path, autocad: Path, sequences: dict | None = None,
            probes: list[str] | None = None) -> dict:
    verdicts = []
    for name, events in probe_list(sequences, studio, autocad):
        if probes and name not in probes:
            continue
        left, right = load_receipts(studio, name), load_receipts(autocad, name)
        rules = event_rules(events)
        count = max([len(events)] + [i + 1 for i in list(left) + list(right)])
        for index in range(count):
            event = events[index] if index < len(events) else (left.get(index) or right.get(index) or {}).get("event") or {}
            rule = rules[index] if index < len(rules) else "?"
            verdicts.append(compare_event(name, index, event, rule, left.get(index), right.get(index)))
    counts = {k: sum(1 for v in verdicts if v["verdict"] == k) for k in ("match", "diff", "unknown")}
    return {"schema": SCHEMA, "studio": str(studio), "autocad": str(autocad), "tolerance": TOLERANCE,
            "counts": counts, "ok": bool(verdicts) and counts["match"] == len(verdicts), "verdicts": verdicts}


def _detail(v: dict) -> str:
    if v["verdict"] == "unknown":
        return v.get("reason", "")
    if v["verdict"] != "diff":
        return ""
    d = v["first_diff"]
    if d["kind"] == "status":
        return f"status studio={d['studio']} autocad={d['autocad']}"
    if d["kind"] == "changed":
        fields = ", ".join(f"{k} {d['studio'].get(k)} vs {d['autocad'].get(k)}" for k in d["fields"])
        return f"{d['type']} changed: {fields}"
    return f"{d['type']} {d['kind'].replace('_', ' ')}"


def print_table(report: dict) -> None:
    print(f"{'probe':<20} {'ev':>3} {'op':<13} {'rule':<5} {'verdict':<8} detail")
    for v in report["verdicts"]:
        print(f"{v['probe']:<20} {v['event_index']:>3} {str(v['op']):<13} {v['rule']:<5} {v['verdict']:<8} "
              f"{_detail(v)[:160]}")
    c = report["counts"]
    print(f"compare: {c['match']} match, {c['diff']} diff, {c['unknown']} unknown -> {'PASS' if report['ok'] else 'FAIL'}")


def run_compare(studio: Path, autocad: Path, out: Path | None, sequences: dict | None,
                probes: list[str] | None = None, quiet: bool = False) -> tuple[dict, int]:
    for label, root in (("--studio", studio), ("--autocad", autocad)):
        if not root.is_dir():
            raise InputError(f"{label} {root} is not a directory")
    report = compare(studio, autocad, sequences, probes)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=1, sort_keys=True), encoding="utf-8")
    if not quiet:
        print_table(report)
    return report, 0 if report["ok"] else 1


# ---- self-test ------------------------------------------------------------------------------------------------

SELF_TEST_SEQUENCES = {
    "probes": [
        {"probe": "p3-toggle-circle", "events": [
            {"op": "toggle_start", "args": {"radius": 3}},
            {"op": "click", "point": [0, 0]},
            {"op": "args", "values": {"radius": 5}},
            {"op": "click", "point": [20, 0]},
            {"op": "toggle_stop"},
            {"op": "args", "values": {"radius": 9}},
            {"op": "undo"},
        ]},
        {"probe": "p5-live-slider", "events": [
            {"op": "run", "args": {"width": 10, "height": 5}},
            {"op": "args", "values": {"width": 12}},
        ]},
    ]
}


def _circle(x, y, r):
    return {"type": "CIRCLE", "layer": "LEAF-PROBE", "center": [x, y], "radius": r}


def _rect(w, h):
    return {"type": "LWPOLYLINE", "layer": "LEAF-PROBE", "vertices": [[0, 0], [w, 0], [w, h], [0, h]], "closed": True}


def _studio_fixture() -> dict[str, list[dict]]:
    """Receipts as P1 writes them for SELF_TEST_SEQUENCES (statuses and entities after each event)."""
    p3 = [("armed", []), ("ok", [_circle(0, 0, 3)]), ("ok", [_circle(0, 0, 5)]),
          ("ok", [_circle(0, 0, 5), _circle(20, 0, 5)]), ("disarmed", [_circle(0, 0, 5), _circle(20, 0, 5)]),
          ("ok", [_circle(0, 0, 5), _circle(20, 0, 9)]), ("ok", [_circle(0, 0, 5)])]
    p5 = [("ok", [_rect(10, 5)]), ("ok", [_rect(12, 5)])]
    out = {}
    for spec, rows in zip(SELF_TEST_SEQUENCES["probes"], (p3, p5)):
        out[spec["probe"]] = [{"probe": spec["probe"], "event_index": i, "event": ev, "status": status,
                               "entities": ents, "undo_depth": 0}
                              for i, (ev, (status, ents)) in enumerate(zip(spec["events"], rows))]
    return out


def _autocad_twin(studio: dict[str, list[dict]]) -> dict[str, list[dict]]:
    """The same receipts as AutoCAD reports them: handles, explicit z = 0, a repeated closing vertex, shuffled
    order and sub-tolerance noise. All of it must still compare as a match."""
    out = copy.deepcopy(studio)
    for receipts in out.values():
        for receipt in receipts:
            ents = []
            for n, ent in enumerate(receipt["entities"]):
                ent = copy.deepcopy(ent)
                ent["handle"] = format(0x2A0 + n, "X")
                ent["layer"] = "leaf-probe"
                if "center" in ent:
                    ent["center"] = [ent["center"][0] + 4e-7, ent["center"][1], 0.0]
                    ent["radius"] = ent["radius"] - 3e-7
                if ent.get("closed"):
                    ent["vertices"] = ent["vertices"] + [list(ent["vertices"][0])]
                ents.append(ent)
            receipt["entities"] = list(reversed(ents))
    return out


def _write_set(root: Path, receipts: dict[str, list[dict]]) -> None:
    for probe, rows in receipts.items():
        folder = root / probe
        folder.mkdir(parents=True, exist_ok=True)
        for r in rows:
            (folder / f"{r['event_index']:02d}-{r['event']['op']}.json").write_text(json.dumps(r), encoding="utf-8")


def self_test() -> int:
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, ok, detail))
        print(f"self-test: {'ok  ' if ok else 'FAIL'} {name}" + (f" ({detail})" if detail and not ok else ""))

    def find(report: dict, probe: str, index: int) -> dict:
        return next((v for v in report["verdicts"] if v["probe"] == probe and v["event_index"] == index), {})

    studio = _studio_fixture()
    with tempfile.TemporaryDirectory(prefix="cadpar-compare-") as tmp:
        base = Path(tmp)
        _write_set(base / "studio", studio)

        # 1. identical sets (modulo handles, z = 0, closing vertex, order, 1e-7 noise) match, exit 0.
        _write_set(base / "same", _autocad_twin(studio))
        report, code = run_compare(base / "studio", base / "same", base / "same.json", SELF_TEST_SEQUENCES, quiet=True)
        check("identical sets match", code == 0 and report["counts"] == {"match": 9, "diff": 0, "unknown": 0},
              f"exit {code}, counts {report['counts']}")
        check("report file written", json.loads((base / "same.json").read_text(encoding="utf-8"))["ok"] is True)
        check("rules follow the toggle state",
              [find(report, "p3-toggle-circle", i).get("rule") for i in range(7)] == ["L3", "L3", "L4", "L3", "L5", "L5", "L8"]
              and [find(report, "p5-live-slider", i).get("rule") for i in range(2)] == ["L1", "L2"])

        # 2. a changed radius is a diff on the right probe, event and rule.
        radius = _autocad_twin(studio)
        radius["p3-toggle-circle"][2]["entities"] = [_circle(0, 0, 4)]
        _write_set(base / "radius", radius)
        report, code = run_compare(base / "studio", base / "radius", None, SELF_TEST_SEQUENCES, quiet=True)
        v = find(report, "p3-toggle-circle", 2)
        diff = v.get("first_diff") or {}
        check("changed radius reported", code == 1 and v.get("verdict") == "diff" and v.get("rule") == "L4"
              and v.get("op") == "args" and diff.get("kind") == "changed" and diff.get("fields") == ["radius"]
              and report["counts"]["diff"] == 1, json.dumps(v)[:300])

        # 3. a missing circle is reported as missing in AutoCAD.
        missing = _autocad_twin(studio)
        missing["p3-toggle-circle"][3]["entities"] = [_circle(0, 0, 5)]
        _write_set(base / "missing", missing)
        report, code = run_compare(base / "studio", base / "missing", None, SELF_TEST_SEQUENCES, quiet=True)
        v = find(report, "p3-toggle-circle", 3)
        diff = v.get("first_diff") or {}
        check("missing circle reported", code == 1 and v.get("verdict") == "diff" and v.get("rule") == "L3"
              and diff.get("kind") == "missing_in_autocad" and diff.get("type") == "CIRCLE"
              and _equal((diff.get("studio") or {}).get("center"), [20.0, 0.0, 0.0]), json.dumps(v)[:300])

        # 4. a status-only difference (same entities) is a diff too.
        status = _autocad_twin(studio)
        status["p5-live-slider"][1]["status"] = "noop"
        status["p5-live-slider"][1]["entities"] = [_rect(12, 5)]
        _write_set(base / "status", status)
        report, code = run_compare(base / "studio", base / "status", None, SELF_TEST_SEQUENCES, quiet=True)
        v = find(report, "p5-live-slider", 1)
        check("status difference reported", code == 1 and (v.get("first_diff") or {}).get("kind") == "status"
              and v.get("rule") == "L2", json.dumps(v)[:300])

        # 5. driver_error yields unknown (never match) and a nonzero exit; so does a missing receipt.
        broken = _autocad_twin(studio)
        broken["p3-toggle-circle"][1] = {**broken["p3-toggle-circle"][1], "status": "driver_error",
                                         "message": "pipe run did not answer within 10 s"}
        del broken["p5-live-slider"][1]
        _write_set(base / "broken", broken)
        report, code = run_compare(base / "studio", base / "broken", None, SELF_TEST_SEQUENCES, quiet=True)
        v1, v2 = find(report, "p3-toggle-circle", 1), find(report, "p5-live-slider", 1)
        check("driver_error is unknown", code == 1 and v1.get("verdict") == "unknown"
              and "driver_error" in v1.get("reason", "") and v2.get("verdict") == "unknown"
              and report["counts"]["unknown"] == 2 and report["counts"]["match"] == 7 and not report["ok"],
              f"exit {code}, counts {report['counts']}")

        # 6. the CLI path end to end: compare subcommand exit code and table.
        (base / "seq.json").write_text(json.dumps(SELF_TEST_SEQUENCES), encoding="utf-8")
        code = main(["compare", "--studio", str(base / "studio"), "--autocad", str(base / "radius"),
                     "--out", str(base / "cli.json"), "--sequences", str(base / "seq.json")])
        check("compare CLI exits 1 on a diff", code == 1 and (base / "cli.json").is_file(), f"exit {code}")

    failed = [name for name, ok, _ in checks if not ok]
    print(f"self-test: {'PASS' if not failed else 'FAIL'} ({len(checks) - len(failed)}/{len(checks)} checks)")
    return 0 if not failed else 1


# ---- main -----------------------------------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Diff Studio-emulator and real-AutoCAD probe receipts.")
    parser.add_argument("--self-test", action="store_true", help="run the offline self-test and exit")
    sub = parser.add_subparsers(dest="command")
    cmp_parser = sub.add_parser("compare", help="compare two receipt directories")
    cmp_parser.add_argument("--studio", required=True, help="P1 receipts (run_emulator_probes.py --out)")
    cmp_parser.add_argument("--autocad", required=True, help="P2 receipts (run_autocad_probes.py --out)")
    cmp_parser.add_argument("--out", required=True, help="report JSON path")
    cmp_parser.add_argument("--sequences", default=str(SEQUENCES), help="event sequences (default: probes/sequences.json)")
    cmp_parser.add_argument("--probe", action="append", help="compare only this probe (repeatable)")
    ns = parser.parse_args(argv)
    if ns.self_test:
        return self_test()
    if ns.command != "compare":
        parser.print_help()
        return 2
    try:
        sequences = json.loads(Path(ns.sequences).read_text(encoding="utf-8")) if ns.sequences else None
        _, code = run_compare(Path(ns.studio).resolve(), Path(ns.autocad).resolve(), Path(ns.out).resolve(),
                              sequences, ns.probe)
        return code
    except (OSError, ValueError, InputError) as ex:
        print(f"compare_probes: {ex}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
