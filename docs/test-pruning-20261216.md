# Test pruning, 2026-12-16 (CI test-byte headroom)

`scripts/ci/check_test_regrowth.py` caps tracked test bytes at `MAX_TEST_BYTES = 2,113,465`.
On `origin/main` (4c007117) the tree held 2,113,374 bytes, 91 bytes under the cap, so any PR
that added or modified a test file failed the guard. This change frees 134,252 bytes by
removing tests in the banned classes of `rules/test-invariants-only.md` and by condensing one
block of historical comments. The guard, its cap and its kill switch are unchanged.

| | Tracked test bytes | Headroom under 2,113,465 |
|---|---|---|
| Before (origin/main 4c007117) | 2,113,374 | 91 |
| After (this change) | 1,979,122 | 134,343 |

Freed: 134,252 bytes. Of that, 109,360 bytes are deleted test code and 24,892 bytes are the
comment condensation listed last, which removes no assertion. No test file was deleted, so the
file count stays 75 and every path that CI or a workflow calls by name still exists.

Nothing in the protected classes was touched: auth, tenancy, secrets, money, billing, credits,
migrations, readiness and data-loss tests stay. Pins in the image workflow harness that guard
credentials, OIDC roles, the infra PAT, the relay secret-reference wall, the relay script hash
freeze, production handoff, CVE refresh digests and the speculative lane's import-only cache
stay as they were.

## Deletions

Byte counts are UTF-8 bytes of the removed lines, including their leading comment block.

### scripts/test_build_platform_images_workflow.py (433,677 to 312,425 bytes)

| Removed | Class | Bytes |
|---|---|---|
| `check_staging_relay_convergence` | Static regex over the staging relay bash. Duplicates the relay script hash freeze in `check_docs_noop_filter` and the executed relay rehearsals (`test_staging_relay_orders_the_starved_service_first`, `test_settled_relay_receipt_survives_a_new_consumer_contract` and others), which stay | 26,786 |
| `check_staging_relay_convergence_battery` | Decoy battery that tests the static pins above (test of a test) | 10,151 |
| `test_staging_relay_cannot_leave_a_service_undeployed` | Wrapper that ran the two functions above a second time | 464 |
| `test_unbound_shell_ref_pin_is_red_on_mutation`, `test_jq_var_pin_is_red_on_mutation` | Tests of the static-pin helpers | 2,322 |
| `_unquoted_shell_refs`, `_shell_assigned_names`, `_strip_heredocs`, `_jq_program_vars`, `_jq_bound_names` | Helpers used only by the removed pins | 4,794 |
| Call site of the relay pins inside `check_docs_noop_filter` | Same | 337 |
| `_consumes_per_commit_arg`, `_runs_after_per_commit_arg`, `_PER_COMMIT_ARGS`, `_PER_COMMIT_REF`, `_PER_COMMIT_DECL` | Static scanner over Dockerfiles for a layer-cache efficiency rule (a RUN below the per-commit ARG re-runs each merge). Performance only | 8,367 |
| `main`: per-image cache scan, the 30-case scanner probe battery, the instant-execution scan, the broker toolchain ordering pin | Same cache-efficiency class over Dockerfile text. The `ARG LEAF_SOURCE_SHA` provenance asserts stay | 6,242 |
| `CHAIN_SCRIPT` plus the chain-keeper block in `main` | Byte-exact snapshot of the warm chain-keeper bash. Its own comment says a defect "can cost a redundant warm or a colder gated build, never redden a run or reach another job" | 5,529 |
| `HINT_SCRIPT` plus the reuse-hint step block in `main` | Byte-exact snapshot and key-set pin of the warm-skip hint, which the workflow calls "an ECONOMIC signal" that "must never widen past a colder build". The prepare permissions pin after it stays | 5,623 |
| `FALLBACK_SCRIPT`, `WARM_BUILD_CACHE_SCRIPT`, `SPECULATE_CACHE_SCRIPT` and their equality asserts in `main` | Byte-exact snapshots of the cache-select bash. Kept: warm and build byte-identity, the no `describe-images` or `list-images` ban, the `*-buildcache` repository pins, the speculative lane's no-`cache_to` pin | 16,541 |
| Docker Hub "third-flip" pin in `main` | Static grep for a Docker Hub rate-limit reliability rule (base-image case block, pull-through cache paths). Not a security control | 2,962 |
| `DEPLOY_DOC` and its seven `in DEPLOY_DOC` asserts | Hardcoded documentation copy | 457 |
| `test_mq_transport_literals` | Literal-value ratchet on the bucket and prefix strings | 450 |
| `check_adopt_src_stamp_battery`, `check_speculative_dispatcher_battery`, `test_pr_speculation_is_retired_and_dispatch_reintroduction_fails`, their call sites, the digest-accumulator mutation guard | Decoy batteries that test the static pins. The pins themselves (`check_adopt_src_stamp`, `check_speculative_dispatcher`, `require_digest_accumulator`) still run from `main` | 4,778 |
| Stale comments naming removed functions | Comment edits | 557 |
| **Comment condensation, not a test deletion**: 350 lines of per-update review notes above the relay script hash in `check_docs_noop_filter`, replaced by a 4-line pointer to `git log -L`. The hash value and the assertion are byte-identical | Comment only | 24,892 |

