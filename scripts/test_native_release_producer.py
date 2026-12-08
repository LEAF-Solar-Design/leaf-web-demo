import copy
"""Recipe unit tests. No Docker builds or provider operations occur here."""
from pathlib import Path
from types import SimpleNamespace
import json
import hashlib
import threading
import os
import subprocess
import base64
import io
import zipfile
import select
import signal
import sys
import textwrap
import time

import pytest

from ci.native_release_producer import image_build_command, SERVICES, FRESHNESS, TRIXIE
from ci import native_release_producer as producer


def write_integration_config(root, origin=""):
    (root / "deploy").mkdir(exist_ok=True)
    (root / "deploy/web-integration-config.json").write_text(json.dumps({
        "schema": "leaf.web-integration-config.v1", "apiOrigin": origin,
    }), encoding="utf-8")


REAL_VERIFY_GIT_IMAGES = producer.verify_git_images


@pytest.fixture(autouse=True)
def git_smoke_calls(monkeypatch):
    calls = []

    def record(images):
        calls.append(images)
        return {}

    monkeypatch.setattr(producer, "verify_git_images", record)
    return calls


@pytest.mark.parametrize("service", ["app", "broker", "harness"])
def test_git_smoke_command_uses_exact_digest_and_runtime_user(service):
    digest = "sha256:" + "a" * 64
    assert producer.git_smoke_command(service, digest) == [
        "docker", "run", "--rm", "--network", "none", "--entrypoint", "git",
        f"{producer.REGISTRY}/leaf-platform-{service}@{digest}", "--version"]


@pytest.mark.parametrize("service", ["web", "canonical-worker", "other"])
def test_git_smoke_command_refuses_other_services(service):
    with pytest.raises(ValueError, match="service"):
        producer.git_smoke_command(service, "sha256:" + "a" * 64)


@pytest.mark.parametrize("digest", ["sha256:" + "a" * 63, "sha256:" + "A" * 64,
                                  "native-tag", "sha256:" + "a" * 64 + "\n", None])
def test_git_smoke_command_refuses_malformed_digest(digest):
    with pytest.raises(ValueError, match="app.*digest"):
        producer.git_smoke_command("app", digest)


def git_smoke_identities(services):
    return {service: {"repository": f"leaf-platform-{service}",
                      "image_digest": "sha256:" + str(index + 1) * 64}
            for index, service in enumerate(services)}


def test_git_smoke_checks_only_required_images_in_order(capsys):
    images = git_smoke_identities(reversed(SERVICES))
    original = copy.deepcopy(images)
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0, stdout=f"git version 2.43.{len(calls)}\nextra output\n")

    versions = REAL_VERIFY_GIT_IMAGES(images, runner=run)
    assert [command for command, _ in calls] == [
        producer.git_smoke_command(service, images[service]["image_digest"])
        for service in ("app", "broker", "harness")]
    assert all(kwargs == {"capture_output": True, "text": True, "timeout": 600, "check": False}
               for _, kwargs in calls)
    assert versions == {"app": "git version 2.43.1", "broker": "git version 2.43.2",
                        "harness": "git version 2.43.3"}
    assert capsys.readouterr().out == "".join(
        f"git smoke {service}: {version}\n" for service, version in versions.items())
    assert images == original


def test_git_smoke_harness_only():
    images = git_smoke_identities(["harness"])
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout="git version 2.39.5\n")

    assert REAL_VERIFY_GIT_IMAGES(images, runner=run) == {"harness": "git version 2.39.5"}
    assert calls == [producer.git_smoke_command("harness", images["harness"]["image_digest"])]


@pytest.mark.parametrize("services", [[], ["web", "canonical-worker"]])
def test_git_smoke_refuses_map_without_required_images(services):
    with pytest.raises(ValueError, match="requires"):
        REAL_VERIFY_GIT_IMAGES(git_smoke_identities(services),
                               runner=lambda *a, **k: pytest.fail("no image should run"))


def test_git_smoke_refuses_wrong_repository():
    images = git_smoke_identities(["broker"])
    images["broker"]["repository"] = "leaf-platform-app"
    with pytest.raises(ValueError, match="broker.*repository"):
        REAL_VERIFY_GIT_IMAGES(images, runner=lambda *a, **k: pytest.fail("repository must be checked first"))


def test_git_smoke_reports_failed_return_code():
    with pytest.raises(ValueError, match="harness.*127"):
        REAL_VERIFY_GIT_IMAGES(git_smoke_identities(["harness"]), runner=lambda *a, **k:
                               SimpleNamespace(returncode=127, stdout="git version 2.43.0\n"))


