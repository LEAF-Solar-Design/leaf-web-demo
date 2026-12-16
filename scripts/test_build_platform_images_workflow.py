#!/usr/bin/env python3
"""Regression checks for the production image build workflow.

Mostly static text invariants, plus stronger bindings for the docs-noop
gate and its staging relay: their structure is asserted against the
PARSED workflow YAML, textual assertions run against comment-stripped
executable bash (a guard that drifts into a comment stops counting),
and the decide script is extracted from the parsed YAML and EXECUTED
against a real git history, including the rename vector that rename
detection would disguise as a docs-only diff.

The retired speculative dispatcher is pinned as a credential-free notice.
"""

from pathlib import Path
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import zipfile

import yaml  # gate venv + prepare job: installed from scripts/requirements-ci.txt


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that refuses duplicate mapping keys.

    yaml.safe_load silently keeps the LAST duplicate key, so a hostile
    file could show these assertions a healthy final value while an
    earlier duplicate carries the payload (whichever one another parser
    honors). Ambiguity fails loud here instead.
    """

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if key in seen:
                raise ValueError(
                    f"duplicate YAML mapping key {key!r} at {key_node.start_mark}"
                )
            seen.add(key)
        return super().construct_mapping(node, deep)


def _strict_yaml(text: str):
    return yaml.load(text, Loader=_StrictLoader)


_BASH_COMMENT = re.compile(r"(?:^|(?<=\s))#.*$")


def _executable_bash(script: str) -> str:
    """Strip bash comments (full-line and trailing) from a run scalar.

    Text assertions run against this so they bind to executable lines
    only: a guard that drifts into a comment stops counting. The hash
    survives when glued to non-space (e.g. ${#array[@]}, "## heading").
    Known tradeoff: a quoted value containing a whitespace-preceded hash
    ("status # data") would be truncated; none of the checked scripts
    carries one, and a false trip here fails loud, never silently green.
    """
    lines = []
    for line in script.splitlines():
        code = _BASH_COMMENT.sub("", line).rstrip()
        if code.strip():
            lines.append(code)
    return "\n".join(lines)


def _folded(value) -> str:
    return " ".join(str(value).split())


WORKFLOW = (
    Path(__file__).resolve().parents[1]
    / ".github"
    / "workflows"
    / "build-platform-images.yml"
)
ROOT = WORKFLOW.parents[2]
def main() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")

    # Newline discipline at the BYTE level (sol-critic round 4 on PR #449;
    # the regression class from round 1): read_text() and splitlines()
    # erase CR bytes, so a wholesale CRLF rewrite of this workflow would
    # sail through every text assertion below, including the byte-exact
    # hint pin. Pin the bytes before trusting the text.
    assert b"\r" not in WORKFLOW.read_bytes(), (
        "build-platform-images.yml must be LF-only")

    # One tag is derived once and passed to every image build and later job.
    assert 'image_tag="prod-$current_short"' in text
    assert 'image_tag="sha-$current_sha"' in text
    assert 'echo "value=$image_tag"' in text
    assert "IMAGE_TAG: ${{ needs.prepare.outputs.tag }}" in text
    assert "TAG: ${{ needs.prepare.outputs.tag }}" in text
    assert (
        "${{ env.ECR_REGISTRY }}/${{ env.IMAGE_NAME }}:${{ env.IMAGE_TAG }}"
    ) in text

    # A trusted main workflow may build an exact reviewed source without
    # granting draft branches their own AWS OIDC subject.
    assert "source_sha:" in text
    assert "source_sha: ${{ steps.source.outputs.sha }}" in text
    assert "source_mode: ${{ steps.source.outputs.mode }}" in text
    assert "ref: ${{ inputs.speculative_group_head && github.sha || inputs.source_sha || github.sha }}" in text
    assert "ref: ${{ needs.prepare.outputs.source_sha }}" in text
    assert "LEAF_SOURCE_SHA=${{ needs.prepare.outputs.source_sha }}" in text
    assert "AUTOFILL_SOLVER_REVISION={0}" in text
    assert "autofill_solver=./autofill-solver" in text
    assert "repository: LEAF-Solar-Design/autofill-solver" in text
    assert "AUTOFILL_SOLVER_DEPLOY_KEY is required" in text
    assert "ssh-key: ${{ secrets.AUTOFILL_SOLVER_DEPLOY_KEY }}" in text
    assert "pull-requests: read" in text
    assert "source_sha must be a full 40-character lowercase hexadecimal commit" in text
    source_start = text.index("      - name: Require exact source to be reviewed")
    solver_start = text.index("      - name: Resolve canonical solver provenance")
    source_body = text[source_start:solver_start]
    assert '--arg repo "$GITHUB_REPOSITORY"' in source_body
    # THREE PR-validating jq blocks live in this step now: the draft-PR
    # dispatch mode, the speculative mode (which validates the exact open
    # PR by number), and the speculative mode's merged-race arm — a PR
    # merged seconds before the dispatched guard read it ends the run
    # green instead of red (runs 33334277156, 33359992686). All must pin
    # the same-repository, non-fork, exact-head jq conditions; only the
    # draft arm requires .draft, only the two live arms require
    # .state == "open", and only the merged arm accepts .merged — the
    # sha comparison itself is never relaxed.
    for required_check, occurrences in (
        ('.state == "open"', 2),
        ('.base.ref == "main"', 3),
        (".head.repo.full_name == $repo", 3),
        (".head.repo.fork == false", 3),
        ("(.head.sha | ascii_downcase) == $sha", 3),
        (".merged == true", 1),
    ):
        assert source_body.count(required_check) == occurrences, required_check
    assert source_body.count(".draft == true") == 1
    assert "exact head of an open same-repository draft PR" in source_body
    # The merged-race arm is benign-exit only: it sets superseded (which
    # gates the later prepare steps and both speculative jobs off) and
    # stops; it never reaches the preview fetch. The wrong-head error
    # stays word-for-word, and the merged jq sits between the open check
    # and that error, so it can only fire once the open arm has refused.
    assert source_body.count('echo "superseded=true" >> "$GITHUB_OUTPUT"') == 2
    assert "Speculation superseded by merge" in source_body
    assert (
        "Speculative source must be the exact current head of the open "
        "same-repository PR." in source_body
    )
    merged_at = source_body.index(".merged == true")
    assert source_body.index('.state == "open"') < merged_at
    assert merged_at < source_body.index(
        "Speculative source must be the exact current head"
    )
    # The speculative arm builds the merge preview only after proving it
    # still merges the dispatched head, and can never promote.
    assert "A speculative run can never promote." in source_body
    assert (
        'fetch --no-tags --depth=2 origin "refs/pull/$SPECULATIVE_PR_NUMBER/merge"'
        in source_body
    )
    # The preview fetch carries a scoped auth header (the checkout persisted
    # no credentials because later prepare steps execute preview-authored
    # scripts); nothing may flip the checkout itself to persisted
    # credentials.
    assert "http.https://github.com/.extraheader" in source_body
    prepare_block = text.split("\n  prepare:\n", 1)[1].split("\n  test:\n", 1)[0]
    assert "persist-credentials: true" not in prepare_block
    assert '"$PREVIEW_SHA^2"' in source_body
    assert 'git checkout --quiet "$PREVIEW_SHA"' in source_body
    assert "Only a source commit on main may request production promotion" in text
    assert "needs.prepare.outputs.source_mode == 'main'" in text
    # SIX jobs hold an ECR credential: warm (the buildcache-scoped role,
    # which reaches only the *-buildcache repositories), build, verify, and
    # the speculative lane's speculate (pushes spec-<tree> images),
    # speculate-manifest (reads live digests to mint the tree-bound
    # manifest), and adopt (aliases the release tag onto verified digests)
    # on the release role. Since the 2026-08-05 adopt/verify fold, adopt
    # also writes the ADOPTED path's supply set with that same credential:
    # its grant set is exactly the union of the two pre-fold jobs
    # (id-token:write + contents:read from both, actions:read from adopt's
    # artifact listing), and the verify half adds only ECR READS the
    # release role already had — no job gained a permission or a role it
    # did not hold before the fold. Each provably needs registry access;
    # the role split is pinned by the role-to-assume assertions below.
    # Raising this number should mean a new job that provably needs
    # registry access, not a convenience.
    # Counted by parsed key and value, not by exact text: `id-token : write`
    # or a quoted key grants OIDC while leaving a literal count short,
    # and a comment mentioning the grant inflates it (sol-critic round 8,
    # findings 3 and 6). The structural line list is built below, so this
    # count is taken once it exists.
    oidc_grants = None  # set immediately after the lexical gate

    # ------------------------------------------------------------------ #
    # Lexical gate. This contract is enforced by TEXT extraction (stdlib
    # only, no YAML parser), so a construct that changes what YAML PARSES
    # while leaving the asserted literals intact would silently void every
    # assertion below it. Rounds 3 through 6 of sol-critic on PR #445 each
    # found another one (bare-dash step markers, anchors, exotic anchor
    # names, tag-fronted anchors, adjacent-value aliases, and finally an
    # anchor on the line AFTER its key), so the position-by-position bans
    # they produced are replaced here by one rule that does not enumerate:
    #
    #   * every line is classified as structural YAML or block-scalar
    #     content. Inside a block scalar (run: |, if: >-) YAML parses
    #     nothing, so shell operators and expression text are free;
    #   * on a structural line, expression spans (${{ ... }}) and quoted
    #     scalars are masked out, since both are opaque text to YAML;
    #   * what remains is pure structure, and there the anchor, alias, tag,
    #     and merge characters may not appear AT ALL. No position analysis,
    #     so no position left to hide in.
    #
    # Document markers are banned for the same reason (a second document
    # could carry its own copy of the asserted literals), and every step
    # item must use the canonical "- " marker so the step splitter used
    # throughout this file provably sees every step.
    # ------------------------------------------------------------------ #
    def _mask_opaque(line: str) -> str:
        # ${{ ... }} expressions and quoted scalars are text to YAML: an
        # anchor inside one is not a node. Masking them keeps GitHub
        # expression operators (&&, ||, !) and quoted content from reading
        # as YAML syntax, while an anchor placed OUTSIDE them stays visible.
        # The double-quote pattern honours backslash escapes so an escaped
        # quote inside a legitimate scalar cannot end the mask early
        # (sol-critic round 7 false positive). Masking is LENGTH-PRESERVING
        # so offsets still index the original line.
        def fill(match: "re.Match[str]") -> str:
            return "x" * (match.end() - match.start())

        masked = re.sub(r"\$\{\{.*?\}\}", fill, line)
        masked = re.sub(r"'(?:[^'])*'", fill, masked)
        masked = re.sub(r'"(?:\\.|[^"\\])*"', fill, masked)
        return masked

    def _comment_cut(line: str) -> str:
        # The line with any trailing comment removed, quotes intact. A `#`
        # inside a quoted scalar or an expression is not a comment.
        cut = _mask_opaque(line).find("#")
        return line if cut < 0 else line[:cut]

    def _uncommented(line: str) -> str:
        # Comment-free AND masked: for scans that must not see YAML
        # indicator characters that are really scalar text.
        return _mask_opaque(_comment_cut(line))

    # A block scalar header may carry an explicit indentation indicator and
    # a chomping indicator in EITHER order (|2-, >-2, |+, ...), and a
    # trailing comment. Content is always indented deeper than the header
    # line, whatever the indicator says, so the indicator does not change
    # the scan below — but an unrecognised header used to leave shell text
    # classified as structure and redden the run (round-7 false positive).
    # The header is matched on the COMMENT-STRIPPED line, so a `# run: |`
    # inline comment cannot spoof one (round-7 finding 1).
    block_header = re.compile(r"(?::|^\s*-)\s*[|>](?:[-+][0-9]?|[0-9][-+]?)?\s*$")
    structural = []
    block_scalar_indent = None
    for line in text.splitlines():
        stripped = line.strip()
        indent = len(line) - len(line.lstrip(" "))
        if block_scalar_indent is not None:
            if not stripped or indent > block_scalar_indent:
                continue
            block_scalar_indent = None
        assert stripped != "-", "bare sequence-dash line: %r" % line
        if re.match(r"^      -", line):
            assert re.match(r"^      - \S", line), (
                "non-canonical step marker: %r" % line)
        assert not re.match(r"^\s*(---|\.\.\.)(\s|$)", line), (
            "YAML document markers are banned in this workflow: %r" % line)
        if not stripped.startswith("#"):
            structural.append(line)
        if block_header.search(_uncommented(line)):
            block_scalar_indent = indent

    # &, *, and ! are YAML indicators ONLY at the start of a node. Inside a
    # plain scalar they are ordinary text, so `run: true && echo ok` and
    # `name: Build & verify` are perfectly legal and must not redden the
    # gate (sol-critic round 8 false positives). The scan therefore looks
    # at node-START positions only: after `key:`, after `- `, after a flow
    # delimiter, or the first character of a continuation line.
    node_start = re.compile(r"(?:^\s*|:\s|-\s|[\[{,]\s*)([&*!])")
    for line in structural:
        masked = _uncommented(line)
        found = node_start.search(masked)
        assert not found, (
            "YAML anchor/alias/tag at a node start is banned in this "
            "workflow: %r in %r" % (found.group(1) if found else "", line))
        assert "<<" not in masked, (
            "YAML merge keys are banned in this workflow: %r" % line)
        # Explicit-key syntax (`? key`) is another way to spell a mapping
        # key that no literal key scan would see.
        assert not re.match(r"^\s*\?\s", masked), (
            "explicit-key syntax is banned in this workflow: %r" % line)

    # Keys may be quoted (`"if":` parses as `if`), so every key-level check
    # in this file reads normalised keys rather than raw text: a quoted key
    # otherwise slips past a literal scan while GitHub honours it
    # (sol-critic round 7, findings 2 and 3).
    def _key_of(line: str):
        match = re.match(
            r'^\s*(?:-\s+)?("(?:\\.|[^"\\])*"|\'[^\']*\'|[^\s:#][^:#]*?)\s*:(?:\s|$)',
            _comment_cut(line),
        )
        if not match:
            return None
        key = match.group(1).strip()
        if len(key) >= 2 and key[0] == key[-1] and key[0] in "\"'":
            key = key[1:-1]
        return key

    def _keys_in(block: str):
        return [k for k in (_key_of(l) for l in block.splitlines()) if k]

    def _value_of(line: str):
        # The comment-stripped value text after `key:`, unquoted. Used where
        # the VALUE carries the invariant (a step condition, a permission
        # grant): `if: true # if: matrix.image == ...` presents the real key
        # with a neutered value while a substring scan stays green
        # (sol-critic round 8, finding 2).
        raw = _comment_cut(line)
        match = re.match(r'^\s*(?:-\s+)?(?:"(?:\\.|[^"\\])*"|\'[^\']*\'|[^\s:#][^:#]*?)\s*:\s*(.*)$', raw)
        if not match:
            return None
        value = match.group(1).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        return value

    # A YAML escape inside a quoted key decodes to a different key than the
    # literal text shows (`"\u0069f"` is `if`), which no text-level
    # normalisation can follow. Keys in this workflow are plain (sol-critic
    # round 8, finding 5).
    for line in structural:
        raw_key = re.match(r'^\s*(?:-\s+)?("(?:\\.|[^"\\])*"|\'[^\']*\')\s*:', line)
        assert not raw_key or "\\" not in raw_key.group(1), (
            "escape sequences in a mapping key are banned: %r" % line)

    # EIGHT jobs request OIDC (see the note above the
    # deferred assignment for the roster and for why this is parsed, not
    # text-matched). Six of them can push. The seventh is cve-harvest (D3,
    # 2026-08-26): it reads leaf-platform-* digests out of ECR to scan them
    # and pushes nothing, and since the pull-role repoint it holds a
    # credential that CANNOT push, not merely one it declines to use.
    # The eighth delegates to the gate's protected-main S3 transport;
    # test_gate_result_transport.py pins its source and environment boundary.
    oidc_grants = [
        l for l in structural
        if _key_of(l) == "id-token" and _value_of(l) == "write"
    ]
    assert len(oidc_grants) == 8, oidc_grants

    # The two image-building job blocks. Everything the warm/build contract
    # asserts below is bound INSIDE these slices: per sol-critic round 1 on
    # PR #445, a global positional search accepted the key steps relocated
    # into `prepare` and a five-image list surviving only in a comment.
    warm_block = text.split("\n  warm:\n", 1)[1].split("\n  build:\n", 1)[0]
    build_block = text.split("\n  build:\n", 1)[1].split("\n  verify:\n", 1)[0]

    # The private key is scoped to the canonical-worker lane of BOTH image
    # jobs: `build`, and `warm` since operator decision D1 (2026-08-05) let
    # the deploy key into the warm lane so canonical-worker stops being the
    # only cold post-gate build. In each lane it is used only for a
    # fail-closed presence check and the one exact solver checkout. It is
    # never passed to Docker as an argument or inherited by the whole job.
    secret_ref = "secrets.AUTOFILL_SOLVER_DEPLOY_KEY"
    assert text.count(secret_ref) == 6
    assert text.count("ssh-key: ${{ secrets.AUTOFILL_SOLVER_DEPLOY_KEY }}") == 3
    assert "AUTOFILL_SOLVER_DEPLOY_KEY=" not in text
    # Five mentions per lane (env key + secret ref, presence test, error
    # message, ssh-key) and none anywhere else: a new reference to the key
    # in any other step or comment must consciously bump this count.
    assert text.count("AUTOFILL_SOLVER_DEPLOY_KEY") == 15
    require_name = "      - name: Require the read-only canonical solver deploy key"
    checkout_name = "      - name: Check out the exact canonical solver source"
    # Exactly one presence-check and one solver-checkout step per image job,
    # and none anywhere else in the workflow: with the global total pinned to
    # 2, a key step relocated into any other job cannot go unnoticed.
    assert text.count(require_name) == 3
    assert text.count(checkout_name) == 3
    for lane, block in (("warm", warm_block), ("build", build_block)):
        assert block.count(require_name) == 1, lane
        assert block.count(checkout_name) == 1, lane
        assert block.index(require_name) < block.index(checkout_name), lane
        # Bind to the individual STEP slices, not the span between step
        # names: per sol-critic round 2 on PR #445, a span swallows any
        # intervening step, so the key env or the ssh-key input could move
        # into an inserted unrelated step while the span counts stayed
        # green. Steps are split on the step-list marker at its exact
        # indentation, so each slice below is one step and nothing else.
        steps = re.split(r"\n      - ", block)
        require_steps = [
            s
            for s in steps
            if s.startswith("name: Require the read-only canonical solver deploy key")
        ]
        checkout_steps = [
            s
            for s in steps
            if s.startswith("name: Check out the exact canonical solver source")
        ]
        assert len(require_steps) == 1, lane
        assert len(checkout_steps) == 1, lane
        require_step = require_steps[0]
        checkout_step = checkout_steps[0]
        # The condition is pinned by parsed VALUE: `if: true # if: matrix...`
        # keeps the literal while presenting the key and checking out the
        # solver on every matrix entry (sol-critic round 8, finding 2).
        # In warm the pair is additionally gated on the chain-keeper skip
        # (2026-08-05): a leg that exits early never fetches the deploy
        # key — the same posture speculate's existence-skip holds.
        expected_solver_condition = (
            "matrix.image == 'canonical-worker' && "
            "steps.chain.outputs.skip != 'true'"
            if lane == "warm"
                else (
                    "matrix.image == 'canonical-worker' && "
                    "steps.surface.outputs.reuse != 'true' && "
                    "steps.resume.outputs.skip != 'true'"
                )
        )
        for step in (require_step, checkout_step):
            conditions = [
                _value_of(l) for l in step.splitlines() if _key_of(l) == "if"
            ]
            assert conditions == [expected_solver_condition], (
                lane, conditions)
        # The presence check carries the key as its own step env and nothing
        # more; the solver checkout is the pinned repository with the key as
        # its ssh-key input and no persisted credentials.
        assert (
            "AUTOFILL_SOLVER_DEPLOY_KEY: ${{ secrets.AUTOFILL_SOLVER_DEPLOY_KEY }}"
            in require_step
        ), lane
        assert require_step.count(secret_ref) == 1, lane
        assert "uses: actions/checkout@v4" in checkout_step, lane
        assert "repository: LEAF-Solar-Design/autofill-solver" in checkout_step, lane
        assert (
            "ssh-key: ${{ secrets.AUTOFILL_SOLVER_DEPLOY_KEY }}" in checkout_step
        ), lane
        assert "persist-credentials: false" in checkout_step, lane
        assert checkout_step.count(secret_ref) == 1, lane
        # One reference in each of those two steps and two in the whole
        # block: the key provably reaches no other step in this job. With
        # the file total pinned to 4, it reaches no other job either.
        assert block.count(secret_ref) == 2, lane

    # The BUILD job cannot publish an untested image: it waits on the full
    # gate, run against the exact commit `prepare` resolved. Branch
    # protection is unavailable on this repository's plan, so this
    # workflow-internal dependency is what enforces that for build, and must
    # not be loosened. It says nothing about the warm job; see the
    # limitation block below.
    assert "uses: ./.github/workflows/test-gate.yml" in text
    assert "needs: [prepare, test, adopt]" in text

    # BOTH image matrices (warm and build) carry all five images and do not
    # cancel siblings after one failure. Warm covering canonical-worker is
    # operator decision D1 (2026-08-05); silently dropping an image from
    # either matrix reopens a cold post-gate build. The regex is anchored to
    # the exact matrix mapping line and counted per job block, so a
    # five-image list surviving only in a comment cannot satisfy it (sol-
    # critic round 1 on PR #445). A failed build matrix entry still blocks
    # the verification job.
    # Membership, not line order: reordering the same five images is a
    # legitimate edit (sol-critic round 11 false positive), dropping one is
    # not. Exactly one matrix line per block, so a second cannot hide
    # beside the pinned one.
    for lane, block in (("warm", warm_block), ("build", build_block)):
        matrices = [
            l for l in block.splitlines() if re.match(r"^\s*image: \[", l)
        ]
        assert len(matrices) == 1, lane
        members = [m.strip() for m in matrices[0].split("[", 1)[1].rstrip("]").split(",")]
        assert sorted(members) == [
            "app", "broker", "canonical-worker", "harness", "web",
        ], (lane, members)
    assert "fail-fast: false" in warm_block
    assert "fail-fast: false" in build_block
    assert "needs: [prepare, adopt, build]" in text
    # Since the 2026-08-05 adopt/verify fold the verify JOB owns only the
    # full-build path; the adopted path's supply set is written inside
    # adopt (byte-identity pinned below). The two writers are mutually
    # exclusive: build runs only when adopted != 'true', and this guard
    # requires build's success.
    verify_guard = (
        "    if: >-\n"
        "      ${{ !cancelled() && !inputs.promote && !inputs.speculative &&\n"
        "          needs.prepare.result == 'success' &&\n"
        "          needs.build.result == 'success' }}\n"
    )
    assert text.count(verify_guard) == 1


    # ECR tags are immutable. Current and previous commits have distinct cache
    # tags, fixed buildcache is forbidden, and a rerun never overwrites cache.
    assert 'current_cache_tag="buildcache-$current_short"' in text
    assert 'previous_cache_tag="buildcache-$previous_short"' in text
    assert '"$previous_cache_tag" == "$current_cache_tag"' in text
    assert "Current and previous cache tags must differ" in text
    assert "cache-to: ${{ steps.cache.outputs.to }}" in text
    assert "cache-from: ${{ steps.cache.outputs.from }}" in text
    assert re.search(r":buildcache(?:[\s,]|$)", text) is None
    assert "cache $CURRENT_CACHE_TAG already exists" in text
    assert "immutable tag will not be overwritten" in text
    assert "skipping cache publication" in text

    # Only push events may select the immediate prior commit. Dispatches and
    # missing predecessor cache manifests leave cache-from empty.
    assert '"$GITHUB_EVENT_NAME" == "push"' in text
    assert "BEFORE_SHA: ${{ github.event.before }}" in text
    assert 'cache_from=""' in text
    assert 'echo "from=$cache_from"' in text
    # The predecessor arm's non-empty guard. It used to be its own
    # `if [[ -n "$PREVIOUS_CACHE_TAG" ]]` wrapped around a dedicated probe;
    # with the four probes collapsed into one (2026-08-31) the same guard is
    # the candidate filter, which drops empty tags and de-duplicates. An
    # empty PREVIOUS_CACHE_TAG must never reach --image-ids as `imageTag=`.
    assert 'tags=("${CURRENT_CACHE_TAG:-}" "${PREVIOUS_CACHE_TAG:-}")' in text
    assert 'if [[ -n "$tag" && "$seen" != *" $tag "* ]]; then' in text
    assert "has no predecessor cache; building without cache input" in text

    # Cache growth has an explicit bounded-retention infrastructure contract.
    assert "expire buildcache-* tags" in text
    assert "after 14 days" in text

    # Handoff depends on the five-image manifest and an accepted staging
    # execution receipt. The historical tag-only production dispatch is gone.
    assert re.search(r"handoff:\s*\n\s+needs: \[prepare\]", text)
    verify_start = text.index("  verify:")
    verify_body = text[verify_start : text.index("\n  speculate:", verify_start)]
    assert "for image in app broker canonical-worker harness web; do" in verify_body
    assert "docker buildx imagetools inspect --raw" in verify_body
    assert '"$ECR_REGISTRY/$repository@$digest"' in verify_body
    assert "platform_release_manifest.py generate-v3" in verify_body
    assert "platform_release_manifest.py generate \\" not in verify_body
    assert "digest-web-dist --root dist" not in verify_body
    assert "--web-artifact-sha256" not in verify_body
    assert (
        "staging-supply-set-${{ needs.prepare.outputs.source_sha }}-attempt-${{ github.run_attempt }}"
        in verify_body
    )
    assert (
        "web-dist-${{ needs.prepare.outputs.source_sha }}-attempt-${{ github.run_attempt }}"
        in verify_body
    )

    handoff_body = text[text.index("  handoff:") :]
    # The handoff guard is a CONJUNCTION, pinned whole: a dispatch that is
    # not a promote, or a promote of a commit that is not on main, must not
    # mint a production handoff candidate. Asserting the operands separately
    # left `||` in place of either `&&` passing (sol-critic round 6), and
    # asserting the block merely EXISTS somewhere let the live guard be
    # weakened while a decoy copy sat in a later block scalar (round 7), so
    # the block is pinned once in the file AND at the job's own `if:` key.
    handoff_guard = (
        "    if: >-\n"
        "      github.event_name == 'workflow_dispatch' &&\n"
        "      inputs.promote &&\n"
        "      needs.prepare.outputs.source_mode == 'main'\n"
    )
    assert text.count(handoff_guard) == 1
    assert handoff_body.index(handoff_guard) < handoff_body.index("    steps:")
    assert [k for k in _keys_in(handoff_body) if k == "if"] == ["if"]
    assert "inputs.promote" in handoff_body
    assert "RELEASE_RUN_ID: ${{ inputs.release_workflow_run_id }}" in handoff_body
    assert "RELEASE_RUN_ATTEMPT: ${{ inputs.release_run_attempt }}" in handoff_body
    assert (
        "ACCEPTANCE_RUN_ATTEMPT: ${{ inputs.staging_acceptance_run_attempt }}"
        in handoff_body
    )
    assert "verify-workflow-run" in handoff_body
    assert "verify-artifact" in handoff_body
    assert '--workflow-path "$RELEASE_WORKFLOW_PATH"' in handoff_body
    assert '--workflow-path "$ACCEPTANCE_WORKFLOW_PATH"' in handoff_body
    assert '--event push --branch main --head-sha "$SOURCE_SHA"' in handoff_body
    assert "--event workflow_dispatch --branch main" in handoff_body
    assert "staging-supply-set-$SOURCE_SHA-attempt-$RELEASE_RUN_ATTEMPT" in handoff_body
    assert "actions/artifacts/$RELEASE_ARTIFACT_ID/zip" in handoff_body
    assert "actions/artifacts/$ACCEPTANCE_ARTIFACT_ID/zip" in handoff_body
    assert "ACCEPTANCE_RECEIPT_RUN_ID=${BASH_REMATCH[1]}" in handoff_body
    assert '--release-run-proof "$RUNNER_TEMP/release-run-proof.json"' in handoff_body
    assert '--expected-receipt-run-id "$ACCEPTANCE_RECEIPT_RUN_ID"' in handoff_body
    assert "/compare/$ACCEPTANCE_HEAD_SHA...main" in handoff_body
    assert "staging-authored-execute-" in text
    assert "platform_release_manifest.py verify-staging" in handoff_body
    # Same-repository Actions reads use github.token. The narrowly scoped PAT
    # is selected only by the helper that reads the Terraform repository. A
    # job-wide PAT caused the first release-run read to fail with HTTP 403 in
    # production-handoff run 33612473907.
    assert "    permissions:\n      actions: read\n      contents: read\n" in handoff_body
    assert "GH_TOKEN: ${{ github.token }}" in handoff_body
    assert "ACCEPTANCE_TOKEN: ${{ secrets.TERRAFORM_REPO_TOKEN }}" in handoff_body
    assert 'GH_TOKEN="$ACCEPTANCE_TOKEN" gh api "$@"' in handoff_body
    assert handoff_body.count(
        'acceptance_api "repos/$ACCEPTANCE_REPOSITORY/'
    ) == 5
    assert 'gh api "repos/$ACCEPTANCE_REPOSITORY/' not in handoff_body
    # The handoff checkout persists no credentials and the repository is
    # private, so the pre-verify-staging main fetch must carry the scoped
    # auth-header idiom on the workflow's own token. A bare
    # `git fetch --no-tags origin main` fails on auth the first time a
    # promote is dispatched (it has never fired: no promote has run), and
    # the cross-repo PAT stays out of the git header.
    assert "git fetch --no-tags origin main" not in handoff_body
    assert "http.https://github.com/.extraheader" in handoff_body
    assert "fetch --no-tags origin main" in handoff_body
    assert "x-access-token:$MAIN_FETCH_TOKEN" in handoff_body
    assert "MAIN_FETCH_TOKEN: ${{ github.token }}" in handoff_body
    assert "--main-ref origin/main" in handoff_body
    assert "production-handoff-candidate-" in handoff_body
    assert "-attempt-${{ github.run_attempt }}" in handoff_body
    assert "gh workflow run deploy-service-production.yml" not in text
    assert "aws ecr put-image" not in handoff_body
    assert "docker/build-push-action" not in handoff_body
    # test carries the promote guard, the speculative guard (a speculative
    # dispatch must not run the gate: its PR's standalone gate run mints
    # the proof), AND the docs-noop build gate: since the 2026-08-05 fold
    # prepare SUCCEEDS on a docs-only push (it publishes the marker), so
    # without the build check test's implicit success() would run the full
    # gate on every docs push. build and verify moved to compound
    # whole-pinned guards (see build_guard/verify_guard), and warm's guard
    # is compound — promote, speculative, the docs gate, and prepare's
    # gate-reuse hint — pinned by exact parsed value below rather than
    # counted here.
    assert text.count("if: ${{ !inputs.promote }}") == 0
    assert text.count("if: ${{ !inputs.promote && !inputs.speculative }}") == 0
    # TWO carriers of this exact guard: the test job and, since the
    # 2026-08-05 chain-keeper change, the warm job — warm always schedules
    # and each leg decides IN-JOB whether to exit early (prepare holds no
    # AWS credential, so only a warm leg can probe ECR for the predecessor
    # tag). The docs-gate clause stays polar CLOSED on purpose: == 'true'
    # skips warm on an empty build output, because on a docs-only push warm
    # would otherwise burn five runners on a tree nothing ships.
    assert text.count(
        "if: ${{ !inputs.promote && !inputs.speculative && "
        "needs.prepare.outputs.build == 'true' }}"
    ) == 2
    warm_job_header = warm_block[: warm_block.index("    steps:")]
    warm_guards = [
        _value_of(l) for l in warm_job_header.splitlines() if _key_of(l) == "if"
    ]
    assert warm_guards == [
        "${{ !inputs.promote && !inputs.speculative && "
        "needs.prepare.outputs.build == 'true' }}"
    ], warm_guards
    # The hint is an ECONOMIC signal with a deliberately narrow blast
    # radius: it may feed warm's per-leg chain-keeper decision and NOTHING
    # else. Skipping the GATE stays the sole business of the called gate's
    # verified reuse probe and fan-in re-verification, and the build job's
    # own tree binding is what refuses an unproven push — a hint defect
    # must never widen past a colder build. Exactly two occurrences: the
    # prepare output that mints it and the chain step env that consumes it.
    # The warm job HEADER no longer reads it: a header-level skip cannot
    # see ECR, and skipping on the hint alone starved the cache chain on
    # every adopted merge (nothing published a buildcache tag across the
    # four adopted merges through run 31006482947).
    assert text.count("gate_reuse_expected") == 2
    prepare_block = text.split("\n  prepare:\n", 1)[1].split("\n  test:\n", 1)[0]
    assert prepare_block.count("gate_reuse_expected") == 1
    assert warm_job_header.count("gate_reuse_expected") == 0
    assert warm_block.count("gate_reuse_expected") == 1
    # BOUND, not merely counted (sol-critic round 1 on PR #449): a
    # hard-coded `gate_reuse_expected: true` in prepare's outputs kept every
    # assertion above green while skipping warm on every non-promote push.
    # The output must carry exactly the hint step's expression, that step
    # must exist in prepare under the referenced id and key its listing on
    # this exact tree's proof-artifact name, and prepare must hold the
    # actions:read grant the listing depends on. A job-level permissions
    # block REPLACES the workflow-level set, so the two standing grants are
    # pinned beside it: dropping either breaks the draft-PR source check or
    # the checkout, and dropping actions:read 403s the hint into a
    # permanent expected=false — warm silently runs on every reuse path
    # again.
    prepare_header = prepare_block[: prepare_block.index("    steps:")]
    hint_outputs = [
        _value_of(l) for l in prepare_header.splitlines()
        if _key_of(l) == "gate_reuse_expected"
    ]
    assert hint_outputs == ["${{ steps.reuse-hint.outputs.expected }}"], hint_outputs
    # No structural line ANYWHERE in this workflow may declare `defaults`
    # or `shell`: jobs.<id>.defaults.run.shell (or the workflow-scoped
    # form) redefines the interpreter of every run step in scope and can
    # selectively skip a pinned script by matching its content — a
    # `bash -c 'grep -Fq <hint marker> "$1" || bash -e "$1"' _ {0}` on
    # prepare passed every step-level pin while the hint emitted nothing
    # (sol-critic round 6 on PR #449); a step-level shell: is already
    # excluded by the hint step's exact key set below. This workflow uses
    # neither key anywhere; introducing one is a conscious contract edit.
    for line in structural:
        assert _key_of(line) not in ("defaults", "shell"), (
            "defaults/shell are banned in this workflow: %r" % line)

    # The hint STEP is located on STRUCTURAL lines only, using the same
    # block-scalar classifier as the lexical gate above: raw-text slicing
    # let a `- run: |` outer step swallow an apparent id:, env:, and a
    # canonical-looking inner script as shell TEXT while its real first
    # lines emitted expected=true (sol-critic round 4 on PR #449, finding
    # 1). A floating id: in another step's env (round 2) and trailing-
    # comment pin carriers (round 3) are the same family: only what YAML
    # PARSES as the step's own keys and the run block's own content may
    # satisfy a pin.
    annotated = []
    scalar_indent = None
    for line in prepare_block.splitlines():
        stripped = line.strip()
        indent = len(line) - len(line.lstrip(" "))
        if scalar_indent is not None:
            if not stripped or indent > scalar_indent:
                annotated.append((line, False))
                continue
            scalar_indent = None
        annotated.append((line, True))
        if block_header.search(_uncommented(line)):
            scalar_indent = indent
    step_starts = [
        i for i, (l, s) in enumerate(annotated) if s and l.startswith("      - ")
    ]
    # prepare's step LIST is pinned, first key and value per step, in
    # order: a step inserted ahead of the hint can poison the environment
    # of every later step (round 7 on PR #449 exported
    # BASH_ENV=/tmp/... via GITHUB_ENV, so the next bash step exited 0
    # before the byte-pinned script ran — empty output, warm silently
    # runs on every reuse path). Adding a step to this job is a conscious
    # contract edit.
    #
    # WHAT THIS PIN DOES NOT PROVE, plainly, in the tradition of the
    # limitation block above the gate-edge assertions: a text contract
    # cannot prove the hint step will EXECUTE its pinned script in an
    # unpoisoned environment — an edit to an EXISTING step's free-text
    # run block can still export BASH_ENV, rewrite PATH, or shadow
    # gh/jq, and no enumerable ban closes arbitrary shell. Every defeat
    # of that kind leaves the hint's output empty or false, and the warm
    # guard's `!= 'true'` polarity maps exactly that to RUNNING warm —
    # the pre-#449 behaviour, slower and never wrong. The enforceable
    # boundary, pinned throughout this section, is blast radius: the
    # hint's output reaches the warm guard and nothing else, so no
    # defeat of the hint can redden a build, skip a gate, or publish an
    # image.
    prepare_step_heads = []
    for n, start in enumerate(step_starts):
        first = annotated[start][0]
        prepare_step_heads.append((_key_of(first), _value_of(first)))
    assert prepare_step_heads == [
        ("uses", "actions/checkout@v4"),
        ("name", "Decide whether this push touched any build input"),
        ("name", "Write the docs-noop marker for the staging relay"),
        ("uses", "actions/upload-artifact@v4"),
        ("name", "Require exact source to be reviewed"),
        ("name", "Resolve canonical solver provenance"),
        ("name", "Validate image workflow invariants"),
        ("name", "Derive immutable image tag"),
        ("name", "Probe for an expected gate reuse (warm-skip hint)"),
    ], prepare_step_heads
    # The folded docs-noop gate's step conditions, pinned per step by
    # parsed value (Codex trap, 2026-08-05 fold: folded job-level if:
    # logic can silently change skip/failure semantics). The checkout and
    # the decide step run unconditionally; the marker pair runs exactly on
    # the docs-only verdict; every later step runs exactly on its
    # negation, so a docs-only push ends prepare green with only the
    # marker published and every downstream job gated off.
    step_ifs = []
    for n, start in enumerate(step_starts):
        end = step_starts[n + 1] if n + 1 < len(step_starts) else len(annotated)
        seg_structural = [l for l, s in annotated[start:end] if s]
        step_ifs.append(
            [_value_of(l) for l in seg_structural if _key_of(l) == "if"]
        )
    docs_gate = "steps.decide.outputs.build == 'true'"
    docs_skip = "steps.decide.outputs.build == 'false'"
    # Steps after the source step additionally gate on its merged-race
    # superseded output: past that arm there is nothing to tag, validate,
    # or hint for, and the tag step must not mint a prod-* value from the
    # PR-head checkout the preview never replaced.
    live_gate = (
        "steps.decide.outputs.build == 'true' && "
        "steps.source.outputs.superseded != 'true'"
    )
    assert step_ifs == [
        [], [], [docs_skip], [docs_skip],
        [docs_gate], [live_gate], [live_gate], [live_gate], [live_gate],
    ], step_ifs
    # The grant backing the listing must sit in prepare's own job-level
    # permissions MAPPING, sliced as a mapping: an `actions: read` parked
    # under a job env satisfied the previous header-wide scan while the
    # real grant vanished and the hint 403'd into a permanent
    # expected=false (round 2, finding 3). A job-level block REPLACES the
    # workflow-level set, so the two standing grants are pinned with it.
    header_lines = prepare_header.splitlines()
    assert header_lines.count("    permissions:") == 1, (
        "prepare declares exactly one job-level permissions block")
    perm_start = header_lines.index("    permissions:")
    perm_lines = []
    for line in header_lines[perm_start + 1:]:
        if line.strip() and not line.startswith("      "):
            break
        perm_lines.append(line)
    prepare_perms = sorted(
        (_key_of(l), _value_of(l)) for l in perm_lines if _key_of(l)
    )
    assert prepare_perms == [
        ("actions", "read"), ("contents", "read"), ("pull-requests", "read"),
    ], prepare_perms
    assert "Production handoff requires the exact release source_sha input" in text
    assert "Production handoff requires the successful release workflow run ID" in text
    assert "Production handoff requires the exact release run attempt" in text
    assert (
        "Production handoff requires the exact staging acceptance run attempt" in text
    )

    # Every build source consumes the same full application revision. The
    # canonical worker also seals its separate solver revision into the image.
    for image in ("app", "broker", "canonical-worker", "harness", "web"):
        dockerfile = (ROOT / "deploy" / f"Dockerfile.{image}").read_text(
            encoding="utf-8"
        )
        assert "ARG LEAF_SOURCE_SHA" in dockerfile
        assert "LEAF_SOURCE_SHA=${LEAF_SOURCE_SHA}" in dockerfile

    # Dockerfile.instant-execution (built by build-instant-execution-image.yml)
    # carries the same per-commit source revision.
    instant = (ROOT / "deploy" / "Dockerfile.instant-execution").read_text(
        encoding="utf-8"
    )
    assert "ARG LEAF_SOURCE_SHA" in instant
    assert "LEAF_SOURCE_SHA=${LEAF_SOURCE_SHA}" in instant

    canonical = (ROOT / "deploy" / "Dockerfile.canonical-worker").read_text(
        encoding="utf-8"
    )
    assert "ARG AUTOFILL_SOLVER_REVISION" in canonical
    assert "/opt/leaf/autofill-solver/.leaf-source-revision" in canonical
    assert "/app/.leaf-source-revision" in canonical

    # ------------------------------------------------------------------ #
    # The warm/build split: layers are prepared in parallel with the test
    # gate, and the DECLARED intent is that no image reaches ECR before the
    # gate is green. This repository has no branch protection, so
    # `build: needs: [prepare, test]` is what enforces that for the build
    # job. It does not constrain warm, which holds the same push role; the
    # limitation block below says what that leaves unenforced. The
    # assertions here pin warm's declared no-publish configuration, which
    # catches drift in what the job is written to do, not what its
    # credentials would permit.
    # ------------------------------------------------------------------ #
    assert "needs: prepare" in warm_block
    assert "continue-on-error: true" in warm_block, (
        "a warm failure must degrade to a cold build, never redden the run")

    # The no-publish contract binds to the actual build step, not the job
    # text: a `push: false` in a comment or an unrelated field must not
    # satisfy it. Steps are split on the step-list marker at its exact
    # indentation, so the slice below is one step's uses:/with: mapping and
    # nothing else.
    warm_steps = re.split(r"\n      - ", warm_block)
    warm_builds = [s for s in warm_steps if "uses: docker/build-push-action" in s]
    assert len(warm_builds) == 1, "warm holds exactly one build-push-action step"
    warm_build_step = warm_builds[0]

    def _with_mapping(step: str) -> str:
        # The action only reads inputs from the step's with: mapping. A
        # push: false parked under env: (or any other step key) satisfies an
        # indentation-only regex while the action input is gone, so the
        # assertion below must scan the with: body and nothing else.
        lines = step.splitlines()
        try:
            start = next(i for i, l in enumerate(lines) if l == "        with:")
        except StopIteration:
            raise AssertionError("a build-push-action step carries no with: mapping")
        body = []
        for line in lines[start + 1:]:
            if line.strip() and not line.startswith("          "):
                break
            body.append(line)
        return "\n".join(body)

    warm_with = _with_mapping(warm_build_step)
    assert re.search(r"^          push: false$", warm_with, re.M), (
        "the warm build step's with: mapping must set the literal input push: false")
    # Key-level, not substring: `"outputs":` parses as the outputs input
    # while evading a literal `outputs:` scan (sol-critic round 7).
    for banned in ("tags", "outputs", "provenance", "sbom", "attests"):
        assert banned not in _keys_in(warm_build_step), (
            "the warm build step must not carry the %r input: every "
            "publication channel of build-push-action stays closed in the "
            "warm lane" % banned)
    # Value-level, not substring: a comment mentioning push: true inside the
    # step is harmless text (sol-critic round 12 false positive), while the
    # real input is already pinned to false by the with:-mapping assertion
    # above. This catches a second push key sneaking in beside it.
    assert [
        _value_of(l) for l in warm_build_step.splitlines() if _key_of(l) == "push"
    ] == ["false"]

    # A warmed layer only matches the gated build if both builds hash the
    # same inputs. Any drift between the two steps' context, Dockerfile,
    # build-args, or extra build-contexts makes warm burn runners while the
    # post-gate build silently goes cold again — the exact regression this
    # job exists to prevent — so the cache-key-bearing inputs must stay
    # byte-identical.
    gated_builds = [
        s
        for s in re.split(r"\n      - ", build_block)
        if "uses: docker/build-push-action" in s
    ]
    assert len(gated_builds) == 1, "build holds exactly one build-push-action step"
    build_with = _with_mapping(gated_builds[0])

    def _with_input(body: str, key: str) -> str:
        lines = body.splitlines()
        try:
            start = next(
                i for i, l in enumerate(lines) if l.startswith("          " + key)
            )
        except StopIteration:
            raise AssertionError("a build step's with: mapping lacks %r" % key)
        taken = [lines[start]]
        for line in lines[start + 1:]:
            if line.strip() and not line.startswith("            "):
                break
            taken.append(line)
        return "\n".join(taken)

    for key in ("context:", "file:", "build-args:", "build-contexts:"):
        assert _with_input(warm_with, key) == _with_input(build_with, key), (
            "warm and build must carry a byte-identical %s input, or the "
            "warmed cache never matches the gated build" % key)

    # Warm may only use these actions. Adding one is a conscious act in a
    # job that holds the solver deploy key, so it should cost a test edit.
    allowed_uses = {
        "actions/checkout@v4",
        "docker/setup-buildx-action@v3",
        "aws-actions/configure-aws-credentials@v6.1.0",
        "aws-actions/amazon-ecr-login@v2",
        "docker/build-push-action@v6",
    }
    warm_uses = [
        _value_of(l) for l in warm_block.splitlines() if _key_of(l) == "uses"
    ]
    assert set(warm_uses) <= allowed_uses, sorted(set(warm_uses) - allowed_uses)
    assert "tags" not in _keys_in(warm_block), (
        "a cache warmer publishes no image tag")

    # The warm job's ONLY credential is the buildcache-scoped role, bound to
    # the role-to-assume VALUE of each lane's credentials step rather than
    # raw text: a comment carrying the expected line while the live step
    # assumed something else satisfied the substring form (sol-critic
    # round 1 on this chip's PR). _key_of/_value_of are comment-cut, so a
    # commented copy contributes nothing here.
    def _assumed_roles(block: str):
        return [
            _value_of(l) for l in block.splitlines()
            if _key_of(l) == "role-to-assume"
        ]

    release_role = "${{ secrets.AWS_ECR_PUSH_ROLE }}"
    cache_role = "${{ secrets.AWS_ECR_BUILDCACHE_PUSH_ROLE }}"
    pull_role = "${{ secrets.AWS_ECR_PULL_ROLE }}"
    assert _assumed_roles(warm_block) == [cache_role], (
        "the warm job's single credentials step must assume the "
        "buildcache-scoped role and nothing else")
    assert _assumed_roles(build_block) == [release_role]
    role_verify_block = text.split("\n  verify:\n", 1)[1].split(
        "\n  speculate:\n", 1)[0]
    assert _assumed_roles(role_verify_block) == [release_role]
    assert _assumed_roles(text) == [
        cache_role,
        release_role,  # build
        release_role,  # verify
        release_role,  # speculate: pushes real spec-* images by design
        release_role,  # speculate-manifest: reads live digests
        release_role,  # adopt: aliases the release tag onto digests
        pull_role,  # cve-harvest: pull-only, it scans and pushes nothing
    ], ("exactly seven role assumptions in the workflow, in job order "
        "warm, build, verify, speculate, speculate-manifest, adopt, "
        "cve-harvest")
    # Substring bans stay as belt-and-braces: comment-inclusive is fine for
    # a NEGATIVE. (Sound: AWS_ECR_BUILDCACHE_PUSH_ROLE does not contain the
    # substring AWS_ECR_PUSH_ROLE.)
    assert "AWS_ECR_PUSH_ROLE" not in warm_block
    assert "AWS_ECR_BUILDCACHE_PUSH_ROLE" not in build_block
    # cve-harvest pulls the five published digests and scans them. It builds
    # nothing, tags nothing, pushes nothing, so it holds the pull-only role
    # (leaf-github-web-demo-ecr-pull-role) and must never regain a push
    # credential -- the substring form also catches a push role reintroduced
    # in a comment as documentation of the old state.
    harvest_block = text.split("\n  cve-harvest:\n", 1)[1].split(
        "\n  handoff:\n", 1)[0]
    assert _assumed_roles(harvest_block) == [pull_role]
    assert "AWS_ECR_PUSH_ROLE" not in harvest_block
    assert "AWS_ECR_BUILDCACHE_PUSH_ROLE" not in harvest_block

    # ALL cache traffic lives in the dedicated *-buildcache repositories,
    # asserted on comment-stripped executable shell lines with the exact
    # permitted assignment. _comment_cut on every surviving line as well: a
    # LIVE release probe with the expected text in a TRAILING comment
    # defeated the whole-line scan while remaining valid shell (sol-critic
    # rounds 1 and 2 on this chip's PR).
    for lane, block in (("warm", warm_block), ("build", build_block)):
        live = [
            _comment_cut(l) for l in block.splitlines()
            if not l.strip().startswith("#")
        ]
        assignments = [l.strip() for l in live if "cache_repo=" in l]
        assert assignments == [
            'cache_repo="$ECR_REGISTRY/$IMAGE_NAME-buildcache"'
        ], lane
        # warm: the CodeBuild page-cache prewarm (2026-08-31, pinned to a
        # dead loopback endpoint below, so it reaches no repository at all),
        # the chain-keeper decide step, and the cache-select step. build:
        # the prewarm, the signed-surface discovery and baked-source witness
        # probes, the exact release-output resume probe, and the cache-select
        # step. Cache-select is ONE probe per lane as of 2026-08-31: the
        # current-warm, predecessor, nearest-ancestor and pre-export
        # existence questions are four arms reading one batch-get-image
        # response, never an ECR listing (neither role is granted one).
        # A count that grows here is a probe fan-out and must be argued for.
        probes = [l for l in live if "--repository-name" in l]
        assert len(probes) == {"warm": 3, "build": 5}[lane], (lane, probes)
        # The prewarm is the ONLY thing in either lane allowed to redirect an
        # AWS endpoint, and there is exactly one of it. A live probe that grew
        # an --endpoint-url would be talking to something that is not ECR, and
        # a prewarm that lost one would be making a real call whose result
        # nothing checks.
        offline = [l for l in live if "--endpoint-url" in l]
        assert offline == ["            --endpoint-url http://127.0.0.1:1 \\"], (
            lane, offline)
        release_probes = [
            p for p in probes
            if re.search(r'--repository-name "\$IMAGE_NAME"(?!-)', p)
        ]
        assert len(release_probes) == {"warm": 0, "build": 3}[lane], (
            lane, release_probes)
        for probe in probes:
            if probe not in release_probes:
                assert '--repository-name "$IMAGE_NAME-buildcache"' in probe, (
                    lane, probe)
        assert len(re.findall(
            r'--repository-name "\$IMAGE_NAME"(?!-)', "\n".join(live)
        )) == {"warm": 0, "build": 3}[lane], lane
    # The speculative lane: its cache IMPORT reads the *-buildcache
    # repository, while its image-existence probe reads the RELEASE
    # repository (it asks whether the spec image tag itself is present).
    cache_speculate_block = text.split("\n  speculate:\n", 1)[1].split(
        "\n  speculate-manifest:\n", 1)[0]
    speculate_live = [
        _comment_cut(l) for l in cache_speculate_block.splitlines()
        if not l.strip().startswith("#")
    ]
    assert [l.strip() for l in speculate_live if "cache_repo=" in l] == [
        'cache_repo="$ECR_REGISTRY/$IMAGE_NAME-buildcache"'
    ]
    speculate_probes = [l for l in speculate_live if "--repository-name" in l]
    # One release-repository existence probe; the predecessor import probe,
    # the nearest-ancestor fallback batch probe, and the CodeBuild page-cache
    # prewarm (2026-08-31) all name the cache repository, though the prewarm
    # reaches nothing: it is pinned to a dead loopback endpoint, asserted next.
    assert len(speculate_probes) == 3
    assert sorted(
        '"$IMAGE_NAME-buildcache"' in p for p in speculate_probes
    ) == [False, True, True], speculate_probes
    speculate_offline = [l for l in speculate_live if "--endpoint-url" in l]
    assert speculate_offline == [
        "            --endpoint-url http://127.0.0.1:1 \\"
    ], speculate_offline
    # No lane anywhere may reach for an ECR listing: neither workflow role is
    # granted one, so a describe-images variant would AccessDenied and
    # silently run every build cold (sol-critic round 1 on this PR).
    assert "describe-images" not in text
    assert "list-images" not in text
    tag_values = [
        _value_of(l) for l in build_block.splitlines() if _key_of(l) == "tags"
    ]
    assert tag_values == ["|"], (
        "the release push tags are one block scalar: release tag, baked "
        "identity witness, and the app-only src- stamp")
    tags_lines = build_block[build_block.index("tags: |"):].splitlines()[1:5]
    assert tags_lines[0].strip() == (
        "${{ env.ECR_REGISTRY }}/${{ env.IMAGE_NAME }}:${{ env.IMAGE_TAG }}"
    ), "the release push tag targets the release repository, never a cache"
    assert tags_lines[1].strip() == (
        "${{ env.ECR_REGISTRY }}/${{ env.IMAGE_NAME }}:sha-${{ "
        "needs.prepare.outputs.source_sha }}"
    ), "every full-build digest carries the sha-<40> blue/green identity witness"
    assert tags_lines[2].strip() == (
        "${{ matrix.image == 'canonical-worker' && "
        "format('{0}/{1}:sha-{2}-solver-{3}', env.ECR_REGISTRY, "
        "env.IMAGE_NAME, needs.prepare.outputs.source_sha, "
        "needs.prepare.outputs.solver_revision) || '' }}"
    ), "canonical-worker also carries the compound app and solver deploy tag"
    assert tags_lines[3].strip() == (
        "${{ matrix.image == 'app' && startsWith(env.IMAGE_TAG, 'prod-') && "
        "format('{0}/{1}:src-{2}', env.ECR_REGISTRY, env.IMAGE_NAME, "
        "needs.prepare.outputs.source_sha) || '' }}"
    ), "the src- identity stamp is app-only and rides release prod-* builds only"
    assert "-buildcache:${{" not in text

    # ------------------------------------------------------------------ #
    # The src-<full-commit> identity namespace: a CI build-identity stamp
    # for the staging migration source diff, NEVER a release or review
    # tag. It is minted in exactly two places (the build push's
    # conditional second tag above, and adopt's post-verify stamp), and
    # nowhere else — the warm, speculate, and handoff arms never touch it.
    assert text.count("src-{2}") == 1
    assert text.count('src_tag="src-$SOURCE_SHA"') == 1
    # Adopt stamps only AFTER every release alias re-verified, only with a
    # full-commit identity, and only best-effort: a failed stamp warns and
    # costs the fast path, it never reddens an adoption that already
    # committed.
    adopt_stamp = text.index('src_tag="src-$SOURCE_SHA"')
    assert text.index("re-verification failed after aliasing") < adopt_stamp
    stamp_block = text[
        text.index('if [[ "$SOURCE_SHA" =~ ^[0-9a-f]{40}$ ]]; then'):
        text.index('spec_run_id="$candidate_run"')
    ]
    assert 'src_tag="src-$SOURCE_SHA"' in stamp_block
    assert "exit" not in stamp_block, (
        "the src- stamp is best-effort; it must never exit the decide step")
    assert "::warning::adopt: could not stamp leaf-platform-app:$src_tag" in text
    assert "already names a different digest" in stamp_block
    assert 'SOURCE_SHA: ${{ needs.prepare.outputs.source_sha }}' in text

    # ------------------------------------------------------------------ #
    # WHAT THIS TEST DOES NOT PROVE, stated plainly so nobody mistakes a
    # green run for a guarantee (sol-critic rounds 8 to 10 on PR #445).
    #
    # A text check cannot prove the absence of a publishing command in
    # arbitrary shell (the attempts and their failures are recorded in this
    # block's git history). Since leaf-automation-aws-terraform's
    # leaf_platform_buildcache.tf landed, the boundary for WARM is IAM
    # rather than inspection: the warm job's configured credential reaches
    # only the five *-buildcache repositories, so no shell step in warm can
    # write a repository the deploy rail reads. ECR has no tag-level IAM
    # condition (aws/containers-roadmap#230), which is why the split is
    # per-repository. The assertions above pin the wiring that keeps that
    # true IN THIS FILE: warm assumes only the cache-scoped role, and cache
    # references point only at cache repositories.
    #
    # Still true and deliberately unfaked:
    #  * the gate edge asserted below constrains the BUILD job only;
    #  * the speculative lane (speculate, speculate-manifest, adopt) holds
    #    the RELEASE role by design -- it pushes real spec-* images from PR
    #    merge previews; its fence is the tag namespace no deploy accepts
    #    plus adopt's tree-bound proof, not IAM;
    #  * the gated build IMPORTS the cache warm wrote, so an attacker with
    #    code execution inside warm could still poison layers that flow
    #    through the gate into a release image (inherent to remote layer
    #    cache reuse, and present before warm existed via the predecessor
    #    cache);
    #  * the same-subject escape (code in warm minting a fresh job token
    #    and assuming the release role directly) is closed by the
    #    ecr-release GitHub environment: every release-role job declares
    #    environment: ecr-release (asserted on the parsed workflow below),
    #    warm never does, and the release role's IAM trust accepts only the
    #    environment-qualified subject once the 2026-08-05 transition in
    #    leaf-automation-aws-terraform's leaf_iam.tf completes. Until the
    #    ref-based subject is removed there, the escape is merely narrowed,
    #    not closed -- the trust policy, not this file, is the boundary.
    #
    # What the warm assertions above and below DO buy: they pin the job's
    # declared configuration, so drift in what it is written to do is
    # caught.
    # ------------------------------------------------------------------ #

    # The gate edge, pinned as an EFFECTIVE job key at its exact
    # indentation. A bare substring search was satisfied by
    # `needs: [prepare] # needs: [prepare, test]` (sol-critic round 6),
    # which drops the gate dependency while reading as intact. `adopt`
    # joined the list for ORDERING (its verdict decides whether this matrix
    # runs at all); the gate dependency is the same edge it always was, and
    # the job guard below additionally requires the gate's success by
    # explicit result check, so a skipped-but-satisfied adopt cannot smuggle
    # a build past a failed gate.
    assert re.search(r"(?m)^    needs: \[prepare, test, adopt\]$", build_block), (
        "the gate edge is what stops the BUILD job publishing an untested "
        "image; nothing else in this repository does")
    assert len(re.findall(r"(?m)^    needs:", build_block)) == 1, (
        "the build job declares exactly one needs: list")
    build_guard = (
        "    if: >-\n"
        "      ${{ !cancelled() && !inputs.promote && !inputs.speculative &&\n"
        "          needs.prepare.result == 'success' &&\n"
        "          needs.test.result == 'success' &&\n"
        "          (needs.adopt.result == 'skipped' ||\n"
        "           (needs.adopt.result == 'success' && needs.adopt.outputs.adopted != 'true')) }}\n"
    )
    assert text.count(build_guard) == 1
    assert build_guard in build_block
    assert "push: true" in build_block

    # The warmed cache is what makes the post-gate build cheap; without this
    # preference the warm job burns five runners and saves nothing. Since the
    # four probes collapsed into one (2026-08-31) the preference is no longer a
    # separate current-warm probe that simply runs first -- it is CANDIDATE
    # ORDER, so that is what is pinned here: this commit's tag seeds the list
    # ahead of the predecessor, exactly once, and the ancestor walk only ever
    # appends.
    assert 'tags=("${CURRENT_CACHE_TAG:-}" "${PREVIOUS_CACHE_TAG:-}")' in build_block
    assert build_block.count('tags=("${CURRENT_CACHE_TAG:-}"') == 1
    assert build_block.count('tags+=("buildcache-$short")') == 1
    assert (
        "::notice::$IMAGE_NAME reusing the warmed cache $CURRENT_CACHE_TAG"
        in build_block
    )

    # Both writers race on the same immutable tag by design, and ECR refuses
    # the loser with ImageTagAlreadyExistsException. The registry cache
    # exporter must therefore tolerate export errors in BOTH jobs, or a lost
    # race fails the gated build. Bound to the EFFECTIVE cache_to assignment,
    # not to any occurrence: a shell comment carrying the option satisfied a
    # plain count while the real export lost it (sol-critic round 6).
    for lane, block in (("warm", warm_block), ("build", build_block)):
        live = [l for l in block.splitlines() if not l.strip().startswith("#")]
        exports = [l for l in live if 'cache_to="type=registry' in l]
        assert len(exports) == 1, lane
        assert exports[0].rstrip().endswith('ignore-error=true"'), lane
        assert len([l for l in live if "ignore-error=true" in l]) == 1, lane
        # And nothing rewrites the variable afterwards: a later
        # `cache_to="${cache_to%,*}"` strips the option back off while every
        # assertion above still passes (sol-critic round 7, finding 4). The
        # only assignments allowed are the empty initialiser and the pinned
        # export line.
        # Direct assignments: the empty initialiser, then the pinned
        # export, optionally hardened with `readonly` or `declare`. This
        # catches DRIFT in how the variable is set. It is not a proof that
        # nothing later rewrites it — shell offers too many spellings, and
        # `declare cache_to="${cache_to%,*}"` slipped past the previous
        # attempt (sol-critic round 11). The named rewrites below are the
        # ones seen in review, not an exhaustive set. Reads are
        # unrestricted, so a debug echo does not redden the gate.
        writes = [
            l for l in live
            if re.match(r"^\s*(?:readonly\s+|declare\s+)?cache_to=", _comment_cut(l))
        ]
        assert len(writes) == 2, (lane, writes)
        # The same prefixes the regex accepts are accepted here, or
        # `declare cache_to=""` would match as a write and then fail the
        # literal comparison (sol-critic round 12).
        assert re.sub(r"^(?:readonly|declare)\s+", "", writes[0].strip()) == (
            'cache_to=""'), lane
        assert writes[1] == exports[0], lane
        for rewrite in (r"\bunset\s+cache_to\b", r"\bexport\s+cache_to\b",
                        r"\bprintf\s+-v\s+cache_to\b", r"\bread\s+cache_to\b"):
            assert not re.search(rewrite, "\n".join(_comment_cut(l) for l in live)), (
                lane, rewrite)

    # ------------------------------------------------------------------ #
    # Tree-bound gate verdict (operator decision D3, 2026-08-05): the called
    # gate may skip its shards when a verified proof already binds the exact
    # tree, so the build job must in turn refuse to push any image unless the
    # gate's proven tree equals the tree it checked out — before the push
    # step, with no way to pass on an empty output. And the called workflow's
    # reuse probe reads cross-run gate-proof artifacts through the Actions
    # API, whose permissions are capped by THIS caller's grant: dropping
    # actions:read here silently disables the skip (every build runs the full
    # gate and the probe 403s), so the grant is pinned.
    # ------------------------------------------------------------------ #
    test_block = text.split("\n  test:\n", 1)[1].split("\n  warm:\n", 1)[0]
    assert "uses: ./.github/workflows/test-gate.yml" in test_block
    assert "actions: read" in test_block
    assert "PROVEN_TREE: ${{ needs.test.outputs.proven_tree }}" in build_block
    assert '[[ "$PROVEN_TREE" =~ ^[0-9a-f]{40}$ ]]' in build_block
    assert 'built_tree="$(git rev-parse ' in build_block
    assert build_block.count("refusing to push images") == 2, (
        "both refusal arms — no proven tree at all, and a foreign tree — "
        "must stay fail-closed")
    # The tree binding stays unconditional. The push has one permitted
        # conditions: the exact-output resume guard or the signed exact-surface
        # reuse guard may skip a complete immutable image. Any other condition
        # could bypass the gate (sol-critic round 6:
    # `if: ${{ false }}` on the binding step left the push enabled while
    # every literal stayed green).
    for step in re.split(r"\n      - ", build_block):
        conditional = "if" in _keys_in(step)
        if "Require the green gate verdict to bind" in step:
            assert not conditional, "the tree binding must not be conditional"
        if "uses: docker/build-push-action" in step:
            conditions = [
                _value_of(l) for l in step.splitlines() if _key_of(l) == "if"
            ]
            assert conditions == [
                "steps.surface.outputs.reuse != 'true' && "
                "steps.resume.outputs.skip != 'true'"
            ], (
                "the image push may only be skipped by an exact-output guard"
            )
    bind_at = build_block.index("Require the green gate verdict to bind")
    push_at = build_block.index("uses: docker/build-push-action")
    assert bind_at < push_at, "the tree binding must precede the push step"

    check_docs_noop_filter(text)

    # ------------------------------------------------------------------ #
    # Speculative PR builds (lane L5, operator decision D3, 2026-08-05).
    # Three jobs joined the workflow: `speculate` (matrix build of the merge
    # preview, pushed under the non-deployable spec-<tree> namespace),
    # `speculate-manifest` (the tree-redefined partial-push invariant: a
    # spec-supply-set artifact exists only when all five digests verify),
    # and `adopt` (the merge-run half: alias the release tag onto verified
    # speculative digests, else degrade to the full build). The pins below
    # hold the seams that keep untested content unreachable by any deploy:
    # the spec namespace never overlaps sha-/prod-, adoption requires the
    # gate's proven tree, and every adopt failure lands on adopted=false.
    # ------------------------------------------------------------------ #
    speculate_block = text.split("\n  speculate:\n", 1)[1].split(
        "\n  speculate-manifest:\n", 1
    )[0]
    manifest_block = text.split("\n  speculate-manifest:\n", 1)[1].split(
        "\n  adopt:\n", 1
    )[0]
    # Bounded at cve-harvest, which sits between adopt and handoff since
    # D3 (2026-08-26). The roster is pinned deliberately: a new job must
    # declare itself here rather than silently widening a slice.
    adopt_block = text.split("\n  adopt:\n", 1)[1].split(
        "\n  cve-harvest:\n", 1
    )[0]

    # Speculative dispatches must never queue inside the release concurrency
    # group (they are dispatched on the main ref). Speculative runs stay
    # newest-wins. Push builds run to completion because the relay deploys
    # finished ancestors of main. A receipt-only handoff gets a run-specific
    # group so a later push cannot evict it before or during its evidence reads.
    # Non-push dispatches (promote, draft-PR builds) still cancel nothing.
    assert (
        "group: build-platform-images-${{ inputs.promote && "
        "format('handoff-run-{0}', github.run_id) || inputs.speculative && "
        "inputs.speculative_group_head && "
        "format('speculative-mg-{0}', inputs.speculative_group_head) || inputs.speculative && "
        "format('speculative-pr-{0}', inputs.speculative_pr_number) || github.ref }}"
    ) in text
    assert (
        "cancel-in-progress: "
        "${{ inputs.speculative == true }}"
    ) in text

    # The spec tag IS the tree, derived in prepare, and the derivation
    # exports the tree for the manifest and adopt jobs.
    assert 'image_tag="spec-$current_tree-$current_spec_short"' in text
    assert "current_tree=\"$(git rev-parse 'HEAD^{tree}')\"" in text
    assert 'echo "tree=$current_tree"' in text
    assert "source_tree: ${{ steps.tag.outputs.tree }}" in text

    # speculate runs ONLY as a speculative dispatch, carries the same
    # five-image matrix as warm/build, and never cancels siblings early.
    speculate_guards = [
        _value_of(l)
        for l in speculate_block.splitlines()
        if _key_of(l) == "if" and l.startswith("    if")
    ]
    assert speculate_guards == [
        "${{ github.event_name == 'workflow_dispatch' && inputs.speculative && "
        "needs.prepare.outputs.superseded != 'true' }}"
    ], speculate_guards
    assert "fail-fast: false" in speculate_block
    speculate_matrices = [
        l for l in speculate_block.splitlines() if re.match(r"^\s*image: \[", l)
    ]
    assert len(speculate_matrices) == 1
    speculate_members = [
        m.strip()
        for m in speculate_matrices[0].split("[", 1)[1].rstrip("]").split(",")
    ]
    assert sorted(speculate_members) == [
        "app", "broker", "canonical-worker", "harness", "web",
    ], speculate_members

    # The speculative build must hash the same inputs as the gated build, or
    # an adopted image would not realize the tree the gate proved. Same
    # byte-identity contract warm already carries.
    speculate_builds = [
        s
        for s in re.split(r"\n      - ", speculate_block)
        if "uses: docker/build-push-action" in s
    ]
    assert len(speculate_builds) == 1, "speculate holds exactly one build step"
    speculate_with = _with_mapping(speculate_builds[0])
    for key in ("context:", "file:", "build-args:", "build-contexts:"):
        speculative_input = _with_input(speculate_with, key)
        if key == "build-args:":
            # The two job-local steps validate the same source configuration.
            # Their distinct IDs do not change the value sent to Docker.
            # check_web_container_config.mjs binds both output producers.
            speculative_input = speculative_input.replace(
                "steps.spec-surface.outputs.integration_origin",
                "steps.surface.outputs.integration_origin",
            )
        assert speculative_input == _with_input(build_with, key), (
            "speculate and build must carry a byte-identical %s input" % key
        )

    # The harness apt cache key comes from the exact signed Debian channel
    # documents. Each real producer resolves both HTTPS resources itself,
    # validates one lowercase SHA256 for each, and passes the same values to
    # Docker. Build and speculate also bind them into the signed surface
    # fingerprint, so a channel update cannot reuse the prior signed image.
    resolver_name = "name: Resolve harness Debian InRelease digests"
    producer_blocks = (
        ("warm", warm_block),
        ("build", build_block),
        ("speculate", speculate_block),
    )
    expected_conditions = {
        "warm": "matrix.image == 'harness' && steps.chain.outputs.skip != 'true'",
        "build": "matrix.image == 'harness'",
        "speculate": "matrix.image == 'harness'",
    }
    security_url = (
        "https://deb.debian.org/debian-security/dists/"
        "bookworm-security/InRelease"
    )
    updates_url = (
        "https://deb.debian.org/debian/dists/bookworm-updates/InRelease"
    )
    for lane, block in producer_blocks:
        resolvers = [
            step
            for step in re.split(r"\n      - ", block)
            if step.startswith(resolver_name)
        ]
        assert len(resolvers) == 1, (lane, len(resolvers))
        resolver = _executable_bash(resolvers[0])
        assert resolver.count(security_url) == 1, lane
        assert resolver.count(updates_url) == 1, lane
        assert "curl --fail --silent --show-error --location" in resolver, lane
        assert "--proto '=https' --tlsv1.2" in resolver, lane
        assert "sha256sum \"$artifact\"" in resolver, lane
        assert '[[ "$digest" =~ ^[0-9a-f]{64}$ ]]' in resolver, lane
        assert 'echo "$output_name=$digest" >> "$GITHUB_OUTPUT"' in resolver, lane
        conditions = [
            _value_of(line)
            for line in resolvers[0].splitlines()
            if _key_of(line) == "if"
        ]
        assert conditions == [expected_conditions[lane]], (lane, conditions)

    harness_arg_outputs = {
        "HARNESS_DEBIAN_SECURITY_INRELEASE_SHA256": "security_sha256",
        "HARNESS_DEBIAN_UPDATES_INRELEASE_SHA256": "updates_sha256",
    }
    build_arg_input = _with_input(build_with, "build-args:")
    for argument, output in harness_arg_outputs.items():
        expression = (
            "${{ matrix.image == 'harness' && format('"
            f"{argument}={{0}}', steps.harness_debian.outputs.{output}) || '' }}}}"
        )
        assert expression in build_arg_input, argument
        assert text.count(expression) == 3, argument

    for lane, block, surface_name in (
        ("build", build_block, "name: Resolve one signed reusable surface"),
        ("speculate", speculate_block, "name: Describe the exact speculative surface"),
    ):
        surfaces = [
            step
            for step in re.split(r"\n      - ", block)
            if step.startswith(surface_name)
        ]
        assert len(surfaces) == 1, (lane, len(surfaces))
        surface = _executable_bash(surfaces[0])
        for argument, output in harness_arg_outputs.items():
            assert (
                f"{argument}: ${{{{ steps.harness_debian.outputs.{output} }}}}"
                in surface
            ), (lane, argument)
            assert f'[[ "${argument}" =~ ^[0-9a-f]{{64}}$ ]]' in surface, (
                lane,
                argument,
            )
            assert (
                f'build_args+=(--build-arg "{argument}=${argument}")' in surface
            ), (lane, argument)

    harness_dockerfile = (ROOT / "deploy" / "Dockerfile.harness").read_text(
        encoding="utf-8"
    )
    assert not re.search(r"^ADD\s+https://", harness_dockerfile, re.M)
    for argument in harness_arg_outputs:
        assert harness_dockerfile.count(f"ARG {argument}") == 1, argument
        assert (
            f'printf \'%s\\n\' "${argument}"' in harness_dockerfile
        ), argument
        assert (
            f'printf \'%s  %s\\n\' "${argument}"' in harness_dockerfile
        ), argument

    # The three python:3.12-slim images (app, broker, canonical-worker) carry
    # the harness contract against the TRIXIE channels: one producer-resolved
    # digest pair, shared across the three, passed to Docker and bound into
    # the signed surface fingerprint — so a Debian channel update both
    # invalidates their apt layers and refuses signed reuse of the pre-update
    # image (the libexpat1 CVE-2026-56408 defect class, applied preventively).
    trixie_resolver_name = "name: Resolve trixie Debian InRelease digests"
    trixie_members = (
        "matrix.image == 'app' || matrix.image == 'broker' || "
        "matrix.image == 'canonical-worker'"
    )
    trixie_expected_conditions = {
        "warm": f"({trixie_members}) && steps.chain.outputs.skip != 'true'",
        "build": trixie_members,
        "speculate": trixie_members,
    }
    trixie_security_url = (
        "https://deb.debian.org/debian-security/dists/"
        "trixie-security/InRelease"
    )
    trixie_updates_url = (
        "https://deb.debian.org/debian/dists/trixie-updates/InRelease"
    )
    for lane, block in producer_blocks:
        resolvers = [
            step
            for step in re.split(r"\n      - ", block)
            if step.startswith(trixie_resolver_name)
        ]
        assert len(resolvers) == 1, (lane, len(resolvers))
        resolver = _executable_bash(resolvers[0])
        assert resolver.count(trixie_security_url) == 1, lane
        assert resolver.count(trixie_updates_url) == 1, lane
        assert "curl --fail --silent --show-error --location" in resolver, lane
        assert "--proto '=https' --tlsv1.2" in resolver, lane
        assert "sha256sum \"$artifact\"" in resolver, lane
        assert '[[ "$digest" =~ ^[0-9a-f]{64}$ ]]' in resolver, lane
        assert 'echo "$output_name=$digest" >> "$GITHUB_OUTPUT"' in resolver, lane
        conditions = [
            _value_of(line)
            for line in resolvers[0].splitlines()
            if _key_of(line) == "if"
        ]
        assert conditions == [trixie_expected_conditions[lane]], (lane, conditions)

    trixie_arg_outputs = {
        "TRIXIE_DEBIAN_SECURITY_INRELEASE_SHA256": "security_sha256",
        "TRIXIE_DEBIAN_UPDATES_INRELEASE_SHA256": "updates_sha256",
    }
    for argument, output in trixie_arg_outputs.items():
        expression = (
            f"${{{{ ({trixie_members}) && format('"
            f"{argument}={{0}}', steps.trixie_debian.outputs.{output}) || '' }}}}"
        )
        assert expression in build_arg_input, argument
        assert text.count(expression) == 3, argument

    for lane, block, surface_name in (
        ("build", build_block, "name: Resolve one signed reusable surface"),
        ("speculate", speculate_block, "name: Describe the exact speculative surface"),
    ):
        surface = _executable_bash(next(
            step
            for step in re.split(r"\n      - ", block)
            if step.startswith(surface_name)
        ))
        for argument, output in trixie_arg_outputs.items():
            assert (
                f"{argument}: ${{{{ steps.trixie_debian.outputs.{output} }}}}"
                in surface
            ), (lane, argument)
            assert f'[[ "${argument}" =~ ^[0-9a-f]{{64}}$ ]]' in surface, (
                lane,
                argument,
            )
            assert (
                f'build_args+=(--build-arg "{argument}=${argument}")' in surface
            ), (lane, argument)

    for trixie_image in ("app", "broker", "canonical-worker"):
        trixie_dockerfile = (
            ROOT / "deploy" / f"Dockerfile.{trixie_image}"
        ).read_text(encoding="utf-8")
        assert not re.search(
            r"^ADD\s+https://", trixie_dockerfile, re.M
        ), trixie_image
        for argument in trixie_arg_outputs:
            assert trixie_dockerfile.count(f"ARG {argument}") == 1, (
                trixie_image, argument)
            assert (
                f'printf \'%s\\n\' "${argument}"' in trixie_dockerfile
            ), (trixie_image, argument)
            assert (
                f'printf \'%s  %s\\n\' "${argument}"' in trixie_dockerfile
            ), (trixie_image, argument)
        # The upgrade itself, on executable lines only: a mention in prose
        # can neither satisfy nor break it.
        trixie_executable = "\n".join(
            line
            for line in trixie_dockerfile.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        )
        assert "apt-get upgrade -y" in trixie_executable, trixie_image

    # The web libexpat refresh follows the same producer-bound cache contract,
    # but against the exact Alpine main APKINDEX exposed by nginx:alpine. Each
    # producer reads the versioned repository from that base, validates the
    # official HTTPS endpoint, hashes the current index bytes, and passes that
    # value to both Docker and the signed surface fingerprint.
    web_resolver_name = "name: Resolve web Alpine main APKINDEX digest"
    web_expected_conditions = {
        "warm": "matrix.image == 'web' && steps.chain.outputs.skip != 'true'",
        "build": "matrix.image == 'web'",
        "speculate": "matrix.image == 'web'",
    }
    for lane, block in producer_blocks:
        resolvers = [
            step
            for step in re.split(r"\n      - ", block)
            if step.startswith(web_resolver_name)
        ]
        assert len(resolvers) == 1, (lane, len(resolvers))
        resolver = _executable_bash(resolvers[0])
        assert (
            '--entrypoint cat "$NGINX_ALPINE_BASE" /etc/apk/repositories'
            in resolver
        ), lane
        assert (
            r"^https://dl-cdn\.alpinelinux\.org/alpine/"
            r"v[0-9]+\.[0-9]+/main/?$" in resolver
        ), lane
        assert '"${main_repo%/}/x86_64/APKINDEX.tar.gz"' in resolver, lane
        assert "curl --fail --silent --show-error --location" in resolver, lane
        assert "--proto '=https' --tlsv1.2" in resolver, lane
        assert 'sha256sum "$artifact"' in resolver, lane
        assert '[[ "$digest" =~ ^[0-9a-f]{64}$ ]]' in resolver, lane
        assert 'echo "main_sha256=$digest" >> "$GITHUB_OUTPUT"' in resolver, lane
        conditions = [
            _value_of(line)
            for line in resolvers[0].splitlines()
            if _key_of(line) == "if"
        ]
        assert conditions == [web_expected_conditions[lane]], (lane, conditions)

    web_argument = "WEB_ALPINE_MAIN_APKINDEX_SHA256"
    web_expression = (
        "${{ matrix.image == 'web' && format('"
        f"{web_argument}={{0}}', steps.web_alpine.outputs.main_sha256) || '' }}}}"
    )
    assert web_expression in build_arg_input
    assert text.count(web_expression) == 3
    for lane, block, surface_name in (
        ("build", build_block, "name: Resolve one signed reusable surface"),
        ("speculate", speculate_block, "name: Describe the exact speculative surface"),
    ):
        surface = _executable_bash(next(
            step
            for step in re.split(r"\n      - ", block)
            if step.startswith(surface_name)
        ))
        assert (
            f"{web_argument}: ${{{{ steps.web_alpine.outputs.main_sha256 }}}}"
            in surface
        ), lane
        assert f'[[ "${web_argument}" =~ ^[0-9a-f]{{64}}$ ]]' in surface, lane
        assert (
            f'build_args+=(--build-arg "{web_argument}=${web_argument}")'
            in surface
        ), lane

    web_dockerfile = (ROOT / "deploy" / "Dockerfile.web").read_text(
        encoding="utf-8"
    )
    assert web_dockerfile.count(f"ARG {web_argument}") == 1
    assert 'apk --repositories-file "$repositories_file" update' in web_dockerfile
    assert f'printf \'%s  %s\\n\' "${web_argument}" "$1"' in web_dockerfile
    assert 'apk --repositories-file "$repositories_file" upgrade libexpat' in (
        web_dockerfile
    )
    assert 'apk version -t "$installed_version" 2.8.4-r0' in web_dockerfile
    assert not re.search(r"^ADD\s+https://", web_dockerfile, re.M)

    # The speculative app leg must mint the same zstd compression as the
    # gated build leg: adoption aliases the speculative digest onto the
    # immutable sha-* tags, so a gzip spec image would keep every merge on
    # gzip no matter what the full-build leg does.
    assert re.search(r"^          push: \$\{\{ matrix\.image != 'app' \}\}$",
                     speculate_with, re.M)
    assert _with_input(speculate_with, "outputs:") == _with_input(
        build_with, "outputs:"
    ), "speculate and build must carry a byte-identical outputs: input"
    assert (
        "tags: ${{ env.ECR_REGISTRY }}/${{ env.IMAGE_NAME }}:${{ env.IMAGE_TAG }}"
        in speculate_with
    )
    # Import-only cache: no export, so no immutable-tag export race exists
    # in this lane at all. Live lines only — the shell comment explaining
    # the posture is allowed to name the option.
    speculate_live = [
        l for l in speculate_block.splitlines() if not l.strip().startswith("#")
    ]
    assert not [l for l in speculate_live if "cache_to" in l], (
        "the speculative lane must not export layer cache"
    )
    assert "cache-to" not in _keys_in(speculate_builds[0])
    assert "Describe the exact speculative surface" in speculate_block
    assert "platform_release_manifest.py surface-fingerprint" in speculate_block
    assert 'echo "lookup_tag=surface-v1-$fingerprint"' in speculate_block
    assert "Materialize one producer-owned speculative v3 service entry" in (
        speculate_block
    )
    assert "platform_release_manifest.py surface-predicate" in speculate_block
    assert 'WORKFLOW_BLOB: ${{ needs.prepare.outputs.workflow_blob }}' in (
        speculate_block
    )
    assert 'build_disposition: "built"' in speculate_block
    assert "Upload one producer-owned speculative v3 service entry" in (
        speculate_block
    )
    assert "pack-web-dist \\\n            --root dist" in speculate_block
    assert "--output \"$RUNNER_TEMP/spec-web-dist.zip\"" in speculate_block
    assert "Upload the provider-bound speculative web deployment artifact" in (
        speculate_block
    )
    assert (
        "name: spec-web-dist-${{ needs.prepare.outputs.source_sha }}-attempt-"
        "${{ github.run_attempt }}"
        in speculate_block
    )
    assert "path: ${{ runner.temp }}/spec-web-dist.zip" in speculate_block
    # The push step and the solver steps are conditional on the
    # existence-skip: a tree already pushed is adopted as-is and the solver
    # key is never fetched for it. Pinned by parsed value, as elsewhere.
    speculate_condition = (
        "matrix.image == 'canonical-worker' && "
        "steps.exists.outputs.present != 'true'"
    )
    for step_name in (
        "name: Require the read-only canonical solver deploy key",
        "name: Check out the exact canonical solver source",
    ):
        steps = [
            s
            for s in re.split(r"\n      - ", speculate_block)
            if s.startswith(step_name)
        ]
        assert len(steps) == 1, step_name
        conditions = [
            _value_of(l) for l in steps[0].splitlines() if _key_of(l) == "if"
        ]
        assert conditions == [speculate_condition], (step_name, conditions)
    assert [
        _value_of(l)
        for l in speculate_builds[0].splitlines()
        if _key_of(l) == "if"
    ] == ["steps.exists.outputs.present != 'true'"]
    assert speculate_block.count(secret_ref) == 2
    # Both preview-consuming jobs re-verify the checkout is the exact
    # preview prepare resolved; a moved preview aborts rather than builds
    # the wrong bytes.
    assert speculate_block.count("Require the same merge preview prepare resolved") == 1
    assert manifest_block.count("Require the same merge preview prepare resolved") == 1

    # The partial-push invariant over tree identity: no provider-bound v3
    # artifact without all five live digests and all five current-run service
    # entries. The mint and upload use separate, monotonic completion outputs.
    manifest_guard = (
        "    if: >-\n"
        "      ${{ !cancelled() && github.event_name == 'workflow_dispatch' &&\n"
        "          inputs.speculative && needs.prepare.result == 'success' &&\n"
        "          needs.prepare.outputs.superseded != 'true' }}\n"
    )
    assert text.count(manifest_guard) == 1
    assert manifest_guard in manifest_block
    assert "complete=false" in manifest_block
    assert "the speculative set is incomplete and no manifest will be minted" in (
        manifest_block
    )
    assert "generate-v3" in manifest_block
    assert "generate-speculative" not in manifest_block
    assert "spec-surface-result-*" in manifest_block
    assert ".producer_source_revision == $source" in manifest_block
    assert ".producer_source_tree == $tree" in manifest_block
    assert ".producer_run_id == $run" in manifest_block
    assert ".producer_run_attempt == $attempt" in manifest_block
    assert '.build_disposition == "built"' in manifest_block
    mint_or_upload = [
        s
        for s in re.split(r"\n      - ", manifest_block)
        if s.startswith("name: Mint the provider-bound speculative v3 supply set")
        or ("uses: actions/upload-artifact" in s and "spec-v3-supply-set" in s)
    ]
    assert len(mint_or_upload) == 2
    assert [
        _value_of(l) for l in mint_or_upload[0].splitlines() if _key_of(l) == "if"
    ] == ["steps.digests.outputs.complete == 'true'"]
    assert [
        _value_of(l) for l in mint_or_upload[1].splitlines() if _key_of(l) == "if"
    ] == ["steps.evidence.outputs.complete == 'true'"]
    assert (
        "name: spec-v3-supply-set-${{ needs.prepare.outputs.source_tree }}"
        in manifest_block
    )
    assert "path: ${{ runner.temp }}/spec-v3-supply-set.json" in manifest_block
    assert "if-no-files-found: error" in manifest_block

    # adopt: absorbed like the gate-reuse probe (a defect costs the
    # optimization, never the push run), reads artifacts with an explicit
    # read-only Actions grant, and follows the probe's provenance
    # discipline: same-repo origin from workflow_run metadata, this
    # workflow's bare path, a main-ref workflow_dispatch run. The provider ZIP
    # digest and closed archive are verified, then the speculative v3 is
    # re-enveloped under this main run BEFORE any tag is written. Only the
    # release prod- namespace may be aliased, and every alias re-verifies.
    adopt_guards = [
        _value_of(l)
        for l in adopt_block.splitlines()
        if _key_of(l) == "if" and l.startswith("    if")
    ]
    assert adopt_guards == [
        "${{ !inputs.promote && github.event_name == 'push' && "
        "needs.prepare.outputs.build == 'true' }}"
    ], adopt_guards
    # NO JOB-level continue-on-error: before the first tag write the EXIT
    # trap (and the individually absorbed SETUP steps — see the parsed
    # step pins below) degrade every failure to adopted=false, and after
    # it adoption is committed — a deliberate exit 1 must fail the run,
    # because the fallback rebuild would collide with the half-aliased
    # immutable release tag. The build guard above refuses to run when
    # adopt FAILED for the same reason.
    adopt_header = adopt_block[: adopt_block.index("    steps:")]
    assert "continue-on-error" not in _keys_in(adopt_header)
    assert "trap on_exit EXIT" in adopt_block
    assert "COMMITTED=false" in adopt_block
    assert adopt_block.count("RERUN THIS RUN") == 2
    assert "positively absent" in adopt_block
    assert [
        _value_of(l)
        for l in adopt_block.splitlines()
        if _key_of(l) == "actions"
    ] == ["read"]
    assert "PROVEN_TREE: ${{ needs.test.outputs.proven_tree }}" in adopt_block
    assert ".workflow_run.head_repository_id == $repo_id" in adopt_block
    assert 'path="${path%%@*}"' in adopt_block
    assert (
        '[[ "$path" == ".github/workflows/build-platform-images.yml" ]] '
        '|| finish false "speculative provider workflow is foreign"'
    ) in adopt_block
    assert (
        '[[ "$(jq -r \'.event // empty\' <<<"$run_record")" == '
        '"workflow_dispatch" ]]'
    ) in adopt_block
    assert (
        '[[ "$(jq -r \'.head_branch // empty\' <<<"$run_record")" == "main" ]]'
    ) in adopt_block
    assert "re-envelope-speculative-v3" in adopt_block
    assert "verify-speculative" not in adopt_block
    assert "--expect-candidate-tree \"$tree\"" in adopt_block
    assert "--expect-workflow-blob \"$candidate_workflow_blob\"" in adopt_block
    assert '--release-source-revision "$SOURCE_SHA"' in adopt_block
    assert '--build-run-id "$GITHUB_RUN_ID"' in adopt_block
    assert 'artifact_name="spec-v3-supply-set-$tree"' in adopt_block
    assert 'actual_archive_digest="sha256:$(sha256sum' in adopt_block
    assert '[ "${#archive_paths[@]}" = "1" ]' in adopt_block
    assert 'candidate_source="$(jq -r' in adopt_block
    # The spec tag binds tree plus the speculative producer source carried by
    # the independently verified v3 service entries.
    assert 'spec_tag="spec-$tree-${candidate_source:0:12}"' in adopt_block
    assert "spec-[0-9a-f]{40}-[0-9a-f]{12}" in adopt_block
    assert adopt_block.index("re-envelope-speculative-v3") < adopt_block.index(
        "aws ecr put-image"
    ), "no tag may be written before the manifest verifies"
    # Exactly two writers: the release-tag alias loop and the post-verify app
    # src- identity stamp. An adopted digest keeps its spec-* baked-identity
    # witness. It must never receive sha-* because that namespace asserts the
    # tag's commit was baked into the image, which is false for adoption.
    assert adopt_block.count("aws ecr put-image") == 2
    assert 'deploy_tag="sha-$SOURCE_SHA"' not in adopt_block
    assert 'deploy_tag="sha-$SOURCE_SHA-solver-$SOLVER_SHA"' not in adopt_block
    assert 're-verification failed for exact deploy tag' not in adopt_block
    assert adopt_block.index('--image-tag "$PROD_TAG"') < adopt_block.index(
        '--image-tag "$src_tag"'
    ), "the src- stamp never precedes the release alias loop"
    assert "refusing to alias non-release tag" in adopt_block
    assert "re-verification failed" in adopt_block
    assert 'echo "adopted=$1"' in adopt_block
    # The decide step carries no if: at all — like the probe, it absorbs
    # failures internally; a conditional here could leave stale outputs
    # deciding whether the build matrix runs.
    decide_steps = [
        s
        for s in re.split(r"\n      - ", adopt_block)
        if s.startswith("name: Adopt a verified speculative supply set")
    ]
    assert len(decide_steps) == 1
    assert "if" not in _keys_in(decide_steps[0])

    # Effective parsed values (sol-critic round 2 on PR #450, finding 3):
    # the text pins above bind format; these bind what GitHub actually
    # evaluates — a guard relocated into a name: scalar or a permission
    # hidden behind write-all fails here.
    wf_doc = _strict_yaml(text)
    wf_jobs = wf_doc["jobs"]

    assert wf_jobs["speculate"]["if"] == (
        "${{ github.event_name == 'workflow_dispatch' && inputs.speculative && "
        "needs.prepare.outputs.superseded != 'true' }}"
    )
    assert wf_jobs["adopt"]["if"] == (
        "${{ !inputs.promote && github.event_name == 'push' && "
        "needs.prepare.outputs.build == 'true' }}"
    )
    assert _folded(wf_jobs["speculate-manifest"]["if"]) == (
        "${{ !cancelled() && github.event_name == 'workflow_dispatch' && "
        "inputs.speculative && needs.prepare.result == 'success' && "
        "needs.prepare.outputs.superseded != 'true' }}"
    )
    assert _folded(wf_jobs["build"]["if"]) == (
        "${{ !cancelled() && !inputs.promote && !inputs.speculative && "
        "needs.prepare.result == 'success' && "
        "needs.test.result == 'success' && "
        "(needs.adopt.result == 'skipped' || "
        "(needs.adopt.result == 'success' && needs.adopt.outputs.adopted != 'true')) }}"
    )
    assert _folded(wf_jobs["verify"]["if"]) == (
        "${{ !cancelled() && !inputs.promote && !inputs.speculative && "
        "needs.prepare.result == 'success' && "
        "needs.build.result == 'success' }}"
    )
    assert wf_jobs["build"]["needs"] == ["prepare", "test", "adopt"]
    assert wf_jobs["verify"]["needs"] == ["prepare", "adopt", "build"]
    assert wf_jobs["adopt"]["needs"] == ["prepare", "test"]

    # A cancelled full-build matrix may be resumed at the image boundary,
    # but never at an individual tag boundary. This guard is parsed from the
    # build job itself so a decoy in another job cannot satisfy the contract.
    build_steps = wf_jobs["build"]["steps"]
    resume_steps = [
        s for s in build_steps
        if s.get("name") == "Inspect exact full-build outputs"
    ]
    assert len(resume_steps) == 1
    resume_step = resume_steps[0]
    assert resume_step["id"] == "resume"
    assert resume_step["env"] == {
        "SOURCE_SHA": "${{ needs.prepare.outputs.source_sha }}",
        "SOLVER_REVISION": "${{ needs.prepare.outputs.solver_revision }}",
    }
    resume_run = _executable_bash(resume_step["run"])
    assert resume_run.count("aws ecr batch-get-image") == 1
    assert "describe-images" not in resume_run
    assert "list-images" not in resume_run
    assert 'required_tags=("$IMAGE_TAG")' in resume_run
    assert 'add_required_tag "sha-$SOURCE_SHA"' in resume_run
    assert 'add_required_tag "sha-$SOURCE_SHA-solver-$SOLVER_REVISION"' in resume_run
    assert 'add_required_tag "src-$SOURCE_SHA"' in resume_run
    assert '--repository-name "$IMAGE_NAME"' in resume_run
    assert '--image-ids "${image_ids[@]}"' in resume_run
    assert 'select(.failureCode != "ImageNotFound")' in resume_run
    assert 'if [ "$present" = "0" ]; then' in resume_run
    assert 'echo "skip=false" >> "$GITHUB_OUTPUT"' in resume_run
    assert 'if [ "$present" != "${#required_tags[@]}" ]; then' in resume_run
    assert "refusing an immutable partial overwrite" in resume_run
    # Load-bearing: without this exact accumulator a complete response with
    # different tag digests leaves an empty array. Bash then counts the one
    # blank printf line as one unique digest and can incorrectly skip.
    def require_digest_accumulator(script: str) -> None:
        assert script.count('digests+=("$digest")') == 1

    require_digest_accumulator(resume_run)
    assert "sort -u | wc -l" in resume_run
    assert 'if [ "$unique_digests" != "1" ]; then' in resume_run
    assert "resolve to different digests" in resume_run
    assert 'echo "skip=true" >> "$GITHUB_OUTPUT"' in resume_run
    assert 'echo "digest=${digests[0]}" >> "$GITHUB_OUTPUT"' in resume_run

    for forbidden_write in (
        "aws ecr put-image", "docker push", "docker build", "buildx build",
    ):
        assert forbidden_write not in resume_run

    step_names = [str(s.get("name", s.get("uses", ""))) for s in build_steps]
    resume_at = step_names.index("Inspect exact full-build outputs")
    assert step_names.index("Login to ECR") < resume_at
    assert resume_at < step_names.index(
        "Require the read-only canonical solver deploy key")
    assert resume_at < step_names.index("Select immutable cache references")
    build_push_at = next(
        i for i, s in enumerate(build_steps)
        if str(s.get("name", "")).startswith("Build and push")
    )
    assert resume_at < build_push_at
    cache_step = next(
        s for s in build_steps
        if s.get("name") == "Select immutable cache references"
    )
    digest_aware_build_guard = (
        "steps.surface.outputs.reuse != 'true' && "
        "steps.resume.outputs.skip != 'true'"
    )
    assert cache_step["if"] == digest_aware_build_guard
    assert build_steps[build_push_at]["if"] == (
        digest_aware_build_guard
    )

    # src- identity stamp, bound to PARSED EXECUTABLE values (the raw-text
    # pins earlier are convenience; these are the load-bearing ones — a
    # commented decoy or a value smuggled into a name: scalar fails here).
    # The build push's tags are the parsed with.tags value, line-exact.
    src_push_steps = [
        s
        for s in wf_jobs["build"]["steps"]
        if str(s.get("name", "")).startswith("Build and push")
    ]
    assert len(src_push_steps) == 1
    src_tag_lines = [
        l.strip()
        for l in src_push_steps[0]["with"]["tags"].splitlines()
        if l.strip()
    ]
    assert src_tag_lines == [
        "${{ env.ECR_REGISTRY }}/${{ env.IMAGE_NAME }}:${{ env.IMAGE_TAG }}",
        "${{ env.ECR_REGISTRY }}/${{ env.IMAGE_NAME }}:sha-${{ "
        "needs.prepare.outputs.source_sha }}",
        "${{ matrix.image == 'canonical-worker' && "
        "format('{0}/{1}:sha-{2}-solver-{3}', env.ECR_REGISTRY, "
        "env.IMAGE_NAME, needs.prepare.outputs.source_sha, "
        "needs.prepare.outputs.solver_revision) || '' }}",
        "${{ matrix.image == 'app' && startsWith(env.IMAGE_TAG, 'prod-') && "
        "format('{0}/{1}:src-{2}', env.ECR_REGISTRY, env.IMAGE_NAME, "
        "needs.prepare.outputs.source_sha) || '' }}",
        "${{ env.DIGEST_AWARE_CONVERGENCE_ENABLED == 'true' && "
        "format('{0}/{1}:surface-v1-{2}', env.ECR_REGISTRY, "
        "env.IMAGE_NAME, steps.surface.outputs.fingerprint) || '' }}",
    ], src_tag_lines
    # The adopt stamp is checked on the decide step's parsed run scalar by
    # a dedicated checker below.
    src_decide_steps = [
        s
        for s in wf_jobs["adopt"]["steps"]
        if str(s.get("name", "")).startswith(
            "Adopt a verified speculative supply set"
        )
    ]
    assert len(src_decide_steps) == 1
    check_adopt_src_stamp(src_decide_steps[0]["run"])

    # The cache fallback's ancestor walk reads real history: the three
    # image-building jobs' checkouts must fetch 20 commits (the walk's
    # --max-count is 15). actions/checkout defaults to depth 1, which
    # would make every walk silently empty while the fallback pins stayed
    # green (sol-critic round 1 on this PR). Parsed, not text-matched.
    for job_name in ("warm", "build", "speculate"):
        steps = wf_jobs[job_name]["steps"]
        # Exactly one step may precede the checkout: the CodeBuild page-cache
        # prewarm (2026-08-31). It must stay a plain `run:` -- anything that
        # reads the repository cannot run before the tree exists, and an
        # `uses:` here would put a third-party action ahead of the source it
        # is meant to be building.
        if str(steps[0].get("name", "")) == "Prewarm the AWS CLI page cache":
            assert "uses" not in steps[0], job_name
            steps = steps[1:]
        first_step = steps[0]
        assert str(first_step.get("uses", "")).startswith(
            "actions/checkout@"), job_name
        assert first_step["with"].get("fetch-depth") == 20, (
            "%s's checkout must declare fetch-depth: 20 for the "
            "nearest-ancestor walk" % job_name)

    # The release role is reachable only through the ecr-release GitHub
    # environment (main-only deployment branch policy): every job that
    # assumes AWS_ECR_PUSH_ROLE declares it as a plain scalar, so its OIDC
    # sub presents repo:...:environment:ecr-release. warm deliberately does
    # NOT declare it (nor does any other job): warm's ref-based subject must
    # stop matching the release role's trust once the leaf_iam.tf transition
    # removes the ref-based subject. Parsed, not text-matched, so a
    # commented copy or a {name: ...} mapping variant cannot satisfy it.
    # cve-harvest joined the set with D3 (2026-08-26) and stays in it after
    # the pull-role repoint: leaf-github-web-demo-ecr-pull-role trusts the
    # SAME repo:...:environment:ecr-release subject, so dropping the
    # environment here would break the scan gate's own assumption too.
    release_env_jobs = {"build", "verify", "speculate", "speculate-manifest",
                        "adopt", "cve-harvest"}
    for job_name in release_env_jobs:
        assert wf_jobs[job_name].get("environment") == "ecr-release", job_name
    for job_name, job in wf_jobs.items():
        if job_name not in release_env_jobs:
            assert "environment" not in job, (
                "%s must not declare a GitHub environment" % job_name)

    # The fail-fast main-ref guard in prepare. workflow_dispatch can target
    # any branch or tag; on a non-main ref the five release-role jobs would
    # otherwise only die at the ecr-release environment's main-only
    # deployment branch policy AFTER burning the full gate (sol-critic on
    # PR #454, round 1). Bound to the comment-stripped executable line so a
    # commented copy cannot satisfy it.
    env_prepare_block = text.split("\n  prepare:\n", 1)[1].split(
        "\n  test:\n", 1)[0]
    env_prepare_live = [
        _comment_cut(l) for l in env_prepare_block.splitlines()
        if not l.strip().startswith("#")
    ]
    guard_lines = [
        l for l in env_prepare_live
        if 'if [ "$GITHUB_REF" != "refs/heads/main" ]; then' in l
    ]
    assert len(guard_lines) == 1, (
        "prepare must fail fast exactly once when not on refs/heads/main")
    assert any(
        "may only run on refs/heads/main" in l for l in env_prepare_live
    ), "the main-ref guard must fail with an actionable error message"
    # The merged adopt job's grant set is exactly the UNION of the two
    # pre-fold jobs (2026-08-05 adopt/verify fold): id-token:write +
    # contents:read were held by both, actions:read by adopt's artifact
    # listing alone. The verify half added no grant and no role — its ECR
    # digest reads ride the release role adopt already assumed for
    # aliasing. verify keeps the smaller pre-fold pair: it never lists
    # artifacts, so it must not hold actions:read.
    assert wf_jobs["adopt"]["permissions"] == {
        "id-token": "write",
        "contents": "read",
        "actions": "read",
    }
    assert wf_jobs["verify"]["permissions"] == {
        "id-token": "write",
        "contents": "read",
    }
    assert "continue-on-error" not in wf_jobs["adopt"]
    # adopt's SETUP steps are individually absorbed (a pre-write failure
    # must degrade through decide, not veto the fallback build); the decide
    # step is the deliberate exception — its only nonzero exit is the
    # post-write committed path, which must fail the run. The steps AFTER
    # decide are the adopted-path verify half: each runs exactly on
    # adopted == 'true'. S3d-a replaces the old all-blocking artifact
    # contract: verification and S3 writes block, while only the three
    # artifact uploads are best effort after their immutable S3 writes.
    adopt_steps = wf_jobs["adopt"]["steps"]
    assert len(adopt_steps) == 13
    assert adopt_steps[4].get("id") == "decide"
    for step in adopt_steps[:4]:
        assert step.get("continue-on-error") is True, step
    assert "continue-on-error" not in adopt_steps[4]
    assert "if" not in adopt_steps[4]
    for step in adopt_steps[5:]:
        assert step.get("if") == "steps.decide.outputs.adopted == 'true'", step
        if step.get("uses") == "actions/upload-artifact@v4":
            assert step.get("continue-on-error") is True, step
        else:
            assert "continue-on-error" not in step, step

    # The full-build verifier consumes matrix-owned v3 entries and the exact
    # web artifact. The adopted path uses the main-run v3 envelope that the
    # decide step re-materialized from the speculative producer evidence.
    verify_steps = wf_jobs["verify"]["steps"]

    def _sole_named(steps, name):
        found = [s for s in steps if s.get("name") == name]
        assert len(found) == 1, name
        return found[0]

    write_step_name = "Write the immutable five-service staging supply set"
    adopt_web = _sole_named(
        adopt_steps, "Verify the provider-bound web source restamp"
    )

    # ---- D3 CVE harvest (2026-08-26) ---------------------------------
    # This job is the repo's only CVE gate on what actually deploys, and it
    # is deliberately toothless in phase 1. Pin the whole contract so a
    # later edit cannot leave a HALF-FLIPPED gate that looks armed and
    # blocks nothing.
    harvest = wf_jobs["cve-harvest"]
    harvest_steps = harvest["steps"]

    # It must scan what DEPLOYS, not what this run happened to build. A gate
    # keyed on the build job's own digest is bypassed three ways, all live:
    # an adopted merge skips the whole matrix, the resume arm skips
    # build-image when the exact tags exist, and the surface-reuse arm does
    # the same. Reading the supply set is what makes this bypass-proof,
    # so the S3 read and the digest resolve are both pinned.
    assert harvest["needs"] == ["prepare", "verify", "adopt"]
    # S3 avoids the shared 500 MB Actions cap that caused run 34643249943
    # to die on "Artifact not found" with all scans skipped, UNAVAILABLE not RED.
    assert not any(
        str(s.get("uses", "")).startswith("actions/download-artifact@")
        for s in harvest_steps
    )
    assert "SUPPLY_SET" not in harvest["env"]
    assert harvest["env"]["SOURCE_SHA"] == "${{ needs.prepare.outputs.source_sha }}"
    read = _sole_named(harvest_steps, "Read the staging supply set this run published from S3")
    read_code = _executable_bash(read["run"])
    assert ('key="${MQ_TRANSPORT_PREFIX}release/$SOURCE_SHA/'
            '$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT/staging-supply-set.json"') in read_code
    assert "--checksum-mode ENABLED" in read_code
    assert "openssl dgst -sha256 -binary supply-set/staging-supply-set.json" in read_code
    # Cross-check the producer against the runner because the producer IS this run.
    for field in (
        '.Metadata["run-id"] == $run',
        '.Metadata["run-attempt"] == $attempt',
        '.Metadata["head-sha"] == $source',
        '.Metadata["repository-id"] == $repo',
        '.Metadata["workflow-ref"] == $workflow',
        ".Metadata.event == $event",
    ):
        assert field in read_code, field
    assert "aws s3api list-objects-v2" not in read_code
    names = [s.get("name") for s in harvest_steps]
    assert (names.index("Configure AWS credentials (OIDC)")
            < names.index("Read the staging supply set this run published from S3")
            < names.index("Resolve the five immutable digests to scan"))
    resolve = next(s for s in harvest_steps if s.get("id") == "digests")
    assert "leaf.staging-supply-set.v3" in resolve["run"]

    # All five services, every one scanned, on the same pinned action the
    # instant-execution gate already uses. A sixth service added to the
    # release matrix without a scan step must fail here.
    scan_steps = [
        s for s in harvest_steps
        if str(s.get("uses", "")).startswith("aquasecurity/trivy-action@")
    ]
    assert [s["name"] for s in scan_steps] == [
        "Scan app",
        "Scan broker",
        "Scan canonical-worker",
        "Scan harness",
        "Scan web",
    ], [s.get("name") for s in scan_steps]
    assert {s["uses"] for s in scan_steps} == {
        "aquasecurity/trivy-action@v0.36.0"
    }
    for step in scan_steps:
        assert step["with"]["severity"] == "HIGH,CRITICAL", step["name"]
        assert step["with"]["ignore-unfixed"] is True, step["name"]

    # THE INVARIANT: the job blocks if and only if its scans block.
    # exit-code 0 everywhere plus continue-on-error is a coherent
    # report-only phase 1; exit-code 1 everywhere with no continue-on-error
    # is a coherent blocking phase 2. Every other combination is a gate that
    # lies, so flipping one without the other fails this test by
    # construction.
    exit_codes = {str(s["with"]["exit-code"]) for s in scan_steps}
    assert exit_codes in ({"0"}, {"1"}), exit_codes
    report_only = exit_codes == {"0"}
    assert harvest.get("continue-on-error", False) is report_only, (
        "cve-harvest: exit-code and continue-on-error disagree, so the gate "
        "either blocks nothing while looking armed, or reddens main on "
        "findings it was only meant to record"
    )
    harvest_upload = _sole_named(harvest_steps, "Upload the harvest")
    assert harvest_upload["continue-on-error"] is True, (
        "the immutable S3 supply set and blocking scan results are authoritative; "
        "the shared Actions artifact quota must not overwrite their verdict"
    )

    assert "leaf.web-source-restamp.v1" in adopt_web["run"]
    assert "spec-candidate/restamped-web/dist" in adopt_web["run"]
    assert "steps.decide.outputs.built_from" in adopt_web["run"]
    adopt_write = _sole_named(adopt_steps, write_step_name)
    verify_write = _sole_named(verify_steps, write_step_name)
    assert verify_write.get("env") is None
    assert adopt_write.get("env") is None
    assert "platform_release_manifest.py generate-v3" in verify_write["run"]
    assert "platform_release_manifest.py generate \\" not in verify_write["run"]
    assert "surface-results" in verify_write["run"]
    assert "spec-candidate/main-v3-supply-set.json" in adopt_write["run"]
    assert "platform_release_manifest.py generate-v3" not in adopt_write["run"]
    assert ".services.web.artifact_sha256" in adopt_write["run"]
    assert ".new_artifact_sha256" in adopt_write["run"]
    assert "source-restamp receipt" in adopt_write["run"]
    assert "cp spec-candidate/main-v3-supply-set.json" in adopt_write["run"]
    decide_run = adopt_steps[4]["run"]
    assert "actions/runs/$candidate_run/artifacts?per_page=100" in decide_run
    assert "spec-web-dist-$candidate_source-attempt-$candidate_run_attempt" in decide_run
    assert "spec-candidate/web-provider.zip" in decide_run
    assert "restamp-web-artifact" in decide_run
    assert "--web-restamp-receipt spec-candidate/web-source-restamp.json" in decide_run
    assert "rebuilt web artifact does not match" not in decide_run
    # Adopt keeps its legacy tag aliases while the full-build verifier binds
    # immutable digests from the five v3 service entries.
    assert wf_jobs["adopt"]["env"]["TAG"] == wf_jobs["verify"]["env"]["TAG"]
    assert wf_jobs["adopt"]["env"]["TAG"] == wf_jobs["adopt"]["env"]["PROD_TAG"]
    # Both mutually exclusive paths still fail closed on missing artifacts.
    adopt_uploads = [
        s for s in adopt_steps
        if str(s.get("uses", "")).startswith("actions/upload-artifact")
    ]
    verify_uploads = [
        s for s in verify_steps
        if str(s.get("uses", "")).startswith("actions/upload-artifact")
    ]
    assert len(adopt_uploads) == 3
    assert len(verify_uploads) == 2
    assert adopt_uploads[0]["with"]["if-no-files-found"] == "error"
    assert verify_uploads[0]["with"]["if-no-files-found"] == "error"
    downloads = [
        s for s in verify_steps
        if str(s.get("uses", "")).startswith("actions/download-artifact")
    ]
    assert len(downloads) == 0
    s3_reads = [
        s for s in verify_steps
        if "aws s3api get-object" in s.get("run", "")
    ]
    assert len(s3_reads) == 2
    assert s3_reads[0]["name"] == "Read exact v3 service entries from S3"
    assert s3_reads[1]["name"] == "Read exact v3 web deployment artifact from S3"
    assert "surface-result-" in s3_reads[0]["run"]
    assert "surface-web-dist.zip" in s3_reads[1]["run"]
    for step in s3_reads:
        assert "--checksum-mode ENABLED" in step["run"]
        assert "ChecksumSHA256" in step["run"]
        assert "if" not in step
    adopt_nodes = [
        s for s in adopt_steps
        if str(s.get("uses", "")).startswith("actions/setup-node")
    ]
    verify_nodes = [
        s for s in verify_steps
        if str(s.get("uses", "")).startswith("actions/setup-node")
    ]
    assert adopt_nodes == []
    assert verify_nodes == []

    # warm's and build's cache-select scripts are byte-identical, the same
    # idiom that binds their build-push inputs: drift would let one lane's
    # fallback rot while the other lane's pins stayed green.
    cache_step_name = "Select immutable cache references"
    warm_cache_run = _sole_named(wf_jobs["warm"]["steps"], cache_step_name)["run"]
    build_cache_run = _sole_named(wf_jobs["build"]["steps"], cache_step_name)["run"]
    assert warm_cache_run == build_cache_run, (
        "warm and build must carry byte-identical cache-select scripts")
    # Identity binding, name -> id -> consumer (sol-critic round 4 on
    # this PR): the name-pinned step must BE the `id: cache` step, that
    # id must be unique in its job, its condition must be exactly the
    # lane's legitimate gate (the resume guard in build), and the lane's build-push
    # step must consume exactly steps.cache's outputs — otherwise a
    # canonical-script decoy under the pinned NAME could sit unreferenced
    # while a renamed hollow step feeds the consumers empty outputs.
    cache_expr_from = "${{ steps.cache.outputs.from }}"
    cache_expr_to = "${{ steps.cache.outputs.to }}"
    for job_name, step_name, expected_if in (
        ("warm", cache_step_name, "steps.chain.outputs.skip != 'true'"),
        (
            "build",
            cache_step_name,
            "steps.surface.outputs.reuse != 'true' && "
            "steps.resume.outputs.skip != 'true'",
        ),
        ("speculate", "Select the merged-onto main tip's cache, import-only",
         "steps.exists.outputs.present != 'true'"),
    ):
        cache_step_parsed = _sole_named(wf_jobs[job_name]["steps"], step_name)
        assert cache_step_parsed.get("id") == "cache", (
            "%s's cache-select step must carry id: cache — the id the "
            "lane's build-push step consumes" % job_name)
        same_id = [
            s for s in wf_jobs[job_name]["steps"] if s.get("id") == "cache"
        ]
        assert len(same_id) == 1, job_name
        assert cache_step_parsed.get("if") == expected_if, (
            job_name, cache_step_parsed.get("if"))
        build_push_steps = [
            s for s in wf_jobs[job_name]["steps"]
            if str(s.get("uses", "")).startswith("docker/build-push-action")
        ]
        assert len(build_push_steps) == 1, job_name
        push_with = build_push_steps[0]["with"]
        assert push_with.get("cache-from") == cache_expr_from, job_name
        if job_name == "speculate":
            assert "cache-to" not in push_with
        else:
            assert push_with.get("cache-to") == cache_expr_to, job_name

    # The staging relay accepts exactly the two supply-set schemas; the
    # deployable fields are the same shape in both.
    relay_text = (WORKFLOW.parent / "dispatch-staging-deploys.yml").read_text(
        encoding="utf-8"
    )
    assert (
        "leaf.staging-supply-set.v1|leaf.staging-supply-set.v2) ;;" in relay_text
    )
    assert relay_text.count("is not an accepted staging supply-set schema") == 1

    # The speculative dispatcher's whole contract lives in check_speculative_dispatcher.
    dispatcher_path = WORKFLOW.parent / "speculate-platform-images.yml"
    check_speculative_dispatcher(dispatcher_path.read_text(encoding="utf-8"))

    # Cache growth for the speculative namespace has the same explicit
    # bounded-retention infrastructure contract buildcache-* carries.
    assert "spec-* tags" in text

    print("build-platform-images workflow invariants: PASS")


def check_docs_noop_filter(text: str) -> None:
    # ------------------------------------------------------------------ #
    # Docs-only no-op gate. The decision must NOT be a native paths /
    # paths-ignore filter: GitHub evaluates those over a truncated
    # changed-file window (its docs cite 300 files), so a large mixed
    # push could hide a code file past the window and silently skip a
    # build — fail-closed in exactly the direction this repo cannot
    # afford. The decision lives in prepare's decide step (real git diff,
    # no window; folded from the former standalone noop job on 2026-08-05
    # — the separate job cost ~8s of work plus ~12s of runner scheduling
    # ahead of every real build, run 30992431627) and
    # scripts/docs_noop_filter.py (imported and exercised below — the
    # shipped logic, not a re-implementation).
    # ------------------------------------------------------------------ #
    assert "paths-ignore" not in text, (
        "native path filtering is fail-closed on truncated diffs; the "
        "decide step in prepare owns the docs-only decision")

    # Structural invariants read from the PARSED workflow, so a guard that
    # drifts into a comment or another step key stops satisfying them.
    wf = _strict_yaml(text)
    on_block = wf.get("on") or wf.get(True)  # YAML 1.1 reads bare `on` as a bool
    assert on_block["push"] == {"branches": ["main"]}, (
        "the push trigger must carry branches only — no native path filter")

    jobs = wf["jobs"]
    # The decide step lives INSIDE prepare since the 2026-08-05 fold; a
    # reintroduced standalone noop job would mean two docs-only deciders
    # (and would silently stop gating anything, since every guard reads
    # prepare's output).
    assert "noop" not in jobs
    prepare_job = jobs["prepare"]
    assert "needs" not in prepare_job, "prepare is the graph's root job"
    assert "if" not in prepare_job
    assert prepare_job["outputs"]["build"] == "${{ steps.decide.outputs.build }}"
    # The merged-race arm's benign exit travels as a first-class prepare
    # output; the speculate / speculate-manifest guards and the late
    # prepare step gates all read exactly this.
    assert prepare_job["outputs"]["superseded"] == (
        "${{ steps.source.outputs.superseded }}"
    )
    # prepare SUCCEEDS on a docs-only push (it must: it publishes the
    # marker artifact), so the docs gate is enforced by the three guards
    # below plus build/verify's needs-result checks — a docs-only push
    # runs NOTHING downstream. Pinned as parsed values; the folded
    # step-level conditions inside prepare are pinned in main().
    assert jobs["test"]["if"] == (
        "${{ !inputs.promote && !inputs.speculative && "
        "needs.prepare.outputs.build == 'true' }}"
    )
    # Since the 2026-08-05 chain-keeper change warm carries the same guard
    # as test: the gate-reuse skip moved into warm's per-leg decide step,
    # which can probe ECR for the predecessor buildcache tag before
    # skipping (a header-level skip cannot, and starved the cache chain on
    # adopted merges).
    assert jobs["warm"]["if"] == (
        "${{ !inputs.promote && !inputs.speculative && "
        "needs.prepare.outputs.build == 'true' }}"
    )
    assert jobs["adopt"]["if"] == (
        "${{ !inputs.promote && github.event_name == 'push' && "
        "needs.prepare.outputs.build == 'true' }}"
    )

    # No always() anywhere downstream of the gate: it would run a train job
    # even after the docs-noop skip (or a failed upstream) shut its needs
    # off. test-gate.yml legitimately uses always() for its fan-in; on a
    # docs-only push the test guard above gates that called workflow off,
    # so the scope is exactly the build workflow and the staging relay.
    relay_text = (WORKFLOW.parent / "dispatch-staging-deploys.yml").read_text(
        encoding="utf-8"
    )
    for label, parsed in (
        ("build-platform-images.yml", wf),
        ("dispatch-staging-deploys.yml", _strict_yaml(relay_text)),
    ):
        for job_name, job in parsed["jobs"].items():
            conditions = [str(job.get("if", ""))]
            conditions += [str(s.get("if", "")) for s in job.get("steps", [])]
            for condition in conditions:
                assert "always(" not in condition, (
                    f"{label} job {job_name}: always() bypasses the "
                    "docs-noop gate and failure propagation"
                )

    # The decide step, extracted from the parsed YAML, then stripped to
    # executable bash. Every assertion from here down binds to text that
    # actually runs; the rehearsal below additionally executes the raw
    # scalar verbatim.
    decide = next(s for s in prepare_job["steps"] if s.get("id") == "decide")
    decide_src = decide["run"]
    decide_code = _executable_bash(decide_src)
    assert decide["env"]["EVENT_NAME"] == "${{ github.event_name }}"
    assert decide["env"]["BEFORE_SHA"] == "${{ github.event.before }}"
    assert decide["env"]["GH_TOKEN"] == "${{ github.token }}"
    # Credential reconciliation (2026-08-05 fold): prepare's checkout
    # persists NO credentials — later prepare steps execute
    # preview-authored scripts on speculative dispatches — while the
    # before-sha fetch needs auth, so the fetch carries its own scoped,
    # non-persisted header (the merge-preview fetch idiom). Without it an
    # unauthenticated fetch would fail this gate open forever, silently
    # rebuilding every docs push; with it, an auth failure still lands on
    # the fail-open arm. The decide step also executes no checkout
    # content on non-push events (the event arm exits first), so a
    # preview tree never runs in this token-bearing step.
    assert "http.https://github.com/.extraheader" in decide_code
    assert "git diff --no-renames --name-only" in decide_code, (
        "rename detection reports only a rename's destination, so a file "
        "moved out of a build-input tree would classify as docs-only; the "
        "decide diff must disable it"
    )
    assert "scripts/docs_noop_filter.py" in decide_code

    # Fail-open arms: every abnormal path must land on build=true before
    # the docs-only verdict is even consulted.
    for arm in (
        '[ "$EVENT_NAME" = "push" ] || build',
        '[[ "$BEFORE_SHA" =~ ^[0-9a-f]{40}$ ]] || build',
        '[[ "$BEFORE_SHA" =~ ^0{40}$ ]] && build',
        '|| build "before-sha unfetchable"',
        '|| build "diff failed"',
        "|| VERDICT=build",
        '[ "$VERDICT" = "skip" ] || build',
    ):
        assert arm in decide_code, f"missing fail-open arm: {arm}"

    # The relay tells a deliberate no-op from a broken run by this marker;
    # its name must mirror the supply-set naming (sha + attempt), and it is
    # published only on an actual skip.
    marker_uploads = [
        s
        for s in prepare_job["steps"]
        if str(s.get("uses", "")).startswith("actions/upload-artifact")
    ]
    assert len(marker_uploads) == 1
    assert (
        marker_uploads[0]["with"]["name"]
        == "docs-noop-${{ github.sha }}-attempt-${{ github.run_attempt }}"
    )
    assert marker_uploads[0]["if"] == "steps.decide.outputs.build == 'false'"

    # Both handoff artifact listings stay pinned above GitHub's default
    # page size (30): today's builds publish ~11 artifacts, and an unpinned
    # listing would silently drop the newest artifact past a growth spurt.
    # Counted over executable text only, so a comment cannot stand in for
    # the pin.
    handoff_code = "\n".join(
        _executable_bash(s.get("run", "")) for s in jobs["handoff"]["steps"]
    )
    assert handoff_code.count("artifacts?per_page=100") == 2

    # The main fetch's auth binding, counted over executable text and the
    # parsed step env so a comment cannot stand in for either half: the
    # header is built from the workflow's own token, the step env supplies
    # it, and the job-level cross-repo PAT never enters the git header.
    assert "x-access-token:$MAIN_FETCH_TOKEN" in handoff_code
    assert "x-access-token:$GH_TOKEN" not in handoff_code
    consume_step = next(
        s
        for s in jobs["handoff"]["steps"]
        if str(s.get("name", "")).startswith("Consume the release manifest")
    )
    assert consume_step["env"]["MAIN_FETCH_TOKEN"] == "${{ github.token }}"

    # Decision vectors run against the SHIPPED module.
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import docs_noop_filter as dnf

    # The motivating shapes: root README (6e73747) and docs/ trees skip.
    assert dnf.decide(["README.md"]) == "skip"
    assert dnf.decide(["docs/GATE-TREE-REUSE.md", "RUN.md"]) == "skip"
    assert dnf.decide(["docs/img/staging-train.png"]) == "skip"
    # A synthetic MIXED diff builds: one code file beside any docs.
    assert dnf.decide(["README.md", "web/src/App.jsx"]) == "build"
    # NESTED markdown is an image input (Dockerfile.app/broker COPY
    # server/ and contract/ wholesale; .dockerignore keeps markdown), so
    # it builds — the ignore set is docs/** plus ROOT *.md only.
    assert dnf.decide(["server/README.md"]) == "build"
    assert dnf.decide(["contract/AUTH.md"]) == "build"
    assert dnf.decide(["web/README.md"]) == "build"
    # Code, workflow, dependency, and root non-markdown changes build.
    assert dnf.decide(["server/app.py"]) == "build"
    assert dnf.decide([".github/workflows/build-platform-images.yml"]) == "build"
    assert dnf.decide(["docker-compose.yml"]) == "build"
    # Unknown / empty / garbage diffs fail open to building.
    assert dnf.decide([]) == "build"
    assert dnf.decide(["", "  "]) == "build"
    assert dnf.decide(['"docs/\\303\\251.md"']) == "build"

    # The relay is a FROZEN three-step surface: tip check, manifest read,
    # guarded dispatch. Adding a step, importing an action, or reordering
    # must break this harness and force a deliberate co-review. Guards are
    # compared with EXACT equality, never substring: a guard weakened to
    # `X == 'true' || true` still contains the healthy text and must fail.
    relay_wf = _strict_yaml(relay_text)
    # Workflow shape is frozen top to bottom (PyYAML reads the bare `on`
    # key as True). A new trigger, job, or permission grant must land here.
    assert set(relay_wf) == {"name", True, "env", "permissions", "concurrency", "jobs"}
    assert relay_wf["env"] == {"RELAY_FLEET_CONVERGENCE_ENABLED": "true"}
    assert relay_wf["name"] == "Dispatch staging deploys"
    assert relay_wf[True] == {
        "workflow_run": {
            "workflows": ["Build platform images"],
            "types": ["completed"],
        }
    }, "the relay trigger is frozen: broadening it re-reviews here"
    # Coalesced across commits (2026-08-24): the group used to be keyed by
    # head_sha, so every commit's relay ran in its own group and an
    # unbounded number could run concurrently, racing for the infra repo's
    # one shared ecs-mutation lock. The group is FIXED so one relay runs at
    # a time.
    #
    # NEVER CANCEL A RUNNING RELAY (2026-09-02). From 2026-08-24 the fixed
    # group carried cancel-in-progress: true, so a newer build's relay killed
    # the running one. Every relay between 00:50Z and 03:07Z on 2026-09-02
    # (runs 33576940731, 33578177149, 33580565170, 33581652351) died inside
    # the deploy step, after dispatching both legs and before watching either
    # to terminal: no receipt, no eviction retry, and a failed leg would have
    # failed unwatched. With cancel-in-progress: false GitHub still keeps at
    # most one PENDING run per group and replaces it with each newer one, so
    # the queue collapses to the newest successful build while the running
    # relay finishes and proves its legs.
    #
    # THE GROUP IS PREDICATED ON THE JOB GATE. workflow_run fires for every
    # completion of the build workflow (workflow_dispatch builds, failed main
    # builds). Those runs skip the job, but group membership is decided when
    # a run is queued, so under a fixed group a no-op completion could replace
    # a pending main relay. Runs the job would skip get a group of their own.
    # The keys are pinned BY NAME with exact values: a count assertion would
    # not notice `cancel-in-progress` flipping back.
    assert set(relay_wf["concurrency"]) == {"group", "cancel-in-progress"}, (
        "the relay concurrency block carries exactly these two keys")
    assert relay_wf["concurrency"]["cancel-in-progress"] is False, (
        "a running relay must never be cancelled by a newer build: cancelling "
        "it mid-watch strands its receipt and its eviction retries")
    relay_group = relay_wf["concurrency"]["group"]
    relay_gate = relay_wf["jobs"]["dispatch"]["if"]
    assert relay_group == (
        "${{ (" + relay_gate + ") && 'dispatch-staging-deploys' "
        "|| format('dispatch-staging-deploys-noop-{0}', github.run_id) }}"
    ), (
        "the group must be the fixed lane for exactly the completions the job "
        "gate admits, and a per-run no-op group for everything else; the "
        "predicate is the job `if` verbatim so the two cannot drift")
    # CAPABILITY WALL: dispatching the infra repo requires the PAT, and the
    # workflow's own token is pinned read-only, so an assembled command in
    # an unguarded script has nothing to dispatch WITH. The token-denial
    # scan below is only a tripwire on top of this.
    assert relay_wf["permissions"] == {
        "actions": "read", "contents": "read", "id-token": "write",
    }
    assert set(relay_wf["jobs"]) == {"dispatch"}
    dispatch_job = relay_wf["jobs"]["dispatch"]
    assert set(dispatch_job) == {
        "if", "runs-on", "environment", "timeout-minutes", "env", "steps", "concurrency",
    }
    assert dispatch_job["environment"] == "ecr-release"
    # Pinned VALUES, not just keys: on a persistent self-hosted runner the
    # PAT-backed step would execute on infrastructure outside GitHub's
    # ephemeral VMs. #1091 moved this job from GitHub-hosted ubuntu-latest to
    # the CodeBuild-hosted runner, which is fresh per run and attempt; the
    # rollback is the one-line runs-on change the workflow's own comment names.
    # The -small suffix (2026-09-22) is CodeBuild's per-job size override on
    # the same ephemeral project; it does not change where the step runs.
    assert dispatch_job["runs-on"] == (
        "codebuild-leaf-gha-runner-web-demo-${{ github.run_id }}-${{ github.run_attempt }}-small"
    )
    assert dispatch_job["runs-on"] != "self-hosted"
    assert not dispatch_job["runs-on"].startswith("[")
    assert not dispatch_job["runs-on"].startswith("self-hosted")
    # 5 -> 105 on 2026-08-07: the relay now watches both deploys to a terminal
    # state instead of dispatching and exiting, and a deploy runs ~8-14 min
    # plus time queued behind the shared staging lock. Must stay above the
    # step's own 95-minute deadline.
    assert dispatch_job["timeout-minutes"] == 95 + 80 + 15 == 190
    assert dispatch_job["concurrency"] == {"group": "dispatch-staging-fleet", "cancel-in-progress": False}
    reconcile_wf = _strict_yaml(
        (WORKFLOW.parent / "reconcile-staging-fleet.yml").read_text(encoding="utf-8")
    )
    assert dispatch_job["concurrency"]["group"] != reconcile_wf["concurrency"]["group"]
    # BUILD_RUN_ATTEMPT moved from the manifest step to the JOB on 2026-08-07
    # with the convergence receipt. The manifest step names the build's own
    # supply set and marker with it, and the receipt publish step names the
    # RECEIPT with it; one definition keeps those names on the same key.
    assert dispatch_job["env"] == {
        "AWS_REGION": "us-east-1",
        "MQ_TRANSPORT_BUCKET": "leaf-mq-transport-807034087062-us-east-1",
        "MQ_TRANSPORT_PREFIX": "mq/leaf-web-demo/",
        "INFRA_REPO": "LEAF-Solar-Design/leaf-automation-aws-terraform",
        "DEPLOY_WORKFLOW": "deploy-leaf-platform-staging.yml",
        "BUILD_RUN_ID": "${{ github.event.workflow_run.id }}",
        "BUILD_HEAD_SHA": "${{ github.event.workflow_run.head_sha }}",
        "BUILD_RUN_ATTEMPT": "${{ github.event.workflow_run.run_attempt }}",
        "DIGEST_AWARE_CONVERGENCE_ENABLED": "true",
        "DIGEST_AWARE_CONSUMER_MARKER": "leaf.staging-digest-aware-consumer.v1",
        "CONSUMER_CONTRACT_WORKFLOW": "publish-leaf-platform-staging-consumer-contract.yml",
        "CONSUMER_CONTRACT_WORKFLOW_PATH": ".github/workflows/publish-leaf-platform-staging-consumer-contract.yml",
    }
    assert dispatch_job["if"] == (
        "github.event.workflow_run.conclusion == 'success' && "
        "github.event.workflow_run.event == 'push' && "
        "github.event.workflow_run.head_branch == 'main'"
    )
    relay_steps = dispatch_job["steps"]
    # Eight steps: tip check, AWS transport identity, manifest read, provider contract read, guarded
    # dispatch, receipt publish, and supply-evidence publish. The last two are
    # the only steps with `uses:`. Reordering must break this harness and force
    # a co-review.
    #
    # 5 -> 6 on 2026-09-03, and this is the co-review the comment asks for. The
    # sixth step publishes the supply evidence envelope the relay already minted
    # and dispatched. Only the relay can mint a usable one, because
    # deploy-leaf-platform-staging.yml refuses an envelope whose
    # relay.workflow_path is not this file, so a downstream lane can dispatch a
    # finalizable deploy only by reusing this one verbatim. It is a PURE UPLOAD
    # with no `run:` and no `env:`, exactly like the receipt step beside it, so
    # the secret-reference wall further down stays closed and this step cannot
    # hold a token or smuggle a
    # dispatch.
    # 6 -> 7 on 2026-09-03, co-review again. The seventh publishes the CONSUMER
    # CONTRACT envelope, the other half of the pair the sixth publishes. The
    # three v3 dispatch inputs travel together, so a lane reusing only the
    # supply envelope is refused at the provider's "digest-aware consumer
    # contract" gate before any credential (measured on run 33719323168: deploy
    # job skipped, nothing mutated). Publishing one without the other lets a
    # consumer get exactly halfway. Same pure-upload shape, no run: and no env:.
    assert [s.get("id") for s in relay_steps] == [
        "tip", None, "manifest", "consumer_contract", "deploy", None, "fleet", "fleet_result", None, None, None]
    (
        tip_step,
        aws_step,
        manifest_step,
        contract_step,
        dispatch_step,
        fleet_checkout,
        fleet_step,
        fleet_result,
        receipt_step,
        contract_envelope_step,
        evidence_step,
    ) = relay_steps
    fleet_gate = "steps.deploy.outputs.converged == 'true' && env.RELAY_FLEET_CONVERGENCE_ENABLED == 'true'"
    assert _folded(fleet_checkout["if"]) == fleet_gate
    assert fleet_checkout["uses"] == "actions/checkout@v4"
    assert fleet_checkout["with"] == {"ref": "${{ github.workflow_sha }}", "path": "fleet-executor", "persist-credentials": False}
    assert _folded(fleet_step["if"]) == fleet_gate
    assert fleet_step["working-directory"] == "fleet-executor"
    assert fleet_step["env"] == {"APP_GITHUB_TOKEN": "${{ github.token }}", "TERRAFORM_GITHUB_TOKEN": "${{ secrets.TERRAFORM_REPO_TOKEN }}"}
    assert "--in-relay --relay-run-id" in fleet_step["run"]
    assert "--execute --timeout-seconds 4800" in fleet_step["run"]
    assert fleet_result["continue-on-error"] is True
    assert fleet_result["with"]["retention-days"] == 3
    assert fleet_result["with"]["path"] == "fleet-result/staging-fleet-result.json"
    assert _folded(fleet_result["if"]) == "!cancelled() && " + fleet_gate
    assert set(contract_envelope_step) == {"name", "if", "uses", "with"}
    assert (
        contract_envelope_step["with"]["path"] == "staging-consumer-contract.b64"
    )
    # Step KEY SETS are exact: no shell:, no working-directory:,
    # no continue-on-error: may appear on any step without breaking this.
    assert set(tip_step) == {"name", "id", "env", "run"}
    assert set(aws_step) == {"name", "if", "uses", "with"}
    assert aws_step["uses"] == "aws-actions/configure-aws-credentials@v6.1.0"
    assert aws_step["if"] == "steps.tip.outputs.current == 'true'"
    assert aws_step["with"] == {
        "role-to-assume": "${{ secrets.AWS_ECR_PUSH_ROLE }}",
        "aws-region": "${{ env.AWS_REGION }}",
        "role-session-name": "GHA-RelayPlatform-${{ github.run_id }}",
    }
    assert set(manifest_step) == {"name", "id", "if", "env", "run"}
    assert set(contract_step) == {"name", "id", "if", "env", "run"}
    assert set(dispatch_step) == {"name", "id", "if", "env", "run"}
    # THE RECEIPT STEP RUNS NO SCRIPT AND HOLDS NO TOKEN. It is a pure upload
    # of a file the guarded step already wrote, so it carries no `env:` at all
    # and cannot be the place a dispatch is smuggled in. The relay rehearsal
    # tests below prove the guarded step writes that file only on convergence.
    assert set(receipt_step) == {"name", "if", "uses", "with"}
    # THE ENVELOPE STEP IS THE SAME SHAPE, for the same reason: no script and no
    # token. It is additionally gated on an envelope existing at all, because a
    # v1 supply set never mints one.
    assert set(evidence_step) == {"name", "if", "uses", "with"}
    assert evidence_step["with"]["path"] == "staging-supply-evidence.b64"
    assert "steps.manifest.outputs.supply_evidence_b64 != ''" in " ".join(
        evidence_step["if"].split()
    )
    # Step ENV dicts are exact: the unguarded steps hold only the
    # read-scoped workflow token, never the infra-repo PAT.
    assert tip_step["env"] == {"GH_TOKEN": "${{ github.token }}"}
    assert manifest_step["env"] == {"GH_TOKEN": "${{ github.token }}"}
    assert contract_step["env"] == {
        "GH_TOKEN": "${{ secrets.TERRAFORM_REPO_TOKEN }}"
    }
    # HOME_TOKEN added 2026-08-07. The per-service tip re-check reads THIS
    # repo, which the infra PAT is not scoped for; github.token is, and the
    # workflow's permissions block above still pins it read-only. This is a
    # read the step already had the right to make, not new capability — the
    # secret-reference count below remains the wall that matters.
    assert dispatch_step["env"] == {
        "GH_TOKEN": "${{ secrets.TERRAFORM_REPO_TOKEN }}",
        "HOME_TOKEN": "${{ github.token }}",
        "IMAGE_TAG": "${{ steps.manifest.outputs.image_tag }}",
        "SUPPLY_SCHEMA": "${{ steps.manifest.outputs.schema }}",
        "SUPPLY_SHA256": "${{ steps.manifest.outputs.artifact_sha256 }}",
        "SUPPLY_ARTIFACT_ID": "${{ steps.manifest.outputs.artifact_id }}",
        "SUPPLY_ARTIFACT_NAME": "${{ steps.manifest.outputs.artifact_name }}",
        "SUPPLY_EVIDENCE_B64": (
            "${{ steps.manifest.outputs.supply_evidence_b64 }}"
        ),
        # The ENVELOPE'S release identity, not the tip's. On the docs-only
        # reconcile these name the candidate build whose images are deployed,
        # and the convergence id is composed from them.
        "RELEASE_SOURCE": "${{ steps.manifest.outputs.release_source }}",
        "RELEASE_ATTEMPT": "${{ steps.manifest.outputs.release_attempt }}",
        "CONSUMER_CONTRACT_B64": (
            "${{ steps.consumer_contract.outputs.consumer_contract_b64 }}"
        ),
        "TF_CONTRACT_HEAD": "${{ steps.consumer_contract.outputs.terraform_head_sha }}",
        "TF_CONSUMER_BLOB": "${{ steps.consumer_contract.outputs.deploy_workflow_blob }}",
        "TF_CONTRACT_RUN_ID": "${{ steps.consumer_contract.outputs.producer_run_id }}",
    }
    assert manifest_step["if"] == "steps.tip.outputs.current == 'true'"
    assert _folded(contract_step["if"]) == (
        "steps.tip.outputs.current == 'true' && "
        "steps.manifest.outputs.deploy == 'true' && "
        "steps.manifest.outputs.schema == 'leaf.staging-supply-set.v3'"
    )
    assert dispatch_step["if"] == (
        "steps.tip.outputs.current == 'true' && "
        "steps.manifest.outputs.deploy == 'true'"
    ), "without this exact guard a docs-only run dispatches an empty tag"

    # The infra PAT appears only in the provider read and guarded dispatch
    # steps. The third secret reference is the narrow OIDC role name used for
    # immutable S3 transport reads.
    def _walk_strings(node, path=""):
        if isinstance(node, dict):
            for key, value in node.items():
                yield from _walk_strings(value, f"{path}.{key}")
        elif isinstance(node, list):
            for index, value in enumerate(node):
                yield from _walk_strings(value, f"{path}[{index}]")
        elif isinstance(node, str):
            yield path, node

    secret_refs = [
        (path, value)
        for path, value in _walk_strings(relay_wf)
        if "secrets." in value
    ]
    assert len(secret_refs) == 4, (
        f"exactly four scoped secret references may exist in the relay: {secret_refs}"
    )
    assert sorted(value for _, value in secret_refs) == sorted([
        "${{ secrets.AWS_ECR_PUSH_ROLE }}",
        "${{ secrets.TERRAFORM_REPO_TOKEN }}",
        "${{ secrets.TERRAFORM_REPO_TOKEN }}",
        "${{ secrets.TERRAFORM_REPO_TOKEN }}",
    ])
    assert any(".steps[1].with.role-to-assume" in path for path, _ in secret_refs)
    assert any(".steps[3].env.GH_TOKEN" in path for path, _ in secret_refs)
    assert any(".steps[4].env.GH_TOKEN" in path for path, _ in secret_refs)

    tip_code = _executable_bash(tip_step["run"])
    manifest_code = _executable_bash(manifest_step["run"])
    contract_code = _executable_bash(contract_step["run"])
    dispatch_code = _executable_bash(dispatch_step["run"])

    # ALL THREE scripts are content-frozen: any edit to their executable
    # text (comments excluded) must update this hash in the same PR, so
    # neither an assembled dispatch in an unguarded step nor an extra
    # PAT-backed command under the guarded step's healthy-looking guard
    # can land silently. The property checks around this stay for
    # readable failures; the hash is the contract, and the capability
    # wall means the unguarded scripts hold no credential able to
    # dispatch even if edited.
    # A COMMENT IS NOT ALWAYS INERT, so the freeze cannot assume it is.
    #
    # Bash removes backslash-newline BEFORE it processes comments, so a
    # full-line comment placed after a continued line is spliced INTO that
    # command and comments out the remainder of it. `_executable_bash` instead
    # drops comment lines and joins the continuation to the next CODE line, so
    # such an edit changes what bash actually runs while leaving the frozen
    # hash below byte-identical. sol-critic demonstrated exactly that on
    # PR #508: the mutated script failed under bash and still hashed to
    # 97ae6184…9214a. Refuse the construct in the frozen scripts outright,
    # which is stricter than modelling it and cannot itself drift.
    for step_name, raw in (("tip", tip_step["run"]),
                           ("manifest", manifest_step["run"]),
                           ("consumer_contract", contract_step["run"]),
                           ("dispatch", dispatch_step["run"])):
        raw_lines = raw.splitlines()
        for idx, line in enumerate(raw_lines[:-1]):
            if (line.rstrip().endswith("\\")
                    and raw_lines[idx + 1].lstrip().startswith("#")):
                raise AssertionError(
                    f"{step_name} step line {idx + 2}: a full-line comment "
                    "follows a line continuation. Bash splices it into the "
                    "continued command and comments out the rest, so this "
                    "changes behaviour while the frozen hash stays identical. "
                    "Put the comment above the statement instead.")

    frozen = hashlib.sha256(
        "\n===\n".join((tip_code, manifest_code, contract_code, dispatch_code)).encode("utf-8")
    ).hexdigest()
    # Every hash update is reviewed for dispatch capability: dispatch sites,
    # infra PAT use, secret references and dispatch inputs. The per-update
    # review notes (2026-08-07 to 2026-09-30) were condensed on 2026-12-16;
    # read them with `git log -L` on this assertion.
    assert frozen == (
        "730f948950d0778a53a42dfb5228efde8500a5ae46dc4c705bab9405abb7a0be"
    ), (
        "relay step scripts changed: review the diff for dispatch "
        "capability, then update this hash in the same PR"
    )

    assert (
        'NOOP_NAME="docs-noop-$BUILD_HEAD_SHA-attempt-$BUILD_RUN_ATTEMPT"'
        in manifest_code
    )
    # DOCS-ONLY RECONCILE (PR #519): the docs-only arm no longer skips. It
    # resolves the last tag built from main and sets deploy=true onto it, so a
    # docs-only merge converges both staging services instead of stranding a
    # split until the next deployable merge. deploy=false is therefore GONE.
    # Both the ordinary same-build path and the reconcile path call the same
    # closed output writer.
    assert manifest_code.count('echo "deploy=false"') == 0, (
        "the docs-only arm must reconcile, not skip: a deploy=false skip is "
        "exactly how a staging split outlived a docs-only merge")
    assert manifest_code.count('echo "deploy=true"') == 1, (
        "deploy=true must be emitted only by the shared output writer")
    assert manifest_code.count("write_manifest_outputs") == 3, (
        "the shared writer must have one definition and exactly two callers")
    # Still ONE run-artifact listing endpoint, inside the shared
    # fetch_supply_set helper that both paths call; the reconcile's run scan
    # lists workflow RUNS, a different endpoint.
    assert manifest_code.count("artifacts?per_page=100") == 1
    # The reconcile is real, not merely named: it scans successful main build
    # runs, keeps only a supply set whose commit is an ANCESTOR of the tip
    # (never-backwards), and fails RED when none is reachable rather than
    # skipping. test_staging_relay_reconciles_a_docs_only_build EXECUTES it.
    assert (
        "reconciling both staging services onto the last tag built from main"
        in manifest_code), "the docs-only arm must announce the reconcile"
    assert 'case "$RELATION" in' in manifest_code, (
        "the reconcile must switch on the EXPLICIT ancestry-compare status: "
        "the last built tag it takes must have a commit that is an ancestor "
        "of the tip, so it can never deploy a non-ancestor image")
    assert "the ancestry compare of candidate run" in manifest_code, (
        "an unreadable ancestry compare must FAIL CLOSED, never skip to an "
        "older tag -- that fallback is the backwards deploy sol-critic caught")
    assert "has nothing to reconcile onto" in manifest_code, (
        "a docs-only build with no reachable supply set must fail loudly, "
        "not skip")
    assert "no $NOOP_NAME marker present" in manifest_code, (
        "manifest-and-marker both absent must stay a hard error: a "
        "successful build without a supply set is a partial run")

    # Only the guarded third step may know how to dispatch anything. This
    # token scan is a heuristic tripwire on top of the capability wall
    # above (read-only permissions plus the PAT pinned to the guarded
    # step): an assembled command in tip or manifest trips this, and even
    # one that slips past has no credential able to dispatch.
    for step_name, code in (("tip", tip_code), ("manifest", manifest_code)):
        for token in (
            "gh workflow run",
            "/dispatches",
            "curl",
            "wget",
            "-X POST",
            "--method",
        ):
            assert token not in code, (
                f"relay {step_name} step must not carry a dispatch "
                f"path: {token}"
            )

    assert "gh workflow run" in dispatch_code
    assert '--repo "$INFRA_REPO"' in dispatch_code
    for dispatch_input in (
        '"service=$SERVICE"',
        '"expected_task_definition=auto-live"',
        '"image_tag=$SERVICE_TAG"',
        '"app_deploy_intent=forward"',
    ):
        assert dispatch_input in dispatch_code

    # Finally, run the extracted decide script for real.
    _rehearse_decide_script(decide_src, dnf)


def _rehearse_decide_script(decide_src: str, dnf) -> None:
    """Execute the workflow's ACTUAL decide script (extracted from the
    parsed YAML, never re-typed here) against a real git history.

    A docs-only push must skip; a code push must build; and the rename
    vector server/app.py -> docs/app.py — which rename detection would
    disguise as a docs-only diff — must build. The abnormal arms
    (foreign event, branch creation, unfetchable before-sha) must fail
    open to building.
    """
    bash = shutil.which("bash")
    git = shutil.which("git")
    assert bash and git, "the decide rehearsal needs bash and git on PATH"

    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)

        def run(cmd, cwd, env=None):
            proc = subprocess.run(
                cmd, cwd=str(cwd), env=env, text=True, capture_output=True
            )
            assert proc.returncode == 0, (
                f"{cmd} rc={proc.returncode}\n{proc.stdout}\n{proc.stderr}"
            )
            return proc

        # A local origin the script's before-sha fetch can really hit.
        origin = tmp / "origin"
        origin.mkdir()
        run([git, "init", "-q", "-b", "main"], origin)
        for key, value in (
            ("user.name", "rehearsal"),
            ("user.email", "rehearsal@invalid"),
            ("commit.gpgsign", "false"),
            ("core.autocrlf", "false"),
            ("uploadpack.allowAnySHA1InWant", "true"),
        ):
            run([git, "config", key, value], origin)

        def commit(message):
            run([git, "add", "-A"], origin)
            run([git, "commit", "-q", "--no-verify", "-m", message], origin)
            return run([git, "rev-parse", "HEAD"], origin).stdout.strip()

        (origin / "server").mkdir()
        (origin / "docs").mkdir()
        (origin / "server" / "app.py").write_text("print('v1')\n", encoding="utf-8")
        (origin / "README.md").write_text("v1\n", encoding="utf-8")
        (origin / "docs" / "guide.md").write_text("v1\n", encoding="utf-8")
        base = commit("base")
        (origin / "README.md").write_text("v2\n", encoding="utf-8")
        (origin / "docs" / "guide.md").write_text("v2\n", encoding="utf-8")
        docs_head = commit("docs-only")
        (origin / "server" / "app.py").write_text("print('v2')\n", encoding="utf-8")
        code_head = commit("code")
        run([git, "mv", "server/app.py", "docs/app.py"], origin)
        rename_head = commit("rename server/app.py -> docs/app.py")

        # The workflow-checkout equivalent, with the SHIPPED filter beside it.
        work = tmp / "work"
        run([git, "clone", "-q", str(origin), str(work)], tmp)
        (work / "scripts").mkdir()
        shutil.copyfile(
            Path(__file__).resolve().parent / "docs_noop_filter.py",
            work / "scripts" / "docs_noop_filter.py",
        )

        # Rename output at the unit level: --no-renames lists BOTH sides and
        # the shipped filter builds; detection-on lists only the destination
        # and would skip — the exact miss --no-renames exists to prevent.
        both_sides = run(
            [git, "diff", "--no-renames", "--name-only", code_head, rename_head],
            work,
        ).stdout.split()
        assert sorted(both_sides) == ["docs/app.py", "server/app.py"]
        assert dnf.decide(both_sides) == "build"
        destination_only = run(
            [git, "diff", "--find-renames", "--name-only", code_head, rename_head],
            work,
        ).stdout.split()
        assert destination_only == ["docs/app.py"]
        assert dnf.decide(destination_only) == "skip", (
            "if this stops skipping, the filter grew rename awareness and "
            "the --no-renames rationale needs revisiting"
        )

        # The script invokes python3; pin that name to THIS interpreter
        # (Windows has no python3, and the Store stub that answers to it
        # is a trap).
        bindir = tmp / "bin"
        bindir.mkdir()
        shim = bindir / "python3"
        shim.write_text(
            '#!/bin/sh\nexec "%s" "$@"\n'
            % str(Path(sys.executable)).replace("\\", "/"),
            encoding="utf-8",
            newline="\n",
        )
        shim.chmod(0o755)

        script = tmp / "decide.sh"
        script.write_text(decide_src, encoding="utf-8", newline="\n")
        out_path = tmp / "github-output.txt"

        def decide_run(event, before, head):
            out_path.write_text("", encoding="utf-8")
            env = dict(os.environ)
            env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
            env["EVENT_NAME"] = event
            env["BEFORE_SHA"] = before
            # The decide script's credentialed-fetch header targets
            # https://github.com/ only; against this local file-path
            # origin the config is inert, so the rehearsal exercises the
            # same code path without needing a real token value.
            env["GH_TOKEN"] = "rehearsal-token"
            env["GITHUB_SHA"] = head
            env["GITHUB_OUTPUT"] = str(out_path).replace("\\", "/")
            proc = subprocess.run(
                [bash, str(script)], cwd=str(work), env=env,
                text=True, capture_output=True,
            )
            assert proc.returncode == 0, (
                f"decide script rc={proc.returncode}\n{proc.stdout}\n{proc.stderr}"
            )
            verdicts = re.findall(
                r"^build=(true|false)$",
                out_path.read_text(encoding="utf-8"),
                re.M,
            )
            assert len(verdicts) == 1, f"expected one verdict, got {verdicts!r}"
            return verdicts[0]

        assert decide_run("push", base, docs_head) == "false"
        assert decide_run("push", docs_head, code_head) == "true"
        assert decide_run("push", code_head, rename_head) == "true", (
            "the rename vector must build: with rename detection on, the "
            "diff arrives as docs/app.py alone and the train silently skips"
        )
        assert decide_run("workflow_dispatch", base, docs_head) == "true"
        assert decide_run("push", "0" * 40, docs_head) == "true"
        assert decide_run("push", "deadbeef" * 5, docs_head) == "true"


def check_speculative_dispatcher(dispatcher_text: str) -> None:
    """Queue mode leaves the PR job with one credential-free notice."""
    assert "secrets." not in dispatcher_text
    document = _strict_yaml(dispatcher_text)
    assert document[True] == {
        "pull_request": {"branches": ["main"]},
        "merge_group": {"types": ["checks_requested"]},
    }
    assert document["permissions"] == {"contents": "read", "actions": "write"}
    assert set(document["jobs"]) == {"dispatch", "dispatch-group"}
    job = document["jobs"]["dispatch"]
    assert set(job) == {"name", "if", "runs-on", "permissions", "timeout-minutes", "steps"}
    assert job["if"] == "github.event_name == 'pull_request'"
    assert job["permissions"] == {}
    assert len(job["steps"]) == 1
    step = job["steps"][0]
    assert set(step) == {"name", "run"}
    assert _executable_bash(step["run"]) == (
        'echo "::notice::PR-mode speculation retired 2026-09-05: '
        'the merge queue builds the group commit; see merge-queue.yml"\n'
        'exit 0'
    )


def _executable_shell(run_text: str) -> str:
    """The run block's executable lines only: full-line comments and blank
    lines dropped. A pin against this text cannot be satisfied by a
    commented decoy, and a live line commented out stops satisfying it."""
    return "\n".join(
        raw
        for raw in run_text.splitlines()
        if raw.strip() and not raw.strip().startswith("#")
    )


def check_adopt_src_stamp(decide_run: str) -> None:
    """The adopted app image's src-<full-commit> identity stamp.

    Invariants, bound to executable shell lines:
    - exactly one live assignment line `src_tag="src-$SOURCE_SHA"` (line-
      exact, so a quoted no-op decoy `: '...'` does not count);
    - the stamp sits AFTER the release-alias re-verify loop and before the
      spec_run_id output block;
    - the stamp block is best-effort: no exit, no finish, no COMMITTED
      mutation — a failure may only warn;
    - it touches only leaf-platform-app and writes only "$src_tag";
    - the full-commit guard on SOURCE_SHA is present and exact.
    """
    text = _executable_shell(decide_run)
    lines = [l.strip() for l in text.splitlines()]
    assert lines.count('src_tag="src-$SOURCE_SHA"') == 1, (
        "exactly one executable src_tag assignment line")
    guard = 'if [[ "$SOURCE_SHA" =~ ^[0-9a-f]{40}$ ]]; then'
    assert lines.count(guard) == 1, "full-commit guard on SOURCE_SHA"
    reverify_at = text.index("re-verification failed after aliasing")
    stamp_at = text.index('src_tag="src-$SOURCE_SHA"')
    assert reverify_at < stamp_at, (
        "the stamp must follow the release-alias re-verify loop")
    start = text.index(guard)
    end = text.index('spec_run_id="$candidate_run"', start)
    assert start < stamp_at < end, "stamp block bounds"
    block = text[start:end]
    for banned in ("exit", "finish ", "COMMITTED="):
        assert banned not in block, (
            f"src- stamp block is best-effort and must not contain {banned!r}")
    assert block.count("aws ecr put-image") == 1
    assert '--image-tag "$src_tag"' in block
    assert block.count("--repository-name leaf-platform-app") == 2, (
        "the stamp probes and writes leaf-platform-app only")
    assert "--repository-name leaf-platform-web" not in block
    assert "::warning::adopt: could not stamp leaf-platform-app:$src_tag" in block
    assert "already names a different digest" in block
    assert text.index('--image-tag "$PROD_TAG"') < stamp_at, (
        "the release alias loop writes before any stamp")


def _relay_deploy_step(job: dict) -> dict:
    """The relay's ONE guarded step, resolved by id and proven unique.

    The receipt step added on 2026-08-07 carries `uses:` and no `run:`, so
    positional selection (`steps[-1]`) no longer names the guarded script.
    Resolving by id also means a future reordering cannot quietly point these
    checks at a different script while every assertion below still passes.
    """
    matches = [s for s in job["steps"] if s.get("id") == "deploy"]
    assert len(matches) == 1, (
        f"exactly one relay step may carry id `deploy`; found {len(matches)}")
    assert "run" in matches[0], "the guarded deploy step must carry a script"
    return matches[0]


_FAKE_GH = r'''#!/usr/bin/env bash
# Fake `gh` for the relay dispatch rehearsal. Answers from the scenario in the
# environment and records every dispatch to $DISPATCH_LOG, so the assertion is
# on what the relay ACTUALLY deploys, not on what its text looks like.
set -uo pipefail

args=("$@")
joined="$*"
url="${args[1]:-}"

case "${args[0]}" in
  api)
    case "$url" in
      *"/branches/main"*)
        # Serve the built sha for the first $FAKE_TIP_OK_READS tip checks,
        # then a newer one, so a scenario can move main BETWEEN services.
        n=$(cat "$FAKE_TIP_FILE")
        if [ "$n" -gt 0 ]; then
          printf '%s' "$((n - 1))" > "$FAKE_TIP_FILE"
          printf '%s\n' "$FAKE_MAIN_SHA"
        else
          printf '%s\n' "moved01"
        fi
        ;;
      *"/actions/workflows/"*"/runs?branch=main"*)
        [ "${FAKE_V3:-0}" = "1" ] || { echo "fake gh: unexpected contract read" >&2; exit 9; }
        n=$(cat "$FAKE_CONTRACT_READ_FILE")
        ids=(${FAKE_CONTRACT_IDS:-99 99 99})
        id="${ids[$((n % ${#ids[@]}))]}"
        printf '%s' "$((n + 1))" > "$FAKE_CONTRACT_READ_FILE"
        if [ "$id" != empty ]; then
          printf '{"id":%s,"head_sha":"%s"}\n' "$id" "$FAKE_TF_HEAD"
        fi
        ;;
      *"/actions/runs/97"|*"/actions/runs/98"|*"/actions/runs/99"|*"/actions/runs/100")
        [ "${FAKE_V3:-0}" = "1" ] || { echo "fake gh: unexpected contract run" >&2; exit 9; }
        printf '{"id":%s,"head_sha":"%s","path":"%s","event":"push","head_branch":"main","run_attempt":1,"status":"completed","conclusion":"success"}\n' "${url##*/}" "$FAKE_TF_HEAD" "$CONSUMER_CONTRACT_WORKFLOW_PATH"
        ;;
      *"/actions/runs/100/artifacts?per_page=100")
        printf '{"total_count":1,"artifacts":[{"id":3100,"name":"leaf-platform-staging-consumer-contract-run-100-attempt-1","expired":false,"digest":"sha256:%s","workflow_run":{"id":100,"head_sha":"%s","head_branch":"main"}}]}\n' "$FAKE_NEW_CONTRACT_DIGEST" "$FAKE_TF_HEAD"
        ;;
      *"/actions/artifacts/3100/zip") cat "$FAKE_NEW_CONTRACT_ZIP"
        ;;
      *"/actions/runs/2000/artifacts?per_page=100")
        printf '{"total_count":1,"artifacts":[{"id":3000,"name":"staging-surface-result-%s-1-web","expired":false}]}\n' "$FAKE_RELEASE_SOURCE"
        ;;
      *"/actions/runs/2001/artifacts?per_page=100")
        printf '{"total_count":1,"artifacts":[{"id":3001,"name":"staging-surface-result-%s-1-app","expired":false}]}\n' "$FAKE_RELEASE_SOURCE"
        ;;
      *"/actions/artifacts/3000/zip") cat "$FAKE_WEB_RESULT_ZIP" ;;
      *"/actions/artifacts/3001/zip") cat "$FAKE_APP_RESULT_ZIP" ;;
      *"/compare/$FAKE_BUILD_SHA..."*)
        if [ "$FAKE_ANCESTRY" = "unreadable" ]; then exit 4; fi
        printf '%s\n' "$FAKE_ANCESTRY"
        ;;
      *"/compare/"*)      printf '%s\n' "$FAKE_RELATION" ;;
      *"/jobs"*)          printf '%s\n' "${FAKE_JOBS:-1}" ;;
      # No receipt or classifier endpoints (2026-09-02): the moved-tip arm
      # after dispatch polls nothing, so a read of either here is a
      # regression and fails the rehearsal loudly below instead of being
      # served.
      *) echo "fake gh: unhandled api ${args[1]}" >&2; exit 9 ;;
    esac
    ;;
  run)
    case "${args[1]}" in
      list)
        # The live-tag read is the only one asking for `conclusion`.
        if [[ "$joined" == *"conclusion"* ]]; then
          if [ "${FAKE_HISTORY_FAILS:-0}" = "1" ]; then exit 4; fi
          printf '%s\n' "$FAKE_HISTORY"
        elif [[ "$joined" == *"displayTitle"* ]]; then
          printf '%s\n' "$FAKE_PENDING"
        else
          printf '%s\n' '[{"databaseId":1000}]'
        fi
        ;;
      view)
        if [ "$(cat "$FAKE_EVICT_FILE")" = "1" ]; then
          printf '0' > "$FAKE_EVICT_FILE"
          printf '%s\n' "completed cancelled"
        else
          printf '%s\n' "completed success"
        fi
        ;;
      *) echo "fake gh: unhandled run ${args[1]}" >&2; exit 9 ;;
    esac
    ;;
  workflow) printf '%s\n' "$joined" >> "$DISPATCH_LOG" ;;
  *) echo "fake gh: unhandled ${args[0]}" >&2; exit 9 ;;
esac
'''


def _rehearse_relay_dispatch(*, image_tag="prod-9999999", web_title, app_title,
                             relation="ahead", main_sha="deadbee",
                             history_fails=False, tip_ok_reads=99, v3=False,
                             ancestry=None, evict=False,
                             contract_ids="99 99 99", changed_consumer=False):
    """Execute the relay's ACTUAL dispatch script (extracted from the parsed
    YAML, never re-typed here) against a fake `gh`. Legacy rehearsals return
    (returncode, stdout, [(service, image_tag)] in dispatch order). A v3
    rehearsal also returns its parsed convergence receipt.

    The static pins prove the script SAYS the right thing. This proves it DOES
    it: which services it deploys, in which order, onto which tag.
    """
    bash = shutil.which("bash")
    jq = shutil.which("jq")
    assert bash and jq, "the relay dispatch rehearsal needs bash and jq on PATH"

    relay = _strict_yaml(
        (WORKFLOW.parent / "dispatch-staging-deploys.yml").read_text(
            encoding="utf-8"))

    history = [
        {"databaseId": rid, "displayTitle": title, "conclusion": "success"}
        for rid, title in ((10, web_title), (11, app_title))
        if title
    ]
    build_sha = "d" * 40 if v3 else "deadbee"
    if v3 and main_sha == "deadbee":
        main_sha = build_sha
    pending = [
        {"databaseId": 2000 + i,
         "displayTitle": (
             f"Deploy leaf-platform staging {svc} ({build_sha}-1-{svc})"
             if v3
             else f"Deploy leaf-platform staging {svc} ({image_tag})"
         )}
        for i, svc in enumerate(("web", "app"))
    ]

    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        bindir = tmp / "bin"
        bindir.mkdir()
        (bindir / "gh").write_text(_FAKE_GH, encoding="utf-8")
        (bindir / "gh").chmod(0o755)
        (bindir / "sleep").write_text(
            "#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        (bindir / "sleep").chmod(0o755)

        log = tmp / "dispatches.log"
        log.write_text("", encoding="utf-8")
        tip_file = tmp / "tip"
        tip_file.write_text(str(tip_ok_reads), encoding="utf-8")
        evict_file = tmp / "evict"
        evict_file.write_text("1" if evict else "0", encoding="utf-8")
        contract_read_file = tmp / "contract-reads"
        contract_read_file.write_text("0", encoding="utf-8")
        receipt = None
        web_result_zip = tmp / "web-result.zip"
        app_result_zip = tmp / "app-result.zip"
        if v3:
            bound_contract = {
                "consumer": {"deploy_workflow_blob": "b" * 40},
                "producer": {"workflow_blob": "c" * 40},
            }
            newer_contract = {
                "consumer": dict(bound_contract["consumer"]),
                "producer": {
                    "repository": "LEAF-Solar-Design/leaf-automation-aws-terraform",
                    "workflow_path": ".github/workflows/publish-leaf-platform-staging-consumer-contract.yml",
                    "workflow_blob": "c" * 40,
                    "run_id": 100,
                    "run_attempt": 1,
                    "event": "push",
                    "branch": "main",
                    "head_sha": "a" * 40,
                    "head_tree": "e" * 40,
                },
            }
            if changed_consumer:
                newer_contract["consumer"]["deploy_workflow_blob"] = "f" * 40
            newer_contract["payload_sha256"] = hashlib.sha256(
                _canonical_json(newer_contract)
            ).hexdigest()
            newer_contract_zip = tmp / "newer-contract.zip"
            with zipfile.ZipFile(newer_contract_zip, "w") as archive:
                archive.writestr("consumer-contract.json", _canonical_json(newer_contract))
            digests = {
                "web": "sha256:" + "1" * 64,
                "app": "sha256:" + "2" * 64,
            }
            supply = {
                "schema": "leaf.staging-supply-set.v3",
                "source_revision": build_sha,
                "services": {
                    service: {
                        "immutable_lookup_tag": (
                            "surface-v1-" + digest.removeprefix("sha256:")
                        ),
                        "image_digest": digest,
                    }
                    for service, digest in digests.items()
                },
            }
            (tmp / "staging-supply-set.json").write_text(
                json.dumps(supply), encoding="utf-8")
            for service, artifact, digest in (
                ("web", web_result_zip, digests["web"]),
                ("app", app_result_zip, digests["app"]),
            ):
                surface_result = {
                    "aws_mutation_count": 1,
                    "candidate_image_digest": digest,
                    "convergence_id": f"{build_sha}-1-{service}",
                    "outcome": "deployed",
                    "release_source_revision": build_sha,
                    "schema": "leaf.staging-surface-result.v1",
                    "service": service,
                    "surface_receipt_sha256": "c" * 64,
                    "terminal_image_digest": digest,
                    "terraform_workflow_blob": "b" * 40,
                }
                with zipfile.ZipFile(artifact, "w") as archive:
                    archive.writestr(
                        "surface-result.json", json.dumps(surface_result))
        script = tmp / "dispatch.sh"
        script.write_text(
            _relay_deploy_step(relay["jobs"]["dispatch"])["run"],
            encoding="utf-8")

        env = dict(os.environ)
        env.update(
            PATH=f"{bindir}{os.pathsep}{env['PATH']}",
            INFRA_REPO="LEAF-Solar-Design/leaf-automation-aws-terraform",
            DEPLOY_WORKFLOW="deploy-leaf-platform-staging.yml",
            GITHUB_REPOSITORY="LEAF-Solar-Design/leaf-web-demo",
            BUILD_HEAD_SHA=build_sha,
            # Job-level env in the real workflow; the receipt payload and the
            # publish step name are both keyed on the build attempt, and the
            # `converged=true` line writes to GITHUB_OUTPUT. Unset, `set -u`
            # would abort the script the moment the loop completes.
            BUILD_RUN_ATTEMPT="1",
            GITHUB_RUN_ID="424242",
            GITHUB_OUTPUT=str(tmp / "github_output"),
            IMAGE_TAG=image_tag,
            GH_TOKEN="fake-pat",
            HOME_TOKEN="fake-token",
            FAKE_MAIN_SHA=main_sha,
            FAKE_BUILD_SHA=build_sha,
            FAKE_ANCESTRY=ancestry if ancestry is not None else f"ahead 0 {build_sha}",
            FAKE_EVICT_FILE=str(evict_file),
            FAKE_JOBS="0" if evict else "1",
            FAKE_TIP_FILE=str(tip_file),
            FAKE_RELATION=relation,
            FAKE_HISTORY=json.dumps(history),
            FAKE_HISTORY_FAILS="1" if history_fails else "0",
            FAKE_PENDING=json.dumps(pending),
            DISPATCH_LOG=str(log),
        )
        if v3:
            env.update(
                FAKE_V3="1",
                FAKE_TF_HEAD="a" * 40,
                FAKE_CONTRACT_IDS=contract_ids,
                FAKE_CONTRACT_READ_FILE=str(contract_read_file),
                FAKE_NEW_CONTRACT_ZIP=str(newer_contract_zip),
                FAKE_NEW_CONTRACT_DIGEST=hashlib.sha256(
                    newer_contract_zip.read_bytes()).hexdigest(),
                FAKE_RELEASE_SOURCE=build_sha,
                FAKE_WEB_RESULT_ZIP=str(web_result_zip),
                FAKE_APP_RESULT_ZIP=str(app_result_zip),
                SUPPLY_SCHEMA="leaf.staging-supply-set.v3",
                SUPPLY_SHA256="f" * 64,
                SUPPLY_ARTIFACT_ID="7",
                SUPPLY_ARTIFACT_NAME=(
                    f"staging-supply-set-{build_sha}-attempt-1"),
                SUPPLY_EVIDENCE_B64="ZXZpZGVuY2U",
                RELEASE_SOURCE=build_sha,
                RELEASE_ATTEMPT="1",
                DIGEST_AWARE_CONVERGENCE_ENABLED="true",
                CONSUMER_CONTRACT_B64=base64.urlsafe_b64encode(
                    _canonical_json({"contract": bound_contract})
                ).rstrip(b"=").decode("ascii"),
                TF_CONTRACT_HEAD="a" * 40,
                TF_CONSUMER_BLOB="b" * 40,
                TF_CONTRACT_RUN_ID="99",
                CONSUMER_CONTRACT_WORKFLOW=(
                    "publish-leaf-platform-staging-consumer-contract.yml"),
                CONSUMER_CONTRACT_WORKFLOW_PATH=(
                    ".github/workflows/"
                    "publish-leaf-platform-staging-consumer-contract.yml"),
            )
        # cwd=tmp so the relay's own file writes (the staging-converged.json
        # receipt payload, surface-results/) land in the throwaway dir
        # rather than leaking into wherever pytest was invoked.
        proc = subprocess.run(
            [bash, str(script)], env=env, text=True, capture_output=True,
            cwd=str(tmp))

        deployed = []
        for line in log.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            parts = line.split()
            svc = next(p for p in parts if p.startswith("service="))
            tag = next(p for p in parts if p.startswith("image_tag="))
            deployed.append((svc.split("=", 1)[1], tag.split("=", 1)[1]))
        receipt_path = tmp / "staging-converged.json"
        if receipt_path.exists():
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        if v3:
            return proc.returncode, proc.stdout + proc.stderr, deployed, receipt
        return proc.returncode, proc.stdout, deployed


WEB_OLD = "Deploy leaf-platform staging web (prod-1111111)"
WEB_NEW = "Deploy leaf-platform staging web (prod-2222222)"
APP_OLD = "Deploy leaf-platform staging app (prod-1111111)"
APP_NEW = "Deploy leaf-platform staging app (prod-2222222)"
TAG = "prod-9999999"

# THE NAMES PRODUCTION ACTUALLY USES. The fixtures above are the LEGACY
# `prod-<sha>` run names. The v3 digest-aware path names its runs
# `<sha>-<attempt>-<service>` (see CONVERGENCE_ID at the dispatch site), and
# every leaf-platform staging deploy run on 2026-08-24 carried that name. The
# ordering read matched `^prod-` only, so it silently stopped deciding the
# moment v3 went live while these legacy fixtures kept it green -- a test that
# modelled a grammar production had left behind. Both grammars are exercised.
SHA_OLD = "1" * 40
SHA_NEW = "2" * 40
WEB_NEW_V3 = f"Deploy leaf-platform staging web ({SHA_NEW}-1-web)"
APP_OLD_V3 = f"Deploy leaf-platform staging app ({SHA_OLD}-1-app)"
WEB_OLD_V3 = f"Deploy leaf-platform staging web ({SHA_OLD}-1-web)"
APP_NEW_V3 = f"Deploy leaf-platform staging app ({SHA_NEW}-2-app)"


def test_staging_relay_orders_the_starved_service_first() -> None:
    """The abandoned service takes the first slot, and ONLY the order moves.

    THE BUG: `for SERVICE in web app` was hardcoded, so web won every race.
    A relay superseded mid-release always dies before its SECOND service, so
    at any merge rate faster than one full release app never advanced while
    web advanced every time. Observed 2026-08-07: three consecutive relays
    produced web deploys with no app deploy between them, and staging ran a
    whole release split for over two hours.

    Every case below runs the real extracted dispatch script and asserts on
    the commands it actually issued.
    """
    # app trails web -> app goes FIRST, and still onto THIS relay's tag.
    rc, out, deployed = _rehearse_relay_dispatch(
        web_title=WEB_NEW, app_title=APP_OLD, relation="behind")
    assert rc == 0
    assert deployed == [("app", TAG), ("web", TAG)], deployed
    assert "trails web" in out

    # web trails app -> the default order already puts web first.
    rc, _, deployed = _rehearse_relay_dispatch(
        web_title=WEB_OLD, app_title=APP_NEW, relation="ahead")
    assert deployed == [("web", TAG), ("app", TAG)], deployed

    # Level pegging -> unchanged behaviour, no compare needed.
    rc, _, deployed = _rehearse_relay_dispatch(
        web_title=WEB_NEW, app_title=APP_NEW)
    assert deployed == [("web", TAG), ("app", TAG)], deployed

    # THE SAME THREE CASES IN THE GRAMMAR PRODUCTION ACTUALLY USES. A reader
    # that understands only `prod-<sha>` returns nothing for these, the guard
    # never fires, and the order silently reverts to the fixed `web app` this
    # read exists to remove. That is not hypothetical: it was the live state of
    # staging all of 2026-08-24, with these very assertions green above it.
    rc, out, deployed = _rehearse_relay_dispatch(
        web_title=WEB_NEW_V3, app_title=APP_OLD_V3, relation="behind")
    assert rc == 0
    assert deployed == [("app", TAG), ("web", TAG)], (
        "a v3-named deploy history must still let app take the first slot; "
        f"got {deployed}")
    assert "trails web" in out, (
        "the ordering read must ANNOUNCE that it decided, so a silent revert "
        "to the fixed order is visible in the relay log")

    rc, _, deployed = _rehearse_relay_dispatch(
        web_title=WEB_OLD_V3, app_title=APP_NEW_V3, relation="ahead")
    assert deployed == [("web", TAG), ("app", TAG)], deployed

    rc, _, deployed = _rehearse_relay_dispatch(
        web_title=WEB_NEW_V3, app_title=APP_NEW_V3)
    assert deployed == [("web", TAG), ("app", TAG)], deployed

    # Mixed grammars, which is what an operator dispatch between two relay
    # deploys actually produces: one service on a v3 convergence id, the other
    # on the legacy alias. Both must still be readable.
    rc, out, deployed = _rehearse_relay_dispatch(
        web_title=WEB_NEW_V3,
        app_title=f"Deploy leaf-platform staging app (sha-{SHA_OLD})",
        relation="behind")
    assert deployed == [("app", TAG), ("web", TAG)], deployed

    # THE READ IS BEST EFFORT AND MAY ONLY REORDER. Every degraded input still
    # deploys BOTH services onto the manifest's tag; none may drop a service,
    # change the tag, or fail the release.
    for name, kwargs in (
        ("history query fails outright", dict(
            web_title=WEB_NEW, app_title=APP_OLD, history_fails=True)),
        ("compare unavailable", dict(
            web_title=WEB_NEW, app_title=APP_OLD, relation="")),
        ("tags unrelated", dict(
            web_title=WEB_NEW, app_title=APP_OLD, relation="diverged")),
        ("a recovery deploy names no immutable tag", dict(
            web_title="Deploy leaf-platform staging web (live baseline)",
            app_title=APP_OLD, relation="behind")),
        ("no successful deploy on record for a service", dict(
            web_title=WEB_NEW, app_title="", relation="behind")),
    ):
        rc, _, deployed = _rehearse_relay_dispatch(**kwargs)
        assert rc == 0, f"{name} must not fail the release, got rc={rc}"
        assert deployed == [("web", TAG), ("app", TAG)], (
            f"{name} must fall back to both services in the fixed order, "
            f"got {deployed}")

    # ORDERING NO LONGER DECIDES WHO GETS SKIPPED, because nothing is skipped
    # for want of a dispatch.
    #
    # This case used to assert the opposite, and asserting it was right at the
    # time: under the serial design only the FIRST service was dispatched
    # unconditionally, the second sat behind another tip re-check, and a single
    # tip movement therefore cost the second service its dispatch outright.
    # sol-critic RED round 2 on PR #506 forced that cost to be named rather
    # than denied.
    #
    # On 2026-08-24 that cost stopped being acceptable: the read that was meant
    # to spread it across both services had been dead since v3 naming went live
    # (see the v3 grammar cases below), so it fell on app every single time.
    # Five consecutive relays between 16:05Z and 16:38Z landed a web deploy and
    # dispatched no app deploy at all, and staging ran split across two source
    # commits for hours. The dispatch phase now takes ONE tip read and issues
    # BOTH dispatches under it, so a tip that moves after that read no longer
    # strands the second leg.
    rc, out, deployed = _rehearse_relay_dispatch(
        web_title=WEB_NEW, app_title=APP_OLD, relation="behind",
        tip_ok_reads=1)
    assert rc == 0
    assert deployed == [("app", TAG), ("web", TAG)], (
        "one tip read covers both legs, so a tip that moves after it must not "
        f"strand the second service; got {deployed}")

    # Main already advanced to a descendant before the single dispatch read.
    rc, out, deployed = _rehearse_relay_dispatch(
        web_title=WEB_NEW, app_title=APP_OLD, relation="behind",
        main_sha="0ther")
    assert (rc, deployed) == (0, [("app", TAG), ("web", TAG)])
    assert "forward guard orders relays" in out

    # Readable non-ancestors stand down cleanly before any dispatch.
    for ancestry in ("diverged 1 abcdef0", "behind 1 abcdef0",
                     "identical 0 abcdef0", "ahead 1 deadbee", "ahead 0 abcdef0"):
        rc, out, deployed = _rehearse_relay_dispatch(
            web_title=WEB_NEW, app_title=APP_OLD, main_sha="0ther",
            ancestry=ancestry)
        assert (rc, deployed) == (0, []), (ancestry, out, deployed)
        assert "not on main's history" in out and "standing down" in out

    # Unreadable and malformed compares fail RED rather than skip or deploy.
    for ancestry in ("unreadable", "", "ahead 0 deadbee extra",
                     "ahead nope deadbee", "ahead 0 null"):
        rc, out, deployed = _rehearse_relay_dispatch(
            web_title=WEB_NEW, app_title=APP_OLD, main_sha="0ther",
            ancestry=ancestry)
        assert (rc, deployed) == (1, []), (ancestry, out, deployed)
        assert "Unreadable ancestry compare" in out

    # Eviction retries accept descendant main; removal after dispatch is RED.
    rc, out, deployed = _rehearse_relay_dispatch(
        web_title=WEB_NEW, app_title=APP_OLD, tip_ok_reads=1, evict=True)
    assert (rc, deployed) == (
        0, [("web", TAG), ("app", TAG), ("web", TAG)]), (out, deployed)
    for ancestry, message in (
        ("diverged 1 abcdef0", "STAGING IS SPLIT AND UNCONVERGED"),
        ("unreadable", "Unreadable ancestry compare"),
    ):
        rc, out, deployed = _rehearse_relay_dispatch(
            web_title=WEB_NEW, app_title=APP_OLD, tip_ok_reads=1, evict=True,
            ancestry=ancestry)
        assert (rc, deployed) == (1, [("web", TAG), ("app", TAG)])
        assert message in out

    print("staging relay need-first ordering rehearsal: PASS")


def test_v3_relay_publishes_frozen_receipt_after_main_advances() -> None:
    """A settled immutable relay is not invalidated by later main movement.

    The fake main endpoint returns the frozen build on its first read and a
    different tip on every later read. Both v3 child runs then return exact
    terminal surface artifacts. Any post-settlement tip gate therefore turns
    this rehearsal red before the receipt can exist.
    """
    rc, out, deployed, receipt = _rehearse_relay_dispatch(
        web_title="",
        app_title="",
        tip_ok_reads=1,
        v3=True,
    )
    assert rc == 0, out
    assert deployed == [
        ("web", "surface-v1-" + "1" * 64),
        ("app", "surface-v1-" + "2" * 64),
    ], (out, deployed)
    assert receipt is not None, out
    assert receipt["schema"] == "leaf.staging-converged.v2"
    assert receipt["release_source_revision"] == "d" * 40
    assert receipt["automatic_surfaces"] == ["web", "app"]
    assert set(receipt["surface_results"]) == {"web", "app"}
    assert all(
        result["outcome"] == "deployed"
        for result in receipt["surface_results"].values()
    )
    assert out.count("Dispatched ") == 2, out


def test_v3_relay_contract_listing_survives_stale_pages() -> None:
    for ids in ("98 99 97", "98 97 98"):
        rc, out, deployed, receipt = _rehearse_relay_dispatch(
            web_title="", app_title="", v3=True, contract_ids=ids,
        )
        assert rc == 0, out
        assert len(deployed) == 2 and receipt is not None, out
        assert "stale" in out, out
        assert "newer byte-equivalent" not in out, out
        if ids == "98 97 98":
            assert "the bound contract stands" in out, out


def test_v3_relay_contract_listing_checks_genuinely_newer_run() -> None:
    for changed in (False, True):
        rc, out, deployed, receipt = _rehearse_relay_dispatch(
            web_title="", app_title="", v3=True,
            contract_ids="98 100 99", changed_consumer=changed,
        )
        if changed:
            assert rc != 0, out
            assert "consumer semantics changed" in out, out
            assert deployed == [] and receipt is None, out
        else:
            assert rc == 0, out
            assert "Accepted one newer byte-equivalent protected consumer contract." in out
            assert len(deployed) == 2 and receipt is not None, out


def test_v3_relay_contract_listing_fails_closed_when_empty() -> None:
    rc, out, deployed, receipt = _rehearse_relay_dispatch(
        web_title="", app_title="", v3=True,
        contract_ids="empty empty empty",
    )
    assert rc != 0, out
    assert "The latest provider-associated Terraform consumer contract is unavailable." in out
    assert deployed == [] and receipt is None, out


def test_settled_relay_receipt_survives_a_new_consumer_contract() -> None:
    """Reproduce relay 33949224748's late veto after both children succeeded."""
    relay = _strict_yaml(
        (WORKFLOW.parent / "dispatch-staging-deploys.yml").read_text(encoding="utf-8")
    )
    shipped = _relay_deploy_step(relay["jobs"]["dispatch"])["run"]
    settled = shipped[shipped.index("# EVERY service landed"):]
    bash = shutil.which("bash")
    assert bash and shutil.which("jq")
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        (tmp / "surface-results").mkdir()
        source = "d" * 40
        for service in ("web", "app"):
            result = {
                "schema": "leaf.staging-surface-result.v1",
                "service": service,
                "release_source_revision": source,
                "convergence_id": f"{source}-1-{service}",
                "candidate_image_digest": "sha256:" + "a" * 64,
                "terminal_image_digest": "sha256:" + "a" * 64,
                "terraform_workflow_blob": "b" * 40,
                "surface_receipt_sha256": "c" * 64,
                "outcome": "deployed",
                "aws_mutation_count": 1,
            }
            (tmp / "surface-results" / f"{service}.json").write_text(
                json.dumps(result), encoding="utf-8")
        (tmp / "staging-supply-set.json").write_text(
            json.dumps({"schema": "leaf.staging-supply-set.v3", "source_revision": source}),
            encoding="utf-8")
        script = tmp / "receipt.sh"
        script.write_text(
            "set -euo pipefail\n"
            "require_contract_still_latest() {\n"
            "  echo 'newer Terraform consumer contract refused: consumer semantics changed' >&2\n"
            "  return 1\n}\n" + settled,
            encoding="utf-8")
        env = dict(os.environ, SUPPLY_SCHEMA="leaf.staging-supply-set.v3",
                   BUILD_HEAD_SHA=source, BUILD_RUN_ATTEMPT="1",
                   GITHUB_RUN_ID="424242", SUPPLY_SHA256="f" * 64,
                   GITHUB_OUTPUT=str(tmp / "github_output"))
        process = subprocess.run([bash, str(script)], cwd=tmp, env=env,
                                 text=True, capture_output=True)
        assert process.returncode == 0, process.stdout + process.stderr
        receipt = json.loads((tmp / "staging-converged.json").read_text())
        assert receipt["release_source_revision"] == source
        assert receipt["schema"] == "leaf.staging-converged.v2"
        assert set(receipt["surface_results"]) == {"web", "app"}
        assert (tmp / "github_output").read_text().strip() == "converged=true"
        assert "consumer semantics changed" not in process.stderr
    # The provider binding still gates dispatch, not completed evidence.
    assert sum(line.strip() == "require_contract_still_latest"
               for line in _executable_bash(shipped).splitlines()) == 1




