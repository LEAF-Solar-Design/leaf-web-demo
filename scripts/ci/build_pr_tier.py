#!/usr/bin/env python3
"""Build the dormant Studio PR tier from admitted history and the live catalog.

No tests are collected. Unknown ownership is retained, never inferred safe from
an absence of failures. Activation requires the explicit --enabled flag.
"""

import argparse
from datetime import date
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[2]
REPO_SLUG = "LEAF-Solar-Design/leaf-web-demo"
SCHEMA = "leaf.ci.pr-tier.v1"
CONTRACT_KEEP_PATH = Path(__file__).with_name("contract-keep.json")

# --------------------------------------------------------------------------- #
# PR-only scopes (Wave 5A). A scoped tier member keeps its tier membership, so
# every main push, explicit full run and fallback still runs it. On a pull
# request it runs only when a changed path matches its scope, it owns a changed
# path, or a path rule selects it. The runner fails closed: a changed path that
# is malformed or outside PR_TIER_SCOPED_ROOTS (scripts/, .codebuild/, root
# config, unknown roots) keeps every scoped suite. "!pattern" excludes a path a
# positive pattern matched; as in .gitignore the last matching pattern wins, so
# a later positive re-includes. Patterns use the runner's path-rule syntax.
#
# Cross-root reads below are grep evidence from the tree, not guesses: web unit
# tests read server/solar_tools, server/tests fixtures, server/*.json,
# platform/*_template.py, harness/tests fixtures, docs/parity and data/; the
# harness reads server/platform_customize.py and web/package.json; platform
# tests import server/platform_link.py, integration_turn_grant_crypto.py and
# build_receipts.py; executor reads server/instant_tools; server tests read
# docs/parity and docs/POSTGRES-CUTOVER.md. Suites whose tests read another
# root's arbitrary files (main-broke, contract-keep, web-reading server tests)
# stay unconditional instead of being scoped.
_SHARED_SCOPE = ("contract/", "vendor/")
_WEB_UNIT_TEST_FILES = (
    "!web/**/*.test.js", "!web/**/*.test.jsx", "!web/**/*.test.mjs",
    "!web/**/*.test.ts", "!web/**/*.test.tsx", "!web/**/__snapshots__/*",
    # Vitest-only configuration and setup (web/vitest.config.js, vitest.setup.js);
    # neither the Next bundle nor Playwright loads them.
    "!web/vitest.*",
)
_BACKEND_ROOTS = ("data/", "da/", "deploy/", "auth0/", "engine/", "executor/",
                  "dispatch/", "device-agent/")
