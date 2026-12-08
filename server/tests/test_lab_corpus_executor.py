"""Actual pinned evaluator and existing durable PostgreSQL producer topology."""
import copy
import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import socket
import shutil
import subprocess
import sys
import tempfile
import time
import types
import uuid

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import lab_corpus_executor as corpus
import lab_corpus_failures as failures


SECCOMP_REFRESH_ATTEMPTS = 3
SECCOMP_REFRESH_BACKOFF_S = (2, 8)


@pytest.mark.parametrize('mutation', ['bytes', 'size', 'digest'])
def test_source_payload_identity_is_checked_in_worker(monkeypatch, mutation):
    import project_reference_materials as originals
    raw = b'original corpus'
    descriptor = {'byte_size': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
    context = {'org_id': 'tenant', 'project_id': 'project', 'corpus': descriptor}
    material = dict(descriptor, name='original.gz', media_type='application/gzip')
    if mutation == 'bytes':
        raw = b'changed! corpus'
    elif mutation == 'size':
        descriptor['byte_size'] += 1
    else:
        descriptor['sha256'] = '0' * 64
    monkeypatch.setattr(corpus, 'admit_sources', lambda scope: {'corpus': material})
    monkeypatch.setattr(originals, 'read_content', lambda *args: raw)
    monkeypatch.setattr(originals, 'validate', lambda *args, **kwargs: None)
    with pytest.raises(ValueError, match='payload mismatch'):
        corpus.read_sources(context)


def job_private_pg16(directory, environment):
    """Pinned PGDG signature, private supply, <=3 packages/128MiB/120 seconds."""
    import re
    import shlex
    import base64
    import binascii
    import urllib.request
    import urllib.error
    deadline = time.monotonic() + 120
    byte_limit = 128 * 1024 * 1024
    env = {'PATH': environment.get('PATH', '/usr/bin:/bin'), 'HOME': str(directory)}
    def refused(stage):
        raise RuntimeError('Job-private PG16 supply refused: ' + stage)
    def command(argv, stage):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            refused('time_budget')
        try:
            result = subprocess.run(argv, cwd=directory, env=env, capture_output=True,
                                    text=True, timeout=remaining)
        except (OSError, subprocess.TimeoutExpired):
            refused(stage)
        if result.returncode:
            refused(stage)
        return result.stdout.strip()
    def fields(text):
        return dict(line.split(': ', 1) for line in text.splitlines()
                    if ': ' in line and not line.startswith(' '))
    # One combined observation, not one allocator job per executable.
    inventory = {}
    for name in ('apt-get', 'gpgv', 'sqv'):
        executable = shutil.which(name, path=env['PATH'])
        item = {'present': executable is not None}
        if executable is not None:
            help_text = command([executable, '--help'], 'backend_help_' + name)
            version = command([executable, '--version'], 'backend_version_' + name)
            (directory / (name + '-help.txt')).write_text(help_text)
            (directory / (name + '-version.txt')).write_text(version)
            item.update(executable=executable, help=help_text,
                        help_sha256=hashlib.sha256(help_text.encode()).hexdigest(),
                        version=version.splitlines()[0][:160])
        inventory[name] = item
    apt_methods = {name: (Path('/usr/lib/apt/methods') / name).is_file()
                   for name in ('gpgv', 'sqv')}
    public_inventory = {name: {key: value for key, value in item.items()
                              if key not in {'help', 'executable'}}
                        for name, item in inventory.items()}
    print('L03_SIGNATURE_BACKENDS ' + json.dumps(
        {'tools': public_inventory, 'apt_methods': apt_methods}, sort_keys=True), flush=True)
    sqv_help = inventory['sqv'].get('help', '')
    if inventory['gpgv']['present']:
        backend = 'gpgv'
    elif all(option in sqv_help for option in ('--keyring', '--cleartext', '--output')):
        backend = 'sqv_cleartext'
    elif '--keyring' in sqv_help and ('--signature-file' in sqv_help or
            re.search(r'<(?:SIG|SIGNATURE)[-_]?FILE>\s+<FILE>', sqv_help)):
        backend = 'sqv_detached'
    else:
        refused('supported_signature_backend_unavailable')
    arch = command(['dpkg', '--print-architecture'], 'architecture')
    multiarch = {'amd64': 'x86_64-linux-gnu', 'arm64': 'aarch64-linux-gnu'}.get(arch)
    if multiarch is None:
        refused('unsupported_architecture')
    release = fields(Path('/etc/os-release').read_text().replace('=', ': ').replace('"', ''))
    distro, codename = release.get('ID'), release.get('VERSION_CODENAME')
    supported = {'debian': {'trixie', 'bookworm', 'forky', 'sid'},
                 'ubuntu': {'stonking', 'resolute', 'noble', 'jammy'}}
    if codename not in supported.get(distro, set()) or (codename == 'stonking' and arch != 'amd64'):
        refused('unsupported_distribution')
    repository = 'https://apt.postgresql.org/pub/repos/apt/'
    metadata_left = 32 * 1024 * 1024
    class FixedOrigin(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            refused('unexpected_redirect')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), FixedOrigin())
    def fetch(url, limit, stage):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            refused('time_budget')
        try:
            with opener.open(url, timeout=min(15, remaining)) as response:
                data = bytearray()
                while True:
                    if time.monotonic() >= deadline:
                        refused('time_budget')
                    chunk = response.read(min(65536, limit + 1 - len(data)))
                    if not chunk:
                        return bytes(data)
                    data.extend(chunk)
                    if len(data) > limit:
                        refused(stage + '_byte_budget')
        except (OSError, urllib.error.URLError):
            refused(stage)
    def metadata(url, stage):
        nonlocal metadata_left
        data = fetch(url, metadata_left, stage)
        metadata_left -= len(data)
        return data
    # No ambient APT source/keyring/state or configuration is read or written.
    key = directory / 'pgdg.asc'
    key.write_bytes(metadata('https://www.postgresql.org/media/keys/ACCC4CF8.asc', 'key_download'))
    keyring = directory / 'keyring'
    keyring.mkdir(mode=0o700)
    # Root independently bound these exact public bytes to the full fingerprint.
    # The pins replace key inspection only; gpgv still verifies the signature.
    fingerprint = 'B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8'
    armored = key.read_bytes()
    if (len(armored) != 4812 or hashlib.sha256(armored).hexdigest()
            != '0144068502a1eddd2a0280ede10ef607d1ec592ce819940991203941564e8e76'):
        refused('key_armored_identity')
    try:
        lines = armored.decode('ascii').splitlines()
        assert lines[0] == '-----BEGIN PGP PUBLIC KEY BLOCK-----'
        assert lines[-1] == '-----END PGP PUBLIC KEY BLOCK-----'
        body = lines[lines.index('') + 1:-1]
        if body[-1].startswith('='):
            body = body[:-1]
        binary = base64.b64decode(''.join(body), validate=True)
    except (UnicodeError, ValueError, AssertionError, IndexError, binascii.Error):
        refused('key_armor_decode')
    if (len(binary) != 3494 or hashlib.sha256(binary).hexdigest()
            != '8ca1b2fb3a2533cc44b87ee146a03858f6e8ea31c1f165dfd38dc270c04ada0f'):
        refused('key_binary_identity')
    trusted_key = keyring / 'trusted.gpg'
    trusted_key.write_bytes(binary)
    suite = codename + '-pgdg'
    release_path = directory / 'Release'
    if backend == 'sqv_detached':
        # Use official detached artifacts; never extract unverified cleartext.
        signed = directory / 'Release.gpg'
        release_path.write_bytes(metadata(repository + 'dists/' + suite + '/Release', 'release_download'))
        signed.write_bytes(metadata(repository + 'dists/' + suite + '/Release.gpg', 'signature_download'))
        argv = [inventory['sqv']['executable'], '--keyring', str(trusted_key)]
        if '--signature-file' in sqv_help:
            argv += ['--signature-file', str(signed), str(release_path)]
        else:
            argv += [str(signed), str(release_path)]
        command(argv, 'release_signature')
    else:
        signed = directory / 'InRelease'
        signed.write_bytes(metadata(repository + 'dists/' + suite + '/InRelease', 'inrelease_download'))
        if backend == 'gpgv':
            status = command([inventory['gpgv']['executable'], '--homedir', str(keyring),
                '--keyring', str(trusted_key), '--status-fd', '1', '--output', str(release_path),
                str(signed)], 'inrelease_signature')
            if not any(line.startswith('[GNUPG:] VALIDSIG ' + fingerprint + ' ')
                       for line in status.splitlines()):
                refused('inrelease_signer')
        else:
            command([inventory['sqv']['executable'], '--keyring', str(trusted_key),
                     '--cleartext', '--output', str(release_path), str(signed)], 'inrelease_signature')
    print('L03_SIGNATURE_VERIFIED backend=' + backend + ' sole_key=' + fingerprint
          + ' release_sha256=' + hashlib.sha256(release_path.read_bytes()).hexdigest(), flush=True)
    index_name = 'main/binary-' + arch + '/Packages.gz'
    checksums = {}
    in_sha = False
    for line in release_path.read_text().splitlines():
        if line == 'SHA256:':
            in_sha = True
        elif line.startswith(' ') and in_sha:
            parts = line.split()
            if len(parts) == 3:
                checksums[parts[2]] = parts[:2]
        else:
            in_sha = False
    identity = checksums.get(index_name)
    if identity is None:
        refused('signed_index_missing')
    packed = metadata(repository + 'dists/' + suite + '/' + index_name, 'index_download')
    if hashlib.sha256(packed).hexdigest() != identity[0] or len(packed) != int(identity[1]):
        refused('signed_index_identity')
    import io
    with gzip.GzipFile(fileobj=io.BytesIO(packed)) as stream:
        unpacked = stream.read(metadata_left + 1)
    if len(unpacked) > metadata_left:
        refused('metadata_byte_budget')
    metadata_left -= len(unpacked)
    index = [fields(part) for part in unpacked.decode().split('\n\n')]
    print('L03_PGDG_INDEX distro=' + distro + ' suite=' + suite + ' architecture=' + arch
          + ' key_sha256=' + hashlib.sha256(key.read_bytes()).hexdigest()
          + ' binary_key_sha256=' + hashlib.sha256(binary).hexdigest()
          + ' signed_artifact_sha256=' + hashlib.sha256(signed.read_bytes()).hexdigest()
          + ' index_sha256=' + identity[0] + ' fingerprint=' + fingerprint, flush=True)
    # Fixed explicit supplier set, never an open-ended dependency resolver.
    packages = ('postgresql-16', 'postgresql-client-16', 'libpq5')
    expected, declared_bytes = {}, 0
    for name in packages:
        rows = [row for row in index if row.get('Package') == name and row.get('Architecture') == arch
                and (not name.startswith('postgresql-') or row.get('Version', '').split('.', 1)[0] == '16')]
        if not rows:
            refused('candidate_missing_' + name)
        metadata = rows[0]
        candidate = metadata.get('Version', '')
        if re.fullmatch(r'[0-9A-Za-z:~.+-]{1,128}', candidate) is None:
            refused('candidate_identity')
        if name.startswith('postgresql-') and candidate.rsplit(':', 1)[-1].split('.', 1)[0] != '16':
            refused('candidate_not_major16')
        if (metadata is None or len(metadata.get('SHA256', '')) != 64
                or any(c not in '0123456789abcdef' for c in metadata['SHA256'])):
            refused('authenticated_metadata_' + name)
        try:
            size, installed_size = int(metadata['Size']), int(metadata['Installed-Size']) * 1024
        except (KeyError, ValueError):
            refused('package_size_metadata')
        if min(size, installed_size) <= 0:
            refused('package_size_metadata')
        declared_bytes += size + installed_size
        if declared_bytes > byte_limit:
            refused('declared_byte_budget')
        expected[name] = metadata
    print('L03_PG_SUPPLY supplier=authenticated_private_pgdg packages=3 byte_limit=134217728 seconds_limit=120', flush=True)
    downloaded_bytes = 0
    for name, metadata in expected.items():
        filename = metadata.get('Filename', '')
        if re.fullmatch(r'pool/[0-9A-Za-z_+./~%-]+\.deb', filename) is None or '..' in filename:
            refused('package_location')
        data = fetch(repository + filename, min(int(metadata['Size']), byte_limit - downloaded_bytes), 'download_' + name)
        downloaded_bytes += len(data)
        (directory / (name + '.deb')).write_bytes(data)
    archives = list(directory.glob('*.deb'))
    if len(archives) != len(packages) or sum(path.stat().st_size for path in archives) > byte_limit:
        refused('download_byte_or_package_budget')
    prefix = directory / 'prefix'
    prefix.mkdir(mode=0o700)
    observed = set()
    for archive in archives:
        row = fields(command(['dpkg-deb', '--field', str(archive), 'Package', 'Version', 'Architecture'],
                             'package_readback'))
        metadata = expected.get(row.get('Package'))
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        if (metadata is None or row['Package'] in observed or row.get('Version') != metadata['Version']
                or row.get('Architecture') != arch or digest != metadata['SHA256']
                or archive.stat().st_size != int(metadata['Size'])):
            refused('package_identity_mismatch')
        observed.add(row['Package'])
        command(['dpkg-deb', '--extract', str(archive), str(prefix)], 'package_extract')
        if downloaded_bytes + sum(path.stat().st_size for path in prefix.rglob('*')
                                  if not path.is_symlink() and path.is_file()) > byte_limit:
            refused('extracted_byte_budget')
        print('L03_PG_PACKAGE name=' + row['Package'] + ' version=' + row['Version']
              + ' architecture=' + arch + ' sha256=' + digest + ' bytes=' + str(archive.stat().st_size), flush=True)
    if observed != set(packages):
        refused('supplier_set')
    # Child-local fixed loader paths only. The consumer's environment is unchanged.
    wrappers = directory / 'bin'
    wrappers.mkdir(mode=0o700)
    libraries = str(prefix / 'usr/lib' / multiarch) + ':' + str(prefix / 'usr/lib/postgresql/16/lib')
    for name in ('initdb', 'pg_ctl', 'postgres'):
        target = prefix / 'usr/lib/postgresql/16/bin' / name
        if not target.is_file() or target.is_symlink() or not os.access(target, os.X_OK):
            refused('native_executable_' + name)
        raw = ('#!/bin/sh\nexport LD_LIBRARY_PATH=' + shlex.quote(libraries)
               + '\nexec ' + shlex.quote(str(target)) + ' "$@"\n').encode()
        wrapper = wrappers / name
        wrapper.write_bytes(raw)
        wrapper.chmod(0o700)
        print('L03_PG_WRAPPER name=' + name + ' sha256=' + hashlib.sha256(wrapper.read_bytes()).hexdigest(), flush=True)
    if time.monotonic() > deadline:
        refused('time_budget')
    return dict(environment, LEAF_PG_BIN=str(wrappers))