_MANIFEST_FAKE_GH = r"""#!/usr/bin/env bash
# Fake `gh` for the relay MANIFEST reconcile rehearsal. Answers the reads the
# docs-only reconcile makes, from the scenario in the environment, so the
# assertion is on the tag the reconcile ACTUALLY resolves, not on its text.
set -uo pipefail
args=("$@")
url="${args[1]:-}"
case "${args[0]}" in
  api)
    case "$url" in
      *"/actions/runs?branch=main"*)
        # Newest-first successful main build run scan. Rows are already in
        # "id sha attempt" shape; the real --jq reduces to the same.
        printf '%s\n' "$FAKE_ROWS"
        ;;
      *"/compare/"*)
        rest="${url#*/compare/}"
        base="${rest%%...*}"
        if printf '%s' "$FAKE_COMPARE_FAILS" | jq -e --arg s "$base" 'index($s) != null' >/dev/null; then
          echo "fake gh: simulated compare failure for $base" >&2
          exit 4
        fi
        printf '%s\n' "$(printf '%s' "$FAKE_RELATIONS" | jq -r --arg s "$base" '.[$s] // "diverged"')"
        ;;
      *"/artifacts/"*"/zip")
        # The listing call made the exact one-file provider archive.
        cat .pending_supply_set.zip
        ;;
      *"/artifacts?per_page=100")
        rest="${url#*/actions/runs/}"
        run_id="${rest%%/*}"
        rm -f .pending_supply_set.json .pending_supply_set.zip
        # The build run answers the docs-noop marker UNLESS the scenario gave
        # it a supply set of its own, which is the ORDINARY (non-docs-only)
        # path. Every scenario that predates this branch names build-run
        # artifacts nowhere in FAKE_SUPPLY_SETS, so their answer is unchanged.
        if [ "$run_id" = "$BUILD_RUN_ID" ] \
          && ! printf '%s' "$FAKE_SUPPLY_SETS" | jq -e --arg id "$run_id" 'has($id)' >/dev/null; then
          printf '%s\n' '{"total_count":1,"artifacts":[{"name":"docs-noop-'"$BUILD_HEAD_SHA"'-attempt-'"$BUILD_RUN_ATTEMPT"'","id":1,"expired":false}]}'
        else
          entry=$(printf '%s' "$FAKE_SUPPLY_SETS" | jq -c --arg id "$run_id" '.[$id] // empty')
          marker=$(printf '%s' "$FAKE_MARKERS" | jq -c --arg id "$run_id" '.[$id] // empty')
          if [ -n "$entry" ]; then
            sha=$(printf '%s' "$entry" | jq -r '.sha')
            att=$(printf '%s' "$entry" | jq -r '.attempt')
            tag=$(printf '%s' "$entry" | jq -r '.tag')
            rev=$(printf '%s' "$entry" | jq -r '.rev // .sha')
            tree=$(printf '%s:tree' "$rev" | sha1sum | awk '{print $1}')
            digest="sha256:$(printf '%064d' 0 | tr '0' 'a')"
            jq -n --arg rev "$rev" --arg tree "$tree" --arg tag "$tag" \
              --arg digest "$digest" --argjson run "$run_id" \
              '{schema:"leaf.staging-supply-set.v2",source_revision:$rev,
                source_tree:$tree,build_tag:$tag,
                speculative:{built_from_revision:$rev,pr_number:1,workflow_run_id:$run},
                services:{
                  app:{repository:"leaf-platform-app",image_digest:$digest,source_revision:$rev},
                  broker:{repository:"leaf-platform-broker",image_digest:$digest,source_revision:$rev},
                  "canonical-worker":{repository:"leaf-platform-canonical-worker",image_digest:$digest,source_revision:$rev,
                    provenance:{application_source_revision:$rev,solver_source_revision:$rev,
                      solver_source_sha256:"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}},
                  harness:{repository:"leaf-platform-harness",image_digest:$digest,source_revision:$rev},
                  web:{repository:"leaf-platform-web",image_digest:$digest,source_revision:$rev,
                    artifact_sha256:"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}
                }}' \
              > .pending_supply_set.json
            python -c 'import zipfile; z=zipfile.ZipFile(".pending_supply_set.zip","w",zipfile.ZIP_DEFLATED); z.write(".pending_supply_set.json","staging-supply-set.json"); z.close()'
            archive_digest=$(sha256sum .pending_supply_set.zip | awk '{print $1}')
            printf '%s\n' '{"total_count":1,"artifacts":[{"name":"staging-supply-set-'"$sha"'-attempt-'"$att"'","id":'"$run_id"',"expired":false,"digest":"sha256:'"$archive_digest"'","workflow_run":{"id":'"$run_id"',"head_sha":"'"$sha"'"}}]}'
          elif [ -n "$marker" ]; then
            msha=$(printf '%s' "$marker" | jq -r '.sha')
            matt=$(printf '%s' "$marker" | jq -r '.attempt')
            printf '%s\n' '{"total_count":1,"artifacts":[{"name":"docs-noop-'"$msha"'-attempt-'"$matt"'","id":1,"expired":false}]}'
          else
            printf '%s\n' '{"total_count":0,"artifacts":[]}'
          fi
        fi
        ;;
      *"/actions/runs/"*)
        run_id="${url##*/actions/runs/}"
        entry=$(printf '%s' "$FAKE_SUPPLY_SETS" | jq -c --arg id "$run_id" '.[$id] // empty')
        [ -n "$entry" ] || { echo "fake gh: no producer run $run_id" >&2; exit 9; }
        sha=$(printf '%s' "$entry" | jq -r '.sha')
        att=$(printf '%s' "$entry" | jq -r '.attempt')
        jq -n --argjson id "$run_id" --argjson att "$att" --arg sha "$sha" \
          '{id:$id,run_attempt:$att,event:"push",head_sha:$sha,
            path:".github/workflows/build-platform-images.yml",status:"completed",
            conclusion:"success",head_branch:"main",
            repository:{full_name:"LEAF-Solar-Design/leaf-web-demo"},
            head_repository:{full_name:"LEAF-Solar-Design/leaf-web-demo"}}'
        ;;
      *"/git/commits/"*)
        source="${url##*/git/commits/}"
        tree=$(printf '%s:tree' "$source" | sha1sum | awk '{print $1}')
        jq -n --arg source "$source" --arg tree "$tree" \
          '{sha:$source,tree:{sha:$tree}}'
        ;;
      *) echo "fake gh: unhandled api $url" >&2; exit 9 ;;
    esac
    ;;
  *) echo "fake gh: unhandled ${args[0]}" >&2; exit 9 ;;
esac
"""