PR_SCOPE_FAMILIES = {
    # Unit-level web suites: any web/ edit, including test-only edits.
    "web-unit": ("web/", "server/solar_tools/", "server/tests/fixtures/",
                 # web/src/solar/solarFlowModel.test.js reads exactly these modules.
                 "server/tests/test_solar_ground_*", "server/tests/test_solar_solaredge_*",
                 "server/tests/test_solar_tool_central_inverter_add.py",
                 "server/tests/test_solar_tool_solar_feeders_ground.py",
                 "server/tests/test_solar_tool_trackers_to_panel_groups.py",
                 "server/*.json", "server/overlay_registry.py", "server/solar_tracker_rows.py",
                 "server/solar_project_tools.py", "server/solar_project_graph.py",
                 "server/solar_project_admission.py",
                 "platform/*_template.py", "platform/page_design.py", "harness/tests/",
                 "docs/parity/", "docs/CAD-ENGINE-LICENSE-REVIEW.md", "data/", "deploy/",
                 "auth0/") + _SHARED_SCOPE,
    # The production build and mocked (page.route) browser proofs: web runtime
    # only. A unit-test-only web edit cannot change the bundle they load.
    "web-runtime": ("web/",) + _WEB_UNIT_TEST_FILES + _SHARED_SCOPE,
    # Node checks of web runtime source plus their own test files. Their source
    # scanners skip *.test.*/*.spec.* (check_web_container_config.mjs,
    # check_user_facing_copy.mjs); check:staging-fixes also runs a Next build.
    "web-staging-fixes": ("web/",) + _WEB_UNIT_TEST_FILES
                         + ("web/scripts/", "web/src/site/publishedCatalogTool.test.mjs",
                            "deploy/") + _SHARED_SCOPE,
    "web-app-wiring": ("web/",) + _WEB_UNIT_TEST_FILES
                      + ("web/src/app-wiring.test.mjs", "web/src/site/conversationListSeat.test.mjs",
                         "web/src/site/integrationsSeat.test.mjs",
                         "web/src/toolRailStudio.test.mjs") + _SHARED_SCOPE,
    "web-walk-unit": ("web/",) + _WEB_UNIT_TEST_FILES
                     + ("web/walk/", "web/e2e/walk/") + _SHARED_SCOPE,
    # Unmocked full-stack walks (start-leaf: broker, app, harness, web).
    "full-stack": ("web/",) + _WEB_UNIT_TEST_FILES
                  + ("server/", "platform/", "harness/") + _BACKEND_ROOTS + _SHARED_SCOPE,
    "harness": ("harness/", "engine/", "executor/", "platform/migrations/",
                "server/platform_customize.py", "web/package.json",
                "web/package-lock.json") + _SHARED_SCOPE,
    "platform": ("platform/", "server/platform_link.py",
                 "server/integration_turn_grant_crypto.py", "server/build_receipts.py",
                 "web/src/api.js", "web/package.json") + _BACKEND_ROOTS + _SHARED_SCOPE,
    "server": ("server/", "platform/", "docs/parity/", "docs/POSTGRES-CUTOVER.md")
              + _BACKEND_ROOTS + _SHARED_SCOPE,
    # scripts/test_gate_runner.py scans server/, platform/ and these web files.
    "gate-runner": ("server/", "platform/", "executor/", "dispatch/", "tests/",
                    "web/package.json", "web/next.config.mjs",
                    "web/playwright.regressions.config.mjs", "web/e2e/regressions/",
                    "web/e2e/panelsTimingReporter.mjs",
                    "web/scripts/proof-preview.mjs",
                    "web/scripts/run_unified_local_proof.ps1") + _SHARED_SCOPE,
    "executor": ("executor/", "engine/", "data/", "server/instant_tools/") + _SHARED_SCOPE,
    # Wave 10B static diff hygiene gate inspects only *.py and web/e2e/**/*.spec.*.
    "test-hygiene": ("server/", "platform/", "web/e2e/", "scripts/", "tests/",
                     "da/", "executor/", "device-agent/") + _SHARED_SCOPE,
    "test-hygiene-unit": ("scripts/ci/test_hygiene_check.py",
                          "scripts/ci/tests/test_hygiene_check.py",
                          "server/tests/conftest.py",
                          "platform/tests/conftest.py",
                          "web/e2e/helpers/fast-proof.mjs"),
}
_WEB_UNIT_SUITES = (
    "web-vitest-1", "web-vitest-2", "web-vitest-3", "web-vitest-4", "web-vitest-5",
    "web-vitest-6", "web-stage-source-contracts", "web-customization-check",
    "web-customize-panel-check",
    "web-checkout-identity-check", "web-deployed-acceptance-contract",
    "web-prod-readonly-contract", "web-deployed-surface-synthetic-acceptance",
    "web-proof-receipt-contract", "web-author-quota-live-proof", "web-workbench-id-contract",
    "web-project-proof-contract", "web-honesty-ladder", "web-tour-anchors",
    "web-composer-contract", "web-project-session-binding", "web-markdown-contract",
    "web-panel-fold-contract", "web-pending-approvals-contract", "web-route-scene-contract",
    "web-usage-contract", "web-error-classify-contract",
)
# Heavy backend suites (including the >5 s hard-harm sentinels, which exercise
# server Python only). Hard-harm sentinels under ~5 s stay unconditional.
_SERVER_SUITES = (
    "server-lab-runs", "server-lab-worker", "server-solar-frames-piles", "server-sip-r3b-tools",
    "server-native-preview-remote", "server-sip-r3e-groups", "server-sip-r5-routes",
    "server-demo-actor", "server-sip-r6-routes", "server-sip-r3a-graph", "server-sip-r3b-chain",
    "server-sip-r3c-multi-add", "server-sip-r3d-conductors", "server-sip-r4-jobs",
    "server-sip-r5-policy", "server-lab-surface", "server-lab-tool-nodes",
    "server-campaign-dxf-inventory", "server-operator-vocab-freeze",
    "scripts-solar-w1-studio-string-delete",
    "server-entity-scope-binding", "server-router-authz-negative", "server-mcp-tenant-registry",
    "server-authored-tenant-isolation", "server-operator-router-authz-negative",
)
PR_SCOPED_SUITES = {
    **{sid: "web-unit" for sid in _WEB_UNIT_SUITES},
    **{sid: "web-runtime" for sid in (
        "web-build", "web-studio-panels-proof", "web-studio-panels-proof-2",
        "web-version-restore-proof", "web-version-restore-proof-2", "web-author-quota-gate",
        "web-async-author-stage")},
    "web-staging-fixes-check": "web-staging-fixes",
    "web-app-wiring": "web-app-wiring",
    "web-walk-unit": "web-walk-unit",
    **{sid: "full-stack" for sid in ("studio-walk-regressions", "web-link-service-flow",
                                     "web-demo-gate")},
    **{sid: "harness" for sid in ("harness-vitest", "harness-tsc-noemit", "harness-audit-high",
                                  "harness-project-photo-assignment-caller")},
    **{sid: "platform" for sid in ("platform", "platform-static")},
    **{sid: "server" for sid in _SERVER_SUITES},
    "gate-runner-selftest": "gate-runner",
    "executor": "executor",
    "test-hygiene-check": "test-hygiene",
    "scripts-ci-test-hygiene": "test-hygiene-unit",
}
# scripts-solar-w1-studio-autofill-solve (main-broke) keeps the runner's audited
# PR_TIER_DEFERRED_SCOPES entry; this table never overrides a main-broke record.
# A suite retained only because it is new to the catalog is scoped by its root.
NEW_SUITE_SCOPE_BY_CWD = {"server": "server", "..": "platform", "harness": "harness",
                          "web": "web-unit"}