@pytest.fixture(scope='module')
def private_pg():
    """Preserve canonical/parent custody; private native PG consumes local supply."""
    from test_project_drawing_editor import canonical_ci_pg
    import platform_link
    db = platform_link.platform_db()
    authority = None
    run_root = None
    supply_root = None
    aliases = ('DATABASE_URL', 'OVERLAY_PG_URL', 'ANNOTATION_PG_URL')
    prior = {key: os.environ.get(key) for key in aliases}
    try:
        if not canonical_ci_pg() and not (os.environ.get('LEAF_E364B_PG_PARENT') and prior['DATABASE_URL']):
            if any(prior.values()):
                raise ValueError('Ambient PostgreSQL configuration refused.')
            producer = Path(__file__).resolve().parents[2] / 'scripts/proof_project_pg.py'
            spec = importlib.util.spec_from_file_location('_lab_corpus_private_pg', producer)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            environment = dict(os.environ)
            if sys.platform == 'linux':
                # Native and Docker are already known unavailable on this lane.
                # This is the one separately admitted job-private supply method.
                supply_root = Path(tempfile.mkdtemp(prefix='leaf-lab-pg-supply-', dir='/tmp')).resolve()
                os.chmod(supply_root, 0o700)
                environment = job_private_pg16(supply_root, environment)
            run_root = Path(tempfile.mkdtemp(prefix='leaf-lab-corpus-pg-', dir='/tmp')).resolve()
            os.chmod(run_root, 0o700)
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
            authority = module.NativePgAuthority.start('lab-corpus-' + uuid.uuid4().hex[:16],
                run_root=run_root, port=port, environ=environment)
            ready = authority.readiness()
            assert str(ready['server_version']).split('.', 1)[0] == '16', 'Private PG must be major16.'
            print('L03_PRIVATE_PG supplier=native major=16 round_trip_bytes=' + str(ready['round_trip_bytes']), flush=True)
            for key in aliases:
                os.environ[key] = authority.dsn()
        db.reset_pool()
        db.apply_migration()
        yield db
    finally:
        db.reset_pool()
        for key, value in prior.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if authority is not None:
            stopped = authority.stop()
            if stopped and run_root.exists():
                run_root.rmdir()
            assert stopped and not run_root.exists(), 'Private PostgreSQL cleanup failed.'
            print('L03_PRODUCER_PRIVATE_PG cleanup=true directory_absent=true major=16', flush=True)
        elif run_root is not None and run_root.exists() and not any(run_root.iterdir()):
            run_root.rmdir()
        if supply_root is not None and (run_root is None or not run_root.exists()):
            assert (not supply_root.is_symlink() and supply_root.parent == Path('/tmp').resolve()
                    and supply_root.name.startswith('leaf-lab-pg-supply-')), 'Private supply cleanup refused.'
            shutil.rmtree(supply_root)
            assert not supply_root.exists(), 'Private supply remains.'
            print('L03_PG_SUPPLY cleanup=true directory_absent=true', flush=True)