def _rehearse_relay_manifest(*, rows, supply_sets, relations, markers=None,
                             compare_fails=None,
                             build_run_id="100", build_head_sha="docshead",
                             build_attempt="1"):
    """Execute the relay's ACTUAL manifest script (extracted from the parsed
    YAML) against a fake gh, and return (returncode, combined_output,
    {output-key: value}) parsed from the step's GITHUB_OUTPUT.
    """
    bash = shutil.which("bash")
    jq = shutil.which("jq")
    assert bash and jq, "the manifest reconcile rehearsal needs bash and jq on PATH"

    # The production envelope refuses symbolic or shortened source identities.
    # Keep the human-readable scenario labels at each call site, then map them
    # to deterministic full SHA-40 values before the real script sees them.
    sha_map = {}
    for entry in supply_sets.values():
        label = entry.get("rev", entry["sha"])
        suffix = entry["tag"].removeprefix("prod-")
        if re.fullmatch(r"[0-9a-f]{7,40}", suffix):
            sha_map[label] = suffix + hashlib.sha1(
                label.encode("utf-8")
            ).hexdigest()[len(suffix):]
            if "rev" not in entry:
                sha_map[entry["sha"]] = sha_map[label]

    def full_sha(value: str) -> str:
        if re.fullmatch(r"[0-9a-f]{40}", value):
            return value
        return sha_map.get(value, hashlib.sha1(value.encode("utf-8")).hexdigest())

    normalized_rows = []
    for row in rows:
        run_id, sha, attempt = row.split()
        normalized_rows.append(f"{run_id} {full_sha(sha)} {attempt}")
    normalized_supply_sets = json.loads(json.dumps(supply_sets))
    for entry in normalized_supply_sets.values():
        entry["sha"] = full_sha(entry["sha"])
        if "rev" in entry:
            entry["rev"] = full_sha(entry["rev"])
    normalized_relations = {
        full_sha(sha): relation for sha, relation in relations.items()
    }
    normalized_markers = json.loads(json.dumps(markers or {}))
    for entry in normalized_markers.values():
        entry["sha"] = full_sha(entry["sha"])
    normalized_compare_fails = [full_sha(sha) for sha in (compare_fails or [])]
    build_head_sha = full_sha(build_head_sha)

    relay = _strict_yaml(
        (WORKFLOW.parent / "dispatch-staging-deploys.yml").read_text(
            encoding="utf-8"))
    manifest = next(s for s in relay["jobs"]["dispatch"]["steps"]
                    if s.get("id") == "manifest")

    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        bindir = tmp / "bin"
        bindir.mkdir()
        (bindir / "gh").write_text(_MANIFEST_FAKE_GH, encoding="utf-8", newline="\n")
        (bindir / "gh").chmod(0o755)
        (bindir / "aws").write_text(
            "#!/usr/bin/env bash\nexit 1\n", encoding="utf-8", newline="\n"
        )
        (bindir / "aws").chmod(0o755)
        out = tmp / "github_output"
        out.write_text("", encoding="utf-8")
        script = tmp / "manifest.sh"
        script.write_text(manifest["run"], encoding="utf-8", newline="\n")

        env = dict(os.environ)
        env.update(
            PATH=f"{bindir}{os.pathsep}{env['PATH']}",
            GITHUB_REPOSITORY="LEAF-Solar-Design/leaf-web-demo",
            GITHUB_RUN_ID="500",
            GITHUB_RUN_ATTEMPT="1",
            INFRA_REPO="LEAF-Solar-Design/leaf-automation-aws-terraform",
            DEPLOY_WORKFLOW="deploy-leaf-platform-staging.yml",
            MQ_TRANSPORT_BUCKET="fake-transport",
            MQ_TRANSPORT_PREFIX="mq/leaf-web-demo/",
            BUILD_RUN_ID=build_run_id,
            BUILD_HEAD_SHA=build_head_sha,
            BUILD_RUN_ATTEMPT=build_attempt,
            GH_TOKEN="fake-token",
            GITHUB_OUTPUT=str(out),
            FAKE_ROWS="\n".join(normalized_rows),
            FAKE_SUPPLY_SETS=json.dumps(normalized_supply_sets),
            FAKE_RELATIONS=json.dumps(normalized_relations),
            FAKE_MARKERS=json.dumps(normalized_markers),
            FAKE_COMPARE_FAILS=json.dumps(normalized_compare_fails),
        )
        proc = subprocess.run(
            [bash, str(script)], env=env, text=True, capture_output=True,
            cwd=str(tmp))
        outputs = {}
        for line in out.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                outputs[key] = value
        return proc.returncode, proc.stdout + proc.stderr, outputs


