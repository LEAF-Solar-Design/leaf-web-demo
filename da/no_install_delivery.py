#!/usr/bin/env python3
r"""da/no_install_delivery.py - prototype two no-install ways to take Studio work into AutoCAD.

Prototype only (research lane no-install-delivery-2026-12). Not wired into any route.

  fetch     Download one stored drawing version's DWG bytes from the APS OSS store.
  readiness Read-only check that the fixed LeafApplyMutations Activity is provisioned.
  apply     Option A, "Download updated DWG": run a stored Studio mutation plan through
            the fixed LeafApplyMutations Activity (AutoCAD in Autodesk's cloud) against a
            DWG and save the AutoCAD-written output.dwg plus its inspection intake.
            Exactly ONE billable WorkItem per call.
  lsp       Option B, "Download tool as .lsp": emit a standalone AutoLISP file that
            replays a stored mutation plan as one AutoCAD command, using the same
            reviewed interpreter functions the Activity runs (da/apply_lisp.py).

Credentials: --aps-secret-id resolves the APS client in process (AWS Secrets Manager);
nothing secret or presigned is printed or written. Receipts carry no URLs.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from apply_lisp import _LISP_LINES  # noqa: E402  (pure strings, no network)

USD_PER_HR = float(os.environ.get("APS_USD_PER_HR", "10"))
MAX_PLAN_LINES = 5000
_CMD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")


def _credentials(secret_id: str | None) -> dict:
    if secret_id:
        import boto3
        value = boto3.client("secretsmanager", region_name="us-east-1").get_secret_value(
            SecretId=secret_id)["SecretString"]
        os.environ["APS_CREDENTIALS_JSON"] = value
    import client
    return client._load_creds()


def _write_json(path: Path, doc: dict, forbidden: tuple[str, ...]) -> None:
    text = json.dumps(doc, indent=2, sort_keys=True)
    for token in forbidden:
        if token and token in text:
            raise SystemExit("refusing to write a receipt that contains a credential")
    for marker in ("X-Amz-", "Signature=", "https://", "http://"):
        if marker in text:
            raise SystemExit("refusing to write a receipt that contains a URL")
    path.write_text(text + "\n", encoding="utf-8")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------- fetch
def cmd_fetch(args) -> int:
    creds = _credentials(args.aps_secret_id)
    import client
    key = f"tenants/{args.tenant}/drawings/{args.drawing}/v/{int(args.version):08d}.dwg"
    data = client.download_object(key)
    if not data.startswith(b"AC10"):
        print(json.dumps({"ok": False, "reason": "not a DWG", "bytes": len(data),
                          "head": data[:16].hex()}))
        return 1
    out = Path(args.out)
    out.write_bytes(data)
    print(json.dumps({"ok": True, "bytes": len(data), "sha256": _sha(data),
                      "dwg_version": data[:6].decode("ascii", "replace"), "out": str(out)}))
    del creds
    return 0


# ---------------------------------------------------------------- readiness
def cmd_readiness(args) -> int:
    _credentials(args.aps_secret_id)
    import mutation_apply
    print(json.dumps(mutation_apply.readiness(contract=args.contract)))
    return 0


# ---------------------------------------------------------------- apply (option A)
def cmd_apply(args) -> int:
    creds = _credentials(args.aps_secret_id)
    import client
    import mutation_apply

    dwg = Path(args.dwg).read_bytes()
    plan = Path(args.plan).read_bytes()
    if not dwg.startswith(b"AC10"):
        raise SystemExit("input is not a DWG")
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    nonce = os.urandom(6).hex()
    ts = int(time.time())
    in_key = f"nid/{ts}_{nonce}_host.dwg"
    plan_key = f"nid/{ts}_{nonce}_mutation-plan.txt"
    out_key = f"nid/{ts}_{nonce}_output.dwg"
    intake_key = f"nid/{ts}_{nonce}_intake.txt"
    t0 = time.perf_counter()
    client.upload_scratch_object(args.dwg, in_key)
    client.upload_scratch_object(args.plan, plan_key)
    up_ms = int((time.perf_counter() - t0) * 1000)
    out_upload, out_url = client.scratch_signed_upload_url(out_key)
    intake_upload, intake_url = client.scratch_signed_upload_url(intake_key)
    arguments = {
        "HostDwg": {"url": client.scratch_signed_download_url(in_key), "verb": "get"},
        "Plan": {"url": client.scratch_signed_download_url(plan_key), "verb": "get"},
        "Result": {"url": out_url, "verb": "put"},
        "Intake": {"url": intake_url, "verb": "put"},
    }
    activity = client.activity_qualified(mutation_apply.CONTRACTS[args.contract].activity_id)
    submitted = time.time()
    t1 = time.perf_counter()
    status = client.submit_workitem(activity, arguments, dry_run=False, poll=True)
    wi_ms = int((time.perf_counter() - t1) * 1000)
    timing = client._workitem_timing(status, submitted_at=submitted)
    stats = status.get("stats") or {}
    billed_s = None
    try:
        from datetime import datetime
        a = datetime.fromisoformat(stats["timeDownloadStarted"].replace("Z", "+00:00"))
        b = datetime.fromisoformat(stats["timeUploadEnded"].replace("Z", "+00:00"))
        billed_s = (b - a).total_seconds()
    except Exception:  # noqa: BLE001
        pass
    receipt = {
        "schema": "leaf.no-install-delivery.apply.v1",
        "activity": activity.split(".", 1)[-1],
        "workitem_id": status.get("id"),
        "status": status.get("status"),
        "input_dwg_sha256": _sha(dwg), "input_dwg_bytes": len(dwg),
        "plan_sha256": _sha(plan),
        "upload_inputs_ms": up_ms, "workitem_wall_ms": wi_ms,
        "aps_timing_ms": timing, "billed_seconds": billed_s,
        "usd_estimate": round(billed_s / 3600.0 * USD_PER_HR, 4) if billed_s else None,
        "usd_per_hr_assumed": USD_PER_HR,
    }
    if status.get("status") == "success":
        t2 = time.perf_counter()
        client.finalize_scratch_upload(out_key, out_upload)
        out = client.download_scratch_object(out_key)
        client.finalize_scratch_upload(intake_key, intake_upload)
        intake = client.download_scratch_object(intake_key)
        receipt["download_outputs_ms"] = int((time.perf_counter() - t2) * 1000)
        (out_dir / "output.dwg").write_bytes(out)
        (out_dir / "output-intake.txt").write_bytes(intake)
        receipt.update({"output_dwg_sha256": _sha(out), "output_dwg_bytes": len(out),
                        "output_dwg_header": out[:6].decode("ascii", "replace"),
                        "intake_bytes": len(intake)})
    receipt["end_to_end_ms"] = int((time.perf_counter() - t0) * 1000)
    for key in (in_key, plan_key, out_key, intake_key):
        try:
            client.delete_scratch_object(key)
        except Exception:  # noqa: BLE001  (transient bucket expires anyway)
            pass
    _write_json(out_dir / "apply-receipt.json", receipt,
                (creds["client_id"], creds["client_secret"]))
    print(json.dumps(receipt, indent=2))
    return 0 if status.get("status") == "success" else 1


# ---------------------------------------------------------------- lsp (option B)
def _lisp_string(s: str) -> str:
    if any(ch in s for ch in '"\\\r\n') or not s.isprintable():
        raise ValueError("plan line carries a character the .lsp cannot embed safely")
    return '"' + s + '"'


def build_lsp(plan_text: str, command: str, title: str) -> str:
    """Return a standalone .lsp: the reviewed interpreter defuns + one command."""
    if not _CMD_RE.match(command):
        raise ValueError("command name must be 1-32 letters, digits, - or _")
    lines = plan_text.splitlines()
    if not lines or lines[0] not in ("LEAF_MUTATION_PLAN|1", "LEAF_MUTATION_PLAN|2"):
        raise ValueError("only plan grammar 1 and 2 are supported by this prototype")
    if len(lines) < 3 or not lines[1].startswith("BASE_SHA256|") or len(lines) > MAX_PLAN_LINES:
        raise ValueError("plan must carry BASE_SHA256 and at least one operation")
    defuns = [ln for ln in _LISP_LINES if ln.startswith("(defun ")]
    ops = "\n".join("    " + _lisp_string(ln) for ln in lines[2:])
    has_handles = any(ln.split("|", 1)[0] in (
        "REMOVE", "TRANSFORM", "RELAYER", "SETPOINTS", "SETCIRCLE", "SETARC") for ln in lines[2:])
    header = [
        f";;; {title}",
        ";;; Generated by Leaf Automation Studio (prototype, no plugin required).",
        f";;; Plan sha256: {_sha(plan_text.encode('utf-8'))}",
        f";;; Base: {lines[1]}",
        ";;; Usage: APPLOAD this file (or drag it onto the drawing), then type "
        f"{command.upper()}.",
        ";;; The plan text is data. The interpreter validates every field against a",
        ";;; character allowlist and never evaluates plan text or loads other code.",
        ";;; One UNDO undoes the whole edit.",
    ]
    if has_handles:
        header.append(";;; This plan edits existing entities by handle, so it is only valid "
                      "on the exact drawing it was made from.")
    body = [
        # No vl-load-com / vlax (ActiveX): keeps the file AutoCAD LT 2024+ compatible.
        *defuns,
        f'(setq leaf-plan-lines (list\n{ops}\n))',
        (f'(defun c:{command} (/ leaf-ops leaf-op op raw ok n oldecho) '
         '(setq oldecho (getvar "CMDECHO")) (setvar "CMDECHO" 0) '
         '(setq ok T n 0) '
         '(foreach raw leaf-plan-lines (if ok (progn (setq op (leaf-parse-line raw)) '
         '(if op (setq leaf-ops (cons op leaf-ops)) (setq ok nil))))) '
         '(setq leaf-ops (reverse leaf-ops)) '
         '(if (not (and ok leaf-ops)) '
         '(princ "\\nLeaf: this edit does not match the open drawing; nothing was changed.") '
         '(progn (command "_.UNDO" "_Begin") '
         '(foreach leaf-op leaf-ops (if ok (if (leaf-apply leaf-op) (setq n (1+ n)) (setq ok nil)))) '
         '(command "_.UNDO" "_End") '
         '(if ok (princ (strcat "\\nLeaf: applied " (itoa n) " change(s). Type U to undo.")) '
         '(progn (command "_.UNDO" "1") '
         '(princ "\\nLeaf: an operation failed; the drawing was restored."))))) '
         '(setvar "CMDECHO" oldecho) (princ))'),
        f'(princ "\\nLeaf: loaded. Type {command.upper()} to apply.")',
        "(princ)",
    ]
    return "\r\n".join(header + [b for b in body if b]) + "\r\n"


def cmd_lsp(args) -> int:
    raw = Path(args.plan).read_text(encoding="utf-8")
    if raw.lstrip().startswith("{"):
        raw = json.loads(raw)["body"]["plan_text"] if "body" in json.loads(raw) \
            else json.loads(raw)["plan_text"]
    text = build_lsp(raw, args.command, args.title)
    Path(args.out).write_bytes(text.encode("ascii"))
    print(json.dumps({"ok": True, "out": args.out, "bytes": len(text),
                      "sha256": _sha(text.encode("ascii")), "command": args.command.upper()}))
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--aps-secret-id"); f.add_argument("--tenant", required=True)
    f.add_argument("--drawing", required=True); f.add_argument("--version", required=True)
    f.add_argument("--out", required=True)
    r = sub.add_parser("readiness")
    r.add_argument("--aps-secret-id"); r.add_argument("--contract", type=int, default=2)
    a = sub.add_parser("apply")
    a.add_argument("--aps-secret-id"); a.add_argument("--contract", type=int, default=2)
    a.add_argument("--dwg", required=True); a.add_argument("--plan", required=True)
    a.add_argument("--out-dir", required=True)
    s = sub.add_parser("lsp")
    s.add_argument("--plan", required=True); s.add_argument("--out", required=True)
    s.add_argument("--command", default="LEAFAPPLY")
    s.add_argument("--title", default="Leaf Automation Studio edit")
    args = p.parse_args(argv)
    return {"fetch": cmd_fetch, "readiness": cmd_readiness, "apply": cmd_apply,
            "lsp": cmd_lsp}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