@pytest.fixture(scope='module')
def kernel_filter(tmp_path_factory):
    if sys.platform != 'linux':
        return corpus.KERNEL_FILTER
    # Use the identical source producer as Dockerfile.app, in a private test
    # directory. Never change the worker's packages, config or runtime paths.
    source = Path(__file__).resolve().parents[2] / 'deploy/gen_seccomp_filter.c'
    assert hashlib.sha256(source.read_bytes()).hexdigest() == '2953b0e75f8fcfe9dbb1cb3af681285275da8f5d58f4c2998631529ecf7b0cd6'
    directory = tmp_path_factory.mktemp('canonical-corpus-cage')
    compiler = shutil.which('cc')
    assert compiler, 'Canonical corpus cage producer needs a C compiler and libseccomp development files.'
    env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(directory)}
    built = subprocess.run([compiler, '-O2', str(source), '-lseccomp', '-o', str(directory / 'generator')],
        capture_output=True, text=True, timeout=30, env=env)
    if built.returncode != 0:
        env = ephemeral_seccomp_toolchain(directory, env, compiler)
        built = subprocess.run([compiler, '-O2', str(source), '-lseccomp', '-o', str(directory / 'generator')],
            capture_output=True, text=True, timeout=30, env=env)
    assert built.returncode == 0, 'Canonical corpus cage generator failed: ' + built.stderr[:2048]
    output = directory / 'seccomp-dwg2dxf.bpf'
    generated = subprocess.run([str(directory / 'generator'), str(output)],
        capture_output=True, text=True, timeout=5, env=env)
    assert generated.returncode == 0 and output.stat().st_size > 0
    print('L03_LINUX_CAGE producer_sha256=2953b0e75f8fcfe9dbb1cb3af681285275da8f5d58f4c2998631529ecf7b0cd6 filter_sha256=' + hashlib.sha256(output.read_bytes()).hexdigest())
    return output