def test_staging_relay_reconciles_a_docs_only_build() -> None:
    """A docs-only merge converges staging instead of stranding a split.

    Runs the extracted manifest script against a fake gh: the docs-only build
    published a marker and no supply set, so the reconcile scans main's
    successful build runs newest-first and takes the newest tag whose commit is
    an ANCESTOR of the tip (or IS the tip -- a same-head sibling build), setting
    deploy=true onto it. Then feeds that tag to the real dispatch script and
    asserts BOTH staging services deploy onto it -- the split-closing behaviour
    end to end. This is the DOES half of the static pins in the invariants test.
    """
    # Rows newest-first: 100 is the docs-only build itself (skipped), 98 carries
    # the newest tag whose commit IS an ancestor of the tip (must win). No newer
    # non-ancestor sits above it, so the reconcile lands on 98.
    rows = ["100 docshead 1", "98 ancestor 1"]
    supply = {"98": {"sha": "ancestor", "attempt": "1", "tag": "prod-abc1234"}}
    relations = {"ancestor": "ahead"}

    rc, out, outputs = _rehearse_relay_manifest(
        rows=rows, supply_sets=supply, relations=relations)
    assert rc == 0, out
    assert outputs.get("deploy") == "true", (out, outputs)
    assert outputs.get("image_tag") == "prod-abc1234", (out, outputs)

    # END TO END: hand the resolved tag to the REAL dispatch script; both
    # services land on it through the single watched dispatch site.
    rc2, out2, deployed = _rehearse_relay_dispatch(
        image_tag="prod-abc1234", web_title=None, app_title=None,
        relation="ahead")
    assert rc2 == 0, out2
    assert deployed == [("web", "prod-abc1234"), ("app", "prod-abc1234")], deployed

    # IDENTICAL IS USED, NOT SKIPPED (sol-critic RED round 4 on PR #519). Because
    # docs-only-ness is decided per-PUSH (the build gate diffs github.event.before
    # against the head), a SIBLING push can reach the tip's SAME head sha from a
    # different base, build real images, and publish a provenance-matched supply
    # set for the tip itself (e.g. main reverts away from a deployed commit then
    # returns to it). Run 99 is that sibling: head sha == the tip, valid supply
    # set, compares 'identical'. Its tag is the tip's OWN live images, so it MUST
    # win over the older ancestor 98 -- skipping it (the old `identical) continue`)
    # would roll staging BACKWARDS onto prod-abc1234.
    rc_id, out_id, outputs_id = _rehearse_relay_manifest(
        rows=["100 docshead 1", "99 docshead 1", "98 ancestor 1"],
        supply_sets={"99": {"sha": "docshead", "attempt": "1",
                            "tag": "prod-cafe123"},
                     "98": {"sha": "ancestor", "attempt": "1",
                            "tag": "prod-abc1234"}},
        relations={"docshead": "identical", "ancestor": "ahead"})
    assert rc_id == 0, out_id
    assert outputs_id.get("deploy") == "true", (out_id, outputs_id)
    assert outputs_id.get("image_tag") == "prod-cafe123", (
        "a same-head sibling build of the tip's own images must win over the "
        "older ancestor", out_id, outputs_id)
    assert outputs_id.get("image_tag") != "prod-abc1234", (out_id, outputs_id)

    # NEVER-BACKWARDS (sol-critic RED round 3 on PR #519). A NEWER valid supply
    # set whose commit is NON-ancestral -- 'diverged' (main was rewritten under
    # a deployed commit) or 'behind' (a deployable merge landed after this
    # docs-only tip) -- MUST fail closed, never skip to the older ancestor. That
    # skip IS the backwards deploy: run 99's newer tag may be live, so shipping
    # run 98's older tag rolls both services back. The old code lumped
    # 'behind'/'diverged' with a clean skip and shipped prod-abc1234.
    for newer_relation in ("diverged", "behind"):
        rc_nb, out_nb, outputs_nb = _rehearse_relay_manifest(
            rows=["100 docshead 1", "99 newer 1", "98 ancestor 1"],
            supply_sets={"99": {"sha": "newer", "attempt": "1",
                                "tag": "prod-new9999"},
                         "98": {"sha": "ancestor", "attempt": "1",
                                "tag": "prod-abc1234"}},
            relations={"newer": newer_relation, "ancestor": "ahead"})
        assert rc_nb != 0, (newer_relation, out_nb)
        assert "cannot reconcile safely" in out_nb, (newer_relation, out_nb)
        assert "may be live" in out_nb, (newer_relation, out_nb)
        assert outputs_nb.get("deploy") != "true", (newer_relation, outputs_nb)
        assert outputs_nb.get("image_tag") != "prod-abc1234", (
            "must not fall back to the older ancestor tag",
            newer_relation, outputs_nb)
        assert outputs_nb.get("image_tag") != "prod-new9999", (
            "and must not deploy the unproven newer tag either",
            newer_relation, outputs_nb)

    # NEGATIVE: a docs-only build whose ONLY candidate is a non-ancestor with a
    # valid supply set fails RED at the divergence -- it may be live, so the
    # reconcile refuses rather than skip-and-strand or deploy backwards.
    rc3, out3, outputs3 = _rehearse_relay_manifest(
        rows=["100 docshead 1", "97 orphan 1"],
        supply_sets={"97": {"sha": "orphan", "attempt": "1",
                            "tag": "prod-dead999"}},
        relations={"orphan": "diverged"})
    assert rc3 != 0, out3
    assert "cannot reconcile safely" in out3, out3
    assert "may be live" in out3, out3
    assert outputs3.get("deploy") != "true", outputs3

    # And a scan that finds ONLY docs-noop markers above (no ancestor supply
    # set at all) still fails RED at the END rather than exiting green
    # undeployed -- skipping was how a split used to survive a docs-only merge.
    rc3b, out3b, outputs3b = _rehearse_relay_manifest(
        rows=["100 docshead 1", "99 docsonly99 1"],
        supply_sets={},
        relations={},
        markers={"99": {"sha": "docsonly99", "attempt": "1"}})
    assert rc3b != 0, out3b
    assert "has nothing to reconcile onto" in out3b, out3b
    assert outputs3b.get("deploy") != "true", outputs3b

    # A newer DOCS-ONLY run (marker present, no supply set) between the tip
    # and the deployable ancestor must be SKIPPED, not mistaken for a
    # rollback risk -- otherwise the reconcile could never see past the first
    # docs-only commit.
    rc4, out4, outputs4 = _rehearse_relay_manifest(
        rows=["100 docshead 1", "99 docsonly99 1", "98 ancestor 1"],
        supply_sets={"98": {"sha": "ancestor", "attempt": "1",
                            "tag": "prod-abc1234"}},
        relations={"ancestor": "ahead"},
        markers={"99": {"sha": "docsonly99", "attempt": "1"}})
    assert rc4 == 0, out4
    assert outputs4.get("image_tag") == "prod-abc1234", (out4, outputs4)

    # DEFECT 1 (sol-critic RED round 2): a newer DEPLOYABLE run whose supply
    # set is missing (deleted / partial upload, and NO docs-noop marker) must
    # FAIL CLOSED, never fall back to the older ancestor -- that fallback is a
    # backwards deploy. The old `|| continue` skipped it and shipped prod-abc.
    rc5, out5, outputs5 = _rehearse_relay_manifest(
        rows=["100 docshead 1", "99 gonerun 1", "98 ancestor 1"],
        supply_sets={"98": {"sha": "ancestor", "attempt": "1",
                            "tag": "prod-abc1234"}},
        relations={"ancestor": "ahead"})
    assert rc5 != 0, out5
    assert "cannot reconcile safely" in out5, out5
    assert "neither a supply set nor a docs-noop marker" in out5, out5
    assert outputs5.get("deploy") != "true", outputs5
    assert outputs5.get("image_tag") != "prod-abc1234", (
        "must not fall back to the older ancestor tag", outputs5)

    # DEFECT 2 (sol-critic RED round 2): a supply set whose internal
    # source_revision does not equal its run's head sha must FAIL CLOSED -- it
    # could name an older revision and tag than the run it hangs off.
    rc6, out6, outputs6 = _rehearse_relay_manifest(
        rows=["100 docshead 1", "99 run99head 1"],
        supply_sets={"99": {"sha": "run99head", "attempt": "1",
                            "tag": "prod-abc1234", "rev": "olderrev"}},
        relations={"olderrev": "ahead", "run99head": "ahead"})
    assert rc6 != 0, out6
    assert "not the run's head" in out6, out6
    assert outputs6.get("deploy") != "true", outputs6

    # DEFECT 1 (sol-critic RED round 2): a TRANSIENT ancestry-compare failure
    # on a candidate must FAIL CLOSED, never `|| true`-skip to an older
    # ancestor (that fallback is the backwards deploy). Newer candidate 99's
    # compare fails; the reconcile must not fall back to 98's older tag.
    rc7, out7, outputs7 = _rehearse_relay_manifest(
        rows=["100 docshead 1", "99 flakerun 1", "98 ancestor 1"],
        supply_sets={"99": {"sha": "flakerun", "attempt": "1",
                            "tag": "prod-new9999"},
                     "98": {"sha": "ancestor", "attempt": "1",
                            "tag": "prod-abc1234"}},
        relations={"ancestor": "ahead"},
        compare_fails=["flakerun"])
    assert rc7 != 0, out7
    assert "could not be read" in out7, out7
    assert outputs7.get("deploy") != "true", outputs7
    assert outputs7.get("image_tag") != "prod-abc1234", (
        "a failed compare must not fall back to the older ancestor tag",
        outputs7)