def test_git_smoke_reports_timeout():
    def run(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    with pytest.raises(ValueError, match="app.*timed out"):
        REAL_VERIFY_GIT_IMAGES(git_smoke_identities(["app"]), runner=run)


@pytest.mark.parametrize("stdout", ["not git\n", "", "\ngit version 2.43.0\n", "git version x.y\n"])
def test_git_smoke_refuses_invalid_first_stdout_line(stdout):
    with pytest.raises(ValueError, match="broker.*invalid version"):
        REAL_VERIFY_GIT_IMAGES(git_smoke_identities(["broker"]), runner=lambda *a, **k:
                               SimpleNamespace(returncode=0, stdout=stdout))


@pytest.mark.parametrize("refuse", [False, True])
def test_build_images_smokes_final_ordered_map_once_after_builds_settle(tmp_path, monkeypatch, refuse):
    identities = git_smoke_identities(SERVICES)
    settled = set()
    lock = threading.Lock()
    calls = []
    failure = ValueError("git smoke harness refused")

    def build(root, service, source, number, freshness, metadata, *, log_path=None, **kwargs):
        assert root == tmp_path and source == "d" * 40 and number == 73
        if log_path is not None:
            log_path.write_text("build succeeded\n", encoding="utf-8")
        with lock:
            settled.add(service)
        return identities[service]

    def smoke(images):
        assert settled == set(SERVICES)
        assert list(images) == list(SERVICES)
        assert images == identities
        assert all(images[service] is identities[service] for service in SERVICES)
        calls.append(images)
        if refuse:
            raise failure
        return {}

    monkeypatch.setattr(producer, "build_image", build)
    monkeypatch.setattr(producer, "verify_git_images", smoke)

    def run():
        return producer._build_images(tmp_path, tuple(reversed(SERVICES)), "d" * 40, 73,
                                      {service: {} for service in SERVICES}, tmp_path)

    if refuse:
        with pytest.raises(ValueError) as raised:
            run()
        assert raised.value is failure
    else:
        assert run() is calls[0]
    assert len(calls) == 1


def pin_race_case(tmp_path, monkeypatch, *, service="broker", markers=None,
                  error=None, unchanged=False, refresh_error=None, retry_error=None):
    freshness = {name: {pin: "a" * 64 for pin in FRESHNESS.get(name, TRIXIE)}
                 for name in SERVICES}
    fresh = dict(freshness[service]) if unchanged else {pin: "b" * 64 for pin in freshness[service]}
    original = error if error is not None else subprocess.CalledProcessError(1, ["docker", "buildx"])
    calls = {name: [] for name in SERVICES}
    refreshes = []
    log = "InRelease: FAILED\nsha256sum: WARNING: 1 computed checksum did NOT match\n" if markers is None else markers
    extras = {"canonical-worker": {"solver_revision": "c" * 40, "solver_root": tmp_path / "solver"}}

    def build(root, name, source, number, pins, metadata, *, log_path=None, **kwargs):
        assert root == tmp_path and source == "d" * 40 and number == 73
        assert kwargs == extras.get(name, {})
        calls[name].append((pins, metadata, log_path))
        if log_path is not None:
            log_path.write_text(log if name == service else "build succeeded\n", encoding="utf-8")
        if name == service:
            if len(calls[name]) == 1:
                raise original
            if retry_error is not None:
                raise retry_error
        return {"service": name, "attempt": len(calls[name])}

    def refresh(name):
        assert all(calls[item] for item in SERVICES)
        refreshes.append(name)
        if refresh_error is not None:
            raise refresh_error
        return fresh

    monkeypatch.setattr(producer, "build_image", build)
    monkeypatch.setattr(producer, "refresh_debian_freshness", refresh)

    def run():
        return producer._build_images(tmp_path, SERVICES, "d" * 40, 73, freshness, tmp_path, extras)

    return run, calls, refreshes, original, fresh


def test_inrelease_pin_race_rebuilds_once_with_refreshed_pins(tmp_path, monkeypatch, capsys):
    run, calls, refreshes, _, fresh = pin_race_case(tmp_path, monkeypatch)
    images = run()
    assert list(images) == list(SERVICES)
    assert images == {name: {"service": name, "attempt": 2 if name == "broker" else 1}
                      for name in SERVICES}
    assert refreshes == ["broker"]
    assert calls["broker"][1] == (fresh, tmp_path / "broker.retry1.json", tmp_path / "broker.retry1.log")
    assert calls["broker"][1][0] is fresh
    assert {name: len(items) for name, items in calls.items()} == {
        name: 2 if name == "broker" else 1 for name in SERVICES}
    output = capsys.readouterr().out
    message = "image broker: package index pin moved during build; rebuilding once with refreshed pins\n"
    assert output.count(message) == 1
    assert output.index("==== image build log: web ====") < output.index(message)
    assert "==== image build log: broker (retry 1) ====\n" in output


def test_inrelease_unchanged_pins_preserve_original_failure(tmp_path, monkeypatch):
    run, calls, refreshes, original, _ = pin_race_case(tmp_path, monkeypatch, unchanged=True)
    with pytest.raises(subprocess.CalledProcessError) as raised:
        run()
    assert raised.value is original
    assert refreshes == ["broker"]
    assert all(len(items) == 1 for items in calls.values())


def test_inrelease_missing_markers_do_not_refresh(tmp_path, monkeypatch):
    for markers in ("unrelated failure", "InRelease: FAILED", "computed checksum did NOT match"):
        run, calls, refreshes, original, _ = pin_race_case(tmp_path, monkeypatch, markers=markers)
        with pytest.raises(subprocess.CalledProcessError) as raised:
            run()
        assert raised.value is original
        assert refreshes == []
        assert all(len(items) == 1 for items in calls.values())


def test_inrelease_web_failure_does_not_refresh(tmp_path, monkeypatch):
    run, calls, refreshes, original, _ = pin_race_case(tmp_path, monkeypatch, service="web")
    with pytest.raises(subprocess.CalledProcessError) as raised:
        run()
    assert raised.value is original
    assert refreshes == []
    assert all(len(items) == 1 for items in calls.values())


def test_inrelease_retry_failure_replaces_original_without_third_build(tmp_path, monkeypatch, capsys):
    retry_error = subprocess.CalledProcessError(2, ["docker", "buildx", "retry"])
    run, calls, refreshes, _, _ = pin_race_case(tmp_path, monkeypatch, retry_error=retry_error)
    with pytest.raises(subprocess.CalledProcessError) as raised:
        run()
    assert raised.value is retry_error
    assert refreshes == ["broker"]
    assert {name: len(items) for name, items in calls.items()} == {
        name: 2 if name == "broker" else 1 for name in SERVICES}
    assert "==== image build log: broker (retry 1) ====" in capsys.readouterr().out


def test_inrelease_refresh_failure_preserves_original_build_error(tmp_path, monkeypatch):
    run, calls, refreshes, original, _ = pin_race_case(
        tmp_path, monkeypatch, refresh_error=ValueError("channel unavailable"))
    with pytest.raises(subprocess.CalledProcessError) as raised:
        run()
    assert raised.value is original
    assert refreshes == ["broker"]
    assert all(len(items) == 1 for items in calls.values())


APP_FRONTEND_LOG = '''#0 building with "default" instance using docker driver

#1 [internal] load build definition from Dockerfile.app
#1 transferring dockerfile: 18.41kB done
#1 DONE 0.0s

#2 resolve image config for docker-image://docker.io/docker/dockerfile:1
#2 DONE 0.2s

#3 docker-image://docker.io/docker/dockerfile:1@sha256:4edf897a3ffa55b89f906fc8cc78afdb3f1834cc9c7083565e611a8a7d5fe99e
#3 resolve docker.io/docker/dockerfile:1@sha256:4edf897a3ffa55b89f906fc8cc78afdb3f1834cc9c7083565e611a8a7d5fe99e done
#3 DONE 0.3s
Dockerfile.app:1
--------------------
   1 | >>> # syntax=docker/dockerfile:1
   2 |     #
--------------------
ERROR: failed to build: failed to solve: frontend grpc server closed unexpectedly
'''

# 11-20 publisher leaf-studio-native-release:f3e0d733 (tx d10-b734ebf6, 514ada2b),
# verbatim: a cold frontend pull numbers the pull #2 and cuts it off at '#2 ...',
# and the image config resolve becomes #3. The warm-only recognizer refused it.
APP_FRONTEND_COLD_LOG = '''#0 building with "default" instance using docker driver

#1 [internal] load build definition from Dockerfile.app
#1 transferring dockerfile: 18.55kB done
#1 DONE 0.0s

#2 docker-image://docker.io/docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
#2 resolve docker.io/docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183 0.0s done
#2 sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183 9.08kB / 9.08kB done
#2 sha256:5ced2b5924f16646d161345ccad27201d92ad077c3037ad9eff7b630528fbf12 1.13kB / 1.13kB done
#2 sha256:9f6532f13aff6f7b95b5a64912de3a4f05c3d902168bcedbc3d385c3cbdefdf9 1.41kB / 1.41kB done
#2 sha256:03f648a05b5780c2a0e4b43c93eb1838c6b9b32131b25f4199f42a788d106315 15.19MB / 15.19MB 0.2s
#2 extracting sha256:03f648a05b5780c2a0e4b43c93eb1838c6b9b32131b25f4199f42a788d106315 0.2s done
#2 ...

#3 resolve image config for docker-image://docker.io/docker/dockerfile:1
#3 DONE 0.1s
Dockerfile.app:1
--------------------
   1 | >>> # syntax=docker/dockerfile:1
   2 |     #
   3 |     # Leaf platform — tenant-facing APP process (FastAPI async job spine + catalog +
--------------------
ERROR: failed to build: failed to solve: frontend grpc server closed unexpectedly
'''

# 11-22 publisher leaf-studio-native-release:139e4bde, tx d10-85c4af33, c715afeb.
APP_FRONTEND_FIRST_LOG = '''#0 building with "default" instance using docker driver

#1 docker-image://docker.io/docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
#1 resolve docker.io/docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183 0.0s done
#1 sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183 9.08kB / 9.08kB done
#1 sha256:5ced2b5924f16646d161345ccad27201d92ad077c3037ad9eff7b630528fbf12 1.13kB / 1.13kB done
#1 sha256:9f6532f13aff6f7b95b5a64912de3a4f05c3d902168bcedbc3d385c3cbdefdf9 1.41kB / 1.41kB done
#1 sha256:03f648a05b5780c2a0e4b43c93eb1838c6b9b32131b25f4199f42a788d106315 15.19MB / 15.19MB 0.2s done
#1 extracting sha256:03f648a05b5780c2a0e4b43c93eb1838c6b9b32131b25f4199f42a788d106315 0.2s done
#1 DONE 0.4s

#2 [internal] load build definition from Dockerfile.app
#2 transferring dockerfile: 18.55kB done
#2 DONE 0.0s

#3 resolve image config for docker-image://docker.io/docker/dockerfile:1
#3 DONE 0.1s
Dockerfile.app:1
--------------------
   1 | >>> # syntax=docker/dockerfile:1
   2 |     #
   3 |     # Leaf platform — tenant-facing APP process (FastAPI async job spine + catalog +
--------------------
ERROR: failed to build: failed to solve: frontend grpc server closed unexpectedly
'''

# Same publisher, broker image: the first real build vertices after the frontend.
BUILD_STEP_LINES = '''
#4 [context python:3.12-slim] load metadata for 807034087062.dkr.ecr.us-east-1.amazonaws.com/public-ecr/docker/library/python:3.12-slim
#4 ...

#5 [auth] sharing credentials for 807034087062.dkr.ecr.us-east-1.amazonaws.com
#5 DONE 0.0s
'''

UNRELATED_ERROR = ('ERROR: failed to build: failed to solve: process "/bin/sh -c apt-get update" '
                   'did not complete successfully: exit code: 1')
FRONTEND_ERROR = 'ERROR: failed to build: failed to solve: frontend grpc server closed unexpectedly'


@pytest.mark.parametrize('log, expected', [
    pytest.param(APP_FRONTEND_LOG, True, id='warm-crash-retries'),
    pytest.param(APP_FRONTEND_COLD_LOG, True, id='cold-crash-retries'),
    pytest.param(APP_FRONTEND_FIRST_LOG, True, id='first-crash-retries'),
    pytest.param(APP_FRONTEND_FIRST_LOG.replace('Dockerfile.app:1', BUILD_STEP_LINES + 'Dockerfile.app:1'), False,
                 id='first-crash-after-build-step'),
    pytest.param(APP_FRONTEND_FIRST_LOG.replace(FRONTEND_ERROR, UNRELATED_ERROR), False, id='first-unrelated-failure'),
    pytest.param(APP_FRONTEND_FIRST_LOG.replace('#1 DONE 0.4s\n', ''), False, id='first-frontend-not-done'),
    pytest.param(APP_FRONTEND_FIRST_LOG.replace('#3 DONE 0.1s\n', ''), False, id='first-config-not-done'),
    pytest.param(APP_FRONTEND_LOG.replace('Dockerfile.app:1', BUILD_STEP_LINES + 'Dockerfile.app:1'), False,
                 id='warm-crash-after-build-step'),
    pytest.param(APP_FRONTEND_COLD_LOG.replace('Dockerfile.app:1', BUILD_STEP_LINES + 'Dockerfile.app:1'), False,
                 id='cold-crash-after-build-step'),
    pytest.param(APP_FRONTEND_COLD_LOG.replace(FRONTEND_ERROR, UNRELATED_ERROR), False, id='cold-unrelated-failure'),
    pytest.param(APP_FRONTEND_LOG.replace(FRONTEND_ERROR, UNRELATED_ERROR), False, id='warm-unrelated-failure'),
    pytest.param(APP_FRONTEND_COLD_LOG.replace('#2 ...\n', ''), False, id='cold-pull-neither-done-nor-cut'),
    pytest.param(APP_FRONTEND_COLD_LOG.replace('#3 DONE 0.1s\n', ''), False, id='cold-config-not-done'),
    pytest.param(APP_FRONTEND_COLD_LOG.replace('#3 resolve image config', '#2 resolve image config')
                 .replace('#3 DONE', '#2 DONE'), False, id='cold-missing-vertex-3'),
    pytest.param(APP_FRONTEND_COLD_LOG.replace(
        '#3 DONE 0.1s\n', '#3 DONE 0.1s\n#2 docker-image://docker.io/docker/dockerfile:1@sha256:' + 'a' * 64 + '\n'),
        False, id='cold-second-frontend'),
])
def test_app_frontend_recognizer_accepts_only_pre_build_shapes(tmp_path, log, expected):
    path = tmp_path / 'app.log'
    path.write_text(log, encoding='utf-8')
    assert producer._app_frontend_closed_before_build(path) is expected


@pytest.mark.parametrize('frontend_log', [APP_FRONTEND_LOG, APP_FRONTEND_COLD_LOG, APP_FRONTEND_FIRST_LOG],
                         ids=['warm', 'cold', 'first'])
@pytest.mark.parametrize('unchanged', [False, True])
def test_frontend_app_retries_once_with_refreshed_pins_preserving_siblings(tmp_path, monkeypatch, git_smoke_calls,
                                                                          capsys, unchanged, frontend_log):
    # 11-10 publisher a64c6119: the frontend retry reused trixie pins that had moved.
    run, calls, refreshes, _, fresh = pin_race_case(tmp_path, monkeypatch, service="app",
                                                    markers=frontend_log, unchanged=unchanged)
    sleeps = []
    monkeypatch.setattr(producer.time, 'sleep', sleeps.append)
    images = run()
    assert sleeps == [producer.APP_FRONTEND_RETRY_BACKOFF_SECONDS]
    assert refreshes == ['app']
    assert {name: len(rows) for name, rows in calls.items()} == {name: 2 if name == 'app' else 1 for name in SERVICES}
    assert calls['app'][1] == (fresh, tmp_path / 'app.retry1.json', tmp_path / 'app.retry1.log')
    assert calls['app'][1][0] is fresh
    if not unchanged:
        assert calls['app'][1][0] != calls['app'][0][0]
    assert images == {name: {'service': name, 'attempt': 2 if name == 'app' else 1} for name in SERVICES}
    assert git_smoke_calls == [images]
    assert (tmp_path / 'app.log').read_text(encoding='utf-8') == frontend_log
    state = 'pins unchanged' if unchanged else 'pins refreshed'
    assert capsys.readouterr().out.count(
        f'image app: syntax frontend transport closed before build; rebuilding once with identical source ({state})\n') == 1


def test_frontend_app_refresh_failure_keeps_original_error_without_retry(tmp_path, monkeypatch):
    run, calls, refreshes, original, _ = pin_race_case(
        tmp_path, monkeypatch, service="app", markers=APP_FRONTEND_LOG,
        refresh_error=ValueError("channel unavailable"))
    with pytest.raises(subprocess.CalledProcessError) as raised:
        run()
    assert raised.value is original
    assert refreshes == ['app']
    assert all(len(rows) == 1 for rows in calls.values())


@pytest.mark.parametrize('first_log', [APP_FRONTEND_LOG, APP_FRONTEND_COLD_LOG, APP_FRONTEND_FIRST_LOG],
                         ids=['warm', 'cold', 'first'])
@pytest.mark.parametrize('retry_log', [APP_FRONTEND_LOG, APP_FRONTEND_COLD_LOG, APP_FRONTEND_FIRST_LOG,
                                       'InRelease: FAILED\ncomputed checksum did NOT match\n'],
                         ids=['warm', 'cold', 'first', 'pin-race'])
def test_frontend_second_failure_is_terminal_without_pin_retry(tmp_path, monkeypatch, retry_log, first_log):
    monkeypatch.setattr(producer.time, 'sleep', lambda seconds: None)
    failure = subprocess.CalledProcessError(2, ['docker', 'buildx'])
    run, calls, refreshes, _, _ = pin_race_case(tmp_path, monkeypatch, service='app', markers=first_log, retry_error=failure)
    build = producer.build_image
    def again(*args, **kwargs):
        try:
            return build(*args, **kwargs)
        finally:
            if kwargs.get('log_path') == tmp_path / 'app.retry1.log':
                kwargs['log_path'].write_text(retry_log)
    monkeypatch.setattr(producer, 'build_image', again)
    with pytest.raises(subprocess.CalledProcessError) as raised:
        run()
    # One refresh before the single retry; a retry failure is never retried again.
    assert raised.value is failure and refreshes == ['app']
    assert len(calls['app']) == 2
    assert all(len(calls[name]) == 1 for name in SERVICES if name != 'app')


@pytest.mark.parametrize('fault', ['missing', 'truncated-start', 'oversized', 'later-step', 'extra-error', 'incomplete',
                                 'wrong-dockerfile', 'wrong-frontend', 'nonprocess', 'broker', 'web'])
@pytest.mark.parametrize('base', [APP_FRONTEND_LOG, APP_FRONTEND_COLD_LOG, APP_FRONTEND_FIRST_LOG],
                         ids=['warm', 'cold', 'first'])
def test_frontend_nonqualifying_failure_remains_terminal(tmp_path, monkeypatch, fault, base):
    sleeps = []
    monkeypatch.setattr(producer.time, 'sleep', sleeps.append)
    log = base
    if fault == 'truncated-start': log = log[log.index('#1'):]
    if fault == 'oversized': log = 'x' * (producer.BUILD_LOG_TAIL_BYTES + 1) + log
    if fault == 'later-step': log = log.replace('Dockerfile.app:1', '#4 [build 1/1] RUN compile\nDockerfile.app:1')
    if fault == 'extra-error': log = log.replace('Dockerfile.app:1', 'ERROR: source compilation failed\nDockerfile.app:1')
    if fault == 'incomplete': log = log.replace('#3 DONE 0.3s\n', '').replace('#3 DONE 0.1s\n', '')
    assert fault != 'incomplete' or log != base
    if fault == 'wrong-dockerfile': log = log.replace('Dockerfile.app', 'Dockerfile.broker')
    if fault == 'wrong-frontend': log = log.replace('docker/dockerfile:1', 'other/frontend:1')
    error = ValueError('not a build process failure') if fault == 'nonprocess' else None
    service = fault if fault in ('broker', 'web') else 'app'
    run, calls, refreshes, original, _ = pin_race_case(tmp_path, monkeypatch, service=service, markers=log, error=error)
    build = producer.build_image
    def maybe_missing(*args, **kwargs):
        try:
            return build(*args, **kwargs)
        finally:
            if fault == 'missing' and kwargs.get('log_path') == tmp_path / 'app.log':
                kwargs['log_path'].unlink()
    monkeypatch.setattr(producer, 'build_image', maybe_missing)
    with pytest.raises(type(original)) as raised:
        run()
    assert raised.value is original and refreshes == []
    assert sleeps == []
    assert all(len(rows) == 1 for rows in calls.values())


def test_refresh_debian_freshness_fetches_only_service_channels(monkeypatch):
    urls = []

    def digest(url):
        urls.append(url)
        return ("a" if "-security/" in url else "b") * 64

    monkeypatch.setattr(producer, "_channel_digest", digest)
    for service, distribution, names in (("broker", "trixie", TRIXIE),
                                         ("harness", "bookworm", FRESHNESS["harness"])):
        urls.clear()
        assert producer.refresh_debian_freshness(service) == {names[0]: "a" * 64, names[1]: "b" * 64}
        assert urls == [
            f"https://deb.debian.org/debian-security/dists/{distribution}-security/InRelease",
            f"https://deb.debian.org/debian/dists/{distribution}-updates/InRelease",
        ]
    urls.clear()
    for service in ("web", "unknown"):
        with pytest.raises(ValueError, match="^no Debian package pin for this service$"):
            producer.refresh_debian_freshness(service)
    assert urls == []


def test_inrelease_non_process_failure_does_not_refresh(tmp_path, monkeypatch):
    run, calls, refreshes, original, _ = pin_race_case(
        tmp_path, monkeypatch, error=ValueError("invalid image metadata"))
    with pytest.raises(ValueError) as raised:
        run()
    assert raised.value is original
    assert refreshes == []
    assert all(len(items) == 1 for items in calls.values())


def forge_case(tmp_path, monkeypatch):
    """Fake providers and commands; retain real gate, build and packaging code."""
    roots = {role: tmp_path / role for role in producer.FORGE_CHECKOUTS}
    for root in roots.values():
        root.mkdir()
        (root / ".git").mkdir()
    source = roots["source_snapshot"]
    write_integration_config(source)
    (source / "deploy/autofill-solver-sources.json").write_text(
        json.dumps({producer.FORGE_SOLVER_REVISION: "d" * 64}))
    adapter = source / "server/solver_adapters/autofill.py"
    adapter.parent.mkdir(parents=True)
    adapter.write_text('def _source_sha256(root):\n    return "d" * 64\n')
    output = tmp_path / "output"
    output.mkdir()
    revisions = ["a" * 40, producer.FORGE_CONTRACT_REVISION, producer.FORGE_SOLVER_REVISION]
    repositories = ["leaf-web-demo", "leaf-automation-aws-terraform", "autofill-solver"]
    snapshots = {role: dict(repository={"id": index + 1, "full_name": "LEAF-Solar-Design/" + repo},
        commit=revision, tree=str(index + 1) * 40,
        bucket="leaf-developer-platform-artifacts-807034087062-us-east-1",
        key="forge-ci-relay/LEAF-Solar-Design/" + repo + "/snapshot.zip", version_id="snapshot-v1",
        zip_sha256="b" * 64, bundle_sha256="c" * 64)
        for index, (role, revision, repo) in enumerate(zip(roots, revisions, repositories))}
    request = dict(schema=producer.FORGE_REQUEST_SCHEMA, mode="gate", transaction_id="test",
        reservation_id="test-gate", source_revision="a" * 40, source_tree="1" * 40,
        authority_sha256="e" * 64, executor_package=dict(bucket="package", key="package.zip",
            version_id="package-v1", sha256="f" * 64), **snapshots)
    env = {variable: str(roots[role]) for role, variable in producer.FORGE_CHECKOUTS.items()}
    env.update(LEAF_FORGE_OUTPUT_DIR=str(output), LEAF_FORGE_REQUEST_FILE=str(tmp_path / "request.json"))
    records, objects, calls, events = {}, {}, [], []
    actual_checkouts = {path.resolve(): (snapshots[role]["commit"], snapshots[role]["tree"])
                        for role, path in roots.items()}
    loader = "reviewed fixture loader\n"
    monkeypatch.setattr(producer, "FORGE_BUILDSPEC_SHA256", hashlib.sha256(loader.encode()).hexdigest())

    def bind():
        mode = "gate" if request["mode"] == "gate" else "release"
        identity = native_identity("leaf-studio-native-" + mode)
        encoded = json.dumps(request, sort_keys=True, separators=(",", ":")).encode()
        Path(env["LEAF_FORGE_REQUEST_FILE"]).write_bytes(encoded)
        env.update(LEAF_NATIVE_REQUEST_B64=base64.b64encode(encoded).decode(), LEAF_NATIVE_MODE=mode,
            CODEBUILD_BUILD_ARN=identity["build_arn"], CODEBUILD_BUILD_NUMBER="7",
            CODEBUILD_BUILD_ID=identity["build_arn"].split("build/")[1])
        row = dict(arn=identity["build_arn"], id=env["CODEBUILD_BUILD_ID"], buildNumber=7,
            projectName="leaf-studio-native-" + mode, buildStatus="IN_PROGRESS", buildComplete=False,
            serviceRole="arn:aws:iam::807034087062:role/leaf-studio-native-" + mode + "-role",
            source={"type": "NO_SOURCE", "buildspec": loader}, resolvedSourceVersion="not-a-git-sha",
            environment={"environmentVariables": [{"name": name, "value": env[name], "type": "PLAINTEXT"}
                for name in ("LEAF_NATIVE_MODE", "LEAF_NATIVE_REQUEST_B64")]})
        records[identity["build_arn"]] = row
        return row

    def get_builds(*, ids):
        events.append("codebuild")
        return {"builds": [copy.deepcopy(records[key]) for key in ids if key in records],
                "buildsNotFound": [key for key in ids if key not in records]}

    def get_object(**kwargs):
        events.append("s3")
        assert kwargs["ExpectedBucketOwner"] == "807034087062"
        payload = objects[(kwargs["Bucket"], kwargs["Key"], kwargs["VersionId"])]
        return dict(Body=io.BytesIO(payload), VersionId=kwargs["VersionId"], ContentLength=len(payload))

    cb, s3 = SimpleNamespace(batch_get_builds=get_builds), SimpleNamespace(get_object=get_object)
    base_fields = set(request)

    def decode(encoded):
        value = json.loads(base64.b64decode(encoded))
        extra = {"gate", "gate_proof_sha256"} if value["mode"] == "publisher" else set()
        if set(value) != base_fields | extra or value["schema"] != producer.FORGE_REQUEST_SCHEMA:
            raise ValueError("contract refuses mixed fields")
        if (value["source_revision"] != value["source_snapshot"]["commit"]
                or value["source_tree"] != value["source_snapshot"]["tree"]):
            raise ValueError("contract refuses source snapshot")
        return value

    bootstrap = dict(native_release_bootstrap_sha256="8" * 64, forge_source_bootstrap_sha256="9" * 64)

    def read_gate(descriptor, gate_request, actual_cb, actual_s3, *, trusted_bootstrap, max_archive_bytes):
        # Contract double corroborates the descriptor against independent fake
        # provider records. It emits no made-up provider-success receipt.
        events.append("gate-contract")
        assert actual_cb is cb and actual_s3 is s3
        assert trusted_bootstrap == bootstrap and max_archive_bytes == 4 * 1024 * 1024
        row = cb.batch_get_builds(ids=[descriptor.build_arn])["builds"][0]
        expected_request = base64.b64encode(json.dumps(gate_request, sort_keys=True, separators=(",", ":")).encode()).decode()
        if (row["buildStatus"] != "SUCCEEDED" or row["buildComplete"] is not True
                or descriptor.request_sha256 != hashlib.sha256(base64.b64decode(expected_request)).hexdigest()
                or row["environment"]["environmentVariables"][1]["value"] != expected_request):
            raise ValueError("independent gate request or completion differs")
        response = s3.get_object(Bucket=descriptor.bucket, Key=descriptor.key, VersionId=descriptor.version_id,
                                 ExpectedBucketOwner="807034087062")
        payload = response["Body"].read()
        response["Body"].close()
        if (hashlib.sha256(payload).hexdigest() != descriptor.sha256
                or row["artifacts"]["sha256sum"] != descriptor.sha256):
            raise ValueError("independent gate artifact differs")
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            return None, {name: archive.read(name) for name in archive.namelist()}

    contract = SimpleNamespace(decode_forge_request=decode,
        forge_request_bytes=lambda value: json.dumps(value, sort_keys=True, separators=(",", ":")).encode(),
        parse_forge_descriptor=lambda value, mode: SimpleNamespace(**value), read_forge_release=read_gate)
    monkeypatch.setattr(producer, "load_forge_contract", lambda *args: (contract, bootstrap))
    def fake_authoring_snapshot(root, output, source):
        # This orchestration fixture doubles Git and buildx. The separate real
        # Git context test below exercises the actual snapshot producer.
        assert root == roots["source_snapshot"] and source == request["source_revision"]
        output.mkdir()
        bundle = b"explicit orchestration fixture, not a Git bundle"
        (output / "snapshot.bundle").write_bytes(bundle)
        (output / "manifest.json").write_text(json.dumps({
            "schema": "leaf.platform-source-snapshot.v1", "source_sha": source,
            "source_tree": request["source_tree"],
            "bundle_sha256": hashlib.sha256(bundle).hexdigest(),
        }))
    monkeypatch.setattr(producer, "_prepare_authoring_source_context", fake_authoring_snapshot)
    monkeypatch.setattr(producer, "host_gate_jobs", lambda root: 1)
    monkeypatch.setattr(producer, "resolve_freshness", lambda root:
        {service: {name: "b" * 64 for name in FRESHNESS.get(service, TRIXIE)} for service in SERVICES})

    def run(command, **kwargs):
        calls.append(command)
        assert kwargs.get("timeout", 0) > 0
        assert not any("github.com" in str(arg) for arg in command)
        assert not any(arg in ("clone", "fetch", "start-build", "update-service") for arg in command)
        stdout = ""
        if command[0] == "git":
            path = Path(command[2] if command[1] == "-C" else kwargs["cwd"]).resolve()
            commit, tree = actual_checkouts[path]
            stdout = "" if "status" in command else tree if command[-1] == "HEAD^{tree}" else commit
        elif "--emit-proof" in command:
            Path(command[-1]).write_bytes(b"canonical proof fixture")
        elif command[:3] == ["docker", "buildx", "build"]:
            events.append("build")
            Path(command[command.index("--metadata-file") + 1]).write_text(
                json.dumps({"containerimage.digest": "sha256:" + "c" * 64}))
        elif command[:2] == ["docker", "create"]:
            stdout = "d" * 64
        elif command[:2] == ["docker", "cp"]:
            dist = Path(command[-1])
            engine = dist / "engine"
            engine.mkdir()
            files = {"engine.js": b"engine glue", "engine_bg.wasm": b"\x00asm"}
            for name, content in files.items():
                (engine / name).write_bytes(content)
            (engine / "PROVENANCE.json").write_text(json.dumps({
                "contract": "leaf.cad-engine-stage.v1",
                "files": {name: {"sha256": hashlib.sha256(content).hexdigest(),
                                 "bytes": len(content)}
                          for name, content in files.items()},
            }))
            (dist / "build-config.json").write_text(json.dumps(dict(
                producer.WEB_BUILD_CONFIG, vite_integrations_api_origin="")))
            (dist / "health.json").write_text(json.dumps({"ok": True, "source_sha": "a" * 40}))
        elif "pack-web-dist" in command:
            archive = Path(command[command.index("--output") + 1])
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("health.json", json.dumps({"ok": True, "source_sha": "a" * 40}))
            stdout = json.dumps(dict(artifact_sha256="b" * 64,
                archive_sha256=hashlib.sha256(archive.read_bytes()).hexdigest()))
        return SimpleNamespace(stdout=stdout, returncode=0)

    monkeypatch.setattr(producer.subprocess, "run", run)
    row = bind()
    return SimpleNamespace(env=env, request=request, roots=roots, output=output, row=row, bind=bind,
        cb=cb, s3=s3, records=records, objects=objects, calls=calls, events=events,
        actual_checkouts=actual_checkouts, contract=contract)


def forge_publisher(case):
    producer.produce_forge(case.env, case.cb, case.s3)
    assert {path.name for path in case.output.iterdir()} == {"gate-proof.json"}
    proof = (case.output / "gate-proof.json").read_bytes()
    (case.output / "gate-proof.json").unlink()
    row = case.row
    row.update(buildStatus="SUCCEEDED", buildComplete=True, currentPhase="COMPLETED")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("gate-proof.json", proof)
        bundle.writestr("forge-provenance.json", "bootstrap-owned fixture")
    payload = archive.getvalue()
    digest = hashlib.sha256(payload).hexdigest()
    row["artifacts"] = {"sha256sum": digest}
    case.objects[("gate-bucket", "gate/evidence.zip", "version-1")] = payload
    descriptor = dict(native_identity("leaf-studio-native-gate"), mode="gate",
        source_revision=case.request["source_revision"], source_tree=case.request["source_tree"],
        request_sha256=hashlib.sha256(base64.b64decode(case.env["LEAF_NATIVE_REQUEST_B64"])).hexdigest(),
        buildspec_sha256=producer.FORGE_BUILDSPEC_SHA256,
        bucket="gate-bucket", key="gate/evidence.zip", version_id="version-1", sha256=digest)
    case.request.update(mode="publisher", reservation_id="test-publisher", gate=descriptor,
                        gate_proof_sha256=hashlib.sha256(proof).hexdigest())
    case.row = case.bind()


def test_forge_full_gate_then_five_images_with_exact_members(tmp_path, monkeypatch):
    case = forge_case(tmp_path, monkeypatch)
    forge_publisher(case)
    producer.produce_forge(case.env, case.cb, case.s3)
    shards = [cmd for cmd in case.calls if "--shard-index" in cmd]
    assert len(shards) == 8 and all("--only" not in cmd for cmd in shards)
    assert case.events.index("gate-contract") < case.events.index("build")
    assert len([cmd for cmd in case.calls if cmd[:3] == ["docker", "buildx", "build"]]) == 5
    assert set(path.name for path in case.output.iterdir()) == {"staging-supply-set.json", "web-dist.zip"}
    manifest = json.loads((case.output / "staging-supply-set.json").read_bytes())
    assert set(manifest["services"]) == set(SERVICES)
    assert all(item["source_revision"] == "a" * 40 and item["native_build_number"] == 7
               for item in manifest["services"].values())
    assert manifest["gate"]["proof_sha256"] == case.request["gate_proof_sha256"]
    assert not (case.output / "forge-provenance.json").exists()


@pytest.mark.parametrize("value", [None, "", "staging", "production", "Staging", "staging "])
def test_forge_donor_allow_device_verdict_only_for_staging(tmp_path, monkeypatch, value):
    case = forge_case(tmp_path, monkeypatch)
    case.env.pop("LEAF_GATE_ALLOW_DEVICE_VERDICT", None)
    if value is not None:
        case.env["LEAF_GATE_ALLOW_DEVICE_VERDICT"] = value
    forge_publisher(case)
    fan_in = [cmd for cmd in case.calls if "--verify-gate-proof" in cmd]
    assert len(fan_in) == 1 and "--allow-device-verdict" not in fan_in[0]
    case.calls.clear()
    producer.produce_forge(case.env, case.cb, case.s3)
    donor = [cmd for cmd in case.calls if "--verify-gate-proof" in cmd]
    assert len(donor) == 1
    assert ("--allow-device-verdict" in donor[0]) == (value == "staging")


@pytest.mark.parametrize("field,value", [
    ("arn", "wrong"), ("id", "wrong"), ("projectName", "wrong"), ("buildNumber", 8),
    ("buildNumber", True), ("serviceRole", "wrong"), ("buildStatus", "SUCCEEDED"),
    ("buildComplete", True), ("secondarySources", [{"type": "GITHUB"}]),
    ("secondarySourceVersions", [{"sourceVersion": "a" * 40}]),
    ("source", {"type": "GITHUB", "buildspec": ".codebuild/release.yml"}),
    ("source", {"type": "NO_SOURCE", "buildspec": "untrusted"}),
    ("environment", {"environmentVariables": []}),
])
def test_forge_refuses_provider_mismatch_before_work(tmp_path, monkeypatch, field, value):
    case = forge_case(tmp_path, monkeypatch)
    case.row[field] = value
    with pytest.raises(ValueError):
        producer.produce_forge(case.env, case.cb, case.s3)
    assert case.calls == [] and list(case.output.iterdir()) == []


@pytest.mark.parametrize("role", list(producer.FORGE_CHECKOUTS))
@pytest.mark.parametrize("fault", ["source", "tree", "missing"])
def test_forge_requires_every_exact_materialized_checkout(tmp_path, monkeypatch, role, fault):
    case = forge_case(tmp_path, monkeypatch)
    path = case.roots[role]
    if fault == "missing":
        (path / ".git").rmdir()
    else:
        commit, tree = case.actual_checkouts[path.resolve()]
        case.actual_checkouts[path.resolve()] = ("0" * 40, tree) if fault == "source" else (commit, "0" * 40)
    with pytest.raises(ValueError, match="checkout"):
        producer.produce_forge(case.env, case.cb, case.s3)
    assert not any("--shard-index" in cmd for cmd in case.calls)
    assert list(case.output.iterdir()) == []


@pytest.mark.parametrize("fault", ["file", "request", "schema", "legacy-fields", "contract-pin",
    "solver-pin", "source", "tree", "secondary", "missing-input", "output", "mode", "execution"])
def test_forge_refuses_request_and_transport_substitution(tmp_path, monkeypatch, fault):
    case = forge_case(tmp_path, monkeypatch)
    if fault == "file":
        Path(case.env["LEAF_FORGE_REQUEST_FILE"]).write_text("{}")
    elif fault == "request":
        case.env["LEAF_NATIVE_REQUEST_B64"] = base64.b64encode(b"{}").decode()
    elif fault == "secondary":
        case.env["CODEBUILD_SRC_DIR_provider_contract"] = "legacy"
    elif fault == "missing-input":
        del case.env["LEAF_FORGE_SOLVER_DIR"]
    elif fault == "output":
        (case.output / "forge-provenance.json").write_text("forbidden")
    elif fault == "mode":
        case.env["LEAF_NATIVE_MODE"] = "release"
    elif fault == "execution":
        case.env["CODEBUILD_BUILD_ID"] = "wrong"
    else:
        if fault == "schema": case.request["schema"] = "unknown"
        if fault == "legacy-fields": case.request["contract_revision"] = "f" * 40
        if fault == "contract-pin": case.request["contract_snapshot"]["commit"] = "f" * 40
        if fault == "solver-pin": case.request["solver_snapshot"]["commit"] = "f" * 40
        if fault == "source": case.request["source_revision"] = "f" * 40
        if fault == "tree": case.request["source_tree"] = "f" * 40
        case.bind()
    with pytest.raises(ValueError):
        producer.produce_forge(case.env, case.cb, case.s3)
    assert not any("--shard-index" in cmd for cmd in case.calls)


@pytest.mark.parametrize("fault", ["absent", "failed", "request", "loader", "artifact", "proof", "solver-content"])
def test_forge_publisher_refuses_before_any_image_build(tmp_path, monkeypatch, fault):
    case = forge_case(tmp_path, monkeypatch)
    forge_publisher(case)
    gate = case.request["gate"]
    row = case.records[gate["build_arn"]]
    if fault == "absent": del case.request["gate"]
    if fault == "failed": row["buildStatus"] = "FAILED"
    if fault == "request": row["environment"]["environmentVariables"][1]["value"] = "substituted"
    if fault == "loader": gate["buildspec_sha256"] = "0" * 64
    if fault == "artifact": row["artifacts"]["sha256sum"] = "0" * 64
    if fault == "proof": case.request["gate_proof_sha256"] = "0" * 64
    if fault == "solver-content":
        (case.roots["source_snapshot"] / "deploy/autofill-solver-sources.json").write_text(
            json.dumps({producer.FORGE_SOLVER_REVISION: "0" * 64}))
    case.bind()
    with pytest.raises(ValueError):
        producer.produce_forge(case.env, case.cb, case.s3)
    assert "build" not in case.events and list(case.output.iterdir()) == []


def test_forge_cannot_enter_legacy_identity(tmp_path, monkeypatch):
    case = forge_case(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="legacy"):
        producer.runtime_identity("gate", "a" * 40, case.env, case.cb)


@pytest.mark.parametrize("fault", [None, "digest", "version", "member", "duplicate", "missing-bootstrap"])
def test_forge_contract_comes_only_from_exact_versioned_package(tmp_path, fault):
    code = b'FORGE_REQUEST_SCHEMA = "leaf.native-release.forge-request.v1"\n'
    files = {"scripts/verify_release_provider_evidence.py": code,
             ".codebuild/forge/native_release_bootstrap.py": b"# bootstrap\n",
             ".codebuild/deploy/forge_source_bootstrap.py": b"# source bootstrap\n"}
    if fault == "missing-bootstrap": del files[".codebuild/forge/native_release_bootstrap.py"]
    manifest = dict(schema="leaf.staging-rail.package.v1", infrastructure_source_commit="a" * 40,
                    members={name: hashlib.sha256(data).hexdigest() for name, data in files.items()})
    if fault == "member": manifest["members"]["scripts/verify_release_provider_evidence.py"] = "0" * 64
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("manifest.json", json.dumps(manifest))
        for name, data in files.items(): bundle.writestr(name, data)
        if fault == "duplicate":
            with pytest.warns(UserWarning): bundle.writestr("manifest.json", json.dumps(manifest))
    payload = archive.getvalue()
    package = dict(bucket="leaf-developer-platform-artifacts-807034087062-us-east-1",
                   key="forge-native-release/packages/test.zip", version_id="immutable-version",
                   sha256=hashlib.sha256(payload).hexdigest())
    if fault == "digest": package["sha256"] = "0" * 64
    body = io.BytesIO(payload)
    def get(**kwargs):
        assert kwargs == dict(Bucket=package["bucket"], Key=package["key"],
            VersionId="immutable-version", ExpectedBucketOwner="807034087062")
        return dict(Body=body, ContentLength=len(payload),
                    VersionId="wrong" if fault == "version" else "immutable-version")
    if fault:
        with pytest.raises((ValueError, KeyError)):
            producer.load_forge_contract({"executor_package": package}, SimpleNamespace(get_object=get))
    else:
        contract, bootstrap = producer.load_forge_contract({"executor_package": package}, SimpleNamespace(get_object=get))
        assert contract.FORGE_REQUEST_SCHEMA == producer.FORGE_REQUEST_SCHEMA
        assert bootstrap["native_release_bootstrap_sha256"] == hashlib.sha256(b"# bootstrap\n").hexdigest()
    assert body.closed


def native_identity(project):
    prefix = "arn:aws:codebuild:us-east-1:807034087062:"
    return {"project_arn": prefix + "project/" + project,
            "build_arn": prefix + "build/" + project + ":12345678-1234-1234-1234-123456789abc",
            "build_number": 7}


def assembly_inputs(tmp_path):
    archive = tmp_path / "web.zip"
    archive.write_bytes(b"unit fixture, not a real web ZIP")
    return dict(
        source="a" * 40, tree="b" * 40, producer=native_identity("release"),
        images={service: {"repository": f"leaf-platform-{service}",
                          "image_digest": "sha256:" + "c" * 64,
                          "source_revision": "a" * 40, "native_build_number": 7}
                for service in SERVICES},
        web={"path": str(archive), "artifact_sha256": "d" * 64,
             "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
             "image_digest": "sha256:" + "c" * 64, "source_revision": "a" * 40},
        solver={"revision": "e" * 40, "source_sha256": "f" * 64},
        gate={"producer": native_identity("gate"), "source_revision": "a" * 40,
              "source_tree": "b" * 40, "proof_sha256": "1" * 64,
              "archive": {"bucket": "unit-gates", "key": "gate.zip",
                          "version_id": "immutable-unit-version", "sha256": "2" * 64}},
    )


def test_native_manifest_binds_all_artifacts_without_github_ids(tmp_path):
    inputs = assembly_inputs(tmp_path)
    manifest = producer.assemble_release(**inputs)
    assert manifest["schema"] == "leaf.native-release.v1"
    assert set(manifest["services"]) == set(SERVICES)
    assert manifest["web"]["member"] == "web-dist.zip"
    assert "path" not in manifest["web"]
    assert "build_run_id" not in json.dumps(manifest)
    inputs["gate"]["archive"]["key"] = "changed"
    assert manifest["gate"]["archive"]["key"] == "gate.zip"


@pytest.mark.parametrize("mutation,match", [
    (lambda x: x["images"].pop("broker"), "five"),
    (lambda x: x["images"]["app"].update(source_revision="f" * 40), "source"),
    (lambda x: x["images"]["app"].update(native_build_number=8), "producer"),
    (lambda x: x["gate"].update(producer=native_identity("release")), "separate"),
    (lambda x: x["gate"].update(source_tree="f" * 40), "tree"),
    (lambda x: x["gate"]["archive"].update(version_id="null"), "immutable"),
    (lambda x: x["producer"].update(build_arn=native_identity("other")["build_arn"]), "belong"),
    (lambda x: x["web"].update(image_digest="sha256:" + "f" * 64), "image"),
    (lambda x: Path(x["web"]["path"]).write_bytes(b"changed"), "bytes changed"),
])
def test_native_manifest_rejects_mixed_release(tmp_path, mutation, match):
    inputs = assembly_inputs(tmp_path)
    mutation(inputs)
    with pytest.raises(ValueError, match=match):
        producer.assemble_release(**inputs)


def test_stage_release_writes_only_exact_archive_members(tmp_path):
    inputs = assembly_inputs(tmp_path)
    output = tmp_path / "managed-artifacts"
    members = producer.stage_release(output, **inputs)
    assert set(members) == {"web-dist.zip", "staging-supply-set.json"}
    assert {p.name for p in output.iterdir()} == set(members)
    for name, receipt in members.items():
        data = (output / name).read_bytes()
        assert receipt == {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    assert json.loads((output / "staging-supply-set.json").read_bytes())["provider"] == "aws.codebuild"
    with pytest.raises(FileExistsError):
        producer.stage_release(output, **inputs)


def recipe(service, **kwargs):
    freshness = {name: "b" * 64 for name in FRESHNESS.get(service, TRIXIE)}
    kwargs.setdefault("integration_origin", "")
    return image_build_command(service, "a" * 40, 7, freshness, Path("image.json"), **kwargs)


@pytest.mark.parametrize("service", SERVICES)
def test_preserves_image_recipe_and_uses_native_tag(service):
    command = recipe(service, **({"solver_revision": "c" * 40} if service == "canonical-worker" else {}))
    assert command[:4] == ["docker", "buildx", "build", "--pull"]
    assert f"deploy/Dockerfile.{service}" in command
    assert "linux/amd64" in command
    assert command[-1] == "."
    assert f":native-7-{'a' * 40}" in command[-2]
    assert command.count("--build-context") == (7 if service == "canonical-worker" else 6)
    assert sum(arg.startswith("VITE_INTEGRATIONS_API_ORIGIN=") for arg in command) == (1 if service == "web" else 0)
    if service == "app":
        assert "--push" not in command
        assert "type=image,push=true,compression=zstd,force-compression=true,oci-mediatypes=true" in command
    else:
        assert "--push" in command


def test_solver_is_required_not_invented():
    with pytest.raises(ValueError, match="solver"):
        recipe("canonical-worker")


def test_missing_freshness_cannot_silently_build():
    with pytest.raises(ValueError, match="freshness"):
        image_build_command("app", "a" * 40, 7, {}, Path("image.json"), integration_origin="")


def test_invalid_source_cannot_enter_shell_or_tag():
    with pytest.raises(ValueError, match="source"):
        image_build_command("app", "main;echo unsafe", 7, {}, Path("image.json"), integration_origin="")


def test_bool_is_not_a_native_build_number():
    with pytest.raises(ValueError, match="number"):
        image_build_command("app", "a" * 40, True, {}, Path("image.json"), integration_origin="")


def fake_gate(monkeypatch, *, fail_shard=None, emit=True):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if "--emit-proof" in command and emit:
            Path(command[-1]).write_text("unit-only fake proof", encoding="utf-8")
        index = command[command.index("--shard-index") + 1] if "--shard-index" in command else None
        return SimpleNamespace(stdout="a" * 40, returncode=1 if index == fail_shard else 0)

    monkeypatch.setattr(producer.subprocess, "run", run)
    return calls


def test_native_gate_calls_all_shards_then_canonical_verifiers(tmp_path, monkeypatch):
    calls = fake_gate(monkeypatch)
    result = producer.run_gate(tmp_path, tmp_path / "results", env={"PATH": "test"})
    shards = [command for command, _ in calls if "--shard-index" in command]
    assert sorted(command[command.index("--shard-index") + 1] for command in shards) == list(map(str, range(8)))
    assert all("--only" not in command for command in shards)
    assert "--emit-proof" in calls[-2][0]
    assert calls[-1][0][-2:] == ["--expect-tree", "a" * 40]
    assert all(kwargs["env"] == ({"PATH": "test", "LEAF_NATIVE_GATE_WORKER":
        str(int(command[command.index("--shard-index") + 1]) % 4)}
        if "--shard-index" in command else {"PATH": "test"}) for command, kwargs in calls)
    assert all(0 < kwargs["timeout"] <= 2700 for _, kwargs in calls)
    assert result.name == "gate-proof.json"


def test_native_gate_cannot_use_missing_proof(tmp_path, monkeypatch):
    fake_gate(monkeypatch, emit=False)
    with pytest.raises(ValueError, match="did not emit"):
        producer.run_gate(tmp_path, tmp_path / "results", env={})


def test_native_fan_in_never_allows_device_verdict(tmp_path, monkeypatch):
    calls = fake_gate(monkeypatch)
    producer.run_gate(tmp_path, tmp_path / "results",
                      env={"LEAF_GATE_ALLOW_DEVICE_VERDICT": "staging"})
    verifiers = [command for command, _ in calls if "--verify-gate-proof" in command]
    assert len(verifiers) == 1
    assert "--allow-device-verdict" not in verifiers[0]


def test_gate_restores_canonical_import_path_without_mutating_admission_env(tmp_path, monkeypatch):
    calls = fake_gate(monkeypatch)
    env = {"PYTHONSAFEPATH": "1", "PATH": "test"}
    producer.run_gate(tmp_path, tmp_path / "results", env=env)
    assert env["PYTHONSAFEPATH"] == "1"
    assert all(kwargs["env"] == ({"PATH": "test", "LEAF_NATIVE_GATE_WORKER":
        str(int(command[command.index("--shard-index") + 1]) % 4)}
        if "--shard-index" in command else {"PATH": "test"}) for command, kwargs in calls)


def test_failed_gate_prints_bounded_suite_diagnostic(tmp_path, monkeypatch, capsys):
    fake_gate(monkeypatch, fail_shard="3")
    original = producer.subprocess.run

    def run(command, **kwargs):
        if "--shard-index" in command and command[command.index("--shard-index") + 1] == "3":
            report = Path(command[command.index("--result-json") + 1])
            report.write_text(json.dumps({"results": [{"id": "broken", "status": "FAIL"}]}))
            logs = Path(command[command.index("--log-dir") + 1])
            logs.mkdir()
            (logs / "broken.log").write_text("x" * 10000 + "ModuleNotFoundError")
        return original(command, **kwargs)

    monkeypatch.setattr(producer.subprocess, "run", run)
    with pytest.raises(ValueError, match="shards failed"):
        producer.run_gate(tmp_path, tmp_path / "results", env={})
    output = capsys.readouterr().out
    assert "ModuleNotFoundError" in output
    assert len(output) < 8300


def test_native_gate_preserves_failed_shard_despite_fan_in_exit_zero(tmp_path, monkeypatch):
    calls = fake_gate(monkeypatch, fail_shard="3")
    with pytest.raises(ValueError, match="shards failed"):
        producer.run_gate(tmp_path, tmp_path / "results", env={})
    assert len([command for command, _ in calls if "--shard-index" in command]) == 8


def test_native_gate_refuses_reused_result_directory(tmp_path):
    with pytest.raises(FileExistsError):
        producer.run_gate(tmp_path, tmp_path, env={})


@pytest.mark.parametrize("worker", [None, "0", "1", "3", "7", "8", "-1", "1;echo x", ""])
def test_browser_config_uses_private_worker_port(tmp_path, worker):
    # Evaluate the real config. Only Playwright's identity wrapper is stubbed;
    # no browser, development server or dependency install runs in this test.
    package = tmp_path / "node_modules/@playwright/test"
    package.mkdir(parents=True)
    (package / "package.json").write_text('{"type":"module","exports":"./index.mjs"}')
    (package / "index.mjs").write_text('export const defineConfig = value => value;')
    config = tmp_path / "playwright.config.mjs"
    config.write_bytes((Path(__file__).resolve().parents[1] / "web/playwright.config.mjs").read_bytes())
    # The config imports these scripts (node builtins only); copy them beside the config.
    (tmp_path / "scripts").mkdir()
    for name in ("gate-browser-resources.mjs", "proof-preview.mjs", "proof-bundle-cache.mjs", "next-runtime.mjs"):
        (tmp_path / "scripts" / name).write_bytes(
            (Path(__file__).resolve().parents[1] / "web/scripts" / name).read_bytes())
    env = dict(os.environ)
    env.pop("CI", None)
    env.pop("LEAF_NATIVE_GATE_WORKER", None)
    env.pop("LEAF_PW_PREVIEW", None)
    env.pop("LEAF_GATE_BROWSER_SUITE", None)
    if worker is not None:
        env["LEAF_NATIVE_GATE_WORKER"] = worker
    result = subprocess.run(["node", "--input-type=module", "-e",
        "import c from './playwright.config.mjs'; console.log(JSON.stringify(c));"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10)
    if worker not in (None, "0", "1", "3", "7"):
        assert result.returncode != 0
        assert "Invalid native gate worker" in result.stderr
        return
    assert result.returncode == 0, result.stderr
    value = json.loads(result.stdout)
    port = 5185 + 100 * int(worker or "0")
    assert value["use"]["baseURL"] == f"http://127.0.0.1:{port}"
    assert value["webServer"]["url"] == f"http://127.0.0.1:{port}/app"
    assert value["webServer"]["command"] == f"npm run dev -- --hostname 127.0.0.1 --port {port}"
    assert value["webServer"]["reuseExistingServer"] is False
    if worker is None:
        # CI defaults to the shared proof export; LEAF_PW_PREVIEW=0 opts back into next dev.
        env["CI"] = "1"
        result = subprocess.run(["node", "--input-type=module", "-e",
            "import c from './playwright.config.mjs'; console.log(JSON.stringify(c));"],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr
        preview = json.loads(result.stdout)["webServer"]
        assert preview["command"] == f"node scripts/proof-preview.mjs --port {port}"
        assert preview["url"] == f"http://127.0.0.1:{port}/app"
        assert preview["timeout"] >= 300_000
        env["LEAF_PW_PREVIEW"] = "0"
        result = subprocess.run(["node", "--input-type=module", "-e",
            "import c from './playwright.config.mjs'; console.log(JSON.stringify(c));"],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr
        fallback = json.loads(result.stdout)["webServer"]
        assert fallback["command"] == f"npm run dev -- --hostname 127.0.0.1 --port {port}"


@pytest.mark.parametrize("count", [True, False, 0, 3, 5, 16, 4.0, "4", None])
def test_native_gate_rejects_invalid_worker_count(tmp_path, count):
    with pytest.raises(ValueError, match="worker count"):
        producer.run_gate(tmp_path, tmp_path / "results", env={}, worker_count=count)
    assert not (tmp_path / "results").exists()


@pytest.mark.parametrize("count", [1, 2, 8])
def test_native_gate_supports_bounded_worker_counts(tmp_path, monkeypatch, count):
    calls = fake_gate(monkeypatch)
    producer.run_gate(tmp_path, tmp_path / "results", env={}, worker_count=count)
    shards = [(int(cmd[cmd.index("--shard-index") + 1]), kw["cwd"])
              for cmd, kw in calls if "--shard-index" in cmd]
    assert sorted(shard for shard, _ in shards) == list(range(8))
    assert len({cwd for _, cwd in shards}) == count
    for worker in range(count):
        assigned = [(shard, cwd) for shard, cwd in shards if shard % count == worker]
        assert [shard for shard, _ in assigned] == list(range(worker, 8, count))
        assert len({cwd for _, cwd in assigned}) == 1


def test_native_gate_overlaps_four_isolated_serial_workers(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    root.mkdir()
    results = root / "results"
    barrier = threading.Barrier(4, timeout=5)
    lock = threading.Lock()
    active = set()
    peak = 0
    completed = []
    seen = {}
    copies = []
    executor_sizes = []
    executor = producer.ThreadPoolExecutor

    def pool(*, max_workers):
        executor_sizes.append(max_workers)
        return executor(max_workers=max_workers)

    def run(command, **kwargs):
        nonlocal peak
        cwd = kwargs["cwd"]
        assert kwargs["timeout"] > 0
        if command[0] == "cp":
            assert command[:3] == ["cp", "-a", str(root)]
            destination = Path(command[-1])
            assert destination.name == root.name
            assert not destination.is_relative_to(root)
            assert not destination.is_relative_to(results)
            copies.append(destination)
        if "--shard-index" in command:
            shard = int(command[command.index("--shard-index") + 1])
            assert len(copies) == 3
            assert kwargs["env"]["LEAF_NATIVE_GATE_WORKER"] == str(shard % 4)
            assert Path(command[command.index("--result-json") + 1]).parent == results
            with lock:
                assert cwd not in active
                active.add(cwd)
                peak = max(peak, len(active))
                seen.setdefault(cwd, []).append(shard)
            barrier.wait()
            with lock:
                active.remove(cwd)
                completed.append(shard)
        if "--emit-proof" in command:
            assert sorted(completed) == list(range(8))
            assert not active
            assert cwd == root
            Path(command[-1]).write_text("unit proof")
        if "--verify-gate-proof" in command:
            assert sorted(completed) == list(range(8))
            assert cwd == root
        return SimpleNamespace(stdout="a" * 40, returncode=0)

    monkeypatch.setattr(producer, "ThreadPoolExecutor", pool)
    monkeypatch.setattr(producer.subprocess, "run", run)
    producer.run_gate(root, results, env={})
    assert executor_sizes == [4]
    assert peak == 4
    assert len(seen) == 4
    assert {cwd.name for cwd in seen} == {root.name}
    assert len({cwd.parent for cwd in seen}) == 4
    assert seen[root] == [0, 4]
    assert sorted(seen.values()) == [[0, 4], [1, 5], [2, 6], [3, 7]]
    assert all(not path.parent.parent.exists() for path in copies)


def test_native_gate_joins_workers_and_cleans_scratch_on_exception(tmp_path, monkeypatch):
    barrier = threading.Barrier(4, timeout=5)
    completed = []
    copies = []

    def run(command, **kwargs):
        if command[0] == "cp":
            copies.append(Path(command[-1]))
        if "--shard-index" in command:
            shard = int(command[command.index("--shard-index") + 1])
            if shard < 4:
                barrier.wait()
            if shard == 0:
                raise RuntimeError("shard exploded")
            completed.append(shard)
        assert "--emit-proof" not in command
        return SimpleNamespace(stdout="a" * 40, returncode=0)

    monkeypatch.setattr(producer.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="shard exploded"):
        producer.run_gate(tmp_path, tmp_path / "results", env={})
    assert sorted(completed) == list(range(1, 8))
    assert all(not path.parent.parent.exists() for path in copies)


@pytest.mark.parametrize("worker_count", [1, 2])
def test_native_gate_copy_and_shards_share_deadline(tmp_path, monkeypatch, worker_count):
    now = [100.0]
    calls = []
    copies = []

    def run(command, **kwargs):
        assert kwargs["timeout"] == 5 - len(calls)
        calls.append(command)
        now[0] += 4 if command[0] == "cp" else 1
        if command[0] == "cp":
            copies.append(Path(command[-1]))
        return SimpleNamespace(stdout="a" * 40, returncode=0)

    monkeypatch.setattr(producer.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(producer.subprocess, "run", run)
    with pytest.raises(TimeoutError, match="total runtime"):
        producer.run_gate(tmp_path, tmp_path / "results", env={},
                          timeout_seconds=5, worker_count=worker_count)
    if worker_count == 2:
        assert len(calls) == 2
        assert calls[1][0] == "cp"
    else:
        assert len(calls) == 5
        assert all("--shard-index" in command for command in calls[1:])
    assert all(not path.parent.parent.exists() for path in copies)


def test_native_gate_cleans_scratch_after_copy_failure(tmp_path, monkeypatch):
    copies = []

    def run(command, **kwargs):
        if command[0] == "cp":
            copies.append(Path(command[-1]))
            raise RuntimeError("copy failed")
        assert "--shard-index" not in command
        return SimpleNamespace(stdout="a" * 40, returncode=0)

    monkeypatch.setattr(producer.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="copy failed"):
        producer.run_gate(tmp_path, tmp_path / "results", env={})
    assert copies
    assert all(not path.parent.parent.exists() for path in copies)


@pytest.mark.parametrize("inside_results", [False, True])
def test_native_gate_rejects_scratch_inside_source_before_copy(tmp_path, monkeypatch, inside_results):
    original = producer.tempfile.TemporaryDirectory
    allocated = []
    root = tmp_path / "checkout"
    root.mkdir()
    results = tmp_path / "results"

    def temporary(**kwargs):
        scratch = original(dir=results if inside_results else root, **kwargs)
        allocated.append(Path(scratch.name))
        return scratch

    calls = fake_gate(monkeypatch)
    monkeypatch.setattr(producer.tempfile, "TemporaryDirectory", temporary)
    with pytest.raises(ValueError, match="outside source and results"):
        producer.run_gate(root, results, env={})
    assert len(calls) == 1
    assert all(not path.exists() for path in allocated)


def test_native_gate_prints_failures_in_shard_order(tmp_path, monkeypatch, capsys):
    original_calls = fake_gate(monkeypatch)
    original = producer.subprocess.run

    def run(command, **kwargs):
        result = original(command, **kwargs)
        if "--shard-index" in command:
            shard = int(command[command.index("--shard-index") + 1])
            if shard in (1, 6):
                report = Path(command[command.index("--result-json") + 1])
                report.write_text(json.dumps({"results": [{"id": f"broken{shard}", "status": "FAIL"}]}))
                logs = Path(command[command.index("--log-dir") + 1])
                logs.mkdir()
                (logs / f"broken{shard}.log").write_bytes(b"x" * 10000)
                result.returncode = 1
        return result

    monkeypatch.setattr(producer.subprocess, "run", run)
    with pytest.raises(ValueError, match=r"shards failed: \[1, 6\]"):
        producer.run_gate(tmp_path, tmp_path / "results", env={})
    output = capsys.readouterr().out
    assert output.index("broken1.log") < output.index("broken6.log")
    assert len(output) < 2 * 8300
    assert "--emit-proof" in original_calls[-1][0]


@pytest.mark.parametrize("origin", ["", "https://integrations.example:8443"])
def test_web_package_reads_exact_image_without_starting_it(tmp_path, monkeypatch, origin):
    write_integration_config(tmp_path, origin)
    calls = []
    container = "d" * 64

    def write_web_artifact(dist):
        engine = dist / "engine"
        engine.mkdir()
        files = {"engine.js": b"export default async function init() {}\n",
                 "engine_bg.wasm": b"\x00asm\x01\x00\x00\x00"}
        for name, content in files.items():
            (engine / name).write_bytes(content)
        (engine / "PROVENANCE.json").write_text(json.dumps({
            "contract": "leaf.cad-engine-stage.v1",
            "files": {name: {"sha256": hashlib.sha256(content).hexdigest(),
                             "bytes": len(content)}
                      for name, content in files.items()},
        }), encoding="utf-8")
        (dist / "build-config.json").write_text(
            json.dumps(dict(producer.WEB_BUILD_CONFIG, vite_integrations_api_origin=origin)), encoding="utf-8")
        (dist / "health.json").write_text(
            json.dumps({"ok": True, "source_sha": "a" * 40}), encoding="utf-8")

    def run(command, **kwargs):
        calls.append(command)
        if command[1] == "create":
            return SimpleNamespace(stdout=container)
        if command[1] == "cp":
            write_web_artifact(Path(command[-1]))
        if "pack-web-dist" in command:
            return SimpleNamespace(stdout=json.dumps({"artifact_sha256": "b" * 64, "archive_sha256": "c" * 64}))
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(producer.subprocess, "run", run)
    result = producer.package_web_image(tmp_path, "sha256:" + "e" * 64, "a" * 40, tmp_path / "web")
    assert calls[0][-1].endswith("@sha256:" + "e" * 64)
    assert not any("start" in command or "run" in command for command in calls)
    assert ["docker", "rm", container] in calls
    assert result["archive_sha256"] == "c" * 64


def test_web_image_recipe_materializes_engine_and_reviewed_build_config():
    dockerfile = (Path(__file__).parents[1] / "deploy" / "Dockerfile.web").read_text(
        encoding="utf-8")
    assert "test -f /web/dist/engine/engine.js" in dockerfile
    assert "test -f /web/dist/engine/engine_bg.wasm" in dockerfile
    assert 'JSON.stringify({schema:"leaf.web-build-config.v1"' in dockerfile
    assert 'vite_cad_edit:process.env.VITE_CAD_EDIT' in dockerfile
    assert 'vite_integrations_api_origin:process.env.VITE_INTEGRATIONS_API_ORIGIN' in dockerfile
    assert '"/web/dist/build-config.json"' in dockerfile


@pytest.mark.parametrize("failure", ["engine.js", "engine_bg.wasm", "provenance", "config", "origin", "missing-origin", "schema", "source"])
def test_web_package_refuses_incomplete_engine_or_disabled_build_config(
        tmp_path, monkeypatch, failure):
    write_integration_config(tmp_path)
    container = "d" * 64
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if command[1] == "create":
            return SimpleNamespace(stdout=container)
        if command[1] == "cp":
            dist = Path(command[-1])
            engine = dist / "engine"
            engine.mkdir()
            files = {"engine.js": b"engine glue", "engine_bg.wasm": b"\x00asm"}
            for name, content in files.items():
                if failure != name:
                    (engine / name).write_bytes(content)
            records = {name: {"sha256": hashlib.sha256(content).hexdigest(),
                              "bytes": len(content)}
                       for name, content in files.items()}
            if failure == "provenance":
                records["engine.js"]["sha256"] = "0" * 64
            (engine / "PROVENANCE.json").write_text(json.dumps({
                "contract": "leaf.cad-engine-stage.v1", "files": records,
            }), encoding="utf-8")
            config = dict(producer.WEB_BUILD_CONFIG, vite_integrations_api_origin="")
            if failure == "config":
                config["vite_cad_edit"] = "0"
            if failure == "origin":
                config["vite_integrations_api_origin"] = "https://unexpected.example"
            if failure == "missing-origin":
                del config["vite_integrations_api_origin"]
            if failure == "schema":
                config["schema"] = "unknown"
            (dist / "build-config.json").write_text(json.dumps(config), encoding="utf-8")
            (dist / "health.json").write_text(
                json.dumps({"ok": True, "source_sha": ("b" if failure == "source" else "a") * 40}), encoding="utf-8")
        if "pack-web-dist" in command:
            pytest.fail("an invalid web artifact must not be packed")
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(producer.subprocess, "run", run)
    with pytest.raises((FileNotFoundError, ValueError)):
        producer.package_web_image(
            tmp_path, "sha256:" + "e" * 64, "a" * 40, tmp_path / "web")
    assert ["docker", "rm", container] in calls


def test_web_package_cleans_container_after_copy_failure(tmp_path, monkeypatch):
    write_integration_config(tmp_path)
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if command[1] == "cp":
            raise RuntimeError("copy failed")
        return SimpleNamespace(stdout="d" * 64)

    monkeypatch.setattr(producer.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="copy failed"):
        producer.package_web_image(tmp_path, "sha256:" + "e" * 64, "a" * 40, tmp_path / "web")
    assert calls[-1] == ["docker", "rm", "d" * 64]


def test_runtime_identity_rejects_gate_on_publisher_role():
    identity = native_identity("leaf-studio-native-gate")
    record = dict(arn=identity["build_arn"], buildNumber=7, projectName="leaf-studio-native-gate",
                  resolvedSourceVersion="a" * 40, buildStatus="IN_PROGRESS",
                  serviceRole="arn:aws:iam::807034087062:role/leaf-studio-native-release-role")
    client = SimpleNamespace(batch_get_builds=lambda **kwargs: {"builds": [record]})
    with pytest.raises(ValueError, match="identity"):
        producer.runtime_identity("gate", "a" * 40,
                                  {"CODEBUILD_BUILD_ARN": identity["build_arn"], "CODEBUILD_BUILD_NUMBER": "7"}, client)


def test_external_solver_context_preserves_exact_revision():
    command = producer.image_build_command(
        "canonical-worker", "a" * 40, 7, {key: "b" * 64 for key in TRIXIE}, Path("metadata.json"),
        integration_origin="",
        solver_revision="c" * 40, solver_root=Path("/secondary/solver"),
    )
    assert "autofill_solver=" + str(Path("/secondary/solver")) in command


@pytest.mark.parametrize("gate_succeeds", [True, False])
def test_composed_release_verifies_gate_before_all_five_builds(tmp_path, monkeypatch, gate_succeeds):
    inputs = assembly_inputs(tmp_path)
    gate_identity = native_identity("leaf-studio-native-gate")
    gate_request = dict(gate_identity, source_revision="a" * 40,
                        service_role="arn:aws:iam::807034087062:role/leaf-studio-native-gate-role",
                        repository_url="https://github.com/LEAF-Solar-Design/leaf-web-demo.git",
                        buildspec=".codebuild/release.yml", bucket="unit-gates", key="gate.zip",
                        version_id="unit-version", sha256="f" * 64)
    request = {"source_revision": "a" * 40, "source_tree": "b" * 40,
               "gate": gate_request, "contract_revision": "d" * 40}
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy/autofill-solver-sources.json").write_text(json.dumps({"e" * 40: "f" * 64}))
    work = tmp_path / "scratch"
    work.mkdir()
    events = []
    def gate_read(*args, **kwargs):
        events.append("gate-provider")
        if not gate_succeeds:
            raise ValueError("gate failed")
        return {}, b"provider archive unit fixture"
    contract = SimpleNamespace(NativeRelease=SimpleNamespace, read_native_release=gate_read,
                               _members=lambda *args, **kwargs: {"gate-proof.json": b"canonical proof unit fixture"})
    monkeypatch.setattr(producer, "admit_checkout", lambda *args: events.append("admit"))
    monkeypatch.setattr(producer, "runtime_identity", lambda *args: native_identity("leaf-studio-native-release"))
    monkeypatch.setattr(producer, "load_evidence_contract", lambda *args: contract)
    monkeypatch.setattr(producer.tempfile, "mkdtemp", lambda **kwargs: str(work))
    monkeypatch.setattr(producer.subprocess, "run", lambda *args, **kwargs: events.append("canonical-proof"))
    monkeypatch.setattr(producer, "_git", lambda root, *args: "e" * 40 if args[0] == "rev-parse" else "")
    monkeypatch.setattr(producer, "resolve_freshness", lambda *args: {service: {} for service in SERVICES})
    def build(root, service, source, number, freshness, metadata, **kwargs):
        events.append(service)
        if service == "canonical-worker":
            assert kwargs["solver_revision"] == "e" * 40
            assert kwargs["solver_root"] == Path("/unit/solver")
        return inputs["images"][service]
    monkeypatch.setattr(producer, "build_image", build)
    monkeypatch.setattr(producer, "package_web_image", lambda *args: inputs["web"])
    env = {"CODEBUILD_SRC_DIR_provider_contract": "/unit/contract", "CODEBUILD_SRC_DIR_autofill_solver": "/unit/solver"}
    output = tmp_path / "artifacts"
    if not gate_succeeds:
        with pytest.raises(ValueError, match="gate failed"):
            producer.produce_release(tmp_path, output, request, env, object(), object())
        assert events == ["admit", "gate-provider"]
        assert not output.exists()
    else:
        result = producer.produce_release(tmp_path, output, request, env, object(), object())
        assert events[:3] == ["admit", "gate-provider", "canonical-proof"]
        assert sorted(events[3:]) == sorted(SERVICES)
        assert set(result) == {"staging-supply-set.json", "web-dist.zip"}
        manifest = json.loads((output / "staging-supply-set.json").read_bytes())
        assert manifest["gate"]["producer"] == gate_identity
        assert manifest["producer"]["project_arn"].endswith("/leaf-studio-native-release")


def full_release_case(tmp_path, monkeypatch, build):
    inputs = assembly_inputs(tmp_path)
    gate_request = dict(native_identity("leaf-studio-native-gate"), source_revision="a" * 40,
                        service_role="arn:aws:iam::807034087062:role/leaf-studio-native-gate-role",
                        repository_url="https://github.com/LEAF-Solar-Design/leaf-web-demo.git",
                        buildspec=".codebuild/release.yml", bucket="unit-gates", key="gate.zip",
                        version_id="unit-version", sha256="f" * 64)
    request = {"source_revision": "a" * 40, "source_tree": "b" * 40,
               "gate": gate_request, "contract_revision": "d" * 40}
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy/autofill-solver-sources.json").write_text(json.dumps({"e" * 40: "f" * 64}))
    work = tmp_path / "scratch"
    work.mkdir()
    contract = SimpleNamespace(NativeRelease=SimpleNamespace,
                               read_native_release=lambda *a, **k: ({}, b"provider archive unit fixture"),
                               _members=lambda *a, **k: {"gate-proof.json": b"canonical proof unit fixture"})
    monkeypatch.setattr(producer, "admit_checkout", lambda *a: None)
    monkeypatch.setattr(producer, "runtime_identity", lambda *a: native_identity("leaf-studio-native-release"))
    monkeypatch.setattr(producer, "load_evidence_contract", lambda *a: contract)
    monkeypatch.setattr(producer.tempfile, "mkdtemp", lambda **k: str(work))
    monkeypatch.setattr(producer.subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(producer, "_git", lambda root, *args: "e" * 40 if args[0] == "rev-parse" else "")
    monkeypatch.setattr(producer, "resolve_freshness", lambda *a: {service: {} for service in SERVICES})
    monkeypatch.setattr(producer, "build_image", lambda *a, **k: build(inputs, *a, **k))
    monkeypatch.setattr(producer, "package_web_image", lambda *a: inputs["web"])
    env = {"CODEBUILD_SRC_DIR_provider_contract": "/unit/contract", "CODEBUILD_SRC_DIR_autofill_solver": "/unit/solver"}
    return request, env, work


@pytest.mark.parametrize("value", [None, "", "staging", "production", "Staging", "staging "])
def test_release_donor_allow_device_verdict_only_for_staging(tmp_path, monkeypatch, value):
    request, env, _ = full_release_case(
        tmp_path, monkeypatch, lambda inputs, root, service, *a, **k: inputs["images"][service])
    if value is not None:
        env["LEAF_GATE_ALLOW_DEVICE_VERDICT"] = value
    calls = []
    monkeypatch.setattr(producer.subprocess, "run", lambda command, **kwargs: calls.append(command))
    producer.produce_release(tmp_path, tmp_path / "artifacts", request, env, object(), object())
    donor = [command for command in calls if "--verify-gate-proof" in command]
    assert len(donor) == 1
    assert ("--allow-device-verdict" in donor[0]) == (value == "staging")


def test_release_raises_first_failure_in_services_order_after_all_builds(tmp_path, monkeypatch, capsys):
    attempted = []
    lock = threading.Lock()

    def build(inputs, root, service, source, number, freshness, metadata, **kwargs):
        with lock:
            attempted.append(service)
        assert kwargs["log_path"] == metadata.with_suffix(".log")
        if service == "web":
            raise RuntimeError("web build failed")
        if service == "broker":
            raise RuntimeError("broker build failed")
        if service == "canonical-worker":
            kwargs["log_path"].write_text("worker buildx output")
        return inputs["images"][service]

    request, env, _ = full_release_case(tmp_path, monkeypatch, build)
    output = tmp_path / "artifacts"
    with pytest.raises(RuntimeError, match="broker build failed"):
        producer.produce_release(tmp_path, output, request, env, object(), object())
    assert sorted(attempted) == sorted(SERVICES)
    assert not output.exists()
    printed = capsys.readouterr().out
    headers = [printed.index(f"==== image build log: {service} ====") for service in SERVICES]
    assert headers == sorted(headers)
    assert "worker buildx output" in printed
    assert printed.count("(no log)") == len(SERVICES) - 1


def test_release_builds_all_images_concurrently(tmp_path, monkeypatch):
    barrier = threading.Barrier(len(SERVICES), timeout=5)

    def build(inputs, root, service, source, number, freshness, metadata, **kwargs):
        barrier.wait()
        return inputs["images"][service]

    request, env, _ = full_release_case(tmp_path, monkeypatch, build)
    output = tmp_path / "artifacts"
    producer.produce_release(tmp_path, output, request, env, object(), object())
    manifest = json.loads((output / "staging-supply-set.json").read_bytes())
    assert set(manifest["services"]) == set(SERVICES)


def test_build_logs_print_only_the_bounded_tail(tmp_path, capsys):
    (tmp_path / "app.log").write_bytes(b"HEAD" + b"x" * producer.BUILD_LOG_TAIL_BYTES + b"TAIL")
    producer._print_build_logs(tmp_path, ["app", "web"])
    printed = capsys.readouterr().out
    assert "HEAD" not in printed and "TAIL" in printed
    assert printed.index("==== image build log: app ====") < printed.index("==== image build log: web ====")
    assert printed.rstrip().endswith("(no log)")


@pytest.mark.parametrize("origin", ["", "https://integrations.example", "https://api.example:8443"])
def test_web_build_uses_exact_reviewed_origin(tmp_path, monkeypatch, origin):
    write_integration_config(tmp_path, origin)
    calls = fake_buildx(monkeypatch, tmp_path)
    producer.build_image(tmp_path, "web", "a" * 40, 7,
        {name: "b" * 64 for name in FRESHNESS["web"]}, tmp_path / "image.json")
    command = calls[-1][0]
    assert [arg for arg in command if arg.startswith("VITE_INTEGRATIONS_API_ORIGIN=")] == [
        "VITE_INTEGRATIONS_API_ORIGIN=" + origin]
    assert command[command.index("VITE_INTEGRATIONS_API_ORIGIN=" + origin) - 1] == "--build-arg"


@pytest.mark.parametrize("origin", [
    None, 1, True, [], {}, " https://api.example", "https://api.example ",
    "https://api.example\n", "https://api.\texample", "http://api.example",
    "https://user:pass@api.example", "https://api.example/", "https://api.example/path",
    "https://api.example?x=1", "https://api.example#x", "https://", "https://api.example:",
    "https://api.example:abc", "https://api.example:65536", "https://api.example:443",
    "https://api.example:08443", "HTTPS://api.example", "https://API.example",
    "https://api%2eexample", "https://api.example\\evil", "https://127.1",
    "https://0x7f000001", "https://é.example", "https://xn--a.example", "https://api.example\x00",
])
def test_bad_web_origin_is_rejected_before_docker(tmp_path, monkeypatch, origin):
    write_integration_config(tmp_path, origin)
    monkeypatch.setattr(producer.subprocess, "run", lambda *a, **k: pytest.fail("no command before validation"))
    with pytest.raises(ValueError, match="integration"):
        producer.build_image(tmp_path, "web", "a" * 40, 7,
            {name: "b" * 64 for name in FRESHNESS["web"]}, tmp_path / "image.json")
    assert not (tmp_path / "image.json").exists()


@pytest.mark.parametrize("config", [None, [], {}, {"schema": "wrong", "apiOrigin": ""},
    {"schema": "leaf.web-integration-config.v1"},
    {"schema": "leaf.web-integration-config.v1", "apiOrigin": "", "extra": ""}])
def test_bad_web_config_is_rejected_before_docker(tmp_path, monkeypatch, config):
    write_integration_config(tmp_path)
    (tmp_path / "deploy/web-integration-config.json").write_text(json.dumps(config))
    monkeypatch.setattr(producer.subprocess, "run", lambda *a, **k: pytest.fail("no Docker"))
    with pytest.raises(ValueError, match="integration"):
        producer.build_image(tmp_path, "web", "a" * 40, 7,
            {name: "b" * 64 for name in FRESHNESS["web"]}, tmp_path / "image.json")


@pytest.mark.parametrize("origin", ["", "https://integrations.example:8443"])
def test_web_origin_cli_uses_script_root_without_providers(tmp_path, origin):
    write_integration_config(tmp_path, origin)
    script = tmp_path / "scripts/ci/native_release_producer.py"
    script.parent.mkdir(parents=True)
    script.write_text(Path(producer.__file__).read_text(encoding="utf-8"), encoding="utf-8")
    # -S removes installed cloud packages; poisoned admission inputs must be ignored.
    result = subprocess.run([producer.sys.executable, "-S", str(script), "web-origin"],
        cwd=tmp_path.parent, env=dict(os.environ, LEAF_NATIVE_REQUEST_B64="invalid",
            LEAF_FORGE_REQUEST="invalid", CODEBUILD_SRC_DIR="missing"),
        check=True, text=True, capture_output=True)
    assert result.stdout == origin + "\n"
    assert result.stderr == ""


@pytest.mark.parametrize("raw", [None, "{", ""])
def test_missing_or_unreadable_web_config_precedes_docker(tmp_path, monkeypatch, raw):
    if raw is not None:
        write_integration_config(tmp_path)
        (tmp_path / "deploy/web-integration-config.json").write_text(raw)
    monkeypatch.setattr(producer.subprocess, "run", lambda *a, **k: pytest.fail("no Docker"))
    with pytest.raises((FileNotFoundError, ValueError)):
        producer.build_image(tmp_path, "web", "a" * 40, 7,
            {name: "b" * 64 for name in FRESHNESS["web"]}, tmp_path / "image.json")


def fake_buildx(monkeypatch, tmp_path):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if command[:2] == ["git", "rev-parse"]:
            return SimpleNamespace(stdout="a" * 40 + "\n")
        (tmp_path / "image.json").write_text(json.dumps({"containerimage.digest": "sha256:" + "c" * 64}))
        if "stdout" in kwargs:
            kwargs["stdout"].write(b"buildx output")
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(producer.subprocess, "run", run)
    monkeypatch.setattr(producer, "_prepare_authoring_source_context",
                        lambda root, output, source: output.mkdir())
    return calls


def test_build_image_writes_buildx_output_to_exclusive_log(tmp_path, monkeypatch):
    calls = fake_buildx(monkeypatch, tmp_path)
    log = tmp_path / "app.log"
    freshness = {name: "b" * 64 for name in TRIXIE}
    result = producer.build_image(tmp_path, "app", "a" * 40, 7, freshness, tmp_path / "image.json", log_path=log)
    command, kwargs = calls[-1]
    assert command[:3] == ["docker", "buildx", "build"]
    assert os.fspath(kwargs["stdout"].name) == str(log)
    assert kwargs["stderr"] == subprocess.STDOUT
    assert kwargs["timeout"] == 45 * 60 and kwargs["check"] is True
    assert log.read_bytes() == b"buildx output"
    assert result["image_digest"] == "sha256:" + "c" * 64
    (tmp_path / "image.json").unlink()
    with pytest.raises(FileExistsError):
        producer.build_image(tmp_path, "app", "a" * 40, 7, freshness, tmp_path / "image.json", log_path=log)


def test_build_image_without_log_inherits_console(tmp_path, monkeypatch):
    calls = fake_buildx(monkeypatch, tmp_path)
    freshness = {name: "b" * 64 for name in TRIXIE}
    producer.build_image(tmp_path, "app", "a" * 40, 7, freshness, tmp_path / "image.json")
    command, kwargs = calls[-1]
    assert command[:3] == ["docker", "buildx", "build"]
    assert "stdout" not in kwargs and "stderr" not in kwargs


def fake_buildx_failures(monkeypatch, tmp_path, outputs):
    calls = fake_buildx(monkeypatch, tmp_path)
    succeed = producer.subprocess.run
    errors = []

    def run(command, **kwargs):
        if command[:3] != ["docker", "buildx", "build"]:
            return succeed(command, **kwargs)
        assert (tmp_path / "image.json").read_text() == "{}"
        if len(errors) == len(outputs):
            return succeed(command, **kwargs)
        calls.append((command, kwargs))
        if "stdout" in kwargs:
            kwargs["stdout"].write(outputs[len(errors)])
        error = subprocess.CalledProcessError(1, command, output="original output", stderr="original error")
        errors.append(error)
        raise error

    monkeypatch.setattr(producer.subprocess, "run", run)
    return calls, errors


@pytest.mark.parametrize("marker", [
    "frontend grpc server closed unexpectedly",
    "failed to solve: rpc error: code = Unavailable",
])
def test_build_image_retries_fast_frontend_failure_once(tmp_path, monkeypatch, capsys, marker):
    first_output = b"x" * (64 * 1024) + marker.encode() + b"\n"
    calls, errors = fake_buildx_failures(monkeypatch, tmp_path, [first_output])
    clock = iter([100, 101, 102])
    monkeypatch.setattr(producer.time, "monotonic", lambda: next(clock))
    log = tmp_path / "app.log"
    result = producer.build_image(tmp_path, "app", "a" * 40, 7,
        {name: "b" * 64 for name in TRIXIE}, tmp_path / "image.json", log_path=log)
    builds = [(command, kwargs) for command, kwargs in calls if command[:3] == ["docker", "buildx", "build"]]
    assert len(builds) == 2 and len(errors) == 1
    assert builds[0][0] == builds[1][0]
    assert all(kwargs["timeout"] == 45 * 60 and kwargs["check"] is True
               and kwargs["stderr"] == subprocess.STDOUT for _, kwargs in builds)
    assert (tmp_path / "app.log.attempt1").read_bytes() == first_output
    assert log.read_bytes() == b"buildx output"
    assert result["image_digest"] == "sha256:" + "c" * 64
    assert capsys.readouterr().err == (
        "native_release_producer: retrying app image build once after a BuildKit frontend crash\n")


@pytest.mark.parametrize("elapsed", [300, 400])
def test_build_image_does_not_retry_slow_frontend_failure(tmp_path, monkeypatch, capsys, elapsed):
    calls, errors = fake_buildx_failures(monkeypatch, tmp_path, [FRONTEND_ERROR.encode()])
    clock = iter([100, 100 + elapsed])
    monkeypatch.setattr(producer.time, "monotonic", lambda: next(clock))
    log = tmp_path / "app.log"
    with pytest.raises(subprocess.CalledProcessError) as raised:
        producer.build_image(tmp_path, "app", "a" * 40, 7,
            {name: "b" * 64 for name in TRIXIE}, tmp_path / "image.json", log_path=log)
    assert raised.value is errors[0]
    assert len(calls) == 2 and len(errors) == 1
    assert not (tmp_path / "app.log.attempt1").exists()
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("output", [
    b"source compilation failed",
    FRONTEND_ERROR.encode() + b"x" * (64 * 1024),
])
def test_build_image_does_not_retry_without_marker_in_log_tail(tmp_path, monkeypatch, capsys, output):
    calls, errors = fake_buildx_failures(monkeypatch, tmp_path, [output])
    monkeypatch.setattr(producer.time, "monotonic", lambda: 100)
    log = tmp_path / "app.log"
    with pytest.raises(subprocess.CalledProcessError) as raised:
        producer.build_image(tmp_path, "app", "a" * 40, 7,
            {name: "b" * 64 for name in TRIXIE}, tmp_path / "image.json", log_path=log)
    assert raised.value is errors[0]
    assert len(calls) == 2 and len(errors) == 1
    assert log.read_bytes() == output
    assert not (tmp_path / "app.log.attempt1").exists()
    assert capsys.readouterr().err == ""


def test_build_image_second_frontend_failure_is_terminal(tmp_path, monkeypatch, capsys):
    outputs = [FRONTEND_ERROR.encode(), FRONTEND_ERROR.encode() + b" again"]
    calls, errors = fake_buildx_failures(monkeypatch, tmp_path, outputs)
    monkeypatch.setattr(producer.time, "monotonic", lambda: 100)
    log = tmp_path / "app.log"
    with pytest.raises(subprocess.CalledProcessError) as raised:
        producer.build_image(tmp_path, "app", "a" * 40, 7,
            {name: "b" * 64 for name in TRIXIE}, tmp_path / "image.json", log_path=log)
    assert len(calls) == 3 and len(errors) == 2
    assert raised.value is errors[1]
    assert (tmp_path / "app.log.attempt1").read_bytes() == outputs[0]
    assert log.read_bytes() == outputs[1]
    assert capsys.readouterr().err.count("retrying app image build once") == 1


def test_build_image_refuses_existing_first_attempt_log(tmp_path, monkeypatch):
    calls, errors = fake_buildx_failures(monkeypatch, tmp_path, [FRONTEND_ERROR.encode()])
    monkeypatch.setattr(producer.time, "monotonic", lambda: 100)
    archived = tmp_path / "app.log.attempt1"
    archived.write_bytes(b"existing attempt")
    log = tmp_path / "app.log"
    with pytest.raises(FileExistsError):
        producer.build_image(tmp_path, "app", "a" * 40, 7,
            {name: "b" * 64 for name in TRIXIE}, tmp_path / "image.json", log_path=log)
    assert len(calls) == 2 and len(errors) == 1
    assert archived.read_bytes() == b"existing attempt"
    assert log.read_bytes() == FRONTEND_ERROR.encode()
    assert (tmp_path / "image.json").read_text() == "{}"


def test_build_image_console_failure_never_retries(tmp_path, monkeypatch, capsys):
    calls, errors = fake_buildx_failures(monkeypatch, tmp_path, [FRONTEND_ERROR.encode()])
    monkeypatch.setattr(producer.time, "monotonic", lambda: pytest.fail("console builds must not time retries"))
    with pytest.raises(subprocess.CalledProcessError) as raised:
        producer.build_image(tmp_path, "app", "a" * 40, 7,
            {name: "b" * 64 for name in TRIXIE}, tmp_path / "image.json")
    assert raised.value is errors[0]
    assert len(calls) == 2 and len(errors) == 1
    assert "stdout" not in calls[-1][1] and "stderr" not in calls[-1][1]
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("total,expected", [
    (1, (1, 1)), (2, (2, 1)), (3, (2, 1)), (4, (4, 1)), (5, (4, 1)), (8, (8, 1)),
    (12, (8, 1)), (16, (8, 2)), (200, (8, 16)),
])
def test_gate_parallelism_splits_host_budget(total, expected):
    assert producer.gate_parallelism(total) == expected


@pytest.mark.parametrize("total", [0, -1, True, 4.0, "4", None])
def test_gate_parallelism_rejects_invalid_budget(total):
    with pytest.raises(ValueError, match="job budget"):
        producer.gate_parallelism(total)


def test_native_gate_passes_jobs_to_every_shard(tmp_path, monkeypatch):
    calls = fake_gate(monkeypatch)
    producer.run_gate(tmp_path, tmp_path / "results", env={}, jobs_per_shard=2)
    shards = [command for command, _ in calls if "--shard-index" in command]
    assert len(shards) == 8
    assert all(command[-2:] == ["--jobs", "2"] and command.count("--jobs") == 1 for command in shards)
    assert all("--jobs" not in command for command, _ in calls if "--shard-index" not in command)


def test_native_gate_single_job_shard_command_is_unchanged(tmp_path, monkeypatch):
    calls = fake_gate(monkeypatch)
    producer.run_gate(tmp_path, tmp_path / "results", env={}, jobs_per_shard=1)
    shards = [command for command, _ in calls if "--shard-index" in command]
    assert len(shards) == 8
    assert all("--jobs" not in command and command[-2] == "--log-dir" for command in shards)


@pytest.mark.parametrize("jobs", [0, 17, True, 2.0, "2", None])
def test_native_gate_rejects_invalid_jobs_per_shard(tmp_path, jobs):
    with pytest.raises(ValueError, match="jobs per shard"):
        producer.run_gate(tmp_path, tmp_path / "results", env={}, jobs_per_shard=jobs)
    assert not (tmp_path / "results").exists()


def test_host_gate_jobs_falls_back_to_four_without_runner(tmp_path, capsys):
    assert producer.host_gate_jobs(tmp_path) == 4
    assert "native gate: auto sizing unavailable (FileNotFoundError), using 4" in capsys.readouterr().out
    assert "leaf_run_all_gates_auto" not in producer.sys.modules


def test_host_gate_jobs_uses_runner_auto_sizing(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/run-all-gates.py").write_text(
        "def _effective_cpus():\n    return 36.0\n"
        "def _effective_mem_bytes():\n    return 72 * 2 ** 30\n"
        "def resolve_auto_jobs(cpus, mem):\n    return 16 if (cpus, mem) == (36.0, 72 * 2 ** 30) else 0\n")
    assert producer.host_gate_jobs(tmp_path) == 16
    assert producer.gate_parallelism(producer.host_gate_jobs(tmp_path)) == (8, 2)


def test_host_gate_jobs_rejects_invalid_runner_answer(tmp_path, capsys):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/run-all-gates.py").write_text(
        "def _effective_cpus():\n    return 8.0\n"
        "def _effective_mem_bytes():\n    return None\n"
        "def resolve_auto_jobs(cpus, mem):\n    return 0\n")
    assert producer.host_gate_jobs(tmp_path) == 4
    assert "(ValueError), using 4" in capsys.readouterr().out


@pytest.mark.parametrize("extra", [{"selection": "app", "predecessor": {}}, {"selection": "harness"},
    {"predecessor": {}}, {"selection": "harness", "predecessor": {}, "command": "echo invalid"}])
def test_selective_request_is_closed_before_any_work(tmp_path, extra):
    request = dict(source_revision="a" * 40, source_tree="b" * 40, gate={}, contract_revision="c" * 40, **extra)
    with pytest.raises(ValueError, match="fields"):
        producer.produce_release(tmp_path, tmp_path / "output", request, {}, None, None)


def selective_case(tmp_path, monkeypatch, *, predecessor_ok=True, supports=True, selection="harness"):
    inputs = assembly_inputs(tmp_path)
    previous = producer.assemble_release(**inputs)
    original = copy.deepcopy(previous)
    pins = {"release": {"unit": "independent release pins"}, "gate": {"unit": "independent gate pins"}, "source_tree": "b" * 40}
    identity = native_identity("leaf-studio-native-release")
    identity["build_number"] = 8
    gate_identity = native_identity("leaf-studio-native-gate")
    gate = dict(gate_identity, source_revision="f" * 40,
        service_role="arn:aws:iam::807034087062:role/leaf-studio-native-gate-role",
        repository_url="https://github.com/LEAF-Solar-Design/leaf-web-demo.git", buildspec=".codebuild/release.yml",
        bucket="leaf-studio-release-artifacts-807034087062-us-east-1", key="gate/new.zip",
        version_id="immutable-version", sha256="e" * 64)
    request = dict(source_revision="f" * 40, source_tree="1" * 40, gate=gate,
                   contract_revision="c" * 40, selection=selection, predecessor=pins)
    events = []
    def prior(actual, cb, s3):
        events.append("predecessor")
        assert actual == pins and cb == "cb" and s3 == "s3"
        if not predecessor_ok:
            raise ValueError("predecessor refused")
        return previous, {}, Path(inputs["web"]["path"]).read_bytes()
    contract = SimpleNamespace(NativeRelease=SimpleNamespace,
        HARNESS_SUPPLY_SCHEMA="leaf.native-release.harness.v1" if supports else None,
        APP_HARNESS_SUPPLY_SCHEMA="leaf.native-release.app-harness.v1" if supports else None,
        read_native_predecessor=prior, fixed_native_lane=lambda *a: events.append("fixed-gate"),
        read_native_release=lambda *a, **k: ({}, b"gate"),
        _members=lambda *a, **k: {"gate-proof.json": b"proof"})
    monkeypatch.setattr(producer, "admit_checkout", lambda *a: events.append("checkout"))
    monkeypatch.setattr(producer, "runtime_identity", lambda *a: identity)
    monkeypatch.setattr(producer, "load_evidence_contract", lambda *a: contract)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(producer.tempfile, "mkdtemp", lambda **k: str(work))
    monkeypatch.setattr(producer.subprocess, "run", lambda *a, **k: events.append("canonical-gate"))
    def freshness(root, *, harness_only=False, app_harness=False):
        assert harness_only == (selection == "harness")
        assert app_harness == (selection == "app-harness")
        events.append("freshness")
        return {"app": {}, "harness": {}}
    monkeypatch.setattr(producer, "resolve_freshness", freshness)
    def build(root, service, source, number, freshness, metadata, **kwargs):
        events.append(service)
        assert service in (("harness",) if selection == "harness" else ("app", "harness"))
        assert set(kwargs) == {"log_path"}
        return dict(repository=f"leaf-platform-{service}", image_digest="sha256:" + "0" * 64,
                    source_revision=source, native_build_number=number)
    monkeypatch.setattr(producer, "build_image", build)
    monkeypatch.setattr(producer, "package_web_image", lambda *a: pytest.fail("web must not rebuild"))
    return inputs, previous, original, request, events


def test_harness_build_preserves_complete_verified_members_and_web(tmp_path, monkeypatch):
    inputs, previous, original, request, events = selective_case(tmp_path, monkeypatch)
    output = tmp_path / "output"
    producer.produce_release(tmp_path, output, request, {"CODEBUILD_SRC_DIR_provider_contract": "contract"}, "cb", "s3")
    manifest = json.loads((output / "staging-supply-set.json").read_bytes())
    assert events == ["checkout", "canonical-gate", "fixed-gate", "predecessor", "freshness", "harness"]
    assert previous == original
    assert manifest["schema"] == "leaf.native-release.harness.v1"
    assert manifest["predecessor"] == request["predecessor"]
    assert manifest["services"]["harness"]["source_revision"] == request["source_revision"]
    assert manifest["services"]["harness"]["native_build_number"] == 8
    for name in SERVICES:
        if name != "harness":
            assert manifest["services"][name] == previous["services"][name]
    assert manifest["web"] == previous["web"] and manifest["solver"] == previous["solver"]
    assert (output / "web-dist.zip").read_bytes() == Path(inputs["web"]["path"]).read_bytes()
    assert set(p.name for p in output.iterdir()) == {"web-dist.zip", "staging-supply-set.json"}


@pytest.mark.parametrize("supports", [False, True])
def test_harness_rejects_old_contract_or_failed_predecessor_before_build(tmp_path, monkeypatch, supports):
    _, _, _, request, events = selective_case(tmp_path, monkeypatch, supports=supports, predecessor_ok=False)
    with pytest.raises(ValueError, match="predecessor|contract"):
        producer.produce_release(tmp_path, tmp_path / "output", request,
                                 {"CODEBUILD_SRC_DIR_provider_contract": "contract"}, "cb", "s3")
    assert "freshness" not in events and "harness" not in events
    assert not (tmp_path / "output").exists()


def test_harness_freshness_does_not_resolve_other_image_channels(tmp_path, monkeypatch):
    import io
    urls = []
    def read(url, timeout):
        urls.append(url)
        return io.BytesIO(b"signed channel fixture")
    monkeypatch.setattr(producer.urllib.request, "urlopen", read)
    monkeypatch.setattr(producer.subprocess, "run", lambda *a, **k: pytest.fail("no nginx Docker run"))
    result = producer.resolve_freshness(tmp_path, harness_only=True)
    assert set(result) == {"harness"}
    assert set(result["harness"]) == set(FRESHNESS["harness"])
    assert len(urls) == 2 and all("bookworm" in url for url in urls)


@pytest.mark.parametrize("selection", ["harness", "app-harness"])
def test_selective_builds_only_changed_services_and_preserves_origins(tmp_path, monkeypatch, selection):
    inputs, previous, original, request, events = selective_case(tmp_path, monkeypatch, selection=selection)
    output = tmp_path / "selective-output"
    producer.produce_release(tmp_path, output, request, {"CODEBUILD_SRC_DIR_provider_contract": "contract"}, "cb", "s3")
    manifest = json.loads((output / "staging-supply-set.json").read_bytes())
    selected = ["harness"] if selection == "harness" else ["app", "harness"]
    assert events[:5] == ["checkout", "canonical-gate", "fixed-gate", "predecessor", "freshness"]
    assert sorted(events[5:]) == sorted(selected)
    assert manifest["schema"] == f"leaf.native-release.{selection}.v1"
    assert manifest["selection"] == selection and manifest["source_tree"] == request["source_tree"]
    assert manifest["predecessor"] == request["predecessor"]
    for name in SERVICES:
        if name in selected:
            assert manifest["services"][name]["source_revision"] == request["source_revision"]
            assert manifest["services"][name]["native_build_number"] == 8
        else:
            assert manifest["services"][name] == original["services"][name]
    assert previous == original
    assert manifest["solver"] == previous["solver"] and manifest["web"] == previous["web"]
    assert (output / "web-dist.zip").read_bytes() == Path(inputs["web"]["path"]).read_bytes()


@pytest.mark.parametrize("supports", [True, False])
def test_app_harness_refuses_unverified_predecessor_before_build(tmp_path, monkeypatch, supports):
    _, _, _, request, events = selective_case(tmp_path, monkeypatch,
        selection="app-harness", supports=supports, predecessor_ok=False)
    with pytest.raises(ValueError, match="predecessor|contract"):
        producer.produce_release(tmp_path, tmp_path / "output", request,
            {"CODEBUILD_SRC_DIR_provider_contract": "contract"}, "cb", "s3")
    assert not any(service in events for service in SERVICES)


def test_app_harness_freshness_uses_only_existing_debian_channels(tmp_path, monkeypatch):
    import io
    urls = []
    def read(url, **kwargs):
        urls.append(url); return io.BytesIO(b"signed-channel-fixture")
    monkeypatch.setattr(producer.urllib.request, "urlopen", read)
    monkeypatch.setattr(producer.subprocess, "run", lambda *a, **k: pytest.fail("no Docker allowed"))
    result = producer.resolve_freshness(tmp_path, app_harness=True)
    assert set(result) == {"app", "harness"}
    assert set(result["app"]) == set(TRIXIE)
    assert set(result["harness"]) == set(FRESHNESS["harness"])
    assert len(urls) == 4 and all("debian" in url for url in urls)


@pytest.mark.parametrize("fault", ["source", "tree", "retained", "web"])
def test_selective_composition_rejects_substitutions(tmp_path, fault):
    inputs = assembly_inputs(tmp_path)
    previous = producer.assemble_release(**inputs)
    images = {name: copy.deepcopy(inputs["images"][name]) for name in ("app", "harness")}
    web = Path(inputs["web"]["path"]).read_bytes()
    gate = copy.deepcopy(inputs["gate"])
    if fault == "source": images["app"]["source_revision"] = "f" * 40
    if fault == "tree": gate["source_tree"] = "f" * 40
    if fault == "retained": images["broker"] = inputs["images"]["broker"]
    if fault == "web": web += b"substituted"
    with pytest.raises(ValueError):
        producer.stage_selective_release(tmp_path / "output", selection="app-harness",
            source=inputs["source"], tree=inputs["tree"], identity=inputs["producer"],
            images=images, gate=gate, predecessor={}, previous=previous, web_bytes=web)
    assert not (tmp_path / "output").exists()


def retained_web_case(tmp_path, monkeypatch):
    inputs, previous, original, request, events = selective_case(tmp_path, monkeypatch, selection="app-harness")
    contract = producer.load_evidence_contract(None, None)
    pins = {"source": {"manifest": {"sha256": "a" * 64}}}
    request["retained_web"] = {"pins": pins, "build_id": "independent-web:build2",
        "archive": {"bucket": "release", "key": "web.zip", "version_id": "v2", "sha256": "b" * 64}}
    payload = b"independently authenticated newer web ZIP"
    image = dict(repository="leaf-platform-web", image_digest="sha256:" + "5" * 64,
                 source_revision="4" * 40, native_build_number=2)
    web = dict(path="web-dist.zip", artifact_sha256="6" * 64,
               archive_sha256=hashlib.sha256(payload).hexdigest(),
               image_digest=image["image_digest"], source_revision=image["source_revision"])
    manifest = dict(schema="leaf.native-release.web.v1", selection="web", pins=pins,
        producer={"build_id": "independent-web:build2", "build_number": 2},
        source_revision="4" * 40, source_tree="7" * 40, services={"web": image}, web=web)
    admitted = copy.deepcopy(request["retained_web"])
    def read(actual, cb, s3):
        events.append("retained-web")
        assert actual == admitted and cb == "cb" and s3 == "s3"
        return manifest, {"provider": "aws.codebuild"}, payload
    contract.read_web_supply = read
    return previous, original, request, events, contract, manifest, payload


def test_app_harness_retains_independent_web_without_relabel_or_rebuild(tmp_path, monkeypatch):
    previous, original, request, events, _, web, payload = retained_web_case(tmp_path, monkeypatch)
    output = tmp_path / "output"
    producer.produce_release(tmp_path, output, request, {"CODEBUILD_SRC_DIR_provider_contract": "contract"}, "cb", "s3")
    actual = json.loads((output / "staging-supply-set.json").read_bytes())
    assert events[:6] == ["checkout", "canonical-gate", "fixed-gate", "predecessor", "retained-web", "freshness"]
    assert sorted(events[6:]) == ["app", "harness"]
    assert actual["retained_web"] == request["retained_web"]
    assert actual["web"] == {"member": web["web"]["path"],
                             "artifact_sha256": web["web"]["artifact_sha256"],
                             "archive_sha256": web["web"]["archive_sha256"]}
    assert actual["services"]["web"] == web["services"]["web"]
    assert actual["services"]["web"]["source_revision"] != actual["source_revision"]
    assert (output / "web-dist.zip").read_bytes() == payload
    for name in ("broker", "canonical-worker"):
        assert actual["services"][name] == original["services"][name]
    assert actual["solver"] == original["solver"] and previous == original


@pytest.mark.parametrize("fault", ["missing-verifier", "provider-refusal"])
def test_retained_web_verifier_failure_precedes_build(tmp_path, monkeypatch, fault):
    _, _, request, events, contract, _, _ = retained_web_case(tmp_path, monkeypatch)
    if fault == "missing-verifier":
        del contract.read_web_supply
    else:
        def refuse(*args):
            raise ValueError("independent web verifier refused " + fault)
        contract.read_web_supply = refuse
    with pytest.raises(ValueError, match="verifier"):
        producer.produce_release(tmp_path, tmp_path / "output", request,
            {"CODEBUILD_SRC_DIR_provider_contract": "contract"}, "cb", "s3")
    assert "freshness" not in events and "app" not in events
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("selection", [None, "harness", "other"])
def test_retained_web_rejects_unsupported_selection(tmp_path, monkeypatch, selection):
    _, _, request, events, _, _, _ = retained_web_case(tmp_path, monkeypatch)
    if selection is None:
        del request["selection"]
        del request["predecessor"]
    else:
        request["selection"] = selection
    with pytest.raises(ValueError, match="fields"):
        producer.produce_release(tmp_path, tmp_path / "output", request, {}, "cb", "s3")
    assert events == []


@pytest.mark.parametrize("fault", ["pins", "build", "repository", "source", "image", "bytes"])
def test_retained_web_composition_refuses_substituted_admitted_output(tmp_path, monkeypatch, fault):
    _, _, request, _, _, manifest, _ = retained_web_case(tmp_path, monkeypatch)
    if fault == "pins": manifest["pins"] = {}
    if fault == "build": manifest["producer"]["build_id"] = "substitute"
    if fault == "repository": manifest["services"]["web"]["repository"] = "other"
    if fault == "source": manifest["web"]["source_revision"] = "9" * 40
    if fault == "image": manifest["web"]["image_digest"] = "sha256:" + "9" * 64
    if fault == "bytes": manifest["web"]["archive_sha256"] = "9" * 64
    with pytest.raises(ValueError, match="web"):
        producer.produce_release(tmp_path, tmp_path / "output", request,
            {"CODEBUILD_SRC_DIR_provider_contract": "contract"}, "cb", "s3")
    assert not (tmp_path / "output").exists()


APT_MIRROR_FIXTURES = [
    "E: Failed to fetch https://mirror.invalid/apt/pkg.deb  hAsH sUm MiSmAtCh\n",
    "Err:1 https://mirror.invalid/apt stable/main amd64 pkg 1\n"
    "  File has unexpected size (12 != 34). Mirror sync in progress?\n",
    "E: Failed to fetch https://mirror.invalid/apt/pkg.deb  Mirror sync in progress\n",
    "Err:1 https://mirror.invalid/apt stable/main amd64 pkg 1\n  Hash Sum mismatch\n",
]
NATIVE_INSTALL_COMMANDS = {
    "node": ["npx", "--no-install", "playwright", "install", "--with-deps", "chromium"],
    "python": ["python", "-I", "-m", "playwright", "install", "--with-deps", "chromium"],
}


@pytest.fixture
def native_install_case(tmp_path):
    root = tmp_path / "source"
    for name in (".codebuild", "web", "harness", "scripts"):
        (root / name).mkdir(parents=True)
    helper = root / ".codebuild/native-playwright-install.sh"
    helper.write_bytes((Path(__file__).resolve().parents[1] /
                        ".codebuild/native-playwright-install.sh").read_bytes())
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    config = tmp_path / "config.json"
    events = tmp_path / "events.jsonl"
    # These executables only record argv/cwd and replay synthetic output. No
    # package manager, installer, provider tool or gate is actually invoked.
    stub = f"#!{sys.executable}\n" + textwrap.dedent('''\
        import json, os, signal, sys
        from pathlib import Path
        name, args = Path(sys.argv[0]).name, sys.argv[1:]
        path = Path(os.environ["NATIVE_TEST_EVENTS"])
        prior = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        kind = ("node" if name == "npx" else "python") if "playwright" in args else name
        event = {"name": name, "kind": kind, "args": args, "cwd": os.getcwd(), "pid": os.getpid()}
        with path.open("a") as out:
            out.write(json.dumps(event) + "\\n")
        if name == "timeout":
            os.execvp(args[2], args[2:])
        settings = json.loads(Path(os.environ["NATIVE_TEST_CONFIG"]).read_text())
        if "playwright" in args or (name == "npm" and args == ["ci"]):
            outcomes = settings.get(kind, [{}])
            index = sum(item["name"] == name and
                        ("playwright" in item["args"] if "playwright" in args else item["args"] == ["ci"])
                        for item in prior)
            outcome = outcomes[min(index, len(outcomes) - 1)]
            sys.stdout.write(outcome.get("output", ""))
            sys.stdout.flush()
            if outcome.get("signal"):
                os.kill(os.getpid(), outcome["signal"])
            if outcome.get("block"):
                signal.pause()
            sys.exit(outcome.get("status", 0))
        ''')
    for name in ("npx", "python", "npm", "timeout", "sleep", "node", "aws", "docker"):
        executable = bin_dir / name
        executable.write_text(stub, encoding="utf-8")
        executable.chmod(0o755)
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", TMPDIR=str(scratch),
               NATIVE_TEST_CONFIG=str(config), NATIVE_TEST_EVENTS=str(events),
               LEAF_NATIVE_MODE="gate", CODEBUILD_SRC_DIR=str(root))

    def configure(settings):
        config.write_text(json.dumps(settings), encoding="utf-8")

    def recorded(name=None):
        calls = [json.loads(line) for line in events.read_text().splitlines()] if events.exists() else []
        return [call for call in calls if name is None or call["name"] == name]

    def run(kind, settings, extra=()):
        configure(settings)
        return subprocess.run(["bash", str(helper), *NATIVE_INSTALL_COMMANDS[kind], *extra],
                              cwd=root / "web", env=env, capture_output=True, text=True, timeout=10)

    return SimpleNamespace(root=root, helper=helper, bin=bin_dir, scratch=scratch, env=env,
                           configure=configure, recorded=recorded, run=run)


@pytest.mark.parametrize("kind", NATIVE_INSTALL_COMMANDS)
def test_native_install_success_no_retry(native_install_case, kind):
    case = native_install_case
    result = case.run(kind, {kind: [{"output": APT_MIRROR_FIXTURES[0]}]})
    assert result.returncode == 0 and result.stdout == APT_MIRROR_FIXTURES[0]
    assert len(case.recorded("timeout")) == 1
    assert case.recorded("sleep") == [] and list(case.scratch.iterdir()) == []


@pytest.mark.parametrize("kind", NATIVE_INSTALL_COMMANDS)
@pytest.mark.parametrize("output", APT_MIRROR_FIXTURES)
def test_native_install_mirror_retry_once(native_install_case, kind, output):
    case = native_install_case
    extra = ["literal spaces ; $() `ignored` ' \""]
    result = case.run(kind, {kind: [{"status": 100, "output": output},
                                   {"output": "installed\n"}]}, extra)
    assert result.returncode == 0 and result.stdout == output + "installed\n"
    assert result.stderr == ""
    assert [call["args"] for call in case.recorded("timeout")] == [
        ["--kill-after=30s", "600s", *NATIVE_INSTALL_COMMANDS[kind], *extra]] * 2
    installers = case.recorded(NATIVE_INSTALL_COMMANDS[kind][0])
    assert [call["args"] for call in installers] == [NATIVE_INSTALL_COMMANDS[kind][1:] + extra] * 2
    assert all(call["cwd"] == str(case.root / "web") for call in installers)
    assert [call["args"] for call in case.recorded("sleep")] == [["5"]]
    assert list(case.scratch.iterdir()) == []


@pytest.mark.parametrize("kind", NATIVE_INSTALL_COMMANDS)
def test_native_install_mirror_exhaustion(native_install_case, kind):
    case = native_install_case
    result = case.run(kind, {kind: [{"status": 100, "output": APT_MIRROR_FIXTURES[1]}]})
    assert result.returncode == 75
    assert result.stderr == "infra_unavailable: apt_mirror_sync_exhausted\n"
    assert result.stdout == APT_MIRROR_FIXTURES[1] * 2
    assert len(case.recorded("timeout")) == 2 and len(case.recorded("sleep")) == 1
    assert all("--with-deps" in call["args"] for call in case.recorded("timeout"))
    assert list(case.scratch.iterdir()) == []


@pytest.mark.parametrize("kind", NATIVE_INSTALL_COMMANDS)
@pytest.mark.parametrize("output,status,signum", [
    ("npm ERR! package install failed\n", 42, None),
    ("E: Could not get lock /var/lib/dpkg/lock\n", 100, None),
    ("E: Failed to fetch https://mirror.invalid/pkg 403 Forbidden\n", 100, None),
    ("E: Failed to fetch https://mirror.invalid/pkg Temporary failure resolving mirror.invalid\n", 100, None),
    ("E: Unable to locate package missing\n", 100, None),
    ("E: Failed to fetch https://mirror.invalid/pkg Permission denied\n", 100, None),
    ("E: The repository https://mirror.invalid/apt is not signed\n", 100, None),
    ("Browser download failed: Hash Sum mismatch\n", 1, None),
    ("E: Failed to fetch https://mirror.invalid/pkg 403 Forbidden\n"
     "Browser download failed: Hash Sum mismatch\n", 1, None),
    ("File has unexpected size (12 != 34)\n", 100, None),
    ("Mirror sync in progress\n", 100, None),
    ("E: Failed to fetch https://mirror.invalid/pkg File has unexpected size\n", 100, None),
    (APT_MIRROR_FIXTURES[0], 124, None),
    (APT_MIRROR_FIXTURES[0], 125, None),
    (APT_MIRROR_FIXTURES[0], 126, None),
    (APT_MIRROR_FIXTURES[0], 127, None),
    (APT_MIRROR_FIXTURES[0], 137, None),
    (APT_MIRROR_FIXTURES[0], 143, signal.SIGTERM),
])
def test_native_install_nonmirror_failure(native_install_case, kind, output, status, signum):
    case = native_install_case
    result = case.run(kind, {kind: [{"status": status, "output": output, "signal": signum}]})
    assert result.returncode == status and result.stdout == output
    assert result.stderr == "" and len(case.recorded("timeout")) == 1
    assert case.recorded("sleep") == [] and list(case.scratch.iterdir()) == []


@pytest.mark.parametrize("kind", NATIVE_INSTALL_COMMANDS)
@pytest.mark.parametrize("status", [2, 124, 143])
def test_native_install_second_nonmirror_preserves_status(native_install_case, kind, status):
    case = native_install_case
    result = case.run(kind, {kind: [{"status": 100, "output": APT_MIRROR_FIXTURES[0]},
                                   {"status": status, "output": "different failure\n" if status == 2
                                    else APT_MIRROR_FIXTURES[0]}]})
    assert result.returncode == status and result.stderr == ""
    assert len(case.recorded("timeout")) == 2 and len(case.recorded("sleep")) == 1
    assert list(case.scratch.iterdir()) == []


@pytest.mark.parametrize("kind", NATIVE_INSTALL_COMMANDS)
@pytest.mark.parametrize("signum", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_native_install_cleanup_and_status(native_install_case, kind, signum):
    case = native_install_case
    secret = "https://fixture-user:fixture-secret@mirror.invalid/apt/pkg"
    output = APT_MIRROR_FIXTURES[0] + secret + "\n" + "x" * 100000 + "\nready\n"
    case.configure({kind: [{"status": 100, "output": output, "block": True}]})
    child = subprocess.Popen(["bash", str(case.helper), *NATIVE_INSTALL_COMMANDS[kind]],
                             cwd=case.root, env=case.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        streamed = b""
        deadline = time.monotonic() + 5
        while not streamed.endswith(b"ready\n") and time.monotonic() < deadline:
            if select.select([child.stdout], [], [], 0.1)[0]:
                chunk = os.read(child.stdout.fileno(), 8192)
                assert chunk, "helper exited before streaming installer output"
                streamed += chunk
        assert streamed.decode() == output
        log = next(case.scratch.glob("*/install.log"))
        assert log.stat().st_size <= 65536
        assert log.parent.stat().st_mode & 0o777 == 0o700
        child.send_signal(signum)
        _, stderr = child.communicate(timeout=5)
        assert child.returncode == 128 + signum and stderr == b""
        assert list(case.scratch.iterdir()) == []
        installer = case.recorded(NATIVE_INSTALL_COMMANDS[kind][0])[0]
        with pytest.raises(ProcessLookupError):
            os.kill(installer["pid"], 0)
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=5)


@pytest.mark.parametrize("kind", NATIVE_INSTALL_COMMANDS)
def test_native_install_bounded_log_keeps_early_diagnostic(native_install_case, kind):
    case = native_install_case
    output = APT_MIRROR_FIXTURES[0] + "https://fixture-user:fixture-secret@mirror.invalid/pkg\n" + "x" * 100000
    result = case.run(kind, {kind: [{"status": 100, "output": output}]})
    assert result.returncode == 75 and result.stdout == output * 2
    assert result.stderr == "infra_unavailable: apt_mirror_sync_exhausted\n"
    assert "fixture-secret" not in result.stderr and list(case.scratch.iterdir()) == []


def native_entrypoint_block(entrypoint, case):
    repo = Path(__file__).resolve().parents[1]
    if entrypoint == "forge":
        source = (repo / ".codebuild/native-release-producer.sh").read_text(encoding="utf-8")
        return source[source.index('if [[ "$LEAF_NATIVE_MODE" == gate ]]; then'):]
    source = (repo / ".codebuild/release.yml").read_text(encoding="utf-8")
    install = source.split("  install:\n", 1)[1].split("  pre_build:\n", 1)[0]
    install = textwrap.dedent(install.split("      - |\n")[2])
    build = source.split("  build:\n", 1)[1].split("\nartifacts:\n", 1)[0]
    build = textwrap.dedent(build.split("      - |\n", 1)[1])
    # Replace only the fixed venv location with an inert interpreter stub.
    return (install + "\n" + build).replace("/tmp/leaf-native-venv/bin", str(case.bin))


@pytest.mark.parametrize("entrypoint", ["forge", "legacy"])
@pytest.mark.parametrize("failure", [None, "node", "python", "npm", "npm-web"])
def test_native_entrypoints_use_retry_helper(native_install_case, entrypoint, failure):
    case = native_install_case
    failed = {"status": 100, "output": APT_MIRROR_FIXTURES[0]}
    settings = {"npm": [{}, failed]} if failure == "npm-web" else {failure: [failed]} if failure else {}
    case.configure(settings)
    npm_failed = failure in ("npm", "npm-web")
    result = subprocess.run(["bash", "-euo", "pipefail", "-c", native_entrypoint_block(entrypoint, case)],
                            cwd=case.root, env=case.env, capture_output=True, text=True, timeout=10)
    assert result.returncode == (100 if npm_failed else 75 if failure else 0)
    calls = case.recorded()
    node = [call for call in case.recorded("npx") if "playwright" in call["args"]]
    python = [call for call in case.recorded("python") if "playwright" in call["args"]]
    gate = [call for call in calls if call["name"] == "python" and
            "scripts/ci/native_release_producer.py" in call["args"]]
    tests = [call for call in case.recorded("python") if "pytest" in call["args"]]
    assert len(node) == (0 if npm_failed else 2 if failure == "node" else 1)
    assert len(python) == (0 if npm_failed or failure == "node" else 2 if failure == "python" else 1)
    assert len(gate) == (0 if failure else 1)
    assert len(tests) == (1 if entrypoint == "legacy" and not failure else 0)
    assert len(case.recorded("sleep")) == (1 if failure in ("node", "python") else 0)
    assert len([call for call in case.recorded("npm") if call["args"] == ["ci"]]) == (1 if failure == "npm" else 2)
    for call in node + python:
        assert call["args"][-3:] == ["install", "--with-deps", "chromium"]
        assert call["cwd"] == str(case.root / "web" if call in node else case.root)
    assert list(case.scratch.iterdir()) == []


@pytest.mark.parametrize("entrypoint", ["forge", "legacy"])
def test_native_entrypoints_successful_retry_reaches_gate_once(native_install_case, entrypoint):
    case = native_install_case
    case.configure({kind: [{"status": 100, "output": APT_MIRROR_FIXTURES[0]}, {}]
                    for kind in NATIVE_INSTALL_COMMANDS})
    result = subprocess.run(["bash", "-euo", "pipefail", "-c", native_entrypoint_block(entrypoint, case)],
                            cwd=case.root, env=case.env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0
    assert len(case.recorded("sleep")) == 2
    assert len([call for call in case.recorded("python") if
                "scripts/ci/native_release_producer.py" in call["args"]]) == 1
    assert len([call for call in case.recorded("npm") if call["args"] == ["ci"]]) == 2


@pytest.mark.parametrize("entrypoint", ["forge", "legacy"])
def test_native_entrypoints_release_mode_unchanged(native_install_case, entrypoint):
    case = native_install_case
    case.configure({})
    env = dict(case.env, LEAF_NATIVE_MODE="release")
    result = subprocess.run(["bash", "-euo", "pipefail", "-c", native_entrypoint_block(entrypoint, case)],
                            cwd=case.root, env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0
    assert not any("playwright" in call["args"] for call in case.recorded())
    assert case.recorded("npm") == [] and case.recorded("sleep") == []
    gate = [call for call in case.recorded("python") if
            "scripts/ci/native_release_producer.py" in call["args"]]
    assert len(gate) == 1

def test_authoring_source_build_context_contains_exact_local_snapshot(tmp_path, monkeypatch):
    import shutil
    real_run = subprocess.run
    root = tmp_path / 'checkout'
    root.mkdir()
    def git(*args):
        return real_run(['git', '-c', 'core.hooksPath=', '-C', str(root), *args],
                        check=True, capture_output=True, text=True).stdout.strip()
    git('init', '-b', 'main')
    git('config', 'user.email', 'test@example.com')
    git('config', 'user.name', 'Test')
    (root / 'server').mkdir()
    shutil.copyfile(Path(__file__).resolve().parents[1] / 'server/platform_source_snapshot.py',
                    root / 'server/platform_source_snapshot.py')
    (root / 'README.md').write_text('source material\n')
    git('add', '.')
    git('commit', '-m', 'source')
    sha, tree = git('rev-parse', 'HEAD'), git('rev-parse', 'HEAD^{tree}')
    refs = git('show-ref')
    (root / '.git' / 'private-config-marker').write_text('not part of image')
    metadata = tmp_path / 'image.json'
    seen = []
    def run(command, **kwargs):
        if command[0] != 'docker':
            return real_run(command, **kwargs)
        assert command[:3] == ['docker', 'buildx', 'build']
        index = command.index('--build-context', command.index('--tag') + 1)
        name, directory = command[index + 1].split('=', 1)
        assert name == 'platform_source'
        snapshot = Path(directory)
        assert {p.name for p in snapshot.iterdir()} == {'snapshot.bundle', 'manifest.json'}
        manifest = json.loads((snapshot / 'manifest.json').read_text())
        assert manifest['source_sha'] == sha and manifest['source_tree'] == tree
        assert manifest['bundle_sha256'] == hashlib.sha256((snapshot / 'snapshot.bundle').read_bytes()).hexdigest()
        seen.append(snapshot)
        metadata.write_text(json.dumps({'containerimage.digest': 'sha256:' + 'c' * 64}))
        return SimpleNamespace(stdout='')
    monkeypatch.setattr(producer.subprocess, 'run', run)
    result = producer.build_image(root, 'app', sha, 7,
                                  {name: 'b' * 64 for name in TRIXIE}, metadata)
    assert result['source_revision'] == sha
    assert len(seen) == 1 and not seen[0].exists()
    assert git('status', '--porcelain') == ''
    assert git('show-ref') == refs
    assert (root / '.git' / 'private-config-marker').read_text() == 'not part of image'


def test_authoring_source_context_is_only_added_for_app(tmp_path, monkeypatch):
    write_integration_config(tmp_path)
    calls = fake_buildx(monkeypatch, tmp_path)
    monkeypatch.setattr(producer, '_prepare_authoring_source_context',
                        lambda *args: pytest.fail('web must not prepare source objects'))
    producer.build_image(tmp_path, 'web', 'a' * 40, 7,
                         {name: 'b' * 64 for name in FRESHNESS['web']}, tmp_path / 'image.json')
    assert not any('platform_source=' in str(part) for part in calls[-1][0])