def ephemeral_seccomp_toolchain(directory, env, compiler):
    """Own authenticated APT metadata with a bounded private refresh; never install."""
    def command(argv, *, cwd=directory):
        result = subprocess.run(argv, cwd=cwd, env=env, capture_output=True,
                                text=True, timeout=90)
        if result.returncode != 0:
            # Repository diagnostics can contain operator-owned source URLs.
            # Emit only the fixed stage, never raw download output or config.
            raise AssertionError('Ephemeral canonical seccomp supply unavailable: '
                                 + argv[0] + ' exit ' + str(result.returncode))
        return result.stdout.strip()

    def fields(text):
        return dict(line.split(': ', 1) for line in text.splitlines() if ': ' in line and not line.startswith(' '))

    arch = command(['dpkg', '--print-architecture'])
    apt_options = []
    names = ('libseccomp-dev', 'libseccomp2')

    def candidate_for(name):
        policy = command(['apt-cache', *apt_options, 'policy', name])
        return next((line.split(':', 1)[1].strip() for line in policy.splitlines()
                     if line.strip().startswith('Candidate:')), '')

    candidates = {name: candidate_for(name) for name in names}
    # This fixture owns its metadata; no other CI stage must refresh host lists.
    if any(not candidate or candidate == '(none)' for candidate in candidates.values()):
        state = directory / 'apt-state'
        state.mkdir(mode=0o700)
        lists, cache = state / 'lists', state / 'cache'
        (lists / 'partial').mkdir(parents=True)
        (cache / 'archives' / 'partial').mkdir(parents=True)
        apt_options = ['-o', 'Dir::State::lists=' + str(lists),
                       '-o', 'Dir::Cache=' + str(cache),
                       '-o', 'Dir::Cache::archives=' + str(cache / 'archives')]
        print('L03_EPHEMERAL_SUPPLY metadata=private-refresh')
        for attempt in range(1, SECCOMP_REFRESH_ATTEMPTS + 1):
            if attempt > 1:
                time.sleep(SECCOMP_REFRESH_BACKOFF_S[attempt - 2])
                shutil.rmtree(lists / 'partial')
                (lists / 'partial').mkdir()
                print('L03_EPHEMERAL_SUPPLY metadata=retry attempt=' + str(attempt))
            try:
                refreshed = subprocess.run(['apt-get', *apt_options, 'update'], cwd=directory,
                                          env=env, capture_output=True, text=True, timeout=120)
            except subprocess.TimeoutExpired:
                if attempt == SECCOMP_REFRESH_ATTEMPTS:
                    raise AssertionError('Ephemeral canonical seccomp supply unavailable: metadata_refresh') from None
                continue
            if refreshed.returncode == 0:
                break
            if attempt == SECCOMP_REFRESH_ATTEMPTS:
                raise AssertionError('Ephemeral canonical seccomp supply unavailable: metadata_refresh')
        candidates = {name: candidate_for(name) for name in names}
    expected = {}
    for name in names:
        candidate = candidates[name]
        assert candidate and candidate != '(none)', 'No authenticated seccomp package candidate.'
        records = [fields(part) for part in command(['apt-cache', *apt_options, 'show', name + '=' + candidate]).split('\n\n')]
        metadata = next((row for row in records if row.get('Package') == name
                         and row.get('Version') == candidate and row.get('Architecture') == arch), None)
        assert metadata and len(metadata.get('SHA256', '')) == 64, 'Missing trusted seccomp package digest.'
        expected[name] = metadata
        command(['apt-get', *apt_options, 'download', name + '=' + candidate])
    packages = list(directory.glob('*.deb'))
    assert len(packages) == 2, 'Unexpected ephemeral seccomp supply set.'
    prefix = directory / 'toolchain'
    prefix.mkdir()
    observed = set()
    for package in packages:
        assert package.stat().st_size <= 32 * 1024 * 1024, 'Ephemeral package exceeds its bound.'
        row = fields(command(['dpkg-deb', '--field', str(package), 'Package', 'Version', 'Architecture']))
        metadata = expected.get(row.get('Package'))
        assert metadata and row['Package'] not in observed, 'Unexpected ephemeral package identity.'
        digest = hashlib.sha256(package.read_bytes()).hexdigest()
        assert (row['Version'] == metadata['Version'] and row['Architecture'] == arch
                and digest == metadata['SHA256']), 'Ephemeral package identity mismatch.'
        observed.add(row['Package'])
        command(['dpkg-deb', '--extract', str(package), str(prefix)])
        print('L03_EPHEMERAL_SUPPLY package=' + row['Package'] + ' version=' + row['Version']
              + ' architecture=' + arch + ' sha256=' + digest)
    assert observed == set(expected)
    multiarch = command([compiler, '-print-multiarch'])
    assert multiarch and '/' not in multiarch and '..' not in multiarch
    library = str(prefix / 'usr/lib' / multiarch)
    return dict(env, CPATH=str(prefix / 'usr/include'), LIBRARY_PATH=library, LD_LIBRARY_PATH=library)