def _rehearse_relay_v3_identity_gate(*, release_source, release_attempt,
                                     artifact_name):
    """Run the REAL dispatch step's v3 gate and return (returncode, output).

    Everything the gate needs before the convergence-identity binding is
    supplied; nothing else is faked, so the script either refuses at that
    binding or gets past it. `gh` is a hard failure here on purpose: reaching
    a gh call at all means the gate ACCEPTED the identity, which the caller
    distinguishes by the message, never by the exit code alone.
    """
    bash = shutil.which("bash")
    assert bash, "the v3 identity gate rehearsal needs bash on PATH"
    relay = _strict_yaml(
        (WORKFLOW.parent / "dispatch-staging-deploys.yml").read_text(
            encoding="utf-8"))
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        script = tmp / "dispatch.sh"
        script.write_text(
            _relay_deploy_step(relay["jobs"]["dispatch"])["run"],
            encoding="utf-8", newline="\n")
        # A refusing `gh` keeps this rehearsal OFFLINE. The gate under test runs
        # before any gh call, so the stub only bounds what happens after it.
        bindir = tmp / "bin"
        bindir.mkdir()
        (bindir / "gh").write_text(
            "#!/usr/bin/env bash\necho 'fake gh: not reachable in this "
            "rehearsal' >&2\nexit 9\n", encoding="utf-8", newline="\n")
        (bindir / "gh").chmod(0o755)
        env = dict(os.environ)
        env.update(
            PATH=f"{bindir}{os.pathsep}{env['PATH']}",
            INFRA_REPO="LEAF-Solar-Design/leaf-automation-aws-terraform",
            DEPLOY_WORKFLOW="deploy-leaf-platform-staging.yml",
            GITHUB_REPOSITORY="LEAF-Solar-Design/leaf-web-demo",
            GITHUB_RUN_ID="424242",
            GITHUB_OUTPUT=str(tmp / "github_output"),
            BUILD_HEAD_SHA="d" * 40,
            BUILD_RUN_ATTEMPT="1",
            IMAGE_TAG="surface-v1-" + "e" * 64,
            GH_TOKEN="fake-pat",
            HOME_TOKEN="fake-token",
            SUPPLY_SCHEMA="leaf.staging-supply-set.v3",
            SUPPLY_SHA256="f" * 64,
            SUPPLY_ARTIFACT_ID="7",
            SUPPLY_ARTIFACT_NAME=artifact_name,
            SUPPLY_EVIDENCE_B64="ZXZpZGVuY2U",
            RELEASE_SOURCE=release_source,
            RELEASE_ATTEMPT=release_attempt,
            DIGEST_AWARE_CONVERGENCE_ENABLED="true",
            CONSUMER_CONTRACT_B64="Y29udHJhY3Q",
            TF_CONTRACT_HEAD="a" * 40,
            TF_CONSUMER_BLOB="b" * 40,
            TF_CONTRACT_RUN_ID="99",
        )
        proc = subprocess.run(
            [bash, str(script)], env=env, text=True, capture_output=True,
            cwd=str(tmp))
        return proc.returncode, proc.stdout + proc.stderr