# Never scope these: their reasons record a cross-root break or contract.
UNSCOPABLE_REASONS = frozenset({"main-broke", "contract-keep"})


def pr_scopes_for(reasons, rows):
    """PR-only scopes for tier members plus explicitly listed catalog suites."""
    families = {sid: family for sid, family in PR_SCOPED_SUITES.items() if sid in rows}
    for sid, why in reasons.items():
        if sid not in families and set(why) == {"new-catalog-suite"}:
            family = NEW_SUITE_SCOPE_BY_CWD.get(rows[sid]["cwd"])
            if family:
                families[sid] = family
    for sid in families:
        if UNSCOPABLE_REASONS & set(reasons.get(sid, ())):
            raise ValueError(f"refusing to PR-scope {sid}: {sorted(reasons[sid])}")
    return {sid: list(PR_SCOPE_FAMILIES[family]) for sid, family in sorted(families.items())}


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key: " + key)
        result[key] = value
    return result


def load_input(path):
    raw = Path(path).read_bytes()
    return json.loads(raw, object_pairs_hook=unique_object), hashlib.sha256(raw).hexdigest()


def suite_ids(value, name):
    if not isinstance(value, list):
        raise ValueError("invalid " + name)
    ids = set()
    for sid in value:
        if not isinstance(sid, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", sid):
            raise ValueError(f"invalid {name}: {sid!r}")
        if sid in ids:
            raise ValueError(f"duplicate {name}: {sid}")
        ids.add(sid)
    return ids


def validate_date(value, field):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            date.fromisoformat(value)
            return
        except ValueError:
            pass
    raise ValueError(f"invalid {field}: {value!r}")


def load_contract_keep():
    try:
        document, _ = load_input(CONTRACT_KEEP_PATH)
        if not isinstance(document, dict) or document.get("schema") != "leaf.ci.contract-keep.v1":
            raise ValueError("invalid schema")
        records = document.get("suites")
        if not isinstance(records, list) or not records:
            raise ValueError("suites must be a nonempty array")
        for index, record in enumerate(records):
            if not isinstance(record, dict):
                raise ValueError(f"suites[{index}] must be an object")
            fields = {"id", "reason", "added", "evidence"} ^ record.keys()
            if fields:
                raise ValueError(f"suites[{index}] invalid fields: {sorted(fields)}")
        ids = [record["id"] for record in records]
        suite_ids(ids, "suites.id")
        if ids != sorted(ids):
            raise ValueError("suites must be ordered by id")
        reasons = {}
        for record in records:
            sid, reason, evidence = record["id"], record["reason"], record["evidence"]
            validate_date(record["added"], f"{sid} added")
            if reason == "contract-keep":
                if evidence is not None:
                    raise ValueError(f"{sid} evidence must be null for contract-keep")
            elif reason == "main-broke":
                if not isinstance(evidence, dict) or not evidence:
                    raise ValueError(f"{sid} evidence must be a nonempty object for main-broke")
                if "date" in evidence:
                    validate_date(evidence["date"], f"{sid} evidence.date")
            else:
                raise ValueError(f"{sid} invalid reason: {reason!r}")
            reasons[sid] = reason
        return reasons
    except (OSError, ValueError) as exc:
        raise ValueError(f"{CONTRACT_KEEP_PATH}: {exc}") from exc


def require_contract_ids(reasons, ids, source):
    missing = reasons.keys() - ids
    if missing:
        raise ValueError(f"{CONTRACT_KEEP_PATH}: IDs absent from {source}: {', '.join(sorted(missing))}")


def load_runner():
    # Reuse the runner's ownership and prerequisite rules without changing its
    # public --list document (and therefore its catalog fingerprint).
    spec = importlib.util.spec_from_file_location("leaf_pr_tier_runner", ROOT / "scripts/run-all-gates.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    previous = sys.path[:]
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = previous
    return module


def validate_catalog(catalog):
    if (not isinstance(catalog, dict) or catalog.get("schema") != "leaf.ci.catalog.v1"
            or not isinstance(catalog.get("catalog_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", catalog["catalog_sha256"])
            or not isinstance(catalog.get("suites"), list) or not catalog["suites"]):
        raise ValueError("invalid catalog")
    ids = []
    for row in catalog["suites"]:
        if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                or not isinstance(row.get("cwd"), str) or not row["cwd"]
                or not isinstance(row.get("kind"), str)
                or not isinstance(row.get("command"), list) or not row["command"]
                or any(not isinstance(a, str) for a in row["command"])):
            raise ValueError("invalid catalog suite")
        ids.append(row["id"])
    return suite_ids(ids, "catalog suite IDs")


def build_document(proposal, failures, sentinels, catalog, input_sha256s, runner=None, *, contract_reasons=None):
    """Construct the tier from validated inputs without modifying the catalog or proposal."""
    if not isinstance(proposal, dict) or proposal.get("schema") != SCHEMA:
        raise ValueError("invalid proposal schema")
    proposed = suite_ids(proposal.get("suite_ids"), "proposal suite_ids")
    groups = {key: suite_ids(proposal.get(key), "proposal " + key)
              for key in ("catchers", "hard_harm_sentinels", "prerequisites")}
    if proposed != set().union(*groups.values()):
        raise ValueError("proposal groups do not match suite_ids")
    sentinels = suite_ids(sentinels, "sentinels")
    if not isinstance(failures, dict) or REPO_SLUG not in failures:
        raise ValueError("missing repository failure history")
    for repo, history in failures.items():
        if (not isinstance(repo, str) or not isinstance(history, dict)
                or any(type(history.get(k)) is not int or history[k] < 0 for k in ("runs", "logs"))
                or history["logs"] > history["runs"]
                or not isinstance(history.get("fail_files"), dict)
                or any(not isinstance(path, str) or not path or type(count) is not int or count < 1
                       for path, count in history["fail_files"].items())):
            raise ValueError("invalid failure history: " + str(repo))
    ids = validate_catalog(catalog)
    if contract_reasons is None:
        contract_reasons = load_contract_keep()
    require_contract_ids(contract_reasons, ids, "live catalog")
    dependencies = {}
    for row in catalog["suites"]:
        deps = suite_ids(row.get("prerequisites", []), "catalog prerequisites")
        if not deps <= ids:
            raise ValueError("prerequisite absent from catalog")
        if deps:
            dependencies[row["id"]] = sorted(deps)
    runner = runner or load_runner()
    reasons = {}

    def include(sid, reason):
        if sid in ids:
            reasons.setdefault(sid, set()).add(reason)

    for sid in proposed:
        include(sid, "proposal")
    for sid in sentinels:
        include(sid, "hard-harm-sentinel")
    include("web-version-restore-proof", "studio-keep")
    include("web-version-restore-proof-2", "studio-keep")
    for sid, reason in contract_reasons.items():
        include(sid, reason)
    # An optional baseline makes a future regeneration retain every new suite,
    # even when that suite has an otherwise perfectly understood owner.
    baseline = (suite_ids(proposal["catalog_suite_ids"], "proposal catalog_suite_ids")
                if "catalog_suite_ids" in proposal else ids)
    fail_files = failures[REPO_SLUG]["fail_files"]
    for row in catalog["suites"]:
        sid = row["id"]
        if sid not in baseline:
            include(sid, "new-catalog-suite")
        if not runner.pr_tier_owned_paths(row) and row["kind"] != "vitest":
            include(sid, "unknown-ownership")
        for path in fail_files:
            if runner.pr_tier_owns(row, path):
                include(sid, "fail30:" + runner.pr_tier_path(path))
    closed = runner.pr_tier_closure(reasons, ids, dependencies)
    for sid in closed - reasons.keys():
        include(sid, "prerequisite")
    rows = {row["id"]: row for row in catalog["suites"]}
    return {
        "schema": SCHEMA,
        "enabled": False,
        "generated_from": {"input_sha256s": dict(sorted(input_sha256s.items())),
                           "catalog_sha256": catalog["catalog_sha256"]},
        "catalog_suite_ids": sorted(ids),
        "suite_ids": sorted(reasons),
        "reasons": {sid: sorted(reasons[sid]) for sid in sorted(reasons)},
        "prerequisites": dict(sorted(dependencies.items())),
        "pr_scopes": pr_scopes_for(reasons, rows),
    }


def refresh_document(tier, catalog, *, contract_reasons=None):
    """Re-derive catalog membership and PR scopes for an existing tier.

    The historical evidence inputs are not shipped, so the committed tier is the
    proposal. New live suites are retained as members (fail closed), removed
    suites drop out, contract memberships merge, path_rules are kept.
    """
    if not isinstance(tier, dict) or tier.get("schema") != SCHEMA or type(tier.get("enabled")) is not bool:
        raise ValueError("invalid tier schema or enabled flag")
    snapshot = suite_ids(tier.get("catalog_suite_ids"), "catalog_suite_ids")
    members = suite_ids(tier.get("suite_ids"), "suite_ids")
    old_reasons = tier.get("reasons")
    if not isinstance(old_reasons, dict) or old_reasons.keys() != members:
        raise ValueError("reasons keys must match suite_ids")
    ids = validate_catalog(catalog)
    missing = set(PR_SCOPED_SUITES) - ids
    if missing:
        raise ValueError("PR scope names suites absent from the live catalog: " + ", ".join(sorted(missing)))
    if contract_reasons is None:
        contract_reasons = load_contract_keep()
    require_contract_ids(contract_reasons, ids, "live catalog")
    reasons = {sid: set(values) for sid, values in old_reasons.items() if sid in ids}
    for sid in ids - snapshot:
        reasons.setdefault(sid, set()).add("new-catalog-suite")
    for sid, reason in contract_reasons.items():
        reasons.setdefault(sid, set()).add(reason)
    rules = tier.get("path_rules", {})
    if not isinstance(rules, dict):
        raise ValueError("invalid path_rules")
    dependencies = tier.get("prerequisites", {})
    if not isinstance(dependencies, dict) or any(
            sid not in ids or not set(deps) <= ids for sid, deps in dependencies.items()):
        raise ValueError("prerequisites outside the live catalog")
    rows = {row["id"]: row for row in catalog["suites"]}
    sorted_reasons = {sid: sorted(reasons[sid]) for sid in sorted(reasons)}
    document = dict(tier)
    document.update(
        generated_from=dict(tier.get("generated_from") or {}, catalog_sha256=catalog["catalog_sha256"]),
        catalog_suite_ids=sorted(ids),
        suite_ids=sorted(reasons),
        reasons=sorted_reasons,
        path_rules={sid: rules[sid] for sid in sorted(rules) if sid in ids},
        pr_scopes=pr_scopes_for(sorted_reasons, rows),
    )
    return document


def live_catalog():
    proc = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/run-all-gates.py"), "--list"],
                          cwd=ROOT, capture_output=True, text=True, check=True, timeout=60)
    return json.loads(proc.stdout, object_pairs_hook=unique_object)


def generate(proposal_path, failures_path, sentinels_path, catalog=None, *, enabled=False):
    contract_reasons = load_contract_keep()
    documents, digests = [], {}
    for name, path in (("proposal", proposal_path), ("fail30", failures_path), ("sentinels", sentinels_path)):
        doc, digest = load_input(path)
        documents.append(doc)
        digests[name] = digest
    if catalog is None:
        catalog = live_catalog()
    document = build_document(*documents, catalog, digests, contract_reasons=contract_reasons)
    document["enabled"] = enabled
    return document


def merge_contract_keep(tier):
    contract_reasons = load_contract_keep()
    if not isinstance(tier, dict) or tier.get("schema") != SCHEMA or type(tier.get("enabled")) is not bool:
        raise ValueError("invalid tier schema or enabled flag")
    snapshot = suite_ids(tier.get("catalog_suite_ids"), "catalog_suite_ids")
    members = suite_ids(tier.get("suite_ids"), "suite_ids")
    if not members or not members <= snapshot:
        raise ValueError("suite_ids must be a nonempty subset of catalog_suite_ids")
    reasons = tier.get("reasons")
    if not isinstance(reasons, dict) or reasons.keys() != members:
        raise ValueError("reasons keys must match suite_ids")
    for sid, values in reasons.items():
        if (not isinstance(values, list) or not values
                or any(not isinstance(value, str) or not value.strip() for value in values)
                or len(set(values)) != len(values)):
            raise ValueError(f"invalid reasons for {sid}")
    dependencies = tier.get("prerequisites", {})
    if not isinstance(dependencies, dict) or not dependencies.keys() <= snapshot:
        raise ValueError("invalid prerequisites")
    for sid, deps in dependencies.items():
        if not suite_ids(deps, f"{sid} prerequisites") <= snapshot:
            raise ValueError(f"{sid} prerequisites outside catalog_suite_ids")
    require_contract_ids(contract_reasons, validate_catalog(live_catalog()), "live catalog")
    require_contract_ids(contract_reasons, snapshot, "catalog_suite_ids")

    tier["suite_ids"] = sorted(members.union(contract_reasons))
    for sid, reason in contract_reasons.items():
        values = reasons.setdefault(sid, [])
        if reason not in values:
            values.append(reason)
    for values in reasons.values():
        values.sort()


def replace_tier(path, content):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            output.write(content)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--proposal", type=Path, default=ROOT / "pr-tier-proposal.json")
    parser.add_argument("--fail30", type=Path, default=ROOT / "fail30.json")
    parser.add_argument("--sentinels", type=Path, default=ROOT / "sentinels-strict.json")
    parser.add_argument("--output", type=Path, default=ROOT / "scripts/ci/pr-tier.json")
    parser.add_argument("--sync-contract-keep", action="store_true",
                        help="merge contract memberships and reasons into the existing output tier")
    parser.add_argument("--refresh", action="store_true",
                        help="refresh the existing output tier against the live catalog and PR scopes")
    parser.add_argument("--enabled", action="store_true", help="explicitly activate the generated PR tier")
    parser.add_argument("--stdout", action="store_true", help="print the document without writing files")
    parser.add_argument("--active", type=Path, metavar="POLICY",
                        help="print 1 for a PR or baselined main push with an enabled tier; otherwise 0")
    args = parser.parse_args(argv)
    if args.active is not None:
        # The device worker sets this for a server-issued full run, which must
        # run the whole catalog.
        if os.environ.get("LEAF_CI_FULL") == "1":
            print(0)
            return 0
        is_pr = os.environ.get("CODEBUILD_WEBHOOK_EVENT") in (
            "PULL_REQUEST_CREATED", "PULL_REQUEST_UPDATED", "PULL_REQUEST_REOPENED")
        is_main = (os.environ.get("CODEBUILD_WEBHOOK_EVENT") == "PUSH"
                   and os.environ.get("CODEBUILD_WEBHOOK_HEAD_REF") == "refs/heads/main")
        active = False
        if is_pr or is_main:
            runner = load_runner()
            try:
                if is_main:
                    runner.pr_tier_base()
                active = runner.load_pr_tier(args.active, quiet=True) is not None
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
        print(int(active))
        return 0
    try:
        original_digest = None
        if args.sync_contract_keep:
            document, original_digest = load_input(args.output)
            merge_contract_keep(document)
        elif args.refresh:
            tier, _ = load_input(args.output)
            document = refresh_document(tier, live_catalog())
        else:
            document = generate(args.proposal, args.fail30, args.sentinels, enabled=args.enabled)
        serialized = json.dumps(document, indent=2, sort_keys=True) + "\n"
        if args.stdout:
            print(serialized, end="")
        elif args.sync_contract_keep:
            content = serialized.encode("utf-8")
            if hashlib.sha256(content).hexdigest() != original_digest:
                replace_tier(args.output, content)
        else:
            # Bytes, not write_text: text mode would emit CRLF on Windows.
            replace_tier(args.output, serialized.encode("utf-8"))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print("PR tier generation refused: " + str(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# Compatibility for importers. The activation probe only needs the tier file.
CONTRACT_KEEP = tuple(load_contract_keep())