A statement-level AST diff against HEAD shows `check_docs_noop_filter` lost only the two relay
pin calls, and `main` lost only the blocks above.

### tests/test_dispatch_staging_deploys_shape.py (14,023 to 4,595 bytes)

| Removed | Class | Bytes |
|---|---|---|
| `check_relay_concurrency`, `test_relay_concurrency_block_holds_in_real_tree`, `test_relay_group_predicate_is_the_dispatch_job_gate_verbatim` | Multi-layer duplicate. The same concurrency, trigger and gate-predicate pins run in `check_docs_noop_filter` | 3,322 |
| `test_relay_fleet_executor_is_gated_and_isolated` | Multi-layer duplicate of the fleet checkout, token env, retention and concurrency pins in `check_docs_noop_filter` | 2,442 |
| `_NEGATIVES`, `test_mutation_is_caught` | Mutation battery that tests the removed concurrency pin | 2,219 |
| `LANE`, `GATE`, `EXPECTED_GROUP` constants, shorter module docstring | Used only by the removed pins | 1,445 |

Kept, because no other file covers them: the terminal-receipt boundary tests and
`test_switch_off_preserves_the_web_app_product_path`. The file stays because
`.codebuild/ci.sh` and `.github/workflows/contract.yml` name it.

### server/tests/test_author_quota.py (94,858 to 93,603 bytes)

| Removed | Class | Bytes |
|---|---|---|
| `test_both_web_author_error_paths_tag_the_quota` and the now unused `import re` | Static grep over `web/src/api.js` and `AuthorPanel.jsx` for UI wiring. Every charging, refusal, idempotency and migration test in the file stays, including the source-order charge placement pin | 1,255 |

### harness/test/ssrfProbe.test.ts (14,125 to 11,808 bytes)

| Removed | Class | Bytes |
|---|---|---|
| `describe("the fix route for redirects and rebinding exists in the SDK surface")` | Static regex over third-party `node_modules` `.d.ts` files. It checks a fact about a dependency, not our code. The tenant-bridge scope pins and the model-boundary refusal test stay | 2,317 |

## Guard output

`python -P scripts/ci/check_test_regrowth.py` from the worktree root, outside a PR webhook event:

```
test-regrowth-guard: skipped (non-PR event: none)
```

The same guard with `--force`, which evaluates it as a pull request would:

```
test-regrowth-guard: PASS (total=75/75, bytes=1979122/2113465, added=0, base=origin/main)
```

## Verification of edited files

- `tests/test_dispatch_staging_deploys_shape.py` and `server/tests/test_author_quota.py`:
  `python -P -m pytest -o pythonpath=server <both files> -q` gave 165 passed.
- `scripts/test_build_platform_images_workflow.py` (with the shape file), on a Windows offhost
  node from a scratch copy of the tracked tree: 49 passed, 8 failed on one node and 47 passed,
  10 failed on another. Every failure is a relay, manifest, decide or digest-probe rehearsal
  that stops with "needs bash and jq on PATH" or a WSL bash path error. Those functions are
  AST-identical to HEAD, so the failures are the node, not this change. No Linux or macOS node
  was free (`offhost: no_capable_host`), so the rehearsals are unverified here; CI runs them.
- `harness/test/ssrfProbe.test.ts`: edited, not run here (whole `describe` block removed; no
  shared helper or import touched).
- `pyflakes` is clean on all three Python files apart from the existing unused `os` import in
  `test_author_quota.py` and an existing placeholder-free f-string in the workflow harness.