def test_relay_convergence_identity_names_the_images_not_the_docs_only_tip() -> None:
    """The convergence id must name the ENVELOPE's release, not the tip.

    THE DEADLOCK THIS PINS (observed 2026-08-17, leaf-automation runs
    32019452787 and 32026370399, step "Verify one closed supply envelope
    before provider credentials": "closed supply evidence refused: v3 routed
    convergence identity"). A docs-only main commit builds no images, so its
    build publishes a docs-noop marker and NO supply set, and the relay
    deliberately reconciles onto the newest ancestor's supply set. The relay
    nonetheless stamped CONVERGENCE_ID from its OWN docs-only head, while the
    consumer binds the id to the ENVELOPE's producer source. Those two can
    never agree on that path, so every docs-only merge refused three
    dispatches and then failed "Staging is NOT converged".

    The fix is relay-side and the consumer's guard is untouched: the deploy
    workflow still accepts exactly one id per envelope,
    `<envelope producer source>-<attempt>-<service>`, so the previous commit's
    image still cannot land under a new identity. What changed is only which
    identity this relay computes -- the one belonging to the images it is
    actually deploying.
    """
    docs_head = hashlib.sha1(b"docshead").hexdigest()

    # DOCS-ONLY RECONCILE. Tip is run 100 (marker only); the images come from
    # run 98, attempt 3. The release identity must follow run 98.
    rc, out, outputs = _rehearse_relay_manifest(
        rows=["100 docshead 1", "98 ancestor 3"],
        supply_sets={"98": {"sha": "ancestor", "attempt": "3",
                            "tag": "prod-abc1234"}},
        relations={"ancestor": "ahead"})
    assert rc == 0, out
    assert outputs.get("deploy") == "true", (out, outputs)
    release_source = outputs.get("release_source", "")
    release_attempt = outputs.get("release_attempt", "")
    assert re.fullmatch(r"[0-9a-f]{40}", release_source), (out, outputs)
    assert release_attempt == "3", (
        "the release attempt must be the CANDIDATE build's, not the tip's",
        out, outputs)
    assert release_source != docs_head, (
        "naming the docs-only tip here is the deadlock itself", out, outputs)
    assert release_source.startswith("abc1234"), (
        "the release source must be the commit behind the deployed tag "
        "prod-abc1234", out, outputs)
    # THE CONSUMER'S RELATION, RESTATED. The deploy workflow requires the
    # supply artifact name to be staging-supply-set-<source>-attempt-<attempt>
    # for the same source and attempt it requires in the convergence id, so a
    # relay whose release identity satisfies this cannot produce an id the
    # consumer refuses.
    assert outputs.get("artifact_name") == (
        f"staging-supply-set-{release_source}-attempt-{release_attempt}"
    ), (out, outputs)

    # ORDINARY PATH IS UNCHANGED. When the build publishes its own supply set,
    # the release identity IS the build head and attempt, so the id this relay
    # now computes is byte-identical to the one it computed before.
    # Spelled as a literal SHA-40 (the harness passes 40-hex through its label
    # mapping untouched) so "the release source IS the build head" is asserted
    # against one value, not against the harness's label arithmetic.
    own_head = "abc1234" + "0" * 33
    rc_ord, out_ord, outputs_ord = _rehearse_relay_manifest(
        rows=[f"100 {own_head} 1"],
        supply_sets={"100": {"sha": own_head, "attempt": "1",
                             "tag": "prod-abc1234"}},
        relations={},
        build_run_id="100",
        build_head_sha=own_head)
    assert rc_ord == 0, out_ord
    assert outputs_ord.get("deploy") == "true", (out_ord, outputs_ord)
    assert outputs_ord.get("release_source") == own_head, (
        "the ordinary path's release identity is the build head",
        out_ord, outputs_ord)
    assert outputs_ord.get("release_attempt") == "1", (out_ord, outputs_ord)

    # THE DISPATCH SIDE COMPOSES THE ID FROM THAT IDENTITY, and the surface
    # result it demands back is checked against the same revision. Both were
    # keyed on $BUILD_HEAD_SHA, which is two independent refusals of the same
    # legitimate deploy; neither spelling may come back.
    relay = _strict_yaml(
        (WORKFLOW.parent / "dispatch-staging-deploys.yml").read_text(
            encoding="utf-8"))
    code = _executable_bash(_relay_deploy_step(relay["jobs"]["dispatch"])["run"])
    assert 'CONVERGENCE_ID="$RELEASE_SOURCE-$RELEASE_ATTEMPT-$SERVICE"' in code
    assert 'CONVERGENCE_ID="$BUILD_HEAD_SHA-$BUILD_RUN_ATTEMPT-$SERVICE"' not in code
    assert 'jq -e --arg release "$RELEASE_SOURCE"' in code
    assert 'jq -e --arg release "$BUILD_HEAD_SHA"' not in code
    assert (
        '[ "$SUPPLY_ARTIFACT_NAME" = '
        '"staging-supply-set-$RELEASE_SOURCE-attempt-$RELEASE_ATTEMPT" ]'
    ) in code
    # The convergence RECEIPT stays keyed on the TIP: a superseded relay waits
    # on staging-converged-<tip sha>-attempt-<tip attempt>, which is computed
    # from the build record, not from the release identity.
    assert '--arg sha "$BUILD_HEAD_SHA"' in code

    # NEGATIVE, EXECUTED: a release identity that does NOT name the supply
    # artifact this relay carries must refuse BEFORE any dispatch. This is the
    # genuine mismatch case -- an unrelated or merely descendant sha -- and it
    # is exactly what the consumer's guard exists to stop, so the relay must
    # not be able to emit it either.
    good_name = f"staging-supply-set-{'1' * 40}-attempt-2"
    for label, source, attempt in (
        ("an unrelated sha", "2" * 40, "2"),
        ("the right sha at the wrong attempt", "1" * 40, "9"),
        ("a truncated sha", "1" * 12, "2"),
        ("a non-numeric attempt", "1" * 40, "one"),
        ("an empty release source", "", "2"),
    ):
        rc_bad, out_bad = _rehearse_relay_v3_identity_gate(
            release_source=source, release_attempt=attempt,
            artifact_name=good_name)
        assert rc_bad != 0, (label, out_bad)
        assert "::error::V3 relay" in out_bad, (label, out_bad)
        assert "convergence id" in out_bad, (label, out_bad)
        assert "Dispatched" not in out_bad, (
            "the relay must refuse BEFORE dispatching anything", label, out_bad)

    # POSITIVE, EXECUTED: the matching identity gets PAST the gate. Proven by
    # the docs-only notice, which is printed after the binding and before any
    # dispatch; the run then dies on the unfaked gh, which is expected.
    rc_ok, out_ok = _rehearse_relay_v3_identity_gate(
        release_source="1" * 40, release_attempt="2", artifact_name=good_name)
    assert "::error::V3 relay" not in out_ok, out_ok
    assert "Docs-only reconcile" in out_ok, (
        "a release identity that differs from the tip must be announced, "
        "not refused", out_ok)


def test_build_platform_images_workflow_invariants() -> None:
    # Pytest entry point: the gate runner counts collected tests, and a bare
    # main() collects as zero.
    main()


def _supply_evidence_python() -> str:
    relay = _strict_yaml(
        (WORKFLOW.parent / "dispatch-staging-deploys.yml").read_text(
            encoding="utf-8"
        )
    )
    manifest = next(
        step
        for step in relay["jobs"]["dispatch"]["steps"]
        if step.get("id") == "manifest"
    )["run"]
    match = re.search(
        r"python - <<'SUPPLY_EVIDENCE_PY'\n(.*?)\n\s*SUPPLY_EVIDENCE_PY",
        manifest,
        re.S,
    )
    assert match, "the closed supply evidence producer must stay extractable"
    return match.group(1)


_SUPPLY_SOURCE = "aa7a7c9c5ad5021bea68b24843da3f197dd07ceb"
_SUPPLY_TREE = "2a291fd10d60f844850bc1efda5ed206eadeac60"
_SUPPLY_DIGESTS = {
    "app": "sha256:1d9f84c0d98b0e87b830f194d614d961c0b40c907f17ec917b10b4d0fa913d3b",
    "broker": "sha256:6cd7bceaba696e2a29ec677b4d3ca34e4f5f11bdf39241c04b7d7e3c7373affa",
    "canonical-worker": "sha256:ccbc68ff1bc16eded47fcf2664b6eec3715b182655f8b8d0b06217cc98d9f323",
    "harness": "sha256:d35c4107cb37d36f967007dfea5329cc7cf9bee867449c8fce76dea6c03a9a61",
    "web": "sha256:d664a928c224c5c27412b3c18c8b2db89a1db740c3f8f895fc134263e3231dd2",
}
_SUPPLY_REPOSITORIES = {
    "app": "leaf-platform-app",
    "broker": "leaf-platform-broker",
    "canonical-worker": "leaf-platform-canonical-worker",
    "harness": "leaf-platform-harness",
    "web": "leaf-platform-web",
}


def _real_v2_supply_manifest() -> dict:
    services = {
        name: {
            "image_digest": _SUPPLY_DIGESTS[name],
            "repository": _SUPPLY_REPOSITORIES[name],
            "source_revision": _SUPPLY_SOURCE,
        }
        for name in _SUPPLY_DIGESTS
    }
    services["canonical-worker"]["provenance"] = {
        "application_source_revision": _SUPPLY_SOURCE,
        "solver_source_revision": "3ae53e274a5c6be3edeab30054234d09fdd74b41",
        "solver_source_sha256": (
            "c50ab70db1802f36af2af1ac24f8177d347a1083b9caf4bc85009310addcd721"
        ),
    }
    services["web"]["artifact_sha256"] = (
        "0c330d1e7460eeb5f74c5777c75223831609ded68b199442b8687c2e5192f6af"
    )
    return {
        "build_tag": "prod-aa7a7c9",
        "schema": "leaf.staging-supply-set.v2",
        "services": services,
        "source_revision": _SUPPLY_SOURCE,
        "source_tree": _SUPPLY_TREE,
        "speculative": {
            "built_from_revision": "a67c8860594b428f5380b1587cb280d523e32e64",
            "pr_number": 591,
            "workflow_run_id": 31738039215,
        },
    }


def _run_supply_evidence(manifest, **overrides):
    env = dict(os.environ)
    env.update(
        GITHUB_REPOSITORY="LEAF-Solar-Design/leaf-web-demo",
        GITHUB_RUN_ID="31738400000",
        GITHUB_RUN_ATTEMPT="1",
        SUPPLY_ARTIFACT_ID="9196079750",
        SUPPLY_ARTIFACT_NAME=(
            "staging-supply-set-aa7a7c9c5ad5021bea68b24843da3f197dd07ceb-"
            "attempt-1"
        ),
        SUPPLY_ARTIFACT_PROVIDER_SHA256=(
            "d3787ed751ee6271b1a8bbb8bb8f4c8165d1d48ab4a0c76ff968cbb9ad3ad186"
        ),
        SUPPLY_PRODUCER_RUN_ID="31738360788",
        SUPPLY_PRODUCER_RUN_ATTEMPT="1",
        SUPPLY_PRODUCER_EVENT="push",
        SUPPLY_PRODUCER_SOURCE_REVISION=_SUPPLY_SOURCE,
        SUPPLY_PRODUCER_SOURCE_TREE=_SUPPLY_TREE,
        SUPPLY_DISPATCH_IMAGE_TAG="prod-aa7a7c9",
    )
    env.update({key: str(value) for key, value in overrides.items()})
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        raw = manifest if isinstance(manifest, str) else json.dumps(manifest)
        (tmp / "staging-supply-set.json").write_text(
            raw, encoding="utf-8", newline="\n"
        )
        return subprocess.run(
            [sys.executable, "-c", _supply_evidence_python()],
            cwd=tmp,
            env=env,
            text=True,
            capture_output=True,
        )


def _decode_supply_evidence(encoded: str) -> dict:
    import base64

    padding = "=" * (-len(encoded) % 4)
    return json.loads(base64.urlsafe_b64decode(encoded + padding))


def test_relay_mints_closed_real_v2_supply_evidence() -> None:
    manifest = _real_v2_supply_manifest()
    proc = _run_supply_evidence(manifest)
    assert proc.returncode == 0, proc.stderr
    encoded = proc.stdout.strip()
    assert encoded and "=" not in encoded
    evidence = _decode_supply_evidence(encoded)
    assert set(evidence) == {
        "manifest", "producer", "relay", "schema", "supply_artifact"
    }
    assert evidence["schema"] == "leaf.staging-supply-dispatch-evidence.v1"
    assert evidence["producer"] == {
        "event": "push",
        "repository": "LEAF-Solar-Design/leaf-web-demo",
        "run_attempt": 1,
        "run_id": 31738360788,
        "source_revision": _SUPPLY_SOURCE,
        "source_tree": _SUPPLY_TREE,
        "workflow_path": ".github/workflows/build-platform-images.yml",
    }
    assert evidence["supply_artifact"] == {
        "id": 9196079750,
        "name": (
            "staging-supply-set-aa7a7c9c5ad5021bea68b24843da3f197dd07ceb-"
            "attempt-1"
        ),
        "provider_archive_sha256": (
            "d3787ed751ee6271b1a8bbb8bb8f4c8165d1d48ab4a0c76ff968cbb9ad3ad186"
        ),
    }
    assert evidence["manifest"]["dispatch_image_tag"] == "prod-aa7a7c9"
    raw_manifest = base64.urlsafe_b64decode(
        evidence["manifest"]["json_b64"]
        + "=" * (-len(evidence["manifest"]["json_b64"]) % 4)
    )
    assert json.loads(raw_manifest) == manifest
    assert evidence["manifest"]["sha256"] == hashlib.sha256(
        json.dumps(manifest).encode("utf-8")
    ).hexdigest()
    decoded = json.dumps(evidence, separators=(",", ":"), sort_keys=True)
    assert len(decoded.encode("utf-8")) <= 16_384
    assert not re.search(r"(?i)(secret|token|password|authorization)", decoded)


def test_relay_mints_closed_real_shape_v3_supply_evidence() -> None:
    services = {}
    for index, name in enumerate(_SUPPLY_DIGESTS, start=1):
        surface_fingerprint = format(index + 2, "064x")
        row = {
            "build_disposition": "built",
            "image_digest": _SUPPLY_DIGESTS[name],
            "immutable_lookup_tag": f"surface-v1-{surface_fingerprint}",
            "producer_run_attempt": 1,
            "producer_run_id": 31738360788,
            "producer_source_revision": _SUPPLY_SOURCE,
            "producer_source_tree": _SUPPLY_TREE,
            "producer_workflow_blob": "1" * 40,
            "producer_workflow_path": ".github/workflows/build-platform-images.yml",
            "provenance_digest": _SUPPLY_DIGESTS[name],
            "provenance_subject": (
                "807034087062.dkr.ecr.us-east-1.amazonaws.com/"
                f"{_SUPPLY_REPOSITORIES[name]}"
            ),
            "recipe_fingerprint": "2" * 64,
            "repository": _SUPPLY_REPOSITORIES[name],
            "surface_fingerprint": surface_fingerprint,
        }
        if name == "canonical-worker":
            row["solver_provenance"] = {
                "solver_source_revision": "3ae53e274a5c6be3edeab30054234d09fdd74b41",
                "solver_source_sha256": "4" * 64,
            }
        if name == "web":
            row["artifact_sha256"] = "5" * 64
        services[name] = row
    services["broker"].update(
        build_disposition="reused",
        producer_run_attempt=2,
        producer_run_id=31730000000,
        producer_source_revision="b" * 40,
        producer_source_tree="c" * 40,
    )
    manifest = {
        "build_run_attempt": 1,
        "build_run_id": 31738360788,
        "release_source_revision": _SUPPLY_SOURCE,
        "release_source_tree": _SUPPLY_TREE,
        "schema": "leaf.staging-supply-set.v3",
        "services": services,
    }
    proc = _run_supply_evidence(
        manifest, SUPPLY_DISPATCH_IMAGE_TAG=f"v3-{_SUPPLY_SOURCE[:12]}"
    )
    assert proc.returncode == 0, proc.stderr
    evidence = _decode_supply_evidence(proc.stdout.strip())
    assert evidence["manifest"]["schema"] == "leaf.staging-supply-set.v3"
    raw_manifest = base64.urlsafe_b64decode(
        evidence["manifest"]["json_b64"]
        + "=" * (-len(evidence["manifest"]["json_b64"]) % 4)
    )
    carried_manifest = json.loads(raw_manifest)
    assert all(
        row["immutable_lookup_tag"]
        == f"surface-v1-{row['surface_fingerprint']}"
        for row in carried_manifest["services"].values()
    )
    entries = carried_manifest["services"]
    assert entries["app"]["producer_run_id"] == 31738360788
    assert entries["broker"]["build_disposition"] == "reused"
    assert entries["broker"]["producer_run_id"] == 31730000000

    negatives = []
    wrong_outer = json.loads(json.dumps(manifest))
    wrong_outer["build_run_id"] = 31738360789
    negatives.append(("outer build run", wrong_outer))
    wrong_attempt = json.loads(json.dumps(manifest))
    wrong_attempt["build_run_attempt"] = 2
    negatives.append(("outer build attempt", wrong_attempt))
    wrong_built_run = json.loads(json.dumps(manifest))
    wrong_built_run["services"]["app"]["producer_run_id"] = 31738360789
    negatives.append(("built service run", wrong_built_run))
    wrong_built_source = json.loads(json.dumps(manifest))
    wrong_built_source["services"]["app"]["producer_source_revision"] = "d" * 40
    negatives.append(("built service source", wrong_built_source))
    malformed_reuse = json.loads(json.dumps(manifest))
    malformed_reuse["services"]["broker"]["producer_run_attempt"] = 0
    negatives.append(("reused service attempt", malformed_reuse))
    coordinated_wrong_tree = json.loads(json.dumps(manifest))
    coordinated_wrong_tree["release_source_tree"] = "d" * 40
    for row in coordinated_wrong_tree["services"].values():
        if row["build_disposition"] == "built":
            row["producer_source_tree"] = "d" * 40
    negatives.append(("coordinated outer and built tree", coordinated_wrong_tree))
    extra_service_key = json.loads(json.dumps(manifest))
    extra_service_key["services"]["harness"]["caller_authority"] = "forged"
    negatives.append(("extra v3 service key", extra_service_key))
    for label, lookup_tag in (
        ("prod lookup tag rebinding", "prod-aa7a7c9"),
        ("sha lookup tag rebinding", f"sha-{_SUPPLY_SOURCE}"),
        ("surface lookup tag rebinding", f"surface-v1-{'f' * 64}"),
    ):
        rebound = json.loads(json.dumps(manifest))
        rebound["services"]["app"]["immutable_lookup_tag"] = lookup_tag
        negatives.append((label, rebound))
    for name, candidate in negatives:
        rejected = _run_supply_evidence(
            candidate, SUPPLY_DISPATCH_IMAGE_TAG=f"v3-{_SUPPLY_SOURCE[:12]}"
        )
        assert rejected.returncode != 0, (name, rejected.stdout, rejected.stderr)
        assert not rejected.stdout.strip(), (name, rejected.stdout)


def test_relay_supply_evidence_fails_closed_on_rebinding_and_malformed_input() -> None:
    base = _real_v2_supply_manifest()
    cases = []

    short_source = json.loads(json.dumps(base))
    short_source["source_revision"] = _SUPPLY_SOURCE[:7]
    cases.append(("short-only source", short_source, {}))

    wrong_source = json.loads(json.dumps(base))
    wrong_source["source_revision"] = "b" * 40
    cases.append(("source/run mismatch", wrong_source, {}))

    wrong_tree = json.loads(json.dumps(base))
    wrong_tree["source_tree"] = "d" * 40
    cases.append(("source/tree mismatch", wrong_tree, {}))

    bad_digest = json.loads(json.dumps(base))
    bad_digest["services"]["app"]["image_digest"] = "prod-aa7a7c9"
    cases.append(("tag-only service evidence", bad_digest, {}))

    wrong_tag = json.loads(json.dumps(base))
    wrong_tag["build_tag"] = "prod-bbbbbbb"
    cases.append(("tag/source mismatch", wrong_tag, {}))

    foreign_service = json.loads(json.dumps(base))
    foreign_service["services"]["broker"]["repository"] = "foreign-broker"
    cases.append(("foreign service", foreign_service, {}))

    missing_service = json.loads(json.dumps(base))
    del missing_service["services"]["harness"]
    cases.append(("missing service", missing_service, {}))

    extra_key = json.loads(json.dumps(base))
    extra_key["caller_authority"] = "forged"
    cases.append(("extra manifest key", extra_key, {}))

    mismatch = json.loads(json.dumps(base))
    mismatch["schema"] = "leaf.staging-supply-set.v3"
    cases.append(("v2/v3 shape mismatch", mismatch, {}))

    cases.extend([
        ("foreign repository", base, {"GITHUB_REPOSITORY": "other/repo"}),
        ("wrong producer event", base, {"SUPPLY_PRODUCER_EVENT": "workflow_dispatch"}),
        ("wrong artifact", base, {"SUPPLY_ARTIFACT_ID": "not-an-id"}),
        ("wrong artifact name", base, {"SUPPLY_ARTIFACT_NAME": "prod-aa7a7c9"}),
        ("wrong archive digest", base, {"SUPPLY_ARTIFACT_PROVIDER_SHA256": "short"}),
        ("wrong run", base, {"SUPPLY_PRODUCER_RUN_ID": "0"}),
    ])
    for name, manifest, overrides in cases:
        proc = _run_supply_evidence(manifest, **overrides)
        assert proc.returncode != 0, (name, proc.stdout, proc.stderr)
        assert not proc.stdout.strip(), (name, proc.stdout)

    duplicate = json.dumps(base).replace(
        '"schema": "leaf.staging-supply-set.v2"',
        '"schema": "leaf.staging-supply-set.v2", '
        '"schema": "leaf.staging-supply-set.v2"',
        1,
    )
    proc = _run_supply_evidence(duplicate)
    assert proc.returncode != 0
    assert not proc.stdout.strip()


