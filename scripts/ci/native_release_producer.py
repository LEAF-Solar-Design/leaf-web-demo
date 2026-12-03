"""Native Studio gate and release entry point.

Runs only inside the fixed, separately privileged CodeBuild projects. It never
provisions a provider or deploys a service. Completed-build consumers establish
the enclosing managed ZIP's immutable AWS provenance independently.
"""
from __future__ import annotations

import json
import hashlib
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import io
import zipfile


SERVICES = ("app", "broker", "canonical-worker", "harness", "web")
REGISTRY = "807034087062.dkr.ecr.us-east-1.amazonaws.com"
GIT_IMAGES = ("app", "broker", "harness")
GIT_SMOKE_TIMEOUT_S = 600
BASE_IMAGES = (
    "nginx:alpine", "rust:1-slim", "node:20-slim", "node:22-bookworm",
    "node:22-slim", "python:3.12-slim",
)
FRESHNESS = {
    "harness": ("HARNESS_DEBIAN_SECURITY_INRELEASE_SHA256", "HARNESS_DEBIAN_UPDATES_INRELEASE_SHA256"),
    "web": ("WEB_ALPINE_MAIN_APKINDEX_SHA256",),
}
TRIXIE = ("TRIXIE_DEBIAN_SECURITY_INRELEASE_SHA256", "TRIXIE_DEBIAN_UPDATES_INRELEASE_SHA256")
PIN_RACE_MARKERS = ("computed checksum did NOT match", "InRelease")
# Fast BuildKit frontend transport failures eligible for one image-build retry.
TRANSIENT_BUILDKIT_MARKERS = (
    "frontend grpc server closed unexpectedly",
    "failed to solve: rpc error: code = Unavailable",
)

# Reviewed infrastructure NO_SOURCE loader, normalized to LF (native_release_start.py).
FORGE_BUILDSPEC_SHA256 = "dab800906a375e62bbe09021b57999ff44afdc18d66e1e93b448cb3c9c1e115a"
FORGE_REQUEST_SCHEMA = "leaf.native-release.forge-request.v1"
FORGE_CONTRACT_REVISION = "b35a1647663c106ec6efdc15b741c0270366de65"
FORGE_SOLVER_REVISION = "760d3888018f762e0ab8dbe289dae8a2871216ea"
FORGE_CHECKOUTS = {"source_snapshot": "LEAF_FORGE_SOURCE_DIR",
                   "contract_snapshot": "LEAF_FORGE_CONTRACT_DIR",
                   "solver_snapshot": "LEAF_FORGE_SOLVER_DIR"}
WEB_BUILD_CONFIG = {"schema": "leaf.web-build-config.v1", "vite_cad_edit": "1"}
WEB_ENGINE_FILES = ("engine.js", "engine_bg.wasm")


def read_web_integration_origin(root: Path) -> str:
    """Read the reviewed, exact browser origin; never normalize into acceptance."""
    config = json.loads((root / "deploy/web-integration-config.json").read_text(encoding="utf-8"))
    if (not isinstance(config, dict) or set(config) != {"schema", "apiOrigin"}
            or config["schema"] != "leaf.web-integration-config.v1"
            or not isinstance(config["apiOrigin"], str)):
        raise ValueError("invalid web integration config")
    origin = config["apiOrigin"]
    if origin == "":
        return origin
    # Narrow DNS ASCII subset excludes URL escapes, credentials and browser
    # IPv4 shorthand. Canonical IPv4 literals are deliberately not accepted.
    match = re.fullmatch(
        r"https://([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
        r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*)(?::([1-9][0-9]{0,4}))?", origin)
    if not match:
        raise ValueError("invalid web integration origin")
    host, port = match.groups()
    if (len(host) > 253 or any(label.startswith("xn--") for label in host.split("."))
            or re.fullmatch(r"[0-9]+|0x[0-9a-f]+", host.rsplit(".", 1)[-1])
            or (port is not None and (int(port) > 65535 or int(port) == 443))):
        raise ValueError("noncanonical web integration origin")
    return origin


def _hex(value, length, label):
    if not isinstance(value, str) or not re.fullmatch(rf"[0-9a-f]{{{length}}}", value):
        raise ValueError(f"invalid {label}")
    return value


def _build_identity(value: dict) -> dict:
    """Validate a native identity claim, not its provider authenticity."""
    if not isinstance(value, dict) or set(value) != {"project_arn", "build_arn", "build_number"}:
        raise ValueError("invalid native build identity fields")
    project = value["project_arn"]
    prefix = "arn:aws:codebuild:us-east-1:807034087062:"
    if not isinstance(project, str) or not re.fullmatch(re.escape(prefix) + r"project/[A-Za-z0-9_-]+", project):
        raise ValueError("invalid native project")
    build = value["build_arn"]
    build_prefix = prefix + "build/" + project.split("/", 1)[1] + ":"
    if not isinstance(build, str) or not re.fullmatch(
        re.escape(build_prefix) + r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", build
    ):
        raise ValueError("native build does not belong to project")
    if type(value["build_number"]) is not int or value["build_number"] <= 0:
        raise ValueError("invalid native build number")
    return dict(value)


def assemble_release(*, source: str, tree: str, producer: dict,
                     images: dict, web: dict, solver: dict, gate: dict) -> dict:
    """Bind release bytes without pretending an in-progress build is successful.

    This manifest is a claim inside the managed ZIP. Consumers must authenticate
    the completed publisher and gate builds through independently fetched AWS
    records. The enclosing ZIP's version/hash belong in the external receipt,
    not this document, which would create a circular digest dependency.
    """
    _hex(source, 40, "source")
    _hex(tree, 40, "tree")
    identity = _build_identity(producer)
    if set(images) != set(SERVICES):
        raise ValueError("release requires exactly five service images")
    services = {}
    for service in SERVICES:
        item = images[service]
        if (set(item) != {"repository", "image_digest", "source_revision", "native_build_number"}
                or item["repository"] != f"leaf-platform-{service}"
                or item["source_revision"] != source
                or type(item["native_build_number"]) is not int
                or item["native_build_number"] != identity["build_number"]):
            raise ValueError(f"{service} differs from admitted producer/source")
        digest = item["image_digest"]
        if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError(f"invalid {service} digest")
        services[service] = dict(item)
    if set(solver) != {"revision", "source_sha256"}:
        raise ValueError("invalid solver provenance fields")
    _hex(solver["revision"], 40, "solver revision")
    _hex(solver["source_sha256"], 64, "solver content digest")
    if (set(web) != {"path", "artifact_sha256", "archive_sha256", "image_digest", "source_revision"}
            or web["image_digest"] != services["web"]["image_digest"]
            or web["source_revision"] != source):
        raise ValueError("web archive differs from release image/source")
    _hex(web["artifact_sha256"], 64, "web content digest")
    _hex(web["archive_sha256"], 64, "web archive digest")
    archive = Path(web["path"])
    with archive.open("rb") as stream:
        archive_digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if archive_digest != web["archive_sha256"]:
        raise ValueError("web archive bytes changed")
    if set(gate) != {"producer", "source_revision", "source_tree", "archive", "proof_sha256"}:
        raise ValueError("invalid gate evidence fields")
    gate_identity = _build_identity(gate["producer"])
    if gate_identity["project_arn"] == identity["project_arn"]:
        raise ValueError("gate requires a separate low-privilege project")
    if gate["source_revision"] != source or gate["source_tree"] != tree:
        raise ValueError("gate source/tree differs from release")
    _hex(gate["proof_sha256"], 64, "gate proof digest")
    obj = gate["archive"]
    if not isinstance(obj, dict) or set(obj) != {"bucket", "key", "version_id", "sha256"}:
        raise ValueError("invalid gate archive identity")
    if any(not isinstance(obj[k], str) or not obj[k] for k in ("bucket", "key", "version_id")) or obj["version_id"] == "null":
        raise ValueError("gate requires immutable archive version")
    _hex(obj["sha256"], 64, "gate archive digest")
    return {
        "schema": "leaf.native-release.v1", "provider": "aws.codebuild",
        "source_revision": source, "source_tree": tree, "producer": identity,
        "services": services, "solver": dict(solver),
        "web": {"member": "web-dist.zip", "artifact_sha256": web["artifact_sha256"],
                "archive_sha256": web["archive_sha256"]},
        "gate": json.loads(json.dumps(gate)),
    }