@pytest.fixture
def ephemeral_seccomp_commands(monkeypatch):
    calls = []

    def install(*, missing_host=(), missing_private=(), absent_candidate='(none)', refresh_failure=None):
        payloads = {name: (name + ' fake archive').encode()
                    for name in ('libseccomp-dev', 'libseccomp2')}
        refresh_calls = 0

        def run(argv, **kwargs):
            nonlocal refresh_calls
            calls.append((list(argv), kwargs))
            args = [argv[0]]
            options = {}
            index = 1
            while index < len(argv):
                if argv[index] == '-o':
                    key, value = argv[index + 1].split('=', 1)
                    options[key] = value
                    index += 2
                else:
                    args.append(argv[index])
                    index += 1
            stdout = ''
            if args == ['dpkg', '--print-architecture']:
                stdout = 'amd64\n'
            elif args[:2] == ['apt-cache', 'policy']:
                missing = missing_private if options else missing_host
                version = absent_candidate if args[2] in missing else ('2.6.0' if options else '2.5.0')
                stdout = '  Candidate: ' + version + '\n'
            elif args == ['apt-get', 'update']:
                refresh_calls += 1
                failure = refresh_failure
                if isinstance(failure, tuple):
                    failure, count = failure
                    if refresh_calls > count:
                        failure = None
                partial = Path(options['Dir::State::lists']) / 'partial'
                assert list(partial.iterdir()) == []
                if failure:
                    (partial / 'unfinished-download').write_text('partial metadata')
                if failure == 'timeout':
                    raise subprocess.TimeoutExpired(argv, kwargs['timeout'],
                                                    output='private apt diagnostic', stderr='private apt diagnostic')
                if failure == 'exit':
                    return subprocess.CompletedProcess(argv, 100, 'private apt diagnostic', 'private apt diagnostic')
            elif args[:2] == ['apt-cache', 'show']:
                name, version = args[2].split('=', 1)
                stdout = ('Package: ' + name + '\nVersion: ' + version + '\nArchitecture: amd64\nSHA256: '
                          + hashlib.sha256(payloads[name]).hexdigest() + '\n')
            elif args[:2] == ['apt-get', 'download']:
                name, version = args[2].split('=', 1)
                (Path(kwargs['cwd']) / (name + '_' + version + '.deb')).write_bytes(payloads[name])
            elif args[:2] == ['dpkg-deb', '--field']:
                name, version = Path(args[2]).stem.split('_', 1)
                stdout = 'Package: ' + name + '\nVersion: ' + version + '\nArchitecture: amd64\n'
            elif args[:2] == ['dpkg-deb', '--extract']:
                prefix = Path(args[3])
                (prefix / 'usr/include').mkdir(parents=True, exist_ok=True)
                (prefix / 'usr/lib/x86_64-linux-gnu').mkdir(parents=True, exist_ok=True)
            elif args == ['fake-cc', '-print-multiarch']:
                stdout = 'x86_64-linux-gnu\n'
            else:
                raise AssertionError('Unexpected ephemeral seccomp command: ' + repr(argv))
            return subprocess.CompletedProcess(argv, 0, stdout, '')

        monkeypatch.setattr(subprocess, 'run', run)
        return calls

    yield install
    assert not any(forbidden in argument for argv, _ in calls for argument in argv
                   for forbidden in ('allow-unauthenticated', 'AllowInsecure', 'allow-insecure', 'trusted=yes'))


def test_ephemeral_seccomp_host_metadata(tmp_path, ephemeral_seccomp_commands, capsys):
    calls = ephemeral_seccomp_commands()
    env = {'PATH': '/fake/bin', 'HOME': str(tmp_path)}
    result = ephemeral_seccomp_toolchain(tmp_path, env, 'fake-cc')
    assert not any(argv[0] == 'apt-get' and 'update' in argv for argv, _ in calls)
    assert all('-o' not in argv for argv, _ in calls)
    assert [argv for argv, _ in calls if argv[:2] == ['apt-cache', 'policy']] == [
        ['apt-cache', 'policy', 'libseccomp-dev'], ['apt-cache', 'policy', 'libseccomp2']]
    assert not (tmp_path / 'apt-state').exists()
    assert result == dict(env, CPATH=str(tmp_path / 'toolchain/usr/include'),
                          LIBRARY_PATH=str(tmp_path / 'toolchain/usr/lib/x86_64-linux-gnu'),
                          LD_LIBRARY_PATH=str(tmp_path / 'toolchain/usr/lib/x86_64-linux-gnu'))
    output = capsys.readouterr().out
    assert 'metadata=private-refresh' not in output
    assert output.count('L03_EPHEMERAL_SUPPLY package=') == 2


@pytest.mark.parametrize('missing', ['libseccomp-dev', 'libseccomp2'])
@pytest.mark.parametrize('absent_candidate', ['', '(none)'])
def test_ephemeral_seccomp_private_refresh(tmp_path, ephemeral_seccomp_commands, capsys,
                                          missing, absent_candidate):
    calls = ephemeral_seccomp_commands(missing_host=(missing,), absent_candidate=absent_candidate)
    env = {'PATH': '/fake/bin', 'HOME': str(tmp_path)}
    result = ephemeral_seccomp_toolchain(tmp_path, env, 'fake-cc')
    updates = [(index, argv, kwargs) for index, (argv, kwargs) in enumerate(calls)
               if argv[0] == 'apt-get' and 'update' in argv]
    assert len(updates) == 1
    index, argv, kwargs = updates[0]
    options = ['-o', 'Dir::State::lists=' + str(tmp_path / 'apt-state/lists'),
               '-o', 'Dir::Cache=' + str(tmp_path / 'apt-state/cache'),
               '-o', 'Dir::Cache::archives=' + str(tmp_path / 'apt-state/cache/archives')]
    assert argv == ['apt-get', *options, 'update']
    assert kwargs == dict(cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)
    assert (tmp_path / 'apt-state/lists/partial').is_dir()
    assert (tmp_path / 'apt-state/cache/archives/partial').is_dir()
    before = [argv for argv, _ in calls[:index] if argv[0].startswith('apt-')]
    assert before == [['apt-cache', 'policy', 'libseccomp-dev'], ['apt-cache', 'policy', 'libseccomp2']]
    later = [argv for argv, _ in calls[index + 1:] if argv[0] in ('apt-cache', 'apt-get')]
    assert later == [
        ['apt-cache', *options, 'policy', 'libseccomp-dev'],
        ['apt-cache', *options, 'policy', 'libseccomp2'],
        ['apt-cache', *options, 'show', 'libseccomp-dev=2.6.0'],
        ['apt-get', *options, 'download', 'libseccomp-dev=2.6.0'],
        ['apt-cache', *options, 'show', 'libseccomp2=2.6.0'],
        ['apt-get', *options, 'download', 'libseccomp2=2.6.0']]
    assert result == dict(env, CPATH=str(tmp_path / 'toolchain/usr/include'),
                          LIBRARY_PATH=str(tmp_path / 'toolchain/usr/lib/x86_64-linux-gnu'),
                          LD_LIBRARY_PATH=str(tmp_path / 'toolchain/usr/lib/x86_64-linux-gnu'))
    assert env == {'PATH': '/fake/bin', 'HOME': str(tmp_path)}
    output = capsys.readouterr().out
    assert output.count('L03_EPHEMERAL_SUPPLY metadata=private-refresh\n') == 1
    assert output.count('L03_EPHEMERAL_SUPPLY package=') == 2