def test_relay_binds_provider_archive_and_dispatches_one_unchanged_envelope() -> None:
    relay = _strict_yaml(
        (WORKFLOW.parent / "dispatch-staging-deploys.yml").read_text(
            encoding="utf-8"
        )
    )
    job = relay["jobs"]["dispatch"]
    assert job["environment"] == "ecr-release", (
        "the S3 reader role trusts only the ecr-release environment subject"
    )
    manifest_code = _executable_bash(
        next(step for step in job["steps"] if step.get("id") == "manifest")["run"]
    )
    dispatch_code = _executable_bash(_relay_deploy_step(job)["run"])
    for proof in (
        'artifact_count" -eq 1',
        '.workflow_run.id == $run',
        '.path == $path',
        '.event == "push"',
        'git/commits/$producer_source',
        '.tree.sha | test("^[0-9a-f]{40}$")',
        'sha256sum supply-set.zip',
        '"${artifact_digest#sha256:}"',
        'unzip -Z1 supply-set.zip',
        '.immutable_lookup_tag == ("surface-v1-" + .surface_fingerprint)',
    ):
        assert proof in manifest_code
    assert dispatch_code.count("gh workflow run") == 1
    assert dispatch_code.count(
        'dispatch_args+=(-f "supply_evidence_b64=$SUPPLY_EVIDENCE_B64")'
    ) == 1
    assert '-f "expected_image_digest=' not in dispatch_code
    assert '-f "component_producer_source_revision=' not in dispatch_code
    assert '-f "supply_set_artifact_id=' not in dispatch_code
    assert 'if [ "$SUPPLY_SCHEMA" != "leaf.staging-supply-set.v1" ]' in dispatch_code
    assert 'V2/v3 dispatch is missing its closed supply evidence envelope' in dispatch_code


def test_relay_publishes_the_one_envelope_it_dispatched() -> None:
    """The relay is the ONLY thing that can mint a usable supply evidence
    envelope: deploy-leaf-platform-staging.yml refuses one whose
    relay.workflow_path is not this file. So a downstream lane (the staging
    fleet reconciler and its identity restamp) can only dispatch a finalizable
    deploy by reusing the relay's envelope verbatim, which means the relay has
    to publish it.

    The invariant that matters is that the PUBLISHED value cannot drift from
    the DISPATCHED value. Both come from the same `$evidence` shell variable in
    the manifest step, so this pins that they are written on adjacent lines
    from that one source rather than recomputed.

    Not a secret and not a widening: Actions already prints the envelope in the
    relay's own log as the deploy step's SUPPLY_EVIDENCE_B64 env line.
    """
    relay = _strict_yaml(
        (WORKFLOW.parent / "dispatch-staging-deploys.yml").read_text(encoding="utf-8")
    )
    job = relay["jobs"]["dispatch"]
    steps = job["steps"]
    manifest_code = _executable_bash(
        next(step for step in steps if step.get("id") == "manifest")["run"]
    )

    # One source, two consumers: the dispatch output and the published file.
    assert 'echo "supply_evidence_b64=$evidence" >> "$GITHUB_OUTPUT"' in manifest_code
    assert "printf '%s' \"$evidence\" > staging-supply-evidence.b64" in manifest_code
    # v1 supply sets carry no envelope, so the write is conditional.
    assert 'if [ -n "$evidence" ]; then' in manifest_code

    publish = [
        step
        for step in steps
        if str(step.get("uses", "")).startswith("actions/upload-artifact")
        and step["with"]["path"] == "staging-supply-evidence.b64"
    ]
    assert len(publish) == 1, "exactly one envelope publisher"
    step = publish[0]

    # Same naming convention as the convergence receipt, so one lookup shape
    # finds both.
    assert step["with"]["name"] == (
        "staging-supply-evidence-${{ github.event.workflow_run.head_sha }}"
        "-attempt-${{ github.event.workflow_run.run_attempt }}"
    )
    assert step["with"]["if-no-files-found"] == "error"

    # Published only alongside a convergence receipt, and only when an envelope
    # exists at all.
    condition = " ".join(step["if"].split())
    assert "steps.deploy.outputs.converged == 'true'" in condition
    assert "steps.manifest.outputs.supply_evidence_b64 != ''" in condition

    # A pure upload: no script, so it can never be where a dispatch is smuggled
    # in. Same property the receipt publisher's own comment claims for itself.
    assert "run" not in step
    assert "env" not in step


def test_relay_receipt_archive_stays_single_member() -> None:
    """The envelope goes in its OWN artifact, never alongside the receipt.

    scripts/platform_staging_convergence.py reads the receipt with _zip_member,
    which refuses any archive whose member list is not exactly [filename]
    (PROVIDER_ARCHIVE_SHAPE_INVALID). Adding a second file to the
    staging-converged artifact would break the finalizer outright, so this pins
    that the two artifacts stay separate.
    """
    relay = _strict_yaml(
        (WORKFLOW.parent / "dispatch-staging-deploys.yml").read_text(encoding="utf-8")
    )
    uploads = [
        step
        for step in relay["jobs"]["dispatch"]["steps"]
        if str(step.get("uses", "")).startswith("actions/upload-artifact")
    ]
    receipt_paths = [
        "staging-converged.json",
        "staging-consumer-contract.b64",
        "staging-supply-evidence.b64",
    ]
    receipts = [step for step in uploads if step["with"]["path"] in receipt_paths]
    assert [step["with"]["path"] for step in receipts] == receipt_paths
    fleet = [step for step in uploads if step["with"]["path"] not in receipt_paths]
    assert len(fleet) == 1, "only the separate fleet diagnostic upload may be added"
    assert fleet[0]["with"]["path"] == "fleet-result/staging-fleet-result.json"
    assert 0 < fleet[0]["with"]["retention-days"] <= 3
    assert "always()" not in fleet[0]["if"]
    for step in uploads:
        # One path each, no globs, no directories: each archive holds one file.
        assert chr(10) not in str(step["with"]["path"])
        assert "*" not in str(step["with"]["path"])
    names = [step["with"]["name"] for step in uploads]
    assert len(set(names)) == 4, "the receipt and fleet artifacts must not collide"


def test_digest_aware_producer_is_source_controlled_and_dormant() -> None:
    parsed = _strict_yaml(WORKFLOW.read_text(encoding="utf-8"))
    assert parsed["env"]["DIGEST_AWARE_CONVERGENCE_ENABLED"] == "false"
    build = parsed["jobs"]["build"]
    assert build["permissions"]["attestations"] == "write"
    surface = next(
        step for step in build["steps"]
        if step.get("name") == "Resolve one signed reusable surface"
    )
    code = _executable_bash(surface["run"])
    dormant = code.index(
        '[ "$DIGEST_AWARE_CONVERGENCE_ENABLED" != "true" ]'
    )
    fingerprint = code.index("surface-fingerprint")
    first_registry_read = code.index("aws ecr batch-get-image")
    assert fingerprint < dormant < first_registry_read
    assert surface["env"]["FORCE_REBUILD_ALL"] == "${{ inputs.force_rebuild_all }}"
    forced = code.index('[ "${FORCE_REBUILD_ALL:-false}" = "true" ]')
    assert dormant < forced < first_registry_read
    assert "surface-v1-$fingerprint" in code
    assert "gh attestation verify" in code
    assert '--predicate-type "$SURFACE_PREDICATE_TYPE"' in code
    assert 'compare/$producer...$SOURCE_SHA' in code
    assert 'git fetch --no-tags --depth=1 origin "$producer"' in code
    assert "verify-surface-predicate" in code
    assert 'git rev-parse "$producer^{tree}"' in code
    assert 'git rev-parse "$producer:.github/workflows/build-platform-images.yml"' in code
    assert 'imageTag=sha-$producer' in code
    adopt = parsed["jobs"]["adopt"]
    decide = next(step for step in adopt["steps"] if step.get("id") == "decide")
    decide_code = _executable_bash(decide["run"])
    guard = decide_code.index(
        '[ "$DIGEST_AWARE_CONVERGENCE_ENABLED" = "true" ]'
    )
    first_adoption_read = decide_code.index('gh api "repos/$GITHUB_REPOSITORY"')
    assert guard < first_adoption_read
    assert "finish false" in decide_code[guard:first_adoption_read]


def test_digest_aware_build_attests_each_built_digest_and_never_restamps_reuse() -> None:
    parsed = _strict_yaml(WORKFLOW.read_text(encoding="utf-8"))
    steps = parsed["jobs"]["build"]["steps"]
    image = next(step for step in steps if step.get("id") == "build-image")
    assert "steps.surface.outputs.reuse != 'true'" in image["if"]
    assert any("surface-v1-" in tag for tag in image["with"]["tags"].splitlines())
    predicate = next(
        step for step in steps
        if step.get("name") == "Create exact surface provenance predicate"
    )
    assert predicate["env"]["IMAGE_DIGEST"] == (
        "${{ steps.build-image.outputs.digest || steps.resume.outputs.digest }}"
    )
    attestation = next(
        step for step in steps if step.get("name") == "Sign exact surface provenance"
    )
    assert attestation["uses"] == "actions/attest@v4"
    assert attestation["with"]["subject-digest"] == (
        "${{ steps.build-image.outputs.digest || steps.resume.outputs.digest }}"
    )
    assert attestation["with"]["push-to-registry"] is True
    result = next(
        step for step in steps
        if step.get("name") == "Materialize one exact v3 service entry"
    )
    assert result["env"]["BUILT_DIGEST"] == (
        "${{ steps.build-image.outputs.digest || steps.resume.outputs.digest }}"
    )
    assert "if" not in result
    code = _executable_bash(result["run"])
    assert "if [ \"$REUSED\" = \"true\" ]" in code
    assert "disposition=reused" in code
    assert "disposition=built" in code
    assert "producer_source_revision" in code
    assert "release_source_revision" not in code


def test_digest_aware_fan_in_requires_all_five_exact_service_entries() -> None:
    parsed = _strict_yaml(WORKFLOW.read_text(encoding="utf-8"))
    verify = parsed["jobs"]["verify"]
    writer = next(
        step for step in verify["steps"]
        if step.get("name") == "Write the immutable five-service staging supply set"
    )
    code = _executable_bash(writer["run"])
    assert "for image in app broker canonical-worker harness web" in code
    assert 'if [ "${#matches[@]}" != "1" ]' in code
    assert code.count("--service-entry") == 5
    assert "generate-v3" in code
    assert "docker buildx imagetools inspect --raw" in code
    assert '"$ECR_REGISTRY/$repository@$digest"' in code
    assert "leaf.staging-supply-set.v1" not in code
    assert "platform_release_manifest.py generate \\" not in code


def test_v3_digest_existence_probe_accepts_oci_index_and_fails_closed() -> None:
    """Run the shipped digest probe against the exact OCI-index response shape.

    Build 31758917297 pushed an immutable Buildx digest and then proved the
    false-negative counterexample: BatchGetImage returned no leaf manifest for
    that digest. An authenticated registry inspect is the correct existence
    boundary because it accepts the index media type and addresses it by the
    exact immutable digest.
    """
    parsed = _strict_yaml(WORKFLOW.read_text(encoding="utf-8"))
    writer = next(
        step for step in parsed["jobs"]["verify"]["steps"]
        if step.get("name") == "Write the immutable five-service staging supply set"
    )
    shipped = writer["run"]
    match = re.search(
        r"# BEGIN V3_DIGEST_EXISTENCE_PROBE\n(?P<body>.*?)"
        r"\n\s*# END V3_DIGEST_EXISTENCE_PROBE",
        shipped,
        re.S,
    )
    assert match, "the executable immutable-digest probe must remain extractable"
    probe = "set -euo pipefail\n" + match.group("body") + "\n"
    assert "docker buildx imagetools inspect --raw" in probe
    assert "aws ecr batch-get-image" not in probe
    assert "aws ecr describe-images" not in probe

    bash = shutil.which("bash")
    assert bash, "the immutable-digest rehearsal needs bash on PATH"
    expected = "sha256:" + "b" * 64
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        bindir = tmp / "bin"
        bindir.mkdir()
        docker = bindir / "docker"
        docker.write_text(
            "#!/bin/sh\n"
            "[ \"$1 $2 $3 $4\" = \"buildx imagetools inspect --raw\" ] || exit 2\n"
            "[ \"$5\" = \"$EXPECTED_ECR_REF\" ] || exit 1\n"
            "printf '%s\\n' "
            "'{\"mediaType\":\"application/vnd.oci.image.index.v1+json\"}'\n",
            encoding="utf-8",
            newline="\n",
        )
        docker.chmod(0o755)
        script = tmp / "probe.sh"
        script.write_text(probe, encoding="utf-8", newline="\n")

        def run(candidate_digest: str) -> subprocess.CompletedProcess[str]:
            env = dict(os.environ)
            env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
            env["ECR_REGISTRY"] = "807034087062.dkr.ecr.us-east-1.amazonaws.com"
            env["repository"] = "leaf-platform-app"
            env["digest"] = candidate_digest
            env["image"] = "app"
            env["EXPECTED_ECR_REF"] = (
                f"{env['ECR_REGISTRY']}/{env['repository']}@{expected}"
            )
            return subprocess.run(
                [bash, str(script)],
                text=True,
                capture_output=True,
                env=env,
            )

        assert run(expected).returncode == 0
        altered = "sha256:" + "a" * 64
        result = run(altered)
        assert result.returncode != 0


def test_selector_off_full_build_always_mints_v3_without_enabling_reuse() -> None:
    parsed = _strict_yaml(WORKFLOW.read_text(encoding="utf-8"))
    assert parsed["env"]["DIGEST_AWARE_CONVERGENCE_ENABLED"] == "false"
    build_steps = parsed["jobs"]["build"]["steps"]
    surface = next(step for step in build_steps if step.get("id") == "surface")
    surface_code = _executable_bash(surface["run"])
    fingerprint = surface_code.index("surface-fingerprint")
    dormant = surface_code.index(
        '[ "$DIGEST_AWARE_CONVERGENCE_ENABLED" != "true" ]'
    )
    registry_read = surface_code.index("aws ecr batch-get-image")
    assert fingerprint < dormant < registry_read
    build_image = next(step for step in build_steps if step.get("id") == "build-image")
    assert "steps.surface.outputs.reuse != 'true'" in build_image["if"]
    surface_tag = next(
        tag for tag in build_image["with"]["tags"].splitlines()
        if "surface-v1-" in tag
    )
    assert "env.DIGEST_AWARE_CONVERGENCE_ENABLED == 'true'" in surface_tag
    predicate = next(
        step for step in build_steps
        if step.get("name") == "Create exact surface provenance predicate"
    )
    assert predicate["if"] == "steps.surface.outputs.reuse != 'true'"
    attestation = next(
        step for step in build_steps if step.get("name") == "Sign exact surface provenance"
    )
    assert attestation["if"] == (
        "env.DIGEST_AWARE_CONVERGENCE_ENABLED == 'true' && "
        "steps.surface.outputs.reuse != 'true'"
    )
    materialize = next(
        step for step in build_steps
        if step.get("name") == "Materialize one exact v3 service entry"
    )
    upload = next(
        step for step in build_steps
        if step.get("name") == "Upload exact v3 service entry"
    )
    assert "if" not in materialize
    assert "if" not in upload
    assert materialize["env"]["LOOKUP_TAG"] == "${{ steps.surface.outputs.lookup_tag }}"
    service_put = next(
        step for step in build_steps
        if step.get("name") == "Put exact v3 service entry to S3"
    )
    web_put = next(
        step for step in build_steps
        if step.get("name") == "Put exact v3 web deployment artifact to S3"
    )
    assert "if" not in service_put
    assert web_put["if"] == "matrix.image == 'web'"
    for step in (service_put, web_put):
        assert "aws s3api put-object" in step["run"]
        assert "--if-none-match" in step["run"]
        assert "--checksum-algorithm SHA256" in step["run"]
        for key in (
            "run-id", "run-attempt", "head-sha", "repository-id", "workflow-ref", "event",
        ):
            assert key in step["run"]
    web_upload = next(
        step for step in build_steps
        if step.get("name") == "Preserve the exact v3 web deployment artifact"
    )
    assert upload["continue-on-error"] is True
    assert web_upload["continue-on-error"] is True
    verify_steps = parsed["jobs"]["verify"]["steps"]
    for name in (
        "Read exact v3 service entries from S3",
        "Read exact v3 web deployment artifact from S3",
    ):
        step = next(candidate for candidate in verify_steps if candidate.get("name") == name)
        assert "if" not in step
        for key in (
            "run-id", "run-attempt", "head-sha", "repository-id", "workflow-ref", "event",
        ):
            assert key in step["run"]
    writer = next(
        step for step in verify_steps
        if step.get("name") == "Write the immutable five-service staging supply set"
    )
    assert writer["run"].count("--service-entry") == 5
    assert "generate-v3" in writer["run"]
    assert "leaf.staging-supply-set.v1" not in writer["run"]


def test_digest_aware_relay_requires_consumer_marker_and_exact_surface_receipts() -> None:
    relay_path = WORKFLOW.parent / "dispatch-staging-deploys.yml"
    parsed = _strict_yaml(relay_path.read_text(encoding="utf-8"))
    job = parsed["jobs"]["dispatch"]
    assert job["env"]["DIGEST_AWARE_CONVERGENCE_ENABLED"] == "true"
    build = _strict_yaml(WORKFLOW.read_text(encoding="utf-8"))
    assert build["env"]["DIGEST_AWARE_CONVERGENCE_ENABLED"] == "false"
    assert job["env"]["DIGEST_AWARE_CONSUMER_MARKER"] == (
        "leaf.staging-digest-aware-consumer.v1"
    )
    assert job["env"]["CONSUMER_CONTRACT_WORKFLOW"] == (
        "publish-leaf-platform-staging-consumer-contract.yml"
    )
    contract_step = next(
        step for step in job["steps"]
        if step.get("name") == "Read the provider-associated Terraform consumer contract"
    )
    assert contract_step["env"]["GH_TOKEN"] == "${{ secrets.TERRAFORM_REPO_TOKEN }}"
    contract_code = _executable_bash(contract_step["run"])
    assert "actions/workflows/$CONSUMER_CONTRACT_WORKFLOW/runs" in contract_code
    assert "actions/runs/$RUN_ID/artifacts" in contract_code
    assert "actions/artifacts/$ARTIFACT_ID/zip" in contract_code
    assert "contents/" not in contract_code
    assert "branches/main" not in contract_code
    assert 'steps.manifest.outputs.schema == \'leaf.staging-supply-set.v3\'' in _folded(
        contract_step["if"]
    )
    deploy_step = _relay_deploy_step(job)
    assert deploy_step["env"]["CONSUMER_CONTRACT_B64"] == (
        "${{ steps.consumer_contract.outputs.consumer_contract_b64 }}"
    )
    assert deploy_step["env"]["TF_CONTRACT_HEAD"] == (
        "${{ steps.consumer_contract.outputs.terraform_head_sha }}"
    )
    assert deploy_step["env"]["TF_CONSUMER_BLOB"] == (
        "${{ steps.consumer_contract.outputs.deploy_workflow_blob }}"
    )
    code = _executable_bash(deploy_step["run"])
    assert 'repos/$INFRA_REPO/contents/' not in code
    assert 'repos/$INFRA_REPO/branches/main' not in code
    assert '-f "digest_aware_reconcile=true"' in code
    assert code.count(
        'dispatch_args+=(-f "supply_evidence_b64=$SUPPLY_EVIDENCE_B64")'
    ) == 1
    assert '-f "convergence_id=$CONVERGENCE_ID"' in code
    assert '-f "consumer_contract_b64=$CONSUMER_CONTRACT_B64"' in code
    assert 'repos/$INFRA_REPO/compare/' not in code
    assert 'actions/runs/$latest/artifacts?per_page=100' in code
    assert 'actions/artifacts/$artifact_id/zip' in code
    assert "consumer semantics changed" in code
    assert "producer workflow changed" in code
    assert "payload digest" in code
    for removed_field in (
        "expected_image_digest=",
        "component_producer_source_revision=",
        "component_producer_source_tree=",
        "surface_fingerprint=",
        "recipe_fingerprint=",
        "producer_workflow_path=",
        "producer_workflow_blob=",
        "producer_run_id=",
        "producer_run_attempt=",
        "provenance_subject=",
        "provenance_digest=",
        "release_source_revision=",
        "release_source_tree=",
        "supply_set_artifact_id=",
        "supply_set_artifact_name=",
        "supply_set_sha256=",
    ):
        assert f'-f "{removed_field}' not in code
    assert 'OUTCOME=$(jq -er \'.outcome\'' in code
    assert 'if [ "$OUTCOME" = "deployed" ]' in code
    assert "DEPLOYED_ANY=true" in code
    assert 'schema: "leaf.staging-converged.v2"' in code
    assert "candidate_supply_set: $supply[0]" in code
    assert 'full_fleet_identity_stamped: false' in code
    assert 'harness: "not_automatically_reconciled"' in code


def test_relay_selects_only_successful_consumer_contract_producer_runs() -> None:
    # One failed or still-running Terraform producer run must not block staging:
    # both selections read the newest completed/success run, like the Python
    # convergence path's `status: success` query.
    job = _strict_yaml(
        (WORKFLOW.parent / "dispatch-staging-deploys.yml").read_text(encoding="utf-8")
    )["jobs"]["dispatch"]
    contract_code = _executable_bash(next(
        step for step in job["steps"]
        if step.get("name") == "Read the provider-associated Terraform consumer contract"
    )["run"])
    deploy_code = _executable_bash(_relay_deploy_step(job)["run"])
    latest = re.search(
        r"require_contract_still_latest\(\) \{\n(.*?)\n\s*latest=\$\(", deploy_code, re.S
    )
    assert latest, "require_contract_still_latest's producer run query is missing"
    runs_url = (
        "actions/workflows/$CONSUMER_CONTRACT_WORKFLOW/runs"
        "?branch=main&event=push&status=success&per_page=100"
    )
    for label, code in (("contract step", contract_code), ("deploy step", latest.group(1))):
        assert code.count(runs_url) == 1, label
        assert "for read in 1 2 3; do" in code, label
        assert "runs?branch=main&event=push&per_page=100" not in code, label
        normalized = code.replace('\\"', '"')
        assert '.status == "completed"' in normalized, label
        assert '.conclusion == "success"' in normalized, label
        filtered = normalized.index('.conclusion == "success"')
        assert filtered < normalized.index("sort_by(-.id)"), label
    assert "missing successful contract producer run" in contract_code
    assert '[[ "$READ_ID" =~ ^[1-9][0-9]*$ ]]' in contract_code
    assert "::error::The Terraform consumer-contract listing returned a malformed run id." in contract_code
    assert contract_code.index('[[ "$READ_ID" =~ ^[1-9][0-9]*$ ]]') < contract_code.index('-gt "$RUN_ID"')
    assert '[ "$READ_ID" -gt "$RUN_ID" ]' in contract_code
    assert 'RUN_ID="$READ_ID"' in contract_code
    assert 'cp consumer-contract-read.json consumer-contract-runs.json' in contract_code
    assert '[ "$read_id" -gt "$newest" ]' in latest.group(1)
    assert 'latest_json="$read_json"' in latest.group(1)
    # A newer successful run still walks the successor path, and the fetched run
    # is still required to be terminal success.
    assert '[ "$state" = "completed success" ]' in deploy_code
    assert 'if [ "$latest" -gt "$TF_CONTRACT_RUN_ID" ]; then' in deploy_code
    assert '[[ "$latest" =~ ^[1-9][0-9]*$ ]]' in deploy_code
    assert '[[ "$TF_CONTRACT_RUN_ID" =~ ^[1-9][0-9]*$ ]]' in deploy_code


def test_relay_accepts_only_byte_equivalent_newer_consumer_contract() -> None:
    relay = _strict_yaml(
        (WORKFLOW.parent / "dispatch-staging-deploys.yml").read_text(
            encoding="utf-8"
        )
    )
    code = _executable_bash(_relay_deploy_step(relay["jobs"]["dispatch"])["run"])
    match = re.search(
        r"python3 - <<'CONTRACT_SUCCESSOR_PY'\n(.*?)\n\s*CONTRACT_SUCCESSOR_PY",
        code,
        re.S,
    )
    assert match, "newer consumer-contract validator heredoc missing"
    validator = textwrap.dedent(match.group(1))
    consumer = {
        "contract_schema_path": "contract/leaf-platform-staging-consumer-contract.v1.schema.json",
        "contract_schema_blob": "b" * 40,
        "contract_version": 1,
        "deploy_workflow_path": ".github/workflows/deploy-leaf-platform-staging.yml",
        "deploy_workflow_blob": "c" * 40,
        "pins": {
            "deployment_environment": "aws-apply",
            "digest_aware_marker": "leaf.staging-digest-aware-consumer.v1",
            "mutation_group": "leaf-platform-staging-ecs-mutation",
        },
    }
    workflow_blob = "d" * 40
    bound = {
        "contract": {
            "consumer": consumer,
            "producer": {"workflow_blob": workflow_blob},
        }
    }
    encoded = base64.urlsafe_b64encode(_canonical_json(bound)).rstrip(b"=").decode()
    run_id = 31940000001
    attempt = 1
    head = "e" * 40

    def contract() -> dict:
        value = {
            "artifact": {"file": "consumer-contract.json", "name": "contract"},
            "consumer": json.loads(json.dumps(consumer)),
            "producer": {
                "repository": "LEAF-Solar-Design/leaf-automation-aws-terraform",
                "workflow_path": ".github/workflows/publish-leaf-platform-staging-consumer-contract.yml",
                "workflow_blob": workflow_blob,
                "run_id": run_id,
                "run_attempt": attempt,
                "event": "push",
                "branch": "main",
                "head_sha": head,
                "head_tree": "f" * 40,
            },
            "schema": "leaf.platform-staging-consumer-contract.v1",
            "version": 1,
        }
        value["payload_sha256"] = hashlib.sha256(_canonical_json(value)).hexdigest()
        return value

    def accepted(value: dict) -> bool:
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "newer-consumer-contract.json").write_bytes(
                _canonical_json(value)
            )
            env = os.environ.copy()
            env.update({
                "CONSUMER_CONTRACT_B64": encoded,
                "LATEST_CONTRACT_RUN_ID": str(run_id),
                "LATEST_CONTRACT_RUN_ATTEMPT": str(attempt),
                "LATEST_CONTRACT_HEAD": head,
            })
            return subprocess.run(
                [sys.executable, "-c", validator],
                cwd=tmp,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            ).returncode == 0

    assert accepted(contract())
    for mutate in (
        lambda value: value["consumer"].update(deploy_workflow_blob="0" * 40),
        lambda value: value["producer"].update(workflow_blob="0" * 40),
        lambda value: value["producer"].update(head_sha="0" * 40),
        lambda value: value.update(payload_sha256="0" * 64),
    ):
        rejected = contract()
        mutate(rejected)
        assert not accepted(rejected)


def _consumer_contract_validator_python() -> str:
    relay = _strict_yaml(
        (WORKFLOW.parent / "dispatch-staging-deploys.yml").read_text(
            encoding="utf-8"
        )
    )
    step = next(
        item for item in relay["jobs"]["dispatch"]["steps"]
        if item.get("name")
        == "Read the provider-associated Terraform consumer contract"
    )
    match = re.search(r"python3 - <<'PY'\n(.*?)\n\s*PY", step["run"], re.S)
    assert match, "consumer contract validator heredoc missing"
    return textwrap.dedent(match.group(1))


def _canonical_json(value) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")