def stage_release(output_dir: Path, **inputs) -> dict:
    """Write the exact two members for a CodeBuild-managed ZIP artifact.

    The buildspec must publish only this directory with packaging ZIP. AWS
    owns the enclosing archive digest and version after build completion.
    Independent readiness remains a consumer control, not a manifest boolean.
    """
    manifest = assemble_release(**inputs)
    payload = Path(inputs["web"]["path"]).read_bytes()
    if hashlib.sha256(payload).hexdigest() != manifest["web"]["archive_sha256"]:
        raise ValueError("web archive changed before staging")
    encoded = (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    output_dir.mkdir(parents=True, exist_ok=False)
    # No provider publication happens here. An interrupted directory is never
    # reused on a retry, and a failed build cannot be admitted by the consumer.
    (output_dir / "web-dist.zip").write_bytes(payload)
    (output_dir / "staging-supply-set.json").write_bytes(encoded)
    return {name: {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in (("web-dist.zip", payload), ("staging-supply-set.json", encoded))}


def gate_parallelism(total_jobs: int) -> tuple[int, int]:
    """Pure: split a host's suite-job budget into (checkout workers, jobs per shard).

    Workers is the largest of 8, 4, 2, 1 not above the budget; each shard gets
    the remaining factor, capped at 16. Fails closed on a non-positive budget.
    """
    if type(total_jobs) is not int or total_jobs < 1:
        raise ValueError("gate job budget must be a positive int")
    workers = next(count for count in (8, 4, 2, 1) if count <= total_jobs)
    return workers, min(16, max(1, total_jobs // workers))


def host_gate_jobs(root: Path) -> int:
    """Size the gate from the canonical runner's own auto sizing; 4 when unavailable."""
    try:
        path = root / "scripts" / "run-all-gates.py"
        spec = importlib.util.spec_from_file_location("leaf_run_all_gates_auto", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        try:
            spec.loader.exec_module(module)
            jobs = module.resolve_auto_jobs(module._effective_cpus(), module._effective_mem_bytes())
        finally:
            sys.modules.pop(spec.name, None)
        if type(jobs) is not int or jobs < 1:
            raise ValueError("auto sizing returned an invalid job count")
        return jobs
    except Exception as exc:
        print(f"native gate: auto sizing unavailable ({type(exc).__name__}), using 4", flush=True)
        return 4


def run_gate(root: Path, results_dir: Path, *, env: dict[str, str],
             timeout_seconds: int = 2700, worker_count: int = 4,
             jobs_per_shard: int = 1) -> Path:
    """Run all eight canonical shards and require an emitted tree-bound proof.

    Run this in the dedicated test project, not the image-publishing project.
    Its IAM role may write test artifacts but must not write trusted releases
    or ECR. The caller supplies the test environment and runtime dependencies.
    This function makes no assertion that process env is an isolation boundary.
    """
    if type(timeout_seconds) is not int or timeout_seconds <= 0:
        raise ValueError("gate timeout must be positive")
    if type(worker_count) is not int or worker_count not in (1, 2, 4, 8):
        raise ValueError("gate worker count must be one of 1, 2, 4, 8")
    if type(jobs_per_shard) is not int or not 1 <= jobs_per_shard <= 16:
        raise ValueError("gate jobs per shard must be an int from 1 to 16")
    # One job per shard keeps the shard command byte-identical to the serial runner.
    shard_jobs = ["--jobs", str(jobs_per_shard)] if jobs_per_shard > 1 else []
    root = root.resolve()
    results_dir = results_dir.resolve()
    results_dir.mkdir(parents=True, exist_ok=False)
    proof = results_dir / "gate-proof.json"
    deadline = time.monotonic() + timeout_seconds
    # The canonical pytest commands import from their suite working directory.
    # Keep safe-path for producer admission, but not these trusted test children.
    env = dict(env)
    env.pop("PYTHONSAFEPATH", None)

    def run(command, *, cwd=root, check=True, capture_output=False, child_env=None):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("native gate exceeded total runtime bound")
        return subprocess.run(command, cwd=cwd, env=env if child_env is None else child_env, check=check,
                              capture_output=capture_output, text=True,
                              timeout=remaining)

    tree = run(["git", "rev-parse", "HEAD^{tree}"], capture_output=True).stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", tree):
        raise ValueError("gate checkout has no exact tree")
    runner = [sys.executable, "scripts/run-all-gates.py"]
    failures = []
    errors = []
    # Never place scratch in the source or result tree, even if TMPDIR points
    # there. Validate the resolved allocation before copying any source bytes.
    scratch = tempfile.TemporaryDirectory(prefix="leaf-native-gate-workers-")
    try:
        scratch_root = Path(scratch.name).resolve()
        if scratch_root.is_relative_to(root) or scratch_root.is_relative_to(results_dir):
            raise ValueError("gate worker scratch must be outside source and results")
        roots = [root]
        for worker in range(1, worker_count):
            parent = scratch_root / str(worker)
            parent.mkdir()
            checkout = parent / root.name
            run(["cp", "-a", str(root), str(checkout)])
            roots.append(checkout)

        def work(worker):
            failed, raised = [], []
            for shard in range(worker, 8, worker_count):
                try:
                    result = run(runner + ["--retry", "1", "--shard-count", "8",
                                          "--shard-index", str(shard), "--result-json",
                                          str(results_dir / f"shard-{shard}.json"),
                                          "--log-dir", str(results_dir / f"logs-{shard}")] + shard_jobs,
                                 cwd=roots[worker], check=False,
                                 child_env={**env, "LEAF_NATIVE_GATE_WORKER": str(worker)})
                    if result.returncode != 0:
                        failed.append(shard)
                except Exception as exc:
                    failed.append(shard)
                    raised.append((shard, exc))
            return failed, raised

        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = [pool.submit(work, worker) for worker in range(worker_count)]
            for future in futures:
                failed, raised = future.result()
                failures.extend(failed)
                errors.extend(raised)
        failures.sort()
        for shard in failures:
            report = results_dir / f"shard-{shard}.json"
            if report.is_file():
                for entry in json.loads(report.read_text(encoding="utf-8")).get("results", []):
                    suite_id = entry.get("id", "")
                    if entry.get("status") != "FAIL" or not re.fullmatch(r"[A-Za-z0-9_-]+", suite_id):
                        continue
                    for log in sorted((results_dir / f"logs-{shard}").glob(f"{suite_id}*.log")):
                        with log.open("rb") as stream:
                            stream.seek(0, 2)
                            stream.seek(max(0, stream.tell() - 8192))
                            tail = stream.read(8192).decode("utf-8", errors="replace")
                        print(f"FAILED SUITE LOG {log.name}\n{tail}", flush=True)
        if errors:
            raise min(errors, key=lambda item: item[0])[1]
    finally:
        scratch.cleanup()
    # The canonical verifier owns partition/catalog completeness and the proof
    # format. Do not replace it with a summary of subprocess return codes.
    run(runner + ["--verify-shard-results", str(results_dir), "--emit-proof", str(proof)])
    if failures:
        raise ValueError(f"native gate shards failed: {failures}")
    if not proof.is_file():
        raise ValueError("canonical gate did not emit a proof")
    run(runner + ["--verify-gate-proof", str(proof), "--expect-tree", tree])
    return proof


def image_build_command(service: str, source: str, build_number: int,
                        freshness: dict[str, str], metadata: Path, *,
                        integration_origin: str,
                        solver_revision: str | None = None,
                        solver_root: Path | None = None) -> list[str]:
    """Construct the current canonical image recipe for one native build.

    Native tags do not move production aliases or reuse GitHub run IDs. Every
    required freshness hash must be resolved by the caller before this step.
    """
    if service not in SERVICES or not re.fullmatch(r"[0-9a-f]{40}", source):
        raise ValueError("invalid service or exact source")
    if type(build_number) is not int or build_number <= 0:
        raise ValueError("native build number must be positive")
    required = FRESHNESS.get(service, TRIXIE)
    if set(freshness) != set(required) or any(
        not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
        for value in freshness.values()
    ):
        raise ValueError("package freshness inputs do not match this service")
    command = ["docker", "buildx", "build", "--pull", "--platform", "linux/amd64",
               "--file", f"deploy/Dockerfile.{service}",
               "--metadata-file", str(metadata), "--build-arg", f"LEAF_SOURCE_SHA={source}"]
    for name in required:
        command += ["--build-arg", f"{name}={freshness[name]}"]
    if service == "web":
        if not isinstance(integration_origin, str):
            raise ValueError("web requires a validated integration origin")
        command += ["--build-arg", f"VITE_INTEGRATIONS_API_ORIGIN={integration_origin}"]
    for base in BASE_IMAGES:
        command += ["--build-context", f"{base}=docker-image://{REGISTRY}/public-ecr/docker/library/{base}"]
    if service == "canonical-worker":
        if not isinstance(solver_revision, str) or not re.fullmatch(r"[0-9a-f]{40}", solver_revision):
            raise ValueError("canonical worker requires exact solver source")
        command += ["--build-arg", f"AUTOFILL_SOLVER_REVISION={solver_revision}",
                    "--build-context", f"autofill_solver={solver_root if solver_root is not None else './autofill-solver'}"]
    elif solver_revision is not None:
        raise ValueError("solver source is only valid for canonical worker")
    if service == "app":
        command += ["--output", "type=image,push=true,compression=zstd,force-compression=true,oci-mediatypes=true"]
    else:
        command += ["--push"]
    command += ["--tag", f"{REGISTRY}/leaf-platform-{service}:native-{build_number}-{source}", "."]
    return command


def git_smoke_command(service: str, image_digest: str) -> list[str]:
    """Run git as the image's runtime user against its exact pushed digest."""
    if service not in GIT_IMAGES:
        raise ValueError(f"invalid git smoke service: {service}")
    if not isinstance(image_digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image_digest):
        raise ValueError(f"invalid {service} git smoke digest")
    return ["docker", "run", "--rm", "--network", "none", "--entrypoint", "git",
            f"{REGISTRY}/leaf-platform-{service}@{image_digest}", "--version"]


def verify_git_images(images: dict, *, runner=subprocess.run) -> dict[str, str]:
    """Require working git in every selected release image that needs it."""
    versions = {}
    for service in GIT_IMAGES:
        if service not in images:
            continue
        identity = images[service]
        if identity.get("repository") != f"leaf-platform-{service}":
            raise ValueError(f"invalid {service} git smoke repository")
        command = git_smoke_command(service, identity.get("image_digest"))
        try:
            result = runner(command, capture_output=True, text=True,
                            timeout=GIT_SMOKE_TIMEOUT_S, check=False)
        except subprocess.TimeoutExpired as exc:
            raise ValueError(f"git smoke {service} timed out") from exc
        if result.returncode != 0:
            raise ValueError(f"git smoke {service} failed with return code {result.returncode}")
        lines = result.stdout.splitlines()
        first_line = lines[0] if lines else ""
        if not re.match(r"git version [0-9]+\.[0-9]+", first_line):
            raise ValueError(f"git smoke {service} returned invalid version with return code {result.returncode}")
        print(f"git smoke {service}: {first_line}", flush=True)
        versions[service] = first_line
    if not versions:
        raise ValueError("git smoke requires an app, broker or harness image")
    return versions


def _prepare_authoring_source_context(root: Path, output: Path, source: str) -> None:
    """Package only admitted Git objects, never host config or credentials."""
    tree = subprocess.run(
        ["git", "rev-parse", "HEAD^{tree}"], cwd=root, check=True,
        text=True, capture_output=True, timeout=10,
    ).stdout.strip()
    path = root / "server/platform_source_snapshot.py"
    namespace = {"__name__": "leaf_platform_source_snapshot", "__file__": str(path)}
    # Loading the source must not leave bytecode in the admitted checkout.
    exec(compile(path.read_bytes(), str(path), "exec"), namespace)
    namespace["create_snapshot"](root, output, source, tree)


def build_image(root: Path, service: str, source: str, build_number: int,
                freshness: dict[str, str], metadata: Path, *,
                solver_revision: str | None = None,
                solver_root: Path | None = None,
                log_path: Path | None = None) -> dict:
    """Execute one admitted image build and return its exact pushed digest.

    The caller owns authentication, approval, complete source/gate admission,
    solver content hash verification, and the overall bounded release lifetime.
    This function never discovers credentials or launches another AWS build.
    With log_path, buildx output goes to that new file instead of the console.
    """
    integration_origin = read_web_integration_origin(root) if service == "web" else ""
    command = image_build_command(service, source, build_number, freshness,
                                  metadata, integration_origin=integration_origin,
                                  solver_revision=solver_revision, solver_root=solver_root)
    actual = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, check=True,
                            text=True, capture_output=True, timeout=10).stdout.strip()
    if actual != source:
        raise ValueError("checkout differs from admitted source")
    if service == "canonical-worker":
        actual_solver = subprocess.run(
            ["git", "-C", str(solver_root or "autofill-solver"), "rev-parse", "HEAD"], cwd=root,
            check=True, text=True, capture_output=True, timeout=10,
        ).stdout.strip()
        if actual_solver != solver_revision:
            raise ValueError("solver checkout differs from admitted source")
    # An exclusive destination prevents a failed build from consuming stale
    # successful metadata left by another attempt. Buildx owns the subsequent write.
    metadata = metadata if metadata.is_absolute() else root / metadata
    with metadata.open("x", encoding="utf-8") as stream:
        stream.write("{}")
    context = (tempfile.TemporaryDirectory(prefix="leaf-app-source-")
               if service == "app" else nullcontext())
    with context as scratch:
        if service == "app":
            snapshot = Path(scratch) / "snapshot"
            _prepare_authoring_source_context(root, snapshot, source)
            command[-1:-1] = ["--build-context", f"platform_source={snapshot}"]
        if log_path is None:
            subprocess.run(command, cwd=root, check=True, timeout=45 * 60)
        else:
            for attempt in range(2):
                started = time.monotonic()
                try:
                    # Exclusive, like metadata: a retry never appends to a stale log.
                    with log_path.open("xb") as log:
                        subprocess.run(command, cwd=root, check=True, timeout=45 * 60,
                                       stdout=log, stderr=subprocess.STDOUT)
                except subprocess.CalledProcessError:
                    elapsed = time.monotonic() - started
                    if attempt or elapsed >= 300:
                        raise
                    with log_path.open("rb") as log:
                        log.seek(0, 2)
                        log.seek(max(0, log.tell() - 64 * 1024))
                        tail = log.read(64 * 1024).decode("utf-8", errors="replace")
                    if not any(marker in tail for marker in TRANSIENT_BUILDKIT_MARKERS):
                        raise
                    # Link then unlink is an exclusive rename on POSIX and Windows.
                    os.link(log_path, log_path.with_name(log_path.name + ".attempt1"))
                    log_path.unlink()
                    metadata.unlink()
                    with metadata.open("x", encoding="utf-8") as stream:
                        stream.write("{}")
                    print(f"native_release_producer: retrying {service} image build once "
                          "after a BuildKit frontend crash", file=sys.stderr)
                else:
                    break
    result = json.loads(metadata.read_text(encoding="utf-8"))
    digest = result.get("containerimage.digest")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("buildx did not return one immutable image digest")
    return {"repository": f"leaf-platform-{service}", "image_digest": digest,
            "source_revision": source, "native_build_number": build_number}


def package_web_image(root: Path, image_digest: str, source: str,
                      output_dir: Path) -> dict:
    """Package the exact pushed web image's files, including its compiled engine.

    The temporary container is never started. Only its static web files are
    copied. A second npm build cannot silently create a different release.
    The canonical archive writer preserves the existing web ZIP wire format.
    """
    if (not re.fullmatch(r"sha256:[0-9a-f]{64}", image_digest)
            or not re.fullmatch(r"[0-9a-f]{40}", source)):
        raise ValueError("web package requires exact image and source")
    root, output_dir = root.resolve(), output_dir.resolve()
    integration_origin = read_web_integration_origin(root)
    output_dir.mkdir(parents=True, exist_ok=False)
    dist = output_dir / "dist"
    dist.mkdir()
    image = f"{REGISTRY}/leaf-platform-web@{image_digest}"
    subprocess.run(["docker", "pull", "--platform", "linux/amd64", image],
                   cwd=root, check=True, timeout=600)
    container = subprocess.run(
        ["docker", "create", "--platform", "linux/amd64", "--entrypoint", "/bin/true", image],
        cwd=root, check=True, text=True, capture_output=True, timeout=60,
    ).stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{64}", container):
        raise ValueError("docker did not return an exact temporary container ID")
    try:
        subprocess.run(["docker", "cp", f"{container}:/usr/share/nginx/html/.", str(dist)],
                       cwd=root, check=True, timeout=120)
    finally:
        subprocess.run(["docker", "rm", container], cwd=root, check=True, timeout=60)
    health = json.loads((dist / "health.json").read_text(encoding="utf-8"))
    if health.get("source_sha") != source or health.get("ok") is not True:
        raise ValueError("web image files do not carry the admitted source")
    config = json.loads((dist / "build-config.json").read_text(encoding="utf-8"))
    if config != dict(WEB_BUILD_CONFIG, vite_integrations_api_origin=integration_origin):
        raise ValueError("web image files do not carry the reviewed build config")
    provenance = json.loads(
        (dist / "engine" / "PROVENANCE.json").read_text(encoding="utf-8")
    )
    if (provenance.get("contract") != "leaf.cad-engine-stage.v1"
            or set(provenance.get("files", {})) != set(WEB_ENGINE_FILES)):
        raise ValueError("web image engine provenance differs")
    for name in WEB_ENGINE_FILES:
        path = dist / "engine" / name
        if not path.is_file():
            raise ValueError(f"web image is missing required engine runtime: {name}")
        content = path.read_bytes()
        record = provenance["files"][name]
        if (not content or not isinstance(record, dict)
                or record.get("bytes") != len(content)
                or record.get("sha256") != hashlib.sha256(content).hexdigest()):
            raise ValueError(f"web image engine provenance differs: {name}")
    archive = output_dir / "web-dist.zip"
    result = subprocess.run(
        [sys.executable, "scripts/platform_release_manifest.py", "pack-web-dist",
         "--root", str(dist), "--output", str(archive)],
        cwd=root, check=True, text=True, capture_output=True, timeout=120,
    )
    receipt = json.loads(result.stdout)
    if set(receipt) != {"artifact_sha256", "archive_sha256"} or any(
        not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
        for value in receipt.values()
    ):
        raise ValueError("canonical web packer returned invalid identity")
    return dict(receipt, path=str(archive), image_digest=image_digest, source_revision=source)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, text=True,
                          capture_output=True, timeout=30).stdout.strip()


def admit_checkout(root: Path, source: str, tree: str) -> None:
    _hex(source, 40, "admitted source")
    _hex(tree, 40, "admitted tree")
    if _git(root, "rev-parse", "HEAD") != source or _git(root, "rev-parse", "HEAD^{tree}") != tree:
        raise ValueError("checkout differs from admitted source/tree")
    if _git(root, "status", "--porcelain", "--untracked-files=normal"):
        raise ValueError("native producer requires a clean source checkout")


def runtime_identity(mode: str, source: str, env: dict, codebuild) -> dict:
    """Bind the running job to its fixed project and least-privilege role."""
    if any(key.startswith("LEAF_FORGE_") for key in env):
        raise ValueError("Forge invocation cannot use legacy runtime identity")
    if mode not in ("gate", "release"):
        raise ValueError("unknown native mode")
    project = f"leaf-studio-native-{mode}"
    prefix = "arn:aws:codebuild:us-east-1:807034087062:"
    identity = _build_identity({"project_arn": prefix + "project/" + project,
                                "build_arn": env["CODEBUILD_BUILD_ARN"],
                                "build_number": int(env["CODEBUILD_BUILD_NUMBER"])})
    response = codebuild.batch_get_builds(ids=[identity["build_arn"]])
    rows = response.get("builds", [])
    if response.get("buildsNotFound") or len(rows) != 1:
        raise ValueError("running native build is not unique")
    row = rows[0]
    expected = {"arn": identity["build_arn"], "buildNumber": identity["build_number"],
                "projectName": project, "resolvedSourceVersion": source,
                "serviceRole": f"arn:aws:iam::807034087062:role/{project}-role",
                "buildStatus": "IN_PROGRESS"}
    if any(row.get(key) != value for key, value in expected.items()):
        raise ValueError("running native producer identity differs")
    src = row.get("source", {})
    if (src.get("type") != "GITHUB"
            or src.get("location") != "https://github.com/LEAF-Solar-Design/leaf-web-demo.git"
            or src.get("buildspec") != ".codebuild/release.yml"):
        raise ValueError("running native source configuration differs")
    return identity


def _channel_digest(url: str) -> str:
    with urllib.request.urlopen(url, timeout=30) as response:
        payload = response.read(8 * 1024 * 1024 + 1)
    if not payload or len(payload) > 8 * 1024 * 1024:
        raise ValueError("package channel document exceeds bound")
    return hashlib.sha256(payload).hexdigest()


def refresh_debian_freshness(service: str) -> dict[str, str]:
    if service == "web" or service not in SERVICES:
        raise ValueError("no Debian package pin for this service")
    names = FRESHNESS.get(service, TRIXIE)
    distribution = "bookworm" if names == FRESHNESS["harness"] else "trixie"
    return {
        names[0]: _channel_digest(f"https://deb.debian.org/debian-security/dists/{distribution}-security/InRelease"),
        names[1]: _channel_digest(f"https://deb.debian.org/debian/dists/{distribution}-updates/InRelease"),
    }


def resolve_freshness(root: Path, *, harness_only=False, app_harness=False) -> dict[str, dict[str, str]]:
    """Fetch the same signed package-channel inputs as the image workflow."""
    if harness_only and app_harness:
        raise ValueError("conflicting freshness selection")
    hashes = {}
    channels = (("bookworm", FRESHNESS["harness"]),) if harness_only else (("bookworm", FRESHNESS["harness"]), ("trixie", TRIXIE))
    for distribution, names in channels:
        hashes[names[0]] = _channel_digest(f"https://deb.debian.org/debian-security/dists/{distribution}-security/InRelease")
        hashes[names[1]] = _channel_digest(f"https://deb.debian.org/debian/dists/{distribution}-updates/InRelease")
    if harness_only:
        return {"harness": hashes}
    if app_harness:
        return {service: {name: hashes[name] for name in FRESHNESS.get(service, TRIXIE)}
                for service in ("app", "harness")}
    repositories = subprocess.run(
        ["docker", "run", "--rm", "--pull=always", "--platform", "linux/amd64", "--entrypoint", "cat",
         f"{REGISTRY}/public-ecr/docker/library/nginx:alpine", "/etc/apk/repositories"],
        cwd=root, check=True, text=True, capture_output=True, timeout=600,
    ).stdout.splitlines()
    main = [url for url in repositories if re.fullmatch(r"https://dl-cdn.alpinelinux.org/alpine/v[0-9]+\.[0-9]+/main", url)]
    if len(main) != 1:
        raise ValueError("nginx base does not identify one Alpine main channel")
    hashes[FRESHNESS["web"][0]] = _channel_digest(main[0] + "/x86_64/APKINDEX.tar.gz")
    return {service: {name: hashes[name] for name in FRESHNESS.get(service, TRIXIE)} for service in SERVICES}


def load_evidence_contract(root: Path, revision: str):
    """Use the exact protected secondary-source verifier, never a pip copy."""
    _hex(revision, 40, "evidence contract revision")
    if _git(root, "rev-parse", "HEAD") != revision or _git(root, "status", "--porcelain"):
        raise ValueError("evidence contract checkout differs from admitted revision")
    path = root / "scripts/verify_release_provider_evidence.py"
    spec = importlib.util.spec_from_file_location("native_evidence_contract", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def stage_selective_release(output: Path, *, selection, source, tree, identity, images, gate,
                            predecessor, previous, web_bytes, retained_web=None, retained_manifest=None):
    """Compose verified v1 bytes without changing the retained members' origin."""
    _hex(source, 40, "source")
    _hex(tree, 40, "tree")
    identity = _build_identity(identity)
    if (previous.get("schema") != "leaf.native-release.v1"
            or set(previous["services"]) != set(SERVICES)):
        raise ValueError("harness composition requires verified v1 predecessor")
    selected = {"harness": ("harness",), "app-harness": ("app", "harness")}.get(selection)
    if selected is None or set(images) != set(selected):
        raise ValueError("invalid selective image set")
    for service in selected:
        item = images[service]
        if (not isinstance(item, dict)
                or set(item) != {"repository", "image_digest", "source_revision", "native_build_number"}
                or item["repository"] != f"leaf-platform-{service}"
                or item["source_revision"] != source
                or type(item["native_build_number"]) is not int
                or item["native_build_number"] != identity["build_number"]
                or not isinstance(item["image_digest"], str)
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", item["image_digest"])):
            raise ValueError(f"{service} differs from admitted producer/source")
    if (gate["source_revision"] != source or gate["source_tree"] != tree
            or _build_identity(gate["producer"])["project_arn"] == identity["project_arn"]):
        raise ValueError("gate differs from harness source/tree")
    if (retained_web is None) != (retained_manifest is None) or (retained_web is not None and selection != "app-harness"):
        raise ValueError("retained web requires app-harness and authenticated supply")
    web_origin = previous
    if retained_web is not None:
        web_origin = retained_manifest
        image, web = web_origin["services"]["web"], web_origin["web"]
        if (web_origin.get("schema") != "leaf.native-release.web.v1"
                or web_origin.get("selection") != "web"
                or web_origin["pins"] != retained_web["pins"]
                or web_origin["producer"]["build_id"] != retained_web["build_id"]
                or set(web_origin["services"]) != {"web"}
                or image["repository"] != "leaf-platform-web"
                or image["source_revision"] != web_origin["source_revision"]
                or web["source_revision"] != web_origin["source_revision"]
                or web["image_digest"] != image["image_digest"]
                or web["path"] != "web-dist.zip"):
            raise ValueError("retained web differs from authenticated origin")
        _hex(web_origin["source_revision"], 40, "web source")
        _hex(web_origin["source_tree"], 40, "web tree")
    if hashlib.sha256(web_bytes).hexdigest() != web_origin["web"]["archive_sha256"]:
        raise ValueError("verified predecessor web bytes changed")
    manifest = json.loads(json.dumps(previous))
    manifest.update(schema=f"leaf.native-release.{selection}.v1", selection=selection,
                    source_revision=source, source_tree=tree, producer=identity,
                    gate=gate, predecessor=predecessor)
    if retained_web is not None:
        manifest["retained_web"] = json.loads(json.dumps(retained_web))
        manifest["web"] = {"member": web_origin["web"]["path"],
                           "artifact_sha256": web_origin["web"]["artifact_sha256"],
                           "archive_sha256": web_origin["web"]["archive_sha256"]}
        manifest["services"]["web"] = json.loads(json.dumps(web_origin["services"]["web"]))
    manifest["services"].update(json.loads(json.dumps(images)))
    raw = (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode()
    output.mkdir(parents=True, exist_ok=False)
    data = {"staging-supply-set.json": raw, "web-dist.zip": web_bytes}
    for name, value in data.items():
        (output / name).write_bytes(value)
    return {name: {"size": len(value), "sha256": hashlib.sha256(value).hexdigest()}
            for name, value in data.items()}


def stage_harness_release(output: Path, *, source, tree, identity, harness, gate,
                          predecessor, previous, web_bytes):
    """Preserve the harness-only composition interface."""
    return stage_selective_release(output, selection="harness", source=source, tree=tree,
        identity=identity, images={"harness": harness}, gate=gate, predecessor=predecessor,
        previous=previous, web_bytes=web_bytes)


BUILD_LOG_TAIL_BYTES = 1024 * 1024


def _build_log_tail(path: Path) -> str | None:
    try:
        with path.open("rb") as stream:
            stream.seek(0, 2)
            stream.seek(max(0, stream.tell() - BUILD_LOG_TAIL_BYTES))
            tail = stream.read(BUILD_LOG_TAIL_BYTES)
    except FileNotFoundError:
        return None
    return tail.decode("utf-8", errors="replace")


def _print_build_logs(work: Path, services, *, retry=False) -> None:
    """Print each image log's last 1 MiB in the given order; bounded read, never raises on absence."""
    for service in services:
        label = f"{service} (retry 1)" if retry else service
        print(f"==== image build log: {label} ====", flush=True)
        tail = _build_log_tail(work / (f"{service}.retry1.log" if retry else f"{service}.log"))
        if tail is None:
            print("(no log)", flush=True)
            continue
        print(tail, flush=True)


APP_SYNTAX_FRONTEND = "docker-image://docker.io/docker/dockerfile:1"
APP_FRONTEND_RETRY_BACKOFF_SECONDS = 20


def _app_frontend_closed_before_build(path: Path) -> bool:
    """Recognize only a complete, bounded app syntax-frontend failure log.

    Three shapes qualify, all ending before any build step: a warm frontend
    (#2 resolves the image config, #3 is the cached frontend, all DONE) and a
    cold pull (#2 pulls the frontend and is cut off at '#2 ...', #3 resolves
    the image config; 11-20 publisher f3e0d733), or a completed frontend pull
    at #1, build definition at #2 and config at #3. Fails closed on anything else.
    """
    try:
        with path.open("rb") as stream:
            raw = stream.read(BUILD_LOG_TAIL_BYTES + 1)
        if len(raw) > BUILD_LOG_TAIL_BYTES:
            return False
        text = raw.decode("utf-8")
    except (OSError, UnicodeError):
        return False
    lines = text.rstrip("\r\n").splitlines()
    if not lines or not lines[0].startswith('#0 building with '):
        return False
    definitions = ("#1 [internal] load build definition from Dockerfile.app",
                   "#2 [internal] load build definition from Dockerfile.app")
    if sum(lines.count(line) for line in definitions) != 1:
        return False
    definition = next(line for line in definitions if line in lines)
    required = (definition, "Dockerfile.app:1", "   1 | >>> # syntax=docker/dockerfile:1",
                "ERROR: failed to build: failed to solve: frontend grpc server closed unexpectedly")
    if any(lines.count(line) != 1 for line in required) or lines[-1] != required[-1]:
        return False
    # A later build vertex, source step or another diagnostic cannot qualify.
    progress = [re.match(r"^#(\d+) (.*)$", line) for line in lines if line.startswith('#')]
    if any(match is None or int(match[1]) > 3 for match in progress):
        return False
    if any('[' in match[2] and match[0] != required[0] for match in progress):
        return False
    if any(line and not line.startswith('#') and line not in ("Dockerfile.app:1", required[-1])
           and re.fullmatch(r"-+|\s+\d+ \|.*", line) is None for line in lines):
        return False
    config = f"resolve image config for {APP_SYNTAX_FRONTEND}"
    frontend = re.escape(APP_SYNTAX_FRONTEND) + r"@sha256:[0-9a-f]{64}"
    if (sum(match[2] == config for match in progress) != 1
            or sum(re.fullmatch(frontend, match[2]) is not None for match in progress) != 1):
        return False
    heads: dict[int, str] = {}
    for match in progress:
        heads.setdefault(int(match[1]), match[2])
    if set(heads) != {0, 1, 2, 3}:
        return False
    build_vertex = 1
    if definition == definitions[0] and heads[2] == config and re.fullmatch(frontend, heads[3]):
        config_vertex, frontend_vertex = 2, 3  # warm: frontend already cached
    elif definition == definitions[0] and re.fullmatch(frontend, heads[2]) and heads[3] == config:
        config_vertex, frontend_vertex = 3, 2  # cold: frontend pulled first
    elif (definition == definitions[1] and re.fullmatch(frontend, heads[1])
          and heads[2] == definition.split(' ', 1)[1] and heads[3] == config):
        build_vertex, config_vertex, frontend_vertex = 2, 3, 1
    else:
        return False

    def done(vertex: int) -> bool:
        return any(re.fullmatch(rf"#{vertex} DONE [0-9.]+s", line) for line in lines)

    return (done(build_vertex) and done(config_vertex)
            and (done(frontend_vertex)
                 or (build_vertex == 1 and f"#{frontend_vertex} ..." in lines)))


def _build_images(root: Path, services, source: str, build_number: int,
                  freshness: dict, work: Path, extras: dict | None = None) -> dict:
    """Build the selected images and return them keyed in SERVICES order."""
    ordered = [service for service in SERVICES if service in services]
    extras = extras or {}
    # Independent images build concurrently, one thread per image. Every build
    # settles before any failure is raised, and the raised failure is the first
    # in SERVICES order, so the outcome never depends on thread timing.
    with ThreadPoolExecutor(max_workers=len(ordered)) as pool:
        futures = {service: pool.submit(build_image, root, service, source, build_number,
                                        freshness[service], work / f"{service}.json",
                                        log_path=work / f"{service}.log", **extras.get(service, {}))
                   for service in ordered}
    _print_build_logs(work, ordered)
    errors = {service: futures[service].exception() for service in ordered}
    results = {service: futures[service].result() for service in ordered if errors[service] is None}
    # One retry per image across both classes; never retry a retry's failure.
    for service in ordered:
        if not isinstance(errors[service], subprocess.CalledProcessError):
            continue
        if service == "app" and _app_frontend_closed_before_build(work / "app.log"):
            # The retry starts minutes later, and Debian may have republished an
            # -updates InRelease meanwhile (11-10 publisher a64c6119 reused moved
            # trixie pins and failed). Re-read the same validated channels; if
            # they cannot be read, the original failure stands with no retry.
            try:
                fresh = refresh_debian_freshness(service)
            except Exception:
                continue
            moved = "pins refreshed" if fresh != freshness[service] else "pins unchanged"
            print(f"image app: syntax frontend transport closed before build; rebuilding once with identical source ({moved})", flush=True)
            time.sleep(APP_FRONTEND_RETRY_BACKOFF_SECONDS)
        else:
            if service == "web":
                continue
            tail = _build_log_tail(work / f"{service}.log")
            if tail is None or not all(marker in tail for marker in PIN_RACE_MARKERS):
                continue
            try:
                fresh = refresh_debian_freshness(service)
            except Exception:
                continue
            if fresh == freshness[service]:
                continue
            print(f"image {service}: package index pin moved during build; rebuilding once with refreshed pins", flush=True)
        try:
            results[service] = build_image(root, service, source, build_number, fresh,
                                          work / f"{service}.retry1.json",
                                          log_path=work / f"{service}.retry1.log", **extras.get(service, {}))
            errors[service] = None
        except Exception as exc:
            errors[service] = exc
        _print_build_logs(work, (service,), retry=True)
    for service in ordered:
        error = errors[service]
        if error is not None:
            raise error
    images = {service: results[service] for service in ordered}
    verify_git_images(images)
    return images


def produce_release(root: Path, output: Path, request: dict, env: dict, codebuild, s3) -> dict:
    """Execute the complete admitted producer, without provisioning or deployment."""
    fields = {"source_revision", "source_tree", "gate", "contract_revision"}
    if (not isinstance(request, dict) or set(request) not in (fields, fields | {"selection", "predecessor"},
            fields | {"selection", "predecessor", "retained_web"})
            or ("selection" in request and request["selection"] not in ("harness", "app-harness"))
            or ("retained_web" in request and (request.get("selection") != "app-harness"
                or not isinstance(request["retained_web"], dict)))):
        raise ValueError("release request fields differ")
    source, tree = request["source_revision"], request["source_tree"]
    admit_checkout(root, source, tree)
    identity = runtime_identity("release", source, env, codebuild)
    contract = load_evidence_contract(Path(env["CODEBUILD_SRC_DIR_provider_contract"]), request["contract_revision"])
    if "selection" in request:
        schema_name = "HARNESS_SUPPLY_SCHEMA" if request["selection"] == "harness" else "APP_HARNESS_SUPPLY_SCHEMA"
        if getattr(contract, schema_name, None) != f"leaf.native-release.{request['selection']}.v1":
            raise ValueError("pinned evidence contract does not support selected supply")
    gate_request = contract.NativeRelease(**request["gate"])
    if (gate_request.project_arn != "arn:aws:codebuild:us-east-1:807034087062:project/leaf-studio-native-gate"
            or gate_request.service_role != "arn:aws:iam::807034087062:role/leaf-studio-native-gate-role"
            or gate_request.source_revision != source
            or gate_request.repository_url != "https://github.com/LEAF-Solar-Design/leaf-web-demo.git"
            or gate_request.buildspec != ".codebuild/release.yml"):
        raise ValueError("gate request differs from fixed native gate/source")
    _, gate_payload = contract.read_native_release(gate_request, codebuild, s3, max_archive_bytes=4 * 1024 * 1024)
    proof = contract._members(gate_payload, {"gate-proof.json"}, limit=4 * 1024 * 1024)["gate-proof.json"]
    work = Path(tempfile.mkdtemp(prefix="leaf-native-release-"))
    proof_path = work / "gate-proof.json"
    proof_path.write_bytes(proof)
    subprocess.run([sys.executable, "scripts/run-all-gates.py", "--verify-gate-proof", str(proof_path), "--expect-tree", tree]
                   + (["--allow-device-verdict"] if env.get("LEAF_GATE_ALLOW_DEVICE_VERDICT") == "staging" else []),
                   cwd=root, check=True, timeout=120)
    if "selection" in request:
        contract.fixed_native_lane(gate_request, "gate")
        previous, _, web_bytes = contract.read_native_predecessor(request["predecessor"], codebuild, s3)
        retained_manifest = None
        if "retained_web" in request:
            reader = getattr(contract, "read_web_supply", None)
            if not callable(reader):
                raise ValueError("pinned evidence contract lacks retained web verifier")
            retained_manifest, _, web_bytes = reader(request["retained_web"], codebuild, s3)
        selection = request["selection"]
        selected = ("harness",) if selection == "harness" else ("app", "harness")
        freshness = (resolve_freshness(root, harness_only=True) if selection == "harness"
                     else resolve_freshness(root, app_harness=True))
        images = _build_images(root, selected, source, identity["build_number"], freshness, work)
        gate = {"producer": {"project_arn": gate_request.project_arn, "build_arn": gate_request.build_arn,
                             "build_number": gate_request.build_number},
                "source_revision": source, "source_tree": tree, "proof_sha256": hashlib.sha256(proof).hexdigest(),
                "archive": {"bucket": gate_request.bucket, "key": gate_request.key,
                            "version_id": gate_request.version_id, "sha256": gate_request.sha256}}
        return stage_selective_release(output, selection=selection, source=source, tree=tree, identity=identity,
                                     images=images, gate=gate, predecessor=request["predecessor"],
                                     previous=previous, web_bytes=web_bytes,
                                     retained_web=request.get("retained_web"), retained_manifest=retained_manifest)
    pins = json.loads((root / "deploy/autofill-solver-sources.json").read_text())
    if not isinstance(pins, dict) or len(pins) != 1:
        raise ValueError("release requires one reviewed solver pin")
    revision, source_hash = next(iter(pins.items()))
    _hex(revision, 40, "solver revision")
    _hex(source_hash, 64, "solver content hash")
    solver_root = Path(env["CODEBUILD_SRC_DIR_autofill_solver"])
    if _git(solver_root, "rev-parse", "HEAD") != revision or _git(solver_root, "status", "--porcelain"):
        raise ValueError("solver secondary source differs from reviewed pin")
    freshness = resolve_freshness(root)
    images = _build_images(root, SERVICES, source, identity["build_number"], freshness, work,
                           {"canonical-worker": {"solver_revision": revision, "solver_root": solver_root}})
    web = package_web_image(root, images["web"]["image_digest"], source, work / "web")
    gate = {"producer": {"project_arn": gate_request.project_arn, "build_arn": gate_request.build_arn,
                         "build_number": gate_request.build_number},
            "source_revision": source, "source_tree": tree, "proof_sha256": hashlib.sha256(proof).hexdigest(),
            "archive": {"bucket": gate_request.bucket, "key": gate_request.key,
                        "version_id": gate_request.version_id, "sha256": gate_request.sha256}}
    return stage_release(output, source=source, tree=tree, producer=identity, images=images,
                         web=web, solver={"revision": revision, "source_sha256": source_hash}, gate=gate)


def forge_runtime_identity(request: dict, env: dict, codebuild) -> dict:
    """Authenticate the live loader and request before loading any package code."""
    mode = {"gate": "gate", "publisher": "release"}.get(request.get("mode"))
    if request.get("schema") != FORGE_REQUEST_SCHEMA or mode is None or env.get("LEAF_NATIVE_MODE") != mode:
        raise ValueError("Forge schema or mode differs")
    if any(key.startswith("CODEBUILD_SRC_DIR_") for key in env):
        raise ValueError("Forge invocation has legacy secondary sources")
    encoded = base64.b64encode(json.dumps(request, sort_keys=True, separators=(",", ":"),
                                         allow_nan=False).encode()).decode()
    if env.get("LEAF_NATIVE_REQUEST_B64") != encoded:
        raise ValueError("Forge request encoding differs")
    project = "leaf-studio-native-" + mode
    prefix = "arn:aws:codebuild:us-east-1:807034087062:"
    number = env.get("CODEBUILD_BUILD_NUMBER", "")
    if not number.isdigit() or int(number) <= 0:
        raise ValueError("Forge build number invalid")
    identity = _build_identity(dict(project_arn=prefix + "project/" + project,
                                   build_arn=env.get("CODEBUILD_BUILD_ARN"), build_number=int(number)))
    build_id = identity["build_arn"].removeprefix(prefix + "build/")
    if env.get("CODEBUILD_BUILD_ID") != build_id:
        raise ValueError("Forge execution differs")
    response = codebuild.batch_get_builds(ids=[identity["build_arn"]])
    rows = response.get("builds", [])
    if response.get("buildsNotFound") or len(rows) != 1:
        raise ValueError("Forge execution is not unique")
    row = rows[0]
    expected = dict(arn=identity["build_arn"], id=build_id, projectName=project,
                    buildNumber=identity["build_number"], buildStatus="IN_PROGRESS",
                    serviceRole=f"arn:aws:iam::807034087062:role/{project}-role")
    if (any(row.get(key) != value for key, value in expected.items())
            or type(row.get("buildNumber")) is not int or row.get("buildComplete") is not False):
        raise ValueError("Forge running build identity differs")
    src = row.get("source", {})
    buildspec = src.get("buildspec")
    if (src.get("type") != "NO_SOURCE" or src.get("location")
            or row.get("secondarySources") or row.get("secondarySourceVersions")
            or not isinstance(buildspec, str)
            or hashlib.sha256(buildspec.replace("\r\n", "\n").encode()).hexdigest() != FORGE_BUILDSPEC_SHA256):
        raise ValueError("Forge trusted loader differs")
    variables = row.get("environment", {}).get("environmentVariables")
    expected_variables = [{"name": "LEAF_NATIVE_MODE", "value": mode, "type": "PLAINTEXT"},
                          {"name": "LEAF_NATIVE_REQUEST_B64", "value": encoded, "type": "PLAINTEXT"}]
    if (not isinstance(variables, list) or len(variables) != 2
            or any(item not in expected_variables for item in variables)
            or any(item not in variables for item in expected_variables)):
        raise ValueError("Forge provider request binding differs")
    # NO_SOURCE sourceVersion/resolvedSourceVersion are deliberately not Git facts.
    return identity


def load_forge_contract(request: dict, s3):
    """Read the exact executor package; the snapshot contract pin is legacy-only.

    The authenticated live request binds these bytes. Never import the Forge
    verifier from a candidate checkout or reinterpret a legacy verifier as Forge.
    """
    package = request.get("executor_package")
    if (not isinstance(package, dict) or set(package) != {"bucket", "key", "version_id", "sha256"}
            or package["bucket"] != "leaf-developer-platform-artifacts-807034087062-us-east-1"
            or not isinstance(package["key"], str)
            or not package["key"].startswith("forge-native-release/packages/")
            or not package["key"].endswith(".zip")
            or any(part in ("", ".", "..") for part in package["key"].split("/"))
            or not isinstance(package["version_id"], str) or package["version_id"] in ("", "null")):
        raise ValueError("Forge executor package identity invalid")
    _hex(package["sha256"], 64, "Forge executor package digest")
    response = s3.get_object(Bucket=package["bucket"], Key=package["key"],
                             VersionId=package["version_id"], ExpectedBucketOwner="807034087062")
    limit = 64 * 1024 * 1024
    body = response["Body"]
    try:
        length = response.get("ContentLength")
        if (type(length) is not int or not 0 < length <= limit
                or response.get("VersionId") != package["version_id"] or response.get("DeleteMarker")):
            raise ValueError("Forge executor package object differs")
        payload = body.read(limit + 1)
    finally:
        body.close()
    if len(payload) != length or hashlib.sha256(payload).hexdigest() != package["sha256"]:
        raise ValueError("Forge executor package bytes differ")
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        infos = archive.infolist()
        if (len(infos) > 1024 or len({info.filename for info in infos}) != len(infos)
                or sum(info.file_size for info in infos) > limit):
            raise ValueError("Forge package members exceed bounds or repeat")
        for info in infos:
            name = info.filename
            if (not name or "\\" in name or ":" in name
                    or any(part in ("", ".", "..") for part in name.split("/"))
                    or (info.external_attr >> 16) & 0o170000 == 0o120000
                    or info.file_size > 8 * 1024 * 1024):
                raise ValueError("Forge package member invalid")
        manifest = json.loads(archive.read("manifest.json"))
        if manifest.get("schema") != "leaf.staging-rail.package.v1":
            raise ValueError("Forge package manifest schema differs")
        _hex(manifest.get("infrastructure_source_commit"), 40, "package infrastructure commit")
        members = manifest.get("members")
        if not isinstance(members, dict) or set(members) | {"manifest.json"} != {i.filename for i in infos}:
            raise ValueError("Forge package manifest members differ")
        data = {}
        for name, digest in members.items():
            data[name] = archive.read(name)
            if hashlib.sha256(data[name]).hexdigest() != digest:
                raise ValueError("Forge package member digest differs")
    bootstrap = {"native_release_bootstrap_sha256": members[".codebuild/forge/native_release_bootstrap.py"],
                 "forge_source_bootstrap_sha256": members[".codebuild/deploy/forge_source_bootstrap.py"]}
    member = "scripts/verify_release_provider_evidence.py"
    name = "leaf_forge_producer_contract_" + members[member]
    spec = importlib.util.spec_from_loader(name, loader=None, origin=member)
    contract = importlib.util.module_from_spec(spec)
    contract.__file__ = member
    sys.modules[name] = contract
    try:
        exec(compile(data[member], member, "exec"), contract.__dict__)
    finally:
        sys.modules.pop(name, None)
    if getattr(contract, "FORGE_REQUEST_SCHEMA", None) != FORGE_REQUEST_SCHEMA:
        raise ValueError("executor package lacks Forge provider contract")
    return contract, bootstrap


def admit_forge(env: dict, codebuild, s3):
    """Require the bootstrap seam in full, without GitHub or legacy fallbacks."""
    required = {*FORGE_CHECKOUTS.values(), "LEAF_FORGE_REQUEST_FILE", "LEAF_FORGE_OUTPUT_DIR"}
    if any(not env.get(key) for key in required):
        raise ValueError("Forge bootstrap inputs missing")
    request_file = Path(env["LEAF_FORGE_REQUEST_FILE"])
    if request_file.is_symlink() or not request_file.is_file() or request_file.stat().st_size > 16384:
        raise ValueError("Forge request file invalid")
    raw = request_file.read_bytes()
    request = json.loads(raw)
    if not isinstance(request, dict):
        raise ValueError("Forge request must be an object")
    identity = forge_runtime_identity(request, env, codebuild)
    contract, bootstrap = load_forge_contract(request, s3)
    request = contract.decode_forge_request(env["LEAF_NATIVE_REQUEST_B64"])
    if contract.forge_request_bytes(request) != raw:
        raise ValueError("Forge request file binding differs")
    if (request["contract_snapshot"]["commit"] != FORGE_CONTRACT_REVISION
            or request["solver_snapshot"]["commit"] != FORGE_SOLVER_REVISION):
        raise ValueError("Forge reviewed snapshot pins differ")
    roots = {}
    for role, variable in FORGE_CHECKOUTS.items():
        path = Path(env[variable])
        if path.is_symlink() or not path.is_dir() or not (path / ".git").exists():
            raise ValueError("Forge materialized checkout missing: " + role)
        roots[role] = path.resolve(strict=True)
        snapshot = request[role]
        admit_checkout(roots[role], snapshot["commit"], snapshot["tree"])
    if len(set(roots.values())) != 3 or any(
            a.is_relative_to(b) for a in roots.values() for b in roots.values() if a != b):
        raise ValueError("Forge checkouts overlap")
    output = Path(env["LEAF_FORGE_OUTPUT_DIR"])
    if output.is_symlink() or not output.is_dir() or any(output.iterdir()):
        raise ValueError("Forge output must be an empty directory")
    output = output.resolve(strict=True)
    if any(output.is_relative_to(path) or path.is_relative_to(output) for path in roots.values()):
        raise ValueError("Forge output overlaps a checkout")
    return request, identity, contract, bootstrap, roots, output


def produce_forge(env: dict, codebuild, s3, *, admit_only=False):
    request, identity, contract, bootstrap, roots, output = admit_forge(env, codebuild, s3)
    if admit_only:
        return identity
    root = roots["source_snapshot"]
    source, tree = request["source_revision"], request["source_tree"]
    with tempfile.TemporaryDirectory(prefix="leaf-forge-producer-") as scratch:
        work = Path(scratch)
        if request["mode"] == "gate":
            gate_env = dict(env)
            gate_env.pop("DATABASE_URL", None)
            gate_env.pop("LEAF_CONTAINER_SMOKE", None)
            gate_env["LEAF_AUTOFILL_SOLVER_ABSENT_OK"] = "1"
            workers, jobs = gate_parallelism(host_gate_jobs(root))
            proof = run_gate(root, work / "results", env=gate_env,
                             worker_count=workers, jobs_per_shard=jobs)
            payloads = {"gate-proof.json": proof.read_bytes()}
        else:
            gate_request = {key: value for key, value in request.items()
                            if key not in ("gate", "gate_proof_sha256")}
            gate_request.update(mode="gate", reservation_id=request["transaction_id"] + "-gate")
            gate_descriptor = contract.parse_forge_descriptor(request["gate"], "gate")
            if gate_descriptor.buildspec_sha256 != FORGE_BUILDSPEC_SHA256:
                raise ValueError("Forge gate loader differs")
            _, members = contract.read_forge_release(gate_descriptor, gate_request, codebuild, s3,
                trusted_bootstrap=bootstrap, max_archive_bytes=4 * 1024 * 1024)
            proof = members["gate-proof.json"]
            if hashlib.sha256(proof).hexdigest() != request["gate_proof_sha256"]:
                raise ValueError("Forge gate proof binding differs")
            proof_path = work / "gate-proof.json"
            proof_path.write_bytes(proof)
            subprocess.run([sys.executable, "scripts/run-all-gates.py", "--verify-gate-proof",
                            str(proof_path), "--expect-tree", tree]
                           + (["--allow-device-verdict"] if env.get("LEAF_GATE_ALLOW_DEVICE_VERDICT") == "staging" else []),
                           cwd=root, check=True, timeout=120)
            revision = request["solver_snapshot"]["commit"]
            pins = json.loads((root / "deploy/autofill-solver-sources.json").read_text())
            if not isinstance(pins, dict) or set(pins) != {revision}:
                raise ValueError("Forge solver differs from reviewed content pin")
            source_hash = _hex(pins[revision], 64, "solver content hash")
            solver_root = roots["solver_snapshot"]
            # Reuse the adapter's byte hashing without writing an attestation into
            # the clean materialized checkout. The Docker recipe also attests it.
            path = root / "server/solver_adapters/autofill.py"
            spec = importlib.util.spec_from_file_location("leaf_forge_solver_hash", path)
            adapter = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(adapter)
            if adapter._source_sha256(solver_root) != source_hash:
                raise ValueError("Forge solver content differs")
            images = _build_images(root, SERVICES, source, identity["build_number"],
                resolve_freshness(root), work,
                {"canonical-worker": {"solver_revision": revision, "solver_root": solver_root}})
            web = package_web_image(root, images["web"]["image_digest"], source, work / "web")
            gate = {"producer": {key: getattr(gate_descriptor, key)
                                 for key in ("project_arn", "build_arn", "build_number")},
                    "source_revision": source, "source_tree": tree,
                    "proof_sha256": request["gate_proof_sha256"],
                    "archive": {key: getattr(gate_descriptor, key)
                                for key in ("bucket", "key", "version_id", "sha256")}}
            staged = work / "release"
            stage_release(staged, source=source, tree=tree, producer=identity, images=images,
                          web=web, solver={"revision": revision, "source_sha256": source_hash}, gate=gate)
            payloads = {name: (staged / name).read_bytes()
                        for name in ("staging-supply-set.json", "web-dist.zip")}
        for role, path in roots.items():
            admit_checkout(path, request[role]["commit"], request[role]["tree"])
        if any(output.iterdir()):
            raise ValueError("Forge output changed during production")
        for name, payload in payloads.items():
            with (output / name).open("xb") as stream:
                stream.write(payload)
    return identity


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("gate", "release", "forge", "web-origin"))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--admit-only", action="store_true")
    args = parser.parse_args()
    if args.mode == "web-origin":
        print(read_web_integration_origin(Path(__file__).resolve().parents[2]))
        return 0
    env = dict(os.environ)
    if args.mode == "forge":
        if args.output is not None:
            raise ValueError("Forge output is supplied only by the bootstrap")
        import boto3
        from botocore.config import Config
        config = Config(connect_timeout=10, read_timeout=60, retries={"max_attempts": 1})
        produce_forge(env, boto3.client("codebuild", region_name="us-east-1", config=config),
                      boto3.client("s3", region_name="us-east-1", config=config), admit_only=args.admit_only)
        return 0
    if args.output is None or any(key.startswith("LEAF_FORGE_") for key in env):
        raise ValueError("legacy transport requires its explicit output and no Forge inputs")
    encoded = env["LEAF_NATIVE_REQUEST_B64"]
    if len(encoded) > 32768:
        raise ValueError("native request exceeds bound")
    request = json.loads(base64.b64decode(encoded, validate=True))
    if not isinstance(request, dict) or "schema" in request:
        raise ValueError("unknown or mixed legacy request schema")
    root = Path(env["CODEBUILD_SRC_DIR"])
    import boto3
    codebuild = boto3.client("codebuild", region_name="us-east-1")
    if args.admit_only:
        admit_checkout(root, request["source_revision"], request["source_tree"])
        runtime_identity(args.mode, request["source_revision"], env, codebuild)
        return 0
    if args.mode == "release":
        produce_release(root, args.output, request, env, codebuild, boto3.client("s3", region_name="us-east-1"))
    else:
        if set(request) != {"source_revision", "source_tree"}:
            raise ValueError("gate request fields differ")
        admit_checkout(root, request["source_revision"], request["source_tree"])
        runtime_identity("gate", request["source_revision"], env, codebuild)
        work = Path(tempfile.mkdtemp(prefix="leaf-native-gate-"))
        env.pop("DATABASE_URL", None)
        env.pop("LEAF_CONTAINER_SMOKE", None)
        env["LEAF_AUTOFILL_SOLVER_ABSENT_OK"] = "1"
        workers, jobs = gate_parallelism(host_gate_jobs(root))
        print(f"native gate parallelism: workers={workers} jobs_per_shard={jobs}", flush=True)
        proof = run_gate(root, work / "results", env=env, worker_count=workers, jobs_per_shard=jobs)
        args.output.mkdir(parents=True, exist_ok=False)
        (args.output / "gate-proof.json").write_bytes(proof.read_bytes())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