@pytest.mark.parametrize('missing', ['libseccomp-dev', 'libseccomp2'])
def test_ephemeral_seccomp_candidate_still_missing(tmp_path, ephemeral_seccomp_commands, missing):
    calls = ephemeral_seccomp_commands(missing_host=(missing,), missing_private=(missing,))
    with pytest.raises(AssertionError, match=r'^No authenticated seccomp package candidate\.'):
        ephemeral_seccomp_toolchain(tmp_path, {}, 'fake-cc')
    assert sum(argv[0] == 'apt-get' and 'update' in argv for argv, _ in calls) == 1


@pytest.mark.parametrize('failure', ['exit', 'timeout'])
def test_ephemeral_seccomp_refresh_recovers_after_transient_failure(
        tmp_path, ephemeral_seccomp_commands, monkeypatch, capsys, failure):
    sleeps = []
    monkeypatch.setattr(time, 'sleep', sleeps.append)
    calls = ephemeral_seccomp_commands(missing_host=('libseccomp-dev',), refresh_failure=(failure, 1))
    env = {'PATH': '/fake/bin', 'HOME': str(tmp_path)}
    result = ephemeral_seccomp_toolchain(tmp_path, env, 'fake-cc')
    updates = [(argv, kwargs) for argv, kwargs in calls if argv[0] == 'apt-get' and 'update' in argv]
    assert len(updates) == 2
    assert updates[0] == updates[1]
    assert updates[0][1] == dict(cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)
    assert sleeps == [2]
    assert result == dict(env, CPATH=str(tmp_path / 'toolchain/usr/include'),
                          LIBRARY_PATH=str(tmp_path / 'toolchain/usr/lib/x86_64-linux-gnu'),
                          LD_LIBRARY_PATH=str(tmp_path / 'toolchain/usr/lib/x86_64-linux-gnu'))
    assert env == {'PATH': '/fake/bin', 'HOME': str(tmp_path)}
    output = capsys.readouterr().out
    assert output.count('L03_EPHEMERAL_SUPPLY metadata=private-refresh\n') == 1
    assert output.count('L03_EPHEMERAL_SUPPLY metadata=retry attempt=2\n') == 1
    assert output.count('L03_EPHEMERAL_SUPPLY metadata=retry') == 1
    assert output.count('L03_EPHEMERAL_SUPPLY package=') == 2
    assert 'private apt diagnostic' not in output


def test_ephemeral_seccomp_refresh_failure(tmp_path, ephemeral_seccomp_commands, monkeypatch):
    sleeps = []
    monkeypatch.setattr(time, 'sleep', sleeps.append)
    calls = ephemeral_seccomp_commands(missing_host=('libseccomp-dev',), refresh_failure='exit')
    with pytest.raises(AssertionError) as error:
        ephemeral_seccomp_toolchain(tmp_path, {}, 'fake-cc')
    assert str(error.value) == 'Ephemeral canonical seccomp supply unavailable: metadata_refresh'
    assert 'private apt diagnostic' not in str(error.value)
    assert sum(argv[0] == 'apt-get' and 'update' in argv for argv, _ in calls) == 3
    assert sleeps == [2, 8]
    assert calls[-1][0][-1] == 'update'


def test_ephemeral_seccomp_refresh_timeout(tmp_path, ephemeral_seccomp_commands, monkeypatch):
    sleeps = []
    monkeypatch.setattr(time, 'sleep', sleeps.append)
    calls = ephemeral_seccomp_commands(missing_host=('libseccomp-dev',), refresh_failure='timeout')
    with pytest.raises(AssertionError) as error:
        ephemeral_seccomp_toolchain(tmp_path, {}, 'fake-cc')
    assert str(error.value) == 'Ephemeral canonical seccomp supply unavailable: metadata_refresh'
    assert 'private apt diagnostic' not in str(error.value)
    assert sum(argv[0] == 'apt-get' and 'update' in argv for argv, _ in calls) == 3
    assert sleeps == [2, 8]
    assert calls[-1][1]['timeout'] == 120
    assert calls[-1][0][-1] == 'update'


@pytest.fixture(scope='module')
def installed_template(tmp_path_factory):
    """One digest-verified ``corpus.install()`` per module; never handed out directly."""
    return corpus.install(tmp_path_factory.mktemp('corpus-install-template') / 'package')


@pytest.fixture
def installed(tmp_path, monkeypatch, kernel_filter, installed_template):
    monkeypatch.setattr(corpus, 'KERNEL_FILTER', kernel_filter)
    # Private per-case copy: a case may overwrite modules (suite.py tamper) and
    # require_executor() still re-verifies every pinned digest on this copy.
    path = Path(shutil.copytree(installed_template, tmp_path / 'package'))
    monkeypatch.setattr(corpus, 'INSTALLED', path)
    corpus.require_executor()
    return path


_SYNTHETIC_CACHE = []


def synthetic_inputs():
    """Build the 6,001-row corpus once per module; callers get private row copies.

    Row values are immutable scalars, so a per-row ``dict`` copy is a full deep copy.
    """
    if not _SYNTHETIC_CACHE:
        _SYNTHETIC_CACHE.append(_build_synthetic_inputs())
    rows, raw, suite = _SYNTHETIC_CACHE[0]
    return [dict(row) for row in rows], raw, suite