def _run_consumer_contract_fixture(
    *, run_change=None, contract_change=None, artifact_change=None, duplicate=False
):
    run_id = 31770000001
    attempt = 2
    head = "a" * 40
    name = f"leaf-platform-staging-consumer-contract-run-{run_id}-attempt-{attempt}"
    contract = {
        "artifact": {"file": "consumer-contract.json", "name": name},
        "consumer": {
            "contract_schema_path": "contract/leaf-platform-staging-consumer-contract.v1.schema.json",
            "contract_schema_blob": "b" * 40,
            "contract_version": 1,
            "deploy_workflow_path": ".github/workflows/deploy-leaf-platform-staging.yml",
            "deploy_workflow_blob": "c" * 40,
            "pins": {
                "deployment_environment": "aws-apply",
                "digest_aware_marker": "leaf.staging-digest-aware-consumer.v1",
                "mutation_group": "leaf-platform-staging-ecs-mutation",
            },
        },
        "producer": {
            "repository": "LEAF-Solar-Design/leaf-automation-aws-terraform",
            "workflow_path": ".github/workflows/publish-leaf-platform-staging-consumer-contract.yml",
            "workflow_blob": "d" * 40,
            "run_id": run_id,
            "run_attempt": attempt,
            "event": "push",
            "branch": "main",
            "head_sha": head,
            "head_tree": "e" * 40,
        },
        "schema": "leaf.platform-staging-consumer-contract.v1",
        "version": 1,
    }
    if contract_change:
        contract_change(contract)
    unsigned = dict(contract)
    unsigned.pop("payload_sha256", None)
    contract["payload_sha256"] = hashlib.sha256(_canonical_json(unsigned)).hexdigest()
    raw_contract = _canonical_json(contract) + b"\n"

    run = {
        "id": run_id,
        "run_attempt": attempt,
        "repository": {"full_name": "LEAF-Solar-Design/leaf-automation-aws-terraform"},
        "path": ".github/workflows/publish-leaf-platform-staging-consumer-contract.yml",
        "event": "push",
        "head_branch": "main",
        "head_sha": head,
        "status": "completed",
        "conclusion": "success",
    }
    if run_change:
        run_change(run)

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        archive_path = root / "consumer-contract.zip"
        with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr("consumer-contract.json", raw_contract)
            if duplicate:
                bundle.writestr("foreign.json", b"{}")
        archive_sha = hashlib.sha256(archive_path.read_bytes()).hexdigest()
        artifact = {
            "archive_download_url": "https://api.github.com/artifacts/9207000001/zip",
            "created_at": "2026-08-14T00:00:00Z",
            "digest": f"sha256:{archive_sha}",
            "expired": False,
            "expires_at": "2026-09-13T00:00:00Z",
            "id": 9207000001,
            "name": name,
            "node_id": "artifact-node",
            "size_in_bytes": len(archive_path.read_bytes()),
            "updated_at": "2026-08-14T00:00:01Z",
            "url": "https://api.github.com/artifacts/9207000001",
            "workflow_run": {
                "head_branch": "main",
                "head_repository_id": 1,
                "head_sha": head,
                "id": run_id,
                "repository_id": 2,
            },
        }
        if artifact_change:
            artifact_change(artifact)
        (root / "consumer-contract-run.json").write_text(
            json.dumps(run), encoding="utf-8"
        )
        (root / "consumer-contract-artifact.json").write_text(
            json.dumps(artifact), encoding="utf-8"
        )
        output = root / "github-output"
        completed = subprocess.run(
            [sys.executable, "-c", _consumer_contract_validator_python()],
            cwd=root,
            env={**os.environ, "GITHUB_OUTPUT": str(output)},
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        return completed.returncode, completed.stdout, (
            output.read_text(encoding="utf-8") if output.exists() else ""
        )


def test_provider_consumer_contract_validator_accepts_real_shape() -> None:
    rc, output, github_output = _run_consumer_contract_fixture()
    assert rc == 0, output
    assert "Validated one provider-associated Terraform consumer contract" in output
    assert "consumer_contract_b64=" in github_output
    assert "terraform_head_sha=" + "a" * 40 in github_output
    assert "deploy_workflow_blob=" + "c" * 40 in github_output
    encoded = next(
        line.split("=", 1)[1]
        for line in github_output.splitlines()
        if line.startswith("consumer_contract_b64=")
    )
    assert re.fullmatch(r"[A-Za-z0-9_-]+", encoded)
    assert "=" not in encoded
    envelope = json.loads(
        base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    )
    assert envelope["schema"] == (
        "leaf.platform-staging-consumer-contract-dispatch.v1"
    )


def test_provider_consumer_contract_validator_fails_closed_on_rebinding() -> None:
    cases = (
        {"run_change": lambda run: run.update(path=".github/workflows/foreign.yml")},
        {"run_change": lambda run: run.update(conclusion="failure")},
        {"run_change": lambda run: run.update(head_sha="f" * 40)},
        {"artifact_change": lambda artifact: artifact.update(digest="sha256:" + "f" * 64)},
        {"artifact_change": lambda artifact: artifact.update(expired=True)},
        {"artifact_change": lambda artifact: artifact.update(name="foreign")},
        {"contract_change": lambda contract: contract.update(authority_digest="f" * 64)},
        {"contract_change": lambda contract: contract["consumer"]["pins"].update(digest_aware_marker="foreign")},
        {"duplicate": True},
    )
    for case in cases:
        rc, output, github_output = _run_consumer_contract_fixture(**case)
        assert rc != 0, (case, output)
        assert github_output == "", (case, github_output)


def test_digest_aware_relay_enables_only_v3_and_keeps_v1_v2_compatibility() -> None:
    relay = (WORKFLOW.parent / "dispatch-staging-deploys.yml").read_text(
        encoding="utf-8"
    )
    executable = _executable_bash(relay)
    assert "leaf.staging-supply-set.v1|leaf.staging-supply-set.v2" in executable
    assert "leaf.staging-supply-set.v3" in executable
    assert 'if [ "$SUPPLY_SCHEMA" = "leaf.staging-supply-set.v3" ]' in executable
    assert executable.count('-f "digest_aware_reconcile=true"') == 1
    assert executable.count(
        'dispatch_args+=(-f "supply_evidence_b64=$SUPPLY_EVIDENCE_B64")'
    ) == 1
    assert (
        "V3 supply set arrived while its source-controlled consumer handshake is dormant"
        in executable
    )
    assert 'schema: "leaf.staging-converged.v1"' in executable


def _mq_source(doc: dict) -> str:
    return _executable_bash(next(
        step["run"] for step in doc["jobs"]["prepare"]["steps"]
        if step.get("id") == "source"
    ))


def _mq_group_arm(doc: dict) -> str:
    source = _mq_source(doc)
    return source.split('if [ -n "$SPECULATIVE_GROUP_HEAD" ]; then', 1)[1].split(
        'if [[ ! "$SPECULATIVE_PR_NUMBER"', 1
    )[0]


def _mq_falsify(check, mutations, *, dispatcher=False) -> None:
    """Each row proves its own pin rejects a concrete broken workflow."""
    path = WORKFLOW.parent / "speculate-platform-images.yml" if dispatcher else WORKFLOW
    original = path.read_text(encoding="utf-8")
    check(_strict_yaml(original))
    for old, new in mutations:
        assert old in original, ("merge-group fixture drift", old)
        mutant = original.replace(old, new)
        assert mutant != original
        try:
            check(_strict_yaml(mutant))
        except AssertionError:
            continue
        raise AssertionError(f"merge-group pin accepted mutation: {old!r}")


def test_merge_group_requires_speculative_mode() -> None:
    def check(doc):
        code = _mq_source(doc)
        assert re.search(
            r'if \[ -n "\$SPECULATIVE_GROUP_HEAD" \] && \[ "\$SPECULATIVE_INPUT" != "true" \]; then\s*'
            r'echo "::error::speculative_group_head requires speculative=true\."\s*'
            r'exit 1\s*fi',
            code,
        )
        assert code.index('speculative_group_head requires speculative=true.') < code.index('QUEUE=')
    _mq_falsify(check, [
        ('[ "$SPECULATIVE_INPUT" != "true" ]', '[ "$SPECULATIVE_INPUT" = "true" ]'),
    ])


def test_merge_group_requires_exactly_one_selector() -> None:
    def check(doc):
        code = _mq_source(doc)
        assert re.search(
            r'if \{ \[ -n "\$SPECULATIVE_PR_NUMBER" \] && \[ -n "\$SPECULATIVE_GROUP_HEAD" \]; \} \|\|\s*'
            r'\{ \[ -z "\$SPECULATIVE_PR_NUMBER" \] && \[ -z "\$SPECULATIVE_GROUP_HEAD" \]; \}; then\s*'
            r'echo "::error::Speculative builds require exactly one[^\n]+\n\s*exit 1\s*fi',
            code,
        )
        assert code.index('if [ "$GITHUB_REF" != "refs/heads/main" ]') < code.index("QUEUE=")
    _mq_falsify(check, [
        ('[ -n "$SPECULATIVE_PR_NUMBER" ] && [ -n "$SPECULATIVE_GROUP_HEAD" ]',
         '[ -n "$SPECULATIVE_PR_NUMBER" ] && [ -z "$SPECULATIVE_GROUP_HEAD" ]'),
        ('[ -z "$SPECULATIVE_PR_NUMBER" ] && [ -z "$SPECULATIVE_GROUP_HEAD" ]',
         '[ -z "$SPECULATIVE_PR_NUMBER" ] && [ -n "$SPECULATIVE_GROUP_HEAD" ]'),
    ])


def test_merge_group_live_queue_and_superseded_exit() -> None:
    def check(doc):
        code = _mq_group_arm(doc)
        for token in ('QUEUE=$(gh api graphql', 'repository(owner: $owner, name: $name)',
                      'mergeQueue(branch: "main")', 'entries(first: 50)',
                      'nodes { headCommit { oid } baseCommit { oid } pullRequest { number } }',
                      '.value.headCommit.oid == $head', '(.errors // [] | length) == 0'):
            assert token in code
        assert re.search(r'if \[ -z "\$GROUP_ENTRY" \]; then\s*echo [^\n]+\s*'
                         r'echo "superseded=true" >> "\$GITHUB_OUTPUT"\s*exit 0\s*fi', code)
        assert code.index('echo "superseded=true"') < code.index('fetch --no-tags')
        assert doc["jobs"]["prepare"]["steps"][0]["with"]["ref"] == (
            "${{ inputs.speculative_group_head && github.sha || inputs.source_sha || github.sha }}"
        )
    _mq_falsify(check, [
        ('mergeQueue(branch: "main")', 'mergeQueue(branch: "other")'),
        ('.value.headCommit.oid == $head', '.value.baseCommit.oid == $head'),
        ('echo "superseded=true"', 'echo "superseded=false"'),
    ])


def test_merge_group_arm_has_no_pr_or_label_read() -> None:
    def check(doc):
        code = _mq_group_arm(doc)
        assert not re.search(r'pulls/|labels|api_get|\.head\.sha|SPECULATIVE_PR_NUMBER', code)
        assert re.search(r'exit 0\s*fi\s*$', code)
    _mq_falsify(check, [
        ('QUEUE=$(gh api graphql', 'PULL=$(api_get "repos/$GITHUB_REPOSITORY/pulls/1")\n              QUEUE=$(gh api graphql'),
        ('QUEUE=$(gh api graphql', 'LABELS=$(gh api "repos/$GITHUB_REPOSITORY/issues/1/labels")\n              QUEUE=$(gh api graphql'),
    ])


def test_merge_group_fetch_binds_head_base_members_and_candidate() -> None:
    def check(doc):
        code = _mq_group_arm(doc)
        for token in ('[[ "$SPECULATIVE_GROUP_HEAD" =~ ^[0-9a-f]{40}$ ]]',
                      '[ "$SOURCE_SHA_INPUT" = "$SPECULATIVE_GROUP_HEAD" ]',
                      'fetch --no-tags --depth=2 origin "$SPECULATIVE_GROUP_HEAD"',
                      'GROUP_SHA=$(git rev-parse FETCH_HEAD)',
                      '[ "$GROUP_SHA" != "$SPECULATIVE_GROUP_HEAD" ]',
                      '[ "$(git rev-parse --verify "$GROUP_SHA^1")" != "$GROUP_BASE" ]',
                      'nodes[:($index + 1)]', 'map(.pullRequest.number)', 'join(",")',
                      'git checkout --quiet "$GROUP_SHA"', 'echo "sha=$GROUP_SHA"',
                      'echo "group_members=$GROUP_MEMBERS"', 'echo "group_base=$GROUP_BASE"'):
            assert token in code
        for key in ("group_members", "group_base"):
            assert doc["jobs"]["prepare"]["outputs"][key] == "${{ steps.source.outputs." + key + " }}"
        mint = next(s for s in doc["jobs"]["speculate-manifest"]["steps"] if s.get("id") == "evidence")
        assert '--release-source-revision "${{ needs.prepare.outputs.source_sha }}"' in mint["run"]
    _mq_falsify(check, [
        ('"$GROUP_SHA^1"', '"$GROUP_SHA^2"'),
        ('nodes[:($index + 1)]', 'nodes[:$index]'),
        ('echo "sha=$GROUP_SHA"', 'echo "sha=$SOURCE_SHA_INPUT"'),
    ])


def test_merge_group_speculate_checkouts_keep_exact_sha_guard() -> None:
    def check(doc):
        for name in ("speculate", "speculate-manifest"):
            steps = doc["jobs"][name]["steps"]
            checkout = next(s for s in steps if s.get("uses") == "actions/checkout@v4")
            assert checkout["with"]["ref"] == (
                "${{ inputs.speculative_group_head || format('refs/pull/{0}/merge', inputs.speculative_pr_number) }}"
            )
            assert checkout["with"]["persist-credentials"] is False
            guard = next(s for s in steps if s.get("name") == "Require the same merge preview prepare resolved")
            assert '[ "$checked_out" != "$PREPARED_SHA" ]' in _executable_bash(guard["run"])
            assert guard["env"]["PREPARED_SHA"] == "${{ needs.prepare.outputs.source_sha }}"
    _mq_falsify(check, [
        ("inputs.speculative_group_head || format('refs/pull/{0}/merge'", "inputs.source_sha || format('refs/pull/{0}/merge'"),
        ('[ "$checked_out" != "$PREPARED_SHA" ]', '[ "$checked_out" = "$PREPARED_SHA" ]'),
    ])


def test_merge_group_concurrency_preserves_pr_and_handoff_keys() -> None:
    def check(doc):
        key = doc["concurrency"]["group"]
        assert "inputs.speculative && inputs.speculative_group_head && format('speculative-mg-{0}', inputs.speculative_group_head)" in key
        assert "format('speculative-pr-{0}', inputs.speculative_pr_number)" in key
        assert "format('handoff-run-{0}', github.run_id)" in key
    _mq_falsify(check, [("format('speculative-mg-{0}', inputs.speculative_group_head)",
                         "format('speculative-pr-{0}', inputs.speculative_group_head)")])


def test_merge_group_duplicate_supply_set_guard_precedes_mint_and_upload() -> None:
    def check(doc):
        job = doc["jobs"]["speculate-manifest"]
        assert job["concurrency"] == {
            "group": "speculative-supply-set-${{ needs.prepare.outputs.source_tree }}",
            "cancel-in-progress": False,
        }
        assert job["permissions"]["actions"] == "read"
        steps = job["steps"]
        mint = next(s for s in steps if s.get("id") == "evidence")
        code = _executable_bash(mint["run"])
        group, legacy = code.split('if [ "$GROUP_MODE" = "true" ]; then', 1)[1].split("\nelse\n", 1)
        assert 'aws s3api list-objects-v2 --bucket "$MQ_TRANSPORT_BUCKET"' in group
        assert 'key="${MQ_TRANSPORT_PREFIX}supply-set/$SOURCE_TREE.json"' in group
        assert '--prefix "$key" --max-keys 1' in group
        assert 'any(.Contents[]?; .Key == $key)' in group
        assert 'EXISTING="supply-set/$SOURCE_TREE.json"' in group
        assert "gh api" not in group
        for token in ('gh api --paginate --slurp', 'spec-v3-supply-set-$SOURCE_TREE',
                      '.name == $name', '.expired == false', 'fromdateiso8601) > now',
                      '.workflow_run.repository_id == $repo', '.workflow_run.head_repository_id == $repo',
                      '.workflow_run.id != $run'):
            assert token in legacy
        assert re.search(r'if \[ -n "\$EXISTING" \]; then\s*echo "::notice::[^\n]*\$EXISTING[^\n]*\n\s*exit 0\s*fi', code)
        assert code.index('echo "complete=false"') < code.index('EXISTING=') < code.index('generate-v3') < code.index('echo "complete=true"')
        upload = next(s for s in steps if s.get("uses") == "actions/upload-artifact@v4")
        assert steps.index(mint) < steps.index(upload)
        assert upload["if"] == "steps.evidence.outputs.complete == 'true'"
    _mq_falsify(check, [
        ('EXISTING="supply-set/$SOURCE_TREE.json"', 'EXISTING=""'),
        ('.workflow_run.id != $run', '.workflow_run.id == $run'),
        ('[ -n "$EXISTING" ]', '[ -z "$EXISTING" ]'),
        ('fromdateiso8601) > now', 'fromdateiso8601) < now'),
    ])


def test_speculative_tag_readiness_is_minted_from_digests_not_v3_evidence() -> None:
    """The readiness record must survive a v3 duplicate-guard skip.

    The v3 supply-set upload is gated on `steps.evidence`, which exits early
    (complete=false) whenever another run already minted that TREE's
    artifact -- even if that other run prepared a different SOURCE. Gating
    the readiness record on the same output would let the relay wait
    forever for a record this run will never mint. It must gate on
    `steps.digests` instead, which is true whenever THIS run's own tag has
    all five images, duplicate v3 evidence or not.
    """

    def check(doc):
        steps = doc["jobs"]["speculate-manifest"]["steps"]
        digests = next(s for s in steps if s.get("id") == "digests")
        v3_upload = next(
            s for s in steps
            if s.get("uses") == "actions/upload-artifact@v4"
            and "spec-v3-supply-set" in str(s.get("with", {}))
        )
        materialize = next(s for s in steps if s.get("id") == "readiness")
        readiness_upload = next(
            s for s in steps
            if s.get("uses") == "actions/upload-artifact@v4"
            and "spec-tag-readiness" in str(s.get("with", {}))
        )
        assert steps.index(v3_upload) < steps.index(materialize) < steps.index(readiness_upload)
        assert materialize["if"] == "steps.digests.outputs.complete == 'true'"
        assert readiness_upload["if"] == "steps.digests.outputs.complete == 'true'"
        assert "steps.evidence" not in str(materialize)
        assert "steps.evidence" not in str(readiness_upload)
        digests_code = _executable_bash(digests["run"])
        assert digests_code.index('echo "complete=false"') < digests_code.index("exit 0")
        assert readiness_upload["with"]["name"] == (
            "spec-tag-readiness-${{ needs.prepare.outputs.source_tree }}"
            "-${{ needs.prepare.outputs.source_sha }}"
        )
        assert readiness_upload["with"]["if-no-files-found"] == "error"
        assert readiness_upload["with"]["retention-days"] == 3
        materialize_code = _executable_bash(materialize["run"])
        assert "leaf.speculative-tag-readiness.v1" in materialize_code
        for field in (
            "source_sha", "source_tree", "image_tag",
            "producer_run_id", "producer_run_attempt", "repository_id",
        ):
            assert field in materialize_code
    _mq_falsify(check, [
        ("id: readiness\n        if: steps.digests.outputs.complete == 'true'",
         "id: readiness\n        if: steps.evidence.outputs.complete == 'true'"),
        ("- name: Upload the speculative tag-readiness record\n        if: steps.digests.outputs.complete == 'true'",
         "- name: Upload the speculative tag-readiness record\n        if: steps.evidence.outputs.complete == 'true'"),
    ])


def test_merge_group_dispatches_exact_head_on_main_without_pr_input() -> None:
    def check(doc):
        assert doc[True]["merge_group"] == {"types": ["checks_requested"]}
        assert "format('mg-{0}', github.event.merge_group.head_sha)" in doc["concurrency"]["group"]
        job = doc["jobs"]["dispatch-group"]
        assert job["if"] == "github.event_name == 'merge_group'"
        assert job["steps"][0]["with"] == {
            "ref": "${{ github.event.merge_group.head_sha }}",
            "fetch-depth": 2, "persist-credentials": False,
        }
        step = job["steps"][2]
        assert step["name"] == "Dispatch the merge-group build on the main ref"
        assert step["if"] == "steps.decide.outputs.dispatch == 'true'"
        assert step["env"]["HEAD_SHA"] == "${{ github.event.merge_group.head_sha }}"
        code = _executable_bash(step["run"])
        for token in ('if gh workflow run build-platform-images.yml', '--ref main',
                      '-f "source_sha=$HEAD_SHA"', '-f "speculative=true"',
                      '-f "speculative_group_head=$HEAD_SHA"; then', '::warning::Speculative dispatch failed'):
            assert token in code
        assert 'speculative_pr_number' not in code
    _mq_falsify(check, [
        ('--ref main', '--ref candidate'),
        ('-f "speculative_group_head=$HEAD_SHA"', '-f "speculative_pr_number=1"'),
    ], dispatcher=True)


def test_merge_group_docs_noop_uses_trusted_parent_and_fails_open() -> None:
    def check(doc):
        job = doc["jobs"]["dispatch-group"]
        decide = job["steps"][1]
        assert decide.get("id") == "decide"
        code = _executable_bash(decide["run"])
        for token in ('DISPATCH=true', "git show 'HEAD^1:scripts/docs_noop_filter.py'",
                      'git diff --no-renames --name-only HEAD^1 HEAD',
                      'python3 "$RUNNER_TEMP/docs_noop_filter.py"',
                      'if [ "$VERDICT" = "skip" ]; then', 'DISPATCH=false'):
            assert token in code
        # The verdict must surface as the DISPATCH STEP'S OWN conclusion:
        # mq-supply's docs-only shortcut (merge-queue.yml) accepts a docs-only
        # group only when the step named "Dispatch the merge-group build on
        # the main ref" concluded "skipped". An in-step decision that exits 0
        # concludes "success" and ejects every docs-only group after the
        # 20-minute supply-set wait (measured three times on PR #1219's
        # groups, 2026-09-13), so the skip is a step-level if, never an
        # in-step exit 0.
        assert 'echo "dispatch=$DISPATCH" >> "$GITHUB_OUTPUT"' in code
        assert 'exit 0' not in code
        assert 'gh workflow run' not in code
        assert code.index('DISPATCH=true') < code.index('DISPATCH=false') < code.index('echo "dispatch=$DISPATCH"')
        assert 'python3 scripts/' not in code
        dispatch = job["steps"][2]
        assert dispatch["name"] == "Dispatch the merge-group build on the main ref"
        assert dispatch["if"] == "steps.decide.outputs.dispatch == 'true'"
    _mq_falsify(check, [
        ("HEAD^1:scripts/docs_noop_filter.py", "HEAD:scripts/docs_noop_filter.py"),
        ('git diff --no-renames --name-only HEAD^1 HEAD', 'git diff --name-only HEAD^1 HEAD'),
        ('DISPATCH=false', 'DISPATCH=true'),
        ("if: steps.decide.outputs.dispatch == 'true'", "if: always()"),
    ], dispatcher=True)


def _mq_transport_code(doc, job, step_id="evidence"):
    return _executable_bash(next(
        s["run"] for s in doc["jobs"][job]["steps"]
        if s.get("id") == step_id
    ))


def _mq_transport_puts(doc):
    return [
        s for job in ("speculate", "speculate-manifest")
        for s in doc["jobs"][job]["steps"]
        if "aws s3api put-object" in s.get("run", "")
    ]


def test_mq_transport_puts_are_immutable_and_runner_attested() -> None:
    def check(doc):
        puts = _mq_transport_puts(doc)
        assert len(puts) == 4
        for step in puts:
            code = _executable_bash(step["run"]).replace("\\\n", "")
            assert "inputs.speculative_group_head != '' &&" in step["if"]
            command = next(l for l in code.splitlines() if "aws s3api put-object" in l)
            for flag in (
                '--bucket "$MQ_TRANSPORT_BUCKET"', '--key "$key"',
                "--if-none-match '*'", "--checksum-algorithm SHA256",
                '--metadata "run-id=$GITHUB_RUN_ID,run-attempt=$GITHUB_RUN_ATTEMPT,'
                'workflow-ref=$GITHUB_WORKFLOW_REF,repository-id=$GITHUB_REPOSITORY_ID,'
                'head-sha=$SOURCE_SHA,event=$GITHUB_EVENT_NAME"',
            ):
                assert flag in command
    _mq_falsify(check, [
        ("--if-none-match '*'", "--if-none-match ignored"),
        ("--checksum-algorithm SHA256", "--checksum-algorithm CRC32"),
        ("run-id=$GITHUB_RUN_ID,run-attempt=$GITHUB_RUN_ATTEMPT", "run-id=$FILE_RUN,run-attempt=$FILE_ATTEMPT"),
    ])


def test_mq_transport_writer_keys_are_validated_before_use() -> None:
    def check(doc):
        for step in _mq_transport_puts(doc):
            code = _executable_bash(step["run"])
            for variable, pattern in (
                ("SOURCE_TREE", "^[0-9a-f]{40}$"), ("SOURCE_SHA", "^[0-9a-f]{40}$"),
                ("GITHUB_RUN_ID", "^[1-9][0-9]*$"), ("GITHUB_RUN_ATTEMPT", "^[1-9][0-9]*$"),
            ):
                guard = f'[[ "$' + variable + f'" =~ {pattern} ]] || exit 1'
                assert guard in code
                assert code.index(guard) < code.index('key="')
            if "entry" in step["name"]:
                assert 'case "$IMAGE" in app|broker|canonical-worker|harness|web) ;; *) exit 1 ;; esac' in code
                assert code.index('case "$IMAGE"') < code.index('key="')
                assert "entries/$SOURCE_TREE/$SOURCE_SHA/$GITHUB_RUN_ID/$GITHUB_RUN_ATTEMPT/$IMAGE.json" in code
            if "web dist" in step["name"]:
                assert "web-dist/$SOURCE_TREE/$SOURCE_SHA/$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT/spec-web-dist.zip" in code
            if "readiness" in step["name"]:
                assert "readiness/$SOURCE_TREE/$SOURCE_SHA/$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT.json" in code
    _mq_falsify(check, [
        ('[[ "$SOURCE_TREE" =~ ^[0-9a-f]{40}$ ]] || exit 1', 'echo "invalid tree accepted"'),
        ('[[ "$GITHUB_RUN_ID" =~ ^[1-9][0-9]*$ ]] || exit 1', 'echo "invalid run accepted"'),
        ("$GITHUB_RUN_ID/$GITHUB_RUN_ATTEMPT/$IMAGE.json", "$IMAGE.json"),
    ])


def test_mq_transport_manifest_reads_own_run_and_missing_entry_is_benign() -> None:
    def check(doc):
        code = _mq_transport_code(doc, "speculate-manifest")
        for variable, pattern in (
            ("SOURCE_TREE", "^[0-9a-f]{40}$"), ("SOURCE_SHA", "^[0-9a-f]{40}$"),
            ("GITHUB_RUN_ID", "^[1-9][0-9]*$"), ("GITHUB_RUN_ATTEMPT", "^[1-9][0-9]*$"),
        ):
            guard = '[[ "$' + variable + f'" =~ {pattern} ]] || exit 1'
            assert guard in code
            assert code.index(guard) < code.index('key="')
        assert 'for image in app broker canonical-worker harness web; do' in code
        assert 'entries/$SOURCE_TREE/$SOURCE_SHA/$GITHUB_RUN_ID/$GITHUB_RUN_ATTEMPT/$image.json' in code
        assert '--prefix "$key" --max-keys 1' in code
        assert 'any(.Contents[]?; .Key == $key)' in code
        assert "matches=()" in code
        assert re.search(
            r'if \[ "\$\{#matches\[@\]\}" != "1" \]; then\s*'
            r'echo "::notice::Speculative \$image has [^\n]+\n\s*exit 0\s*fi', code
        )
        assert "grep -Eq" not in code
        assert re.search(r'cat "\$RUNNER_TEMP/mq-entry.err" >&2\s*exit 1', code)
        for binding in (".producer_run_id == $run", ".producer_run_attempt == $attempt",
                        '.Metadata["run-id"] == $run', '.Metadata["run-attempt"] == $attempt'):
            assert binding in code
        download = next(s for s in doc["jobs"]["speculate-manifest"]["steps"]
                        if s.get("uses") == "actions/download-artifact@v4")
        assert download["if"] == "inputs.speculative_group_head == ''"
    _mq_falsify(check, [
        ("$GITHUB_RUN_ID/$GITHUB_RUN_ATTEMPT/$image.json", "$image.json"),
        (".producer_run_id == $run", ".producer_run_id != $run"),
        ('echo "::notice::Speculative $image has', 'echo "::error::Speculative $image has'),
    ])


def test_mq_transport_duplicate_guard_uses_exact_listing_and_fails_closed_pre_s0() -> None:
    def check(doc):
        code = _mq_transport_code(doc, "speculate-manifest")
        group = code.split('if [ "$GROUP_MODE" = "true" ]; then', 1)[1].split("\nelse\n", 1)[0]
        assert 'aws s3api list-objects-v2 --bucket "$MQ_TRANSPORT_BUCKET"' in group
        assert 'supply-set/$SOURCE_TREE.json' in group
        assert 'EXISTING="supply-set/$SOURCE_TREE.json"' in group
        assert '--prefix "$key" --max-keys 1' in group
        assert 'any(.Contents[]?; .Key == $key)' in group
        assert "head-object" not in group and "get-object" not in group
        assert "grep" not in group
        assert re.search(r'cat "\$RUNNER_TEMP/mq-list.err" >&2\s*exit 1', group)
        assert "NoSuchBucket" not in group and "AccessDenied" not in group
        assert code.index("aws s3api list-objects-v2") < code.index('if [ -n "$EXISTING" ]') < code.index("generate-v3")
    _mq_falsify(check, [
        ("aws s3api list-objects-v2", "aws s3api head-object"),
        (".Key == $key", ".Key != $key"),
        ('EXISTING="supply-set/$SOURCE_TREE.json"', 'EXISTING=""'),
        ('cat "$RUNNER_TEMP/mq-list.err" >&2\n              exit 1',
         'cat "$RUNNER_TEMP/mq-list.err" >&2\n              exit 0'),
    ])


def test_mq_transport_supply_412_is_benign_and_readiness_independent() -> None:
    def check(doc):
        puts = _mq_transport_puts(doc)
        supply = next(s for s in puts if "supply set" in s["name"])
        code = _executable_bash(supply["run"])
        assert re.search(r'set \+e\s*aws s3api put-object', code)
        assert re.search(r'rc=\$\?\s*set -e\s*if \[ "\$rc" -ne 0 \]; then', code)
        assert r"'\(PreconditionFailed\)|\(412\)'" in code
        assert 'echo "::notice::Supply set already exists from another run; no duplicate will be minted."' in code
        assert re.search(r'else\s*cat "\$RUNNER_TEMP/mq-supply-put.err" >&2\s*exit "\$rc"', code)
        readiness = next(s for s in puts if "readiness" in s["name"])
        assert "steps.digests.outputs.complete == 'true'" in readiness["if"]
        assert "steps.evidence" not in str(readiness)
        for step in puts:
            if step is not supply:
                assert "set -euo pipefail" in step["run"]
                assert "set +e" not in step["run"]
                assert "PreconditionFailed" not in step["run"]
                assert "continue-on-error" not in step
    _mq_falsify(check, [
        (r"'\(PreconditionFailed\)|\(412\)'", r"'\(AccessDenied\)|\(412\)'"),
        ('exit "$rc"', 'exit 0'),
        ("inputs.speculative_group_head != '' && steps.digests.outputs.complete == 'true'",
         "inputs.speculative_group_head != '' && steps.evidence.outputs.complete == 'true'"),
    ])


def test_mq_transport_artifact_uploads_are_best_effort_only_in_group_mode() -> None:
    def check(doc):
        uploads = [
            s for job in ("speculate", "speculate-manifest")
            for s in doc["jobs"][job]["steps"]
            if s.get("uses") == "actions/upload-artifact@v4"
        ]
        assert len(uploads) == 4
        for step in uploads:
            assert step["continue-on-error"] == "$" + "{{ inputs.speculative_group_head != '' }}"
    _mq_falsify(check, [
        ("continue-on-error: $" + "{{ inputs.speculative_group_head != '' }}", "continue-on-error: true"),
        ("continue-on-error: $" + "{{ inputs.speculative_group_head != '' }}", "continue-on-error: false"),
    ])


def test_mq_transport_adopt_fallback_is_only_before_a_body() -> None:
    def check(doc):
        code = _mq_transport_code(doc, "adopt", "decide")
        assert code.index("aws s3api head-object") < code.index("aws s3api get-object") < code.index('artifact_name="')
        assert re.search(
            r'elif \[ -f spec-candidate/spec-v3-supply-set.json \]; then\s*'
            r'finish false "S3 supply body obtained but transfer failed"', code
        )
        assert 's3_body=true' in code and code.count("s3_body=false") == 1
        assert re.search(
            r'else\s*echo "::notice::adopt: S3 unavailable before a body; using artifact transport:'
            r'[^\n]+\n\s*artifact_name=', code
        )
        for reason in ("S3 supply checksum mismatch", "S3 metadata provenance invalid",
                       "S3 metadata changed during read", "S3 producer fields rebound",
                       "S3 web download failed after supply body"):
            assert f'finish false "{reason}"' in code
        assert re.search(r'if \[ "\$s3_body" != "true" \]; then\s*rm -rf spec-candidate', code)
        assert re.search(r'else\s*web_artifact_name=', code)
    _mq_falsify(check, [
        ('[ -f spec-candidate/spec-v3-supply-set.json ]', '[ -s spec-candidate/spec-v3-supply-set.json ]'),
        ('finish false "S3 supply checksum mismatch"', 's3_body=false'),
        ('finish false "S3 web download failed after supply body"', 'echo "fallback"'),
    ])


def test_mq_transport_adopt_provenance_uses_validated_metadata_ids() -> None:
    def check(doc):
        code = _mq_transport_code(doc, "adopt", "decide")
        for token in (
            'candidate_run="$(jq -er \'.Metadata["run-id"]\' spec-candidate/supply-head.json)"',
            'metadata_attempt="$(jq -er \'.Metadata["run-attempt"]\' spec-candidate/supply-head.json)"',
            '[[ "$candidate_run" =~ ^[1-9][0-9]*$ ]]',
            '[[ "$metadata_attempt" =~ ^[1-9][0-9]*$ ]]',
            '[[ "$metadata_source" =~ ^[0-9a-f]{40}$ ]]',
            '"repos/$GITHUB_REPOSITORY/actions/runs/$candidate_run"',
            '[ "$candidate_run_attempt" = "$metadata_attempt" ]',
            '.repository.id', '.head_repository.id',
            '.release_source_revision == $source',
            '.build_run_id == $run and .build_run_attempt == $attempt',
            '.producer_source_revision == $source',
            '.producer_run_id == $run and .producer_run_attempt == $attempt',
            '.Metadata["repository-id"] == $repo', '.Metadata["workflow-ref"] == $workflow',
            '.Metadata.event == "workflow_dispatch"',
            'web-dist/$tree/$candidate_source/$candidate_run-$candidate_run_attempt/spec-web-dist.zip',
        ):
            assert token in code
        assert code.index('[[ "$tree" =~ ^[0-9a-f]{40}$ ]]') < code.index('s3_key=')
        assert code.index('[[ "$candidate_run" =~ ^[1-9][0-9]*$ ]]') < code.index('actions/runs/$candidate_run')
        assert '[[ "$candidate_source" =~ ^[0-9a-f]{40}$ ]]' in code
        assert code.index('[[ "$candidate_source" =~ ^[0-9a-f]{40}$ ]]') < code.index('web_key=')
        for field, value in (("event", "workflow_dispatch"), ("head_branch", "main"),
                             ("status", "completed"), ("conclusion", "success")):
            assert f'\'.{field} // empty\' <<<"$run_record")" == "{value}"' in code
    _mq_falsify(check, [
        ('[ "$candidate_run_attempt" = "$metadata_attempt" ]', '[ "$candidate_run_attempt" != "$metadata_attempt" ]'),
        ('.build_run_id == $run and .build_run_attempt == $attempt', '.build_run_id == $run'),
        ('[[ "$candidate_source" =~ ^[0-9a-f]{40}$ ]]', '[[ "$candidate_source" =~ . ]]'),
    ])


def test_mq_transport_every_get_checks_sha256_bytes() -> None:
    def check(doc):
        manifest = _mq_transport_code(doc, "speculate-manifest")
        adopt = _mq_transport_code(doc, "adopt", "decide")
        for code, count in ((manifest, 1), (adopt, 2)):
            logical = code.replace("\\\n", "")
            commands = [l for l in logical.splitlines() if "aws s3api get-object" in l]
            assert len(commands) == count
            assert all("--checksum-mode ENABLED" in command for command in commands)
            assert code.count("openssl dgst -sha256 -binary") == count
            assert code.count("| base64 -w0)") == count
            assert code.count("jq -er '.ChecksumSHA256'") == count
            assert code.count('[ "$actual" = "$expected" ] ||') == count
        assert 'exit 1; }' in manifest
        assert 'finish false "S3 web checksum mismatch"' in adopt
        assert adopt.count("aws s3api list-objects-v2") == 2
        assert '--prefix "$s3_key" --max-keys 1' in adopt
        assert '--prefix "$web_key" --max-keys 1' in adopt
    _mq_falsify(check, [
        ("--checksum-mode ENABLED", "--checksum-mode DISABLED"),
        ("openssl dgst -sha256 -binary", "openssl dgst -sha1 -binary"),
        ('[ "$actual" = "$expected" ] ||', '[ "$actual" != "$expected" ] ||'),
    ])



def test_mq_transport_existence_uses_exact_listings_before_metadata_or_bytes() -> None:
    def check(doc):
        manifest = _mq_transport_code(doc, "speculate-manifest")
        adopt = _mq_transport_code(doc, "adopt", "decide")
        assert "head-object" not in manifest
        assert manifest.count("aws s3api list-objects-v2") == 2
        assert manifest.count("any(.Contents[]?; .Key == $key)") == 2
        assert adopt.count("any(.Contents[]?; .Key == $key)") == 2
        assert manifest.count('--prefix "$key" --max-keys 1') == 2
        assert '--prefix "$s3_key" --max-keys 1' in adopt
        assert '--prefix "$web_key" --max-keys 1' in adopt
        assert manifest.index("mq-entry-list.json") < manifest.index("aws s3api get-object")
        assert adopt.index("supply-list.json") < adopt.index("aws s3api head-object")
        assert adopt.index("web-list.json") < adopt.index('--key "$web_key"')
        assert "grep" not in manifest
        assert manifest.count("if ! aws s3api list-objects-v2") == 2
        assert adopt.count("if ! aws s3api list-objects-v2") == 2
        assert len(re.findall(r"cat spec-candidate/s3-error >&2\s*exit 1", adopt)) == 2
    _mq_falsify(check, [
        (".Key == $key", ".Key != $key"),
        ("--max-keys 1", "--max-keys 2"),
        ("aws s3api list-objects-v2", "aws s3api head-object"),
        ('cat spec-candidate/s3-error >&2\n            exit 1',
         'cat spec-candidate/s3-error >&2\n            exit 0'),
    ])


def test_mq_release_supply_set_is_published_by_both_producers() -> None:
    """Both producer arms publish the key CVE harvest reads (run 34643249943)."""
    doc = _strict_yaml(WORKFLOW.read_text(encoding="utf-8"))
    puts = []
    for producer in ("verify", "adopt"):
        job = doc["jobs"][producer]
        steps = job["steps"]
        found = [
            s for s in steps
            if s.get("name") == "Put release staging-supply-set.json to S3"
        ]
        assert len(found) == 1, producer
        put = found[0]
        puts.append(put)
        code = _executable_bash(put["run"])
        assert code.startswith("set -euo pipefail\n")
        key = ('key="${MQ_TRANSPORT_PREFIX}release/$SOURCE_SHA/'
               '$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT/staging-supply-set.json"')
        assert key in code
        for variable, pattern in (
            ("SOURCE_SHA", "^[0-9a-f]{40}$"),
            ("GITHUB_RUN_ID", "^[1-9][0-9]*$"),
            ("GITHUB_RUN_ATTEMPT", "^[1-9][0-9]*$"),
        ):
            guard = '[[' + f' "${variable}" =~ {pattern} ]] || exit 1'
            assert guard in code
            assert code.index(guard) < code.index(key) < code.index("aws s3api put-object")
        logical = code.replace("\\\n", "")
        command = next(l for l in logical.splitlines() if l.startswith("aws s3api put-object"))
        for flag in (
            '--bucket "$MQ_TRANSPORT_BUCKET"', '--key "$key"',
            '--body "$RUNNER_TEMP/staging-supply-set.json"', "--if-none-match '*'",
            "--checksum-algorithm SHA256",
            '--metadata "run-id=$GITHUB_RUN_ID,run-attempt=$GITHUB_RUN_ATTEMPT,'
            'workflow-ref=$GITHUB_WORKFLOW_REF,repository-id=$GITHUB_REPOSITORY_ID,'
            'head-sha=$SOURCE_SHA,event=$GITHUB_EVENT_NAME"',
        ):
            assert flag in command, (producer, flag)
        assert logical.splitlines()[-1] == command
        assert "||" not in command and "&&" not in command
        uploads = [
            s for s in steps
            if s.get("name") == "Upload immutable staging supply-set manifest"
        ]
        assert len(uploads) == 1, producer
        upload = uploads[0]
        assert steps.index(put) + 1 == steps.index(upload)
        assert job["env"]["SOURCE_SHA"] == "${{ needs.prepare.outputs.source_sha }}"
        if producer == "verify":
            assert set(put) == {"name", "run"}
        # The immutable S3 release object is authoritative. The redundant
        # Actions artifact must not fail the producer when the shared quota is
        # full, and remains available as a compatibility fallback when stored.
        assert upload["continue-on-error"] is True
    assert puts[0]["run"] == puts[1]["run"]


def test_every_artifact_upload_declares_bounded_retention() -> None:
    # The 90-day default is a defect on sight under the shared 500 MB cap.
    doc = _strict_yaml(WORKFLOW.read_text(encoding="utf-8"))
    for job_name, job in doc["jobs"].items():
        for step in job.get("steps", []):
            if step.get("uses") == "actions/upload-artifact@v4":
                options = step["with"]
                assert "retention-days" in options, (job_name, step)
                assert 1 <= options["retention-days"] <= 3, (job_name, step)


def _mq_release_pairs(doc):
    steps = doc["jobs"]["adopt"]["steps"]
    names = (
        ("staging-supply-set.json", "Upload immutable staging supply-set manifest",
         '"$RUNNER_TEMP/staging-supply-set.json"'),
        ("web-dist.zip", "Upload deterministic web deployment artifact",
         "spec-candidate/main-web-dist.zip"),
        ("web-source-restamp.json", "Upload provider-bound web source-restamp receipt",
         "spec-candidate/web-source-restamp.json"),
    )
    for filename, upload_name, body in names:
        put = next(s for s in steps if s.get("name") == f"Put release {filename} to S3")
        upload = next(s for s in steps if s.get("name") == upload_name)
        yield steps, filename, body, put, upload


def test_mq_release_keys_validate_every_component_before_construction() -> None:
    def check(doc):
        for _, filename, _, put, _ in _mq_release_pairs(doc):
            code = _executable_bash(put["run"])
            key = ('key="${MQ_TRANSPORT_PREFIX}release/$SOURCE_SHA/'
                   f'$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT/{filename}"')
            assert key in code
            for variable, pattern in (
                ("SOURCE_SHA", "^[0-9a-f]{40}$"),
                ("GITHUB_RUN_ID", "^[1-9][0-9]*$"),
                ("GITHUB_RUN_ATTEMPT", "^[1-9][0-9]*$"),
            ):
                guard = '[[' + f' "${variable}" =~ {pattern} ]] || exit 1'
                assert guard in code
                assert code.index(guard) < code.index(key) < code.index("aws s3api put-object")
    _mq_falsify(check, [
        ('[[ "$SOURCE_SHA" =~ ^[0-9a-f]{40}$ ]] || exit 1', 'echo unchecked'),
        ('[[ "$GITHUB_RUN_ID" =~ ^[1-9][0-9]*$ ]] || exit 1', 'echo unchecked'),
        ('[[ "$GITHUB_RUN_ATTEMPT" =~ ^[1-9][0-9]*$ ]] || exit 1', 'echo unchecked'),
        ('release/$SOURCE_SHA/$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT/',
         'release/$SOURCE_SHA/$FILE_RUN-$GITHUB_RUN_ATTEMPT/'),
    ])


def test_mq_release_puts_are_fail_closed_immutable_and_runner_attested() -> None:
    def check(doc):
        for _, _, body, put, _ in _mq_release_pairs(doc):
            assert set(put) == {"name", "if", "run"}
            assert put["if"] == "steps.decide.outputs.adopted == 'true'"
            code = _executable_bash(put["run"])
            assert code.startswith("set -euo pipefail\n")
            logical = code.replace("\\\n", "")
            command = next(l for l in logical.splitlines() if l.startswith("aws s3api put-object"))
            for flag in (
                '--bucket "$MQ_TRANSPORT_BUCKET"', '--key "$key"',
                f"--body {body}", "--if-none-match '*'",
                "--checksum-algorithm SHA256",
                '--metadata "run-id=$GITHUB_RUN_ID,run-attempt=$GITHUB_RUN_ATTEMPT,'
                'workflow-ref=$GITHUB_WORKFLOW_REF,repository-id=$GITHUB_REPOSITORY_ID,'
                'head-sha=$SOURCE_SHA,event=$GITHUB_EVENT_NAME"',
            ):
                assert flag in command
            assert logical.splitlines()[-1] == command
            assert "||" not in command and "&&" not in command
            assert "set +e" not in code and "PreconditionFailed" not in code
    _mq_falsify(check, [
        ("--if-none-match '*'", "--if-none-match ignored"),
        ("--checksum-algorithm SHA256", "--checksum-algorithm CRC32"),
        ("run-id=$GITHUB_RUN_ID,run-attempt=$GITHUB_RUN_ATTEMPT",
         "run-id=$FILE_RUN,run-attempt=$FILE_ATTEMPT"),
        ("--body spec-candidate/main-web-dist.zip", "--body spec-candidate/spec-web-dist.zip"),
        ("set -euo pipefail", "set +e"),
    ])


def test_mq_release_s3_precedes_each_best_effort_artifact_upload() -> None:
    def check(doc):
        for steps, filename, _, put, upload in _mq_release_pairs(doc):
            assert steps.index(put) + 1 == steps.index(upload)
            assert upload["uses"] == "actions/upload-artifact@v4"
            assert upload["continue-on-error"] is True
            assert upload["if"] == put["if"]
            assert upload["with"]["if-no-files-found"] == "error"
        assert sum(s.get("uses") == "actions/upload-artifact@v4"
                   for s in doc["jobs"]["adopt"]["steps"]) == 3
    _mq_falsify(check, [
        ("continue-on-error: true", "continue-on-error: false"),
        ("- name: Put release web-dist.zip to S3\n        if: steps.decide.outputs.adopted == 'true'",
         "- name: Put release web-dist.zip to S3\n        if: steps.decide.outputs.adopted == 'false'"),
    ])
    text = WORKFLOW.read_text(encoding="utf-8")
    for _, filename, _, _, _ in _mq_release_pairs(_strict_yaml(text)):
        assert ("Native staging deploy hand-off: "
                f"release/<sha40>/<run_id>-<attempt>/{filename}.") in text


def test_staging_relay_prefers_checked_s3_release_transport() -> None:
    relay = _strict_yaml(
        (WORKFLOW.parent / "dispatch-staging-deploys.yml").read_text(encoding="utf-8")
    )
    assert relay["permissions"]["id-token"] == "write"
    steps = relay["jobs"]["dispatch"]["steps"]
    credentials = next(
        step for step in steps
        if step.get("name") == "Configure AWS credentials for the immutable release transport"
    )
    manifest = next(step for step in steps if step.get("id") == "manifest")
    assert steps.index(credentials) < steps.index(manifest)
    code = _executable_bash(manifest["run"])
    get_at = code.index("aws s3api get-object")
    legacy_at = code.index("actions/runs/$run_id/artifacts?per_page=100")
    assert get_at < legacy_at
    assert "release/$producer_source/$run_id-$producer_attempt/staging-supply-set.json" in code
    assert '.ChecksumType == "FULL_OBJECT"' in code
    assert '.ChecksumSHA256 == $checksum' in code
    for field in ('["run-id"]', '["run-attempt"]', '["head-sha"]', '["workflow-ref"]'):
        assert field in code

    build = _strict_yaml(WORKFLOW.read_text(encoding="utf-8"))
    verify_steps = build["jobs"]["verify"]["steps"]
    for name in (
        "Upload immutable staging supply-set manifest",
        "Upload deterministic web deployment artifact",
    ):
        upload = next(step for step in verify_steps if step.get("name") == name)
        assert upload["continue-on-error"] is True


if __name__ == "__main__":
    main()
    test_speculative_tag_readiness_is_minted_from_digests_not_v3_evidence()
