#!/usr/bin/env python3
"""Sync the vendored mushy-code library into this repo, or verify the vendor.

leaf-web-demo consumes LEAF-Solar-Design/mushy-code as a VENDORED GIT-PINNED
COPY rather than a submodule or git dependency: every CI job here runs on a
GitHub-hosted runner whose checkout token cannot read a private sibling repo,
and this repo's CI is deliberately hermetic (see the cross-repo contract
suite's posture). The pin manifests record the upstream commit and a sha256
per vendored file, so `--verify` is tamper-evident without network access.

Vendored surfaces (upstream -> here):

  packages/author-ts/src/**        -> harness/src/vendor/mushy-author/**
  packages/author-ts/scripts/git-worker.cjs
                                   -> harness/scripts/git-worker.cjs
  packages/fold-py/src/mushy_fold/** -> server/_vendor/mushy_fold/**

usage:
  python scripts/sync-mushy-code.py --from <mushy-code checkout>   # re-vendor
  python scripts/sync-mushy-code.py --verify                       # CI check
  python scripts/sync-mushy-code.py --repin --reason "why" [--only REL ...]

Exit 0 on success / verified; 1 on drift or damage (with a per-file report).

PIN CONVENTION:

  A pin can declare ``downstream_overlays``. Each entry names a vendored file
  whose pinned bytes differ from ``upstream_commit`` because leaf-web-demo
  carries a reviewed downstream patch. ``--from`` checks every declared
  overlay before it changes any vendored file. If the incoming checkout would
  replace an overlay, the sync stops with no writes. Remove an overlay entry
  only when the incoming upstream tree reproduces the intended bytes or the
  downstream patch is deliberately retired.

  ``contract_files`` are copied from their upstream paths and verified with
  raw-byte sha256 hashes. Both package pins must name one Kit commit.
  A re-pin with declared overlays is a three-way rebase outside ``--from``
  (magpie AD4 used AD4-revendor.py), which refuses overlay loss by design.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SURFACES = [
    # (upstream_rel, vendored_abs, pin_abs)
    ("packages/author-ts/src", REPO / "harness" / "src" / "vendor" / "mushy-author",
     REPO / "harness" / "src" / "vendor" / "VENDOR-PIN.json"),
    ("packages/fold-py/src/mushy_fold", REPO / "server" / "_vendor" / "mushy_fold",
     REPO / "server" / "_vendor" / "VENDOR-PIN.json"),
]
# Single files ride the first surface's pin manifest.
SINGLE_FILES = [
    ("packages/author-ts/scripts/git-worker.cjs", REPO / "harness" / "scripts" / "git-worker.cjs"),
]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def tree_manifest(root: Path) -> dict[str, str]:
    # Interpreter bytecode is a LOCAL, gitignored artifact: any process that
    # imports the vendored package writes __pycache__ here. It is not vendored
    # content, so it is neither pinned nor counted as drift.
    return {
        p.relative_to(root).as_posix(): sha256(p)
        for p in sorted(root.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
    }


def downstream_overlays(manifest: dict) -> dict[str, str]:
    """Return the declared downstream overlay hashes from one pin manifest."""
    overlays = {}
    for rel, declaration in manifest.get("downstream_overlays", {}).items():
        if isinstance(declaration, str):
            overlays[rel] = declaration
        elif isinstance(declaration, dict) and isinstance(declaration.get("sha256"), str):
            overlays[rel] = declaration["sha256"]
    return overlays


def contract_overlay_entry(manifest: dict, rel: str) -> dict | None:
    """Resolve a contract overlay by manifest name or repository path."""
    contracts = manifest.get("contract_files", {})
    if rel in contracts:
        return contracts[rel]
    return next((entry for entry in contracts.values() if entry.get("path") == rel), None)


def check_sync_preflight(upstream: Path) -> list[str]:
    """Find overlay loss before ``do_sync`` changes any vendored path."""
    problems = []
    for upstream_rel, vendored, pin in SURFACES:
        src = upstream / upstream_rel
        if not src.is_dir():
            problems.append(f"upstream surface missing: {src}")
            continue
        if not pin.is_file():
            continue

        manifest = json.loads(pin.read_text(encoding="utf-8"))
        pinned_files = manifest.get("files", {})
        for entry in manifest.get("contract_files", {}).values():
            upstream_path = entry.get("upstream_path")
            if upstream_path and not (upstream / upstream_path).is_file():
                problems.append(f"upstream contract file missing: {upstream_path}")
        for rel, declared_hash in downstream_overlays(manifest).items():
            current = vendored / rel
            incoming = src / rel
            pinned_hash = pinned_files.get(rel)
            contract = contract_overlay_entry(manifest, rel) if rel not in pinned_files else None
            if contract is not None:
                current = REPO / contract["path"]
                incoming = upstream / contract["upstream_path"] if contract.get("upstream_path") else None
                pinned_hash = contract.get("sha256")

            def overlay_hash(path: Path) -> str:
                return hashlib.sha256(path.read_bytes()).hexdigest() if contract is not None else sha256(path)

            if pinned_hash != declared_hash:
                problems.append(
                    f"{pin.relative_to(REPO)}: overlay {rel} does not match its pinned file hash"
                )
                continue
            if not current.is_file() or overlay_hash(current) != declared_hash:
                problems.append(
                    f"{current.relative_to(REPO)}: declared overlay bytes are missing or changed"
                )
                continue
            if incoming is None or not incoming.is_file():
                problems.append(
                    f"{upstream_rel}/{rel}: incoming checkout omits a declared overlay"
                )
                continue
            if overlay_hash(incoming) != declared_hash:
                problems.append(
                    f"{current.relative_to(REPO)}: incoming checkout would replace a downstream overlay"
                )
    return problems


def do_sync(upstream: Path) -> int:
    head = subprocess.run(
        ["git", "-C", str(upstream), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    dirty = subprocess.run(
        ["git", "-C", str(upstream), "status", "--porcelain"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    if dirty:
        print("refusing to vendor from a DIRTY upstream checkout (pin would lie):")
        print(dirty)
        return 1

    preflight = check_sync_preflight(upstream)
    if preflight:
        print("REFUSING to sync because it would lose or misstate downstream overlays:")
        for problem in preflight:
            print(f"  {problem}")
        print("No vendored files or pin manifests were changed.")
        return 1

    for upstream_rel, vendored, pin in SURFACES:
        src = upstream / upstream_rel
        if not src.is_dir():
            print(f"upstream surface missing: {src}")
            return 1
        if vendored.exists():
            shutil.rmtree(vendored)
        # pyc-free discipline (spec non-negotiable #3): never vendor bytecode.
        shutil.copytree(src, vendored,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        old_manifest = (
            json.loads(pin.read_text(encoding="utf-8")) if pin.exists() else {}
        )
        manifest = {
            "contract": "leaf.vendor-pin.v1",
            "upstream": "LEAF-Solar-Design/mushy-code",
            "upstream_commit": head,
            "surface": upstream_rel,
            "files": tree_manifest(vendored),
        }
        if old_manifest.get("downstream_overlays"):
            manifest["downstream_overlays"] = old_manifest["downstream_overlays"]
        if "disposition" in old_manifest:
            manifest["disposition"] = old_manifest["disposition"]
        if "contract_files" in old_manifest:
            contracts = {}
            for name, old_entry in old_manifest["contract_files"].items():
                entry = dict(old_entry)
                if entry.get("upstream_path"):
                    dst = REPO / entry["path"]
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(upstream / entry["upstream_path"], dst)
                    entry["sha256"] = hashlib.sha256(dst.read_bytes()).hexdigest()
                    entry["upstream_commit"] = head
                contracts[name] = entry
            manifest["contract_files"] = contracts
        extras = {}
        if pin == SURFACES[0][2]:
            for single_rel, single_dst in SINGLE_FILES:
                shutil.copy2(upstream / single_rel, single_dst)
                extras[str(single_dst.relative_to(REPO)).replace("\\", "/")] = sha256(single_dst)
            manifest["single_files"] = extras
        pin.parent.mkdir(parents=True, exist_ok=True)
        pin.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                       encoding="utf-8")
        print(f"vendored {upstream_rel} @ {head[:12]} -> {vendored.relative_to(REPO)}"
              f" ({len(manifest['files'])} files)")
    return 0


def do_repin(only: set[str], reason: str) -> int:
    """Validate all surfaces before writing any downstream pins."""
    pending = []
    unknown = only.copy()
    missing = []
    needs_reason = []
    for _, vendored, pin in SURFACES:
        if not pin.is_file():
            continue
        manifest = json.loads(pin.read_text(encoding="utf-8"))
        files = manifest["files"]
        actual = tree_manifest(vendored)
        unknown.difference_update(actual)
        missing.extend(vendored / rel for rel in sorted(files.keys() - actual.keys()))
        changed = []
        for rel, digest in actual.items():
            if (only and rel not in only) or files.get(rel) == digest:
                continue
            overlays = manifest.setdefault("downstream_overlays", {})
            if rel not in overlays:
                if not reason:
                    needs_reason.append(rel)
                overlays[rel] = {"reason": reason, "sha256": digest}
            elif isinstance(overlays[rel], str):
                overlays[rel] = digest
            else:
                overlays[rel]["sha256"] = digest
            files[rel] = digest
            changed.append(vendored / rel)
        if changed:
            pending.append((pin, manifest, changed))

    for path in missing:
        print(f"MISSING pinned file: {path.relative_to(REPO)}")
    for rel in sorted(unknown):
        print(f"unknown --only path: {rel}")
    if missing or unknown:
        return 1
    if needs_reason:
        print("A non-empty --reason is required for new overlays: " + ", ".join(needs_reason))
        return 2

    count = 0
    for pin, manifest, changed in pending:
        pin.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                       encoding="utf-8")
        for path in changed:
            print(f"repinned {path.relative_to(REPO)}")
        count += len(changed)
    print(f"vendor repin: {count} files in {len(pending)} manifests")
    return 0


def do_verify() -> int:
    bad = 0
    commits = []
    for _upstream_rel, vendored, pin in SURFACES:
        if not pin.exists():
            print(f"missing pin manifest: {pin}")
            bad += 1
            continue
        manifest = json.loads(pin.read_text(encoding="utf-8"))
        commits.append(manifest.get("upstream_commit", ""))
        actual = tree_manifest(vendored) if vendored.is_dir() else {}
        for rel, declared_hash in downstream_overlays(manifest).items():
            pinned_files = manifest.get("files", {})
            contract = contract_overlay_entry(manifest, rel) if rel not in pinned_files else None
            pinned_hash = contract.get("sha256") if contract is not None else pinned_files.get(rel)
            if pinned_hash != declared_hash:
                print(f"INVALID downstream overlay declaration: {pin.relative_to(REPO)}/{rel}")
                bad += 1
        for rel, want in manifest["files"].items():
            got = actual.pop(rel, None)
            if got != want:
                print(f"DRIFT {vendored.relative_to(REPO)}/{rel}: {want[:12]} != {str(got)[:12]}")
                bad += 1
        for rel in actual:
            print(f"UNPINNED file in vendor tree: {vendored.relative_to(REPO)}/{rel}")
            bad += 1
        for rel, want in manifest.get("single_files", {}).items():
            p = REPO / rel
            got = sha256(p) if p.is_file() else None
            if got != want:
                print(f"DRIFT {rel}: {want[:12]} != {str(got)[:12]}")
                bad += 1
        for entry in manifest.get("contract_files", {}).values():
            rel = entry["path"]
            p = REPO / rel
            got = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
            want = entry["sha256"]
            if got != want:
                print(f"DRIFT {rel}: {want[:12]} != {str(got)[:12]}")
                bad += 1
    if len(commits) == 2 and commits[0] != commits[1]:
        print(f"SPLIT PIN harness={commits[0][:12]} server={commits[1][:12]}")
        bad += 1
    if bad:
        print(f"vendor verify: NOT-READY ({bad} problems)")
        return 1
    print("vendor verify: READY (all vendored files match their pin)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--from", dest="upstream", help="path to a clean mushy-code checkout")
    group.add_argument("--verify", action="store_true", help="CI check against vendored pins")
    group.add_argument("--repin", action="store_true", help="record downstream edits")
    ap.add_argument("--only", action="append", metavar="REL", help="vendor-relative path (repeatable)")
    ap.add_argument("--reason", help="required for new downstream overlays")
    args = ap.parse_args()
    if args.repin:
        return do_repin(set(args.only or []), (args.reason or "").strip())
    if args.only or args.reason is not None:
        ap.error("--only and --reason require --repin")
    if args.verify:
        return do_verify()
    return do_sync(Path(args.upstream).resolve())


if __name__ == "__main__":
    raise SystemExit(main())