def _build_synthetic_inputs():
    rows = [{'market_id': f'market-{i // 1000}', 'close_ms': (i // 1000 + 1) * 900000,
             'boundary': 'gt', 'symbol': 'SYNTHETIC', 'k': 10, 'pre_window_s': 0,
             'strike': 100, 'sum_k': 1000, 'last': 100, 'outcome': i % 2,
             'final_avg': 101 if i % 2 else 99,
             'venue_yes_bid_c': 40, 'venue_yes_ask_c': 60, 'venue_ask_size': 5,
             'venue_no_ask_size': 5, 'mad': 1, 'phase': 'k10'} for i in range(6001)]
    raw = gzip.compress(b'\n'.join(json.dumps(row).encode() for row in rows) + b'\n')
    suite = json.dumps({'schema': 'leafhft.block-suite.v1', 'symbol': 'SYNTHETIC',
        'parent_policy': {'min_k': 2}, 'child_min_k': [1],
        'blocks': {'null.identity': [{}]}, 'min_select_tickets': 1_000_000,
        'draws': 1, 'seed': 1}).encode()
    return rows, raw, suite


@pytest.fixture
def lane(private_pg, installed, tmp_path, monkeypatch):
    import jobs
    import platform_link
    import write_loop
    import store as blobs
    platform_link._ensure_platform_package()
    from leaf_platform import store, project_lifecycle, project_reference_materials
    import project_reference_materials as originals
    monkeypatch.setenv('LEAF_JOBS_STORE', 'postgres')
    org = store.create_org('Synthetic offline evaluator proof')
    actor = store.create_identity_binding(org.org_id, 'auth0', str(uuid.uuid4()), role='owner')
    project = project_lifecycle.create_blank_project(org.org_id, actor.binding_id,
        name='Synthetic corpus', idempotency_key=str(uuid.uuid4()))['project']['project_id']
    backend = blobs.FilesystemBackend(str(tmp_path / 'blobs'))
    monkeypatch.setattr(write_loop, 'upload_backend_for_tenant', lambda tenant: backend)
    # Synthetic source inputs, never an original corpus or stored evaluator answer.
    rows, raw, suite = synthetic_inputs()
    materials = {}
    for key, name, mime, data in [('corpus', 'synthetic.jsonl.gz', 'application/gzip', raw),
                                   ('suite', 'suite.json', 'application/json', suite)]:
        prepared = originals.prepare_and_store(org.org_id, project, name, mime, data)
        metadata = project_reference_materials.commit(org.org_id, project, actor.binding_id, prepared)
        materials[key] = {k: metadata[k] for k in ('material_id', 'sha256', 'byte_size')}
    context = corpus.validate_context({'schema': corpus.SCHEMA, 'tenant_id': str(org.org_id),
        'org_id': str(org.org_id), 'project_id': str(project), 'actor_id': str(actor.binding_id),
        'capability_sha256': corpus.ARCHIVE_SHA256, **materials})
    scheduled = []
    class Queue:
        def submit(self, *args, **kwargs):
            scheduled.append((args, kwargs))
    monkeypatch.setattr(jobs, 'ensure_started', lambda: None)
    monkeypatch.setitem(jobs._executors, jobs.LANE_SLOW, Queue())
    return context, jobs, scheduled, rows, backend


def submit(lane, key=None):
    context, jobs, *_ = lane
    return jobs.submit_lab_corpus(context['tenant_id'], context['org_id'], context['project_id'],
        context['actor_id'], context['corpus'], context['suite'],
        capability_sha256=context['capability_sha256'], idempotency_key=key or str(uuid.uuid4()))


def test_actual_pinned_cli_through_durable_job_and_exact_6001_rows(lane, monkeypatch):
    context, jobs, scheduled, rows, _ = lane
    errors = []
    real_run = corpus.run
    def observed(*args, **kwargs):
        try:
            return real_run(*args, **kwargs)
        except Exception as exc:
            errors.append(type(exc).__name__ + ': ' + str(exc))
            raise
    monkeypatch.setattr(corpus, 'run', observed)
    child_errors = tempfile.TemporaryFile(mode='w+b')
    real_popen = corpus.subprocess.Popen
    def start(*args, **kwargs):
        kwargs['stderr'] = child_errors
        return real_popen(*args, **kwargs)
    monkeypatch.setattr(corpus.subprocess, 'Popen', start)
    key = str(uuid.uuid4())
    job_id = submit(lane, key)
    assert submit(lane, key) == job_id and len(scheduled) == 1
    durable = jobs._pg_store.durable_context(job_id)
    assert durable['execution'] == {'operation': corpus.OPERATION, 'lab_corpus': context}
    assert durable['params'] == {} and jobs.get_job(job_id)['dwg'] == ''
    jobs._run_lab_corpus(job_id)
    record = jobs.get_job(job_id)
    child_errors.seek(0)
    diagnostic = child_errors.read(8192).decode(errors='replace')
    child_errors.close()
    if record['status'] != 'complete':
        pytest.fail('\n'.join(errors) + '\n' + diagnostic)
    result = record['result']['result']
    assert result['row_count'] == 6001
    canonical = json.dumps(rows, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    assert result['rows_sha256'] == hashlib.sha256(canonical).hexdigest()
    assert result['context'] == context and result['result']['schema'] == 'leafhft.block-suite-result.v1'
    assert result['result']['suite_sha256'] == context['suite']['sha256']
    assert jobs._redispatch_record(job_id) is False


@pytest.mark.parametrize('mismatch', ['tenant', 'project', 'actor', 'corpus', 'suite', 'capability'])
def test_custody_refusal_before_job_or_process(lane, mismatch):
    context, jobs, scheduled, *_ = lane
    original = copy.deepcopy(context)
    if mismatch == 'tenant':
        context['tenant_id'] = str(uuid.uuid4())
    elif mismatch in {'project', 'actor'}:
        context[mismatch + '_id'] = str(uuid.uuid4())
    elif mismatch in {'corpus', 'suite'}:
        context[mismatch]['sha256'] = '0' * 64
    else:
        context['capability_sha256'] = '0' * 64
    with pytest.raises(Exception):
        submit(lane)
    assert not scheduled
    context.clear()
    context.update(original)


def test_restart_dispatch_reuses_durable_corpus_identity(lane):
    context, jobs, scheduled, *_ = lane
    job_id = submit(lane)
    scheduled.clear()
    assert jobs._redispatch_record(job_id)
    assert scheduled[0][0] == (jobs._run_lab_corpus, job_id)
    worker = str(uuid.uuid4())
    attempt = jobs.claim_lease(job_id, worker)
    assert attempt == 1
    with pytest.raises(ValueError, match='owning attempt'):
        jobs.complete_callback(job_id, 'complete', result_env={'ok': True, 'result': {}},
            worker_id=worker, provenance={'attempt': attempt, 'execution_path': 'local'})
    assert jobs.get_job(job_id)['status'] == 'running'


@pytest.mark.parametrize('reason', ['cancel', 'deadline', 'lease'])
def test_running_child_is_killed_reaped_and_stage_removed(lane, monkeypatch, reason):
    context, *_ = lane
    real_popen = corpus.subprocess.Popen
    children = []
    stages = []
    # Start a real long child to discriminate the actual kill/reap lifecycle.
    def start(argv, **kwargs):
        stages.append(Path(kwargs['cwd']))
        child = real_popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'], **kwargs)
        children.append(child)
        return child
    monkeypatch.setattr(corpus.subprocess, 'Popen', start)
    started = time.monotonic()
    if reason == 'deadline':
        # Hold corpus's clock before spawn so pre-spawn hashing on loaded CI hosts
        # cannot trip the pre-spawn guard before Popen runs; expire once running.
        monkeypatch.setattr(corpus, 'time', types.SimpleNamespace(
            monotonic=lambda: started + 31.0 if children else started,
            sleep=time.sleep))
    with pytest.raises(ValueError, match='lease or execution budget'):
        corpus.run(str(uuid.uuid4()), 'worker', 1, context,
            lambda: reason != 'lease' or not children,
            lambda: reason == 'cancel' and bool(children),
            started + 30)
    assert children and children[0].poll() is not None
    with pytest.raises(ProcessLookupError):
        os.kill(children[0].pid, 0)
    assert all(not p.exists() for p in stages)


def test_changed_installed_module_is_refused(installed):
    (installed / 'scripts/blocks_lab/suite.py').write_text('raise RuntimeError("substitution")')
    with pytest.raises(ValueError, match='module identity'):
        corpus.require_executor()


def test_unregistered_or_generic_operation_is_refused(lane):
    context, jobs, *_ = lane
    with pytest.raises(ValueError, match='internal admission'):
        jobs.submit_job(context['tenant_id'], {'name': corpus.OPERATION}, {}, '', False)
    bad = {'operation': corpus.OPERATION, 'lab_corpus': context, 'native_preview': {}}
    with pytest.raises(ValueError, match='Conflicting'):
        corpus.record_context(bad, {'tool': corpus.OPERATION})


def test_kernel_cage_real_cli_and_network_refusal(installed, tmp_path, monkeypatch):
    """Linux producer prerequisite; PG custody is independently proven above."""
    _, raw, suite = synthetic_inputs()
    org = str(uuid.uuid4())
    descriptor = lambda data: {'material_id': str(uuid.uuid4()),
        'sha256': hashlib.sha256(data).hexdigest(), 'byte_size': len(data)}
    context = {'schema': corpus.SCHEMA, 'tenant_id': org, 'org_id': org,
        'project_id': str(uuid.uuid4()), 'actor_id': str(uuid.uuid4()),
        'corpus': descriptor(raw), 'suite': descriptor(suite),
        'capability_sha256': corpus.ARCHIVE_SHA256}
    monkeypatch.setattr(corpus, 'read_sources', lambda scope: {'corpus': raw, 'suite': suite})
    real_popen = corpus.subprocess.Popen
    with tempfile.TemporaryFile(mode='w+b') as child_errors, monkeypatch.context() as patch:
        def start(*args, **kwargs):
            kwargs['stderr'] = child_errors
            return real_popen(*args, **kwargs)
        patch.setattr(corpus.subprocess, 'Popen', start)
        try:
            result = corpus.run(str(uuid.uuid4()), 'linux-positive', 1, context,
                                lambda: True, lambda: False, time.monotonic() + 30)
        except Exception as exc:
            child_errors.seek(0)
            pytest.fail(type(exc).__name__ + ': ' + str(exc) + '\n'
                        + child_errors.read(8192).decode(errors='replace'))
    assert result['row_count'] == 6001 and result['context'] == context
    command = corpus._command(tmp_path)
    command = command[:command.index(sys.executable)] + [sys.executable, '-I', '-c',
        'import socket\ntry: socket.socket()\nexcept PermissionError: raise SystemExit(0)\nraise SystemExit(9)']
    probe = subprocess.run(command, capture_output=True, timeout=5,
        env={'PATH': '/usr/bin:/bin', 'OPENBLAS_NUM_THREADS': '1', 'OMP_NUM_THREADS': '1'})
    assert probe.returncode == 0, 'Kernel cage did not refuse socket creation.'


@pytest.mark.parametrize('message,reason', [
    ('Pinned corpus evaluator did not produce a bounded result.', 'bounded_result_absent'),
    ('Corpus result identity mismatch.', 'result_identity'),
    ('Corpus attempt lost its lease or execution budget.', 'lease_or_budget'),
    ('Corpus kernel network isolation is unavailable.', 'kernel_isolation_unavailable'),
])
def test_failure_reason_is_fixed_and_survives_child_cleanup(message, reason):
    error = ValueError(message)
    assert failures.failure_reason(error) == reason
    stopped = corpus.CorpusStopped(str(error))
    assert failures.failure_reason(stopped) == reason
    assert message == str(stopped)


def test_failure_reason_does_not_expose_exception_text():
    private = 'synthetic-private-path-or-token'
    assert failures.failure_reason(ValueError(private)) == 'unclassified'
    stopped = corpus.CorpusStopped(private)
    assert private not in failures.failure_reason(stopped)
    assert failures.failure_reason(stopped) == 'unclassified'


@pytest.mark.parametrize('child_stopped', [False, True])
def test_corpus_job_persists_sanitized_failure_category(monkeypatch, child_stopped):
    import jobs
    from types import SimpleNamespace
    observed = []
    reaped = []
    row = {'status': 'running', 'attempt': 1,
           'lease': {'owner': 'owned-worker', 'expires_at': time.time() + 600}}
    monkeypatch.setattr(jobs, 'get_job', lambda job_id: row)
    monkeypatch.setattr(jobs, '_pg_store', SimpleNamespace(durable_context=lambda job_id: {'execution': {}}))
    monkeypatch.setattr(corpus, 'record_context', lambda *args: {})
    failure = ValueError('Corpus result identity mismatch.')
    if child_stopped:
        failure = corpus.CorpusStopped(str(failure))
    def failed(*args, **kwargs):
        raise failure
    monkeypatch.setattr(corpus, 'run', failed)
    monkeypatch.setattr(jobs, '_ack_corpus_reap', lambda *args: reaped.append(args))
    monkeypatch.setattr(jobs, 'complete_callback', lambda *args, **kwargs: observed.append((args, kwargs)))
    jobs._run_lab_corpus('owned-job', _worker_id='owned-worker', _attempt=1)
    assert len(observed) == 1
    args, kwargs = observed[0]
    assert args == ('owned-job', 'failed')
    assert kwargs['error']['error_code'] == 'INTERNAL'
    assert kwargs['error']['corpus_failure'] == 'result_identity'
    assert kwargs['error']['retryable'] is False
    assert bool(reaped) is child_stopped
