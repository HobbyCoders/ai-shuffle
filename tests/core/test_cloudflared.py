"""Native remote-access setup uses verified downloads and works off PATH."""
import hashlib
import io
import os
import tarfile
from types import SimpleNamespace

import pytest

from app.core import cloudflared as client


@pytest.fixture
def local(monkeypatch, tmp_path):
    path = tmp_path / 'bin' / 'cloudflared.exe'
    monkeypatch.setattr(client.shutil, 'which', lambda _: None)
    monkeypatch.setattr(client, '_local_path', lambda: path)
    return path


@pytest.mark.parametrize('archive', [False, True])
def test_verified_install_is_discovered_and_reused_offline(local, monkeypatch, archive):
    binary = b'fake tunnel executable'
    raw = binary
    asset = 'test.tgz' if archive else 'test.exe'
    if archive:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode='w:gz') as bundle:
            member = tarfile.TarInfo('cloudflared')
            member.size = len(binary)
            bundle.addfile(member, io.BytesIO(binary))
        raw = buffer.getvalue()
    monkeypatch.setattr(client, '_asset', lambda: asset)
    monkeypatch.setitem(client._DIGESTS, asset, hashlib.sha256(raw).hexdigest())
    monkeypatch.setattr(client.urllib.request, 'urlopen', lambda *a, **kw: io.BytesIO(raw))
    assert client.install() == str(local)
    assert local.read_bytes() == binary
    monkeypatch.setattr(client.urllib.request, 'urlopen', lambda *a, **kw: pytest.fail('unexpected download'))
    assert client.install() == client.find_executable() == str(local)
    assert list(local.parent.iterdir()) == [local]


def test_bad_checksum_never_publishes_executable(local, monkeypatch):
    monkeypatch.setattr(client, '_asset', lambda: 'test.exe')
    monkeypatch.setitem(client._DIGESTS, 'test.exe', '0' * 64)
    monkeypatch.setattr(client.urllib.request, 'urlopen', lambda *a, **kw: io.BytesIO(b'corrupt'))
    with pytest.raises(RuntimeError, match='checksum'):
        client.install()
    assert not local.exists()
    assert not list(local.parent.iterdir())


def test_existing_system_client_needs_no_download(local, monkeypatch):
    monkeypatch.delenv('SHUFFLE_DESKTOP', raising=False)
    monkeypatch.setattr(client.shutil, 'which', lambda _: '/usr/bin/cloudflared')
    monkeypatch.setattr(client.urllib.request, 'urlopen', lambda *a, **kw: pytest.fail('unexpected download'))
    assert client.install() == client.launch_executable() == '/usr/bin/cloudflared'
    assert not local.parent.exists()


def test_bundle_ignores_path_and_replaces_stale_local_client(local, monkeypatch):
    binary = b'verified bundled executable'
    monkeypatch.setattr(client.shutil, 'which', lambda _: '/usr/bin/cloudflared')
    local.parent.mkdir()
    local.write_bytes(b'stale client')
    monkeypatch.setattr(client, '_asset', lambda: 'test.exe')
    digest = hashlib.sha256(binary).hexdigest()
    monkeypatch.setitem(client._DIGESTS, 'test.exe', digest)
    monkeypatch.setattr(client.urllib.request, 'urlopen', lambda *a, **kw: io.BytesIO(binary))
    calls = []
    def run(args, **kwargs):
        calls.append((args, kwargs))
        assert local.read_bytes() == binary
        return SimpleNamespace(stdout=f'cloudflared version {client.VERSION} (built today)\n')
    monkeypatch.setattr(client.subprocess, 'run', run)

    manifest = client.bundle()

    assert manifest == {
        'version': client.VERSION, 'asset': 'test.exe', 'archiveSha256': digest,
        'sha256': digest, 'executable': str(local),
    }
    assert calls[0][0] == [str(local), '--version']
    assert calls[0][1]['check'] is True
    assert calls[0][1]['timeout'] == 15


def test_bundle_bad_download_fails_even_with_existing_clients(local, monkeypatch):
    monkeypatch.setattr(client.shutil, 'which', lambda _: '/usr/bin/cloudflared')
    local.parent.mkdir()
    local.write_bytes(b'existing local client')
    monkeypatch.setattr(client, '_asset', lambda: 'test.exe')
    monkeypatch.setitem(client._DIGESTS, 'test.exe', '0' * 64)
    monkeypatch.setattr(client.urllib.request, 'urlopen', lambda *a, **kw: io.BytesIO(b'corrupt'))
    monkeypatch.setattr(client.subprocess, 'run', lambda *a, **kw: pytest.fail('executed an unverified download'))

    with pytest.raises(RuntimeError, match='checksum'):
        client.bundle()
    assert local.read_bytes() == b'existing local client'
    assert list(local.parent.iterdir()) == [local]


def test_source_build_reuses_only_a_verified_cached_binary(local, monkeypatch):
    binary = b'verified cached executable'
    local.parent.mkdir()
    local.write_bytes(binary)
    monkeypatch.setattr(client, '_asset', lambda: 'test.exe')
    monkeypatch.setitem(client._DIGESTS, 'test.exe', hashlib.sha256(binary).hexdigest())
    monkeypatch.setattr(client.urllib.request, 'urlopen', lambda *a, **kw: pytest.fail('unexpected download'))
    monkeypatch.setattr(client.subprocess, 'run', lambda *a, **kw: SimpleNamespace(stdout=f'cloudflared version {client.VERSION} (cached)'))
    assert client.bundle(reuse_verified=True)['executable'] == str(local)


def test_source_build_does_not_reuse_a_tampered_cache(local, monkeypatch):
    local.parent.mkdir()
    local.write_bytes(b'tampered')
    verified = b'correct download'
    monkeypatch.setattr(client, '_asset', lambda: 'test.exe')
    monkeypatch.setitem(client._DIGESTS, 'test.exe', hashlib.sha256(verified).hexdigest())
    monkeypatch.setattr(client.urllib.request, 'urlopen', lambda *a, **kw: io.BytesIO(verified))
    monkeypatch.setattr(client.subprocess, 'run', lambda *a, **kw: SimpleNamespace(stdout=f'cloudflared version {client.VERSION} (fresh)'))
    client.bundle(reuse_verified=True)
    assert local.read_bytes() == verified


def test_bundle_rejects_wrong_reported_version(local, monkeypatch):
    monkeypatch.setattr(client, 'install', lambda **kwargs: str(local))
    monkeypatch.setattr(client.subprocess, 'run', lambda *a, **kw: SimpleNamespace(stdout='cloudflared version 2020.1.1 (built long ago)'))
    with pytest.raises(RuntimeError, match='pinned version'):
        client.bundle()


@pytest.fixture
def desktop(local, monkeypatch, tmp_path):
    monkeypatch.setattr(client, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setenv('SHUFFLE_DESKTOP', '1')
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.setattr(client.shutil, 'which', lambda _: 'unverified-on-path.exe')
    monkeypatch.setattr(client, '_asset', lambda: 'test.exe')
    monkeypatch.setitem(client._DIGESTS, 'test.exe', hashlib.sha256(b'pinned').hexdigest())
    local.parent.mkdir()
    local.write_bytes(b'pinned')
    local.chmod(0o755)
    return tmp_path / 'cloudflared' / 'cloudflared.exe'


def test_desktop_launch_reuses_verified_path_across_revisions(desktop, local, monkeypatch):
    assert client.find_executable() == str(local)
    assert not desktop.exists()  # Status checks do not install the client.
    assert client.launch_executable() == str(desktop)
    assert desktop.read_bytes() == b'pinned'

    next_bundle = local.parent / 'next.exe'
    next_bundle.write_bytes(b'pinned')
    monkeypatch.setattr(client, '_local_path', lambda: next_bundle)
    with monkeypatch.context() as reuse:
        reuse.setattr(client.shutil, 'copyfile', lambda *_: pytest.fail('rewrote verified client'))
        assert client.launch_executable() == str(desktop)

    desktop.write_bytes(b'damaged')
    assert client.launch_executable() == str(desktop)
    assert desktop.read_bytes() == b'pinned'


def test_desktop_upgrade_and_rollback_verify_before_replacing(desktop, local, monkeypatch):
    client.launch_executable()
    for pinned in (b'upgrade', b'pinned'):
        previous = desktop.read_bytes()
        monkeypatch.setitem(client._DIGESTS, 'test.exe', hashlib.sha256(pinned).hexdigest())
        with pytest.raises(RuntimeError, match='checksum'):
            client.launch_executable()
        assert desktop.read_bytes() == previous
        assert list(desktop.parent.iterdir()) == [desktop]
        local.write_bytes(pinned)
        assert client.launch_executable() == str(desktop)
        assert desktop.read_bytes() == pinned


def test_desktop_refuses_corrupt_staged_bytes_even_with_a_good_bundle(desktop, monkeypatch):
    monkeypatch.setattr(client.shutil, 'copyfile', lambda _, dest: dest.write_bytes(b'partial'))
    with pytest.raises(RuntimeError, match='checksum'):
        client.launch_executable()
    assert not desktop.exists()


def test_packaged_worker_discovers_client_with_empty_path(tmp_path, monkeypatch):
    server = tmp_path / 'resources' / 'worker' / 'server'
    monkeypatch.setattr(client, '__file__', str(server / 'app' / 'core' / 'cloudflared.py'))
    monkeypatch.setenv('PATH', '')
    executable = server / 'downloads' / 'cloudflared' / client.VERSION / (
        'cloudflared.exe' if client.sys.platform == 'win32' else 'cloudflared'
    )
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b'packaged executable')
    executable.chmod(0o755)
    assert client.find_executable() == str(executable)


def test_setup_failure_keeps_local_mode_available(monkeypatch):
    import run_local
    monkeypatch.setattr(client, 'find_executable', lambda: None)
    def fail():
        raise OSError('offline')
    monkeypatch.setattr(client, 'install', fail)
    messages = []
    monkeypatch.setattr(run_local, 'print_status', lambda message, *_: messages.append(message))
    assert run_local.setup_remote_access() is False
    assert any('python -m app.core.cloudflared' in message for message in messages)


def _staged_server(tmp_path):
    for package in ('app', 'fluid'):
        (tmp_path / package).mkdir()
        (tmp_path / package / 'module.py').write_text('VALUE = 1\n')
    (tmp_path / 'app' / 'broken.py').write_text('def (\n')
    return tmp_path


@pytest.mark.parametrize(('flags', 'compiled'), [
    (['--bundle', '--reuse-verified'], True),  # desktop update staging (source-build.ts)
    (['--bundle'], False),  # the packaged worker build
    ([], False),
])
def test_only_update_staging_prepares_bytecode_and_a_bad_file_never_fails_it(
        tmp_path, monkeypatch, capsys, flags, compiled):
    import importlib.util

    server = _staged_server(tmp_path)
    monkeypatch.chdir(server)
    monkeypatch.setattr(client, 'bundle', lambda **_kw: {'version': 'pinned'})
    monkeypatch.setattr(client, 'install', lambda: 'installed')
    client.main(flags)
    for package in ('app', 'fluid'):
        module = server / package / 'module.py'
        assert os.path.exists(importlib.util.cache_from_source(str(module))) is compiled
    assert ('pinned' if flags else 'installed') in capsys.readouterr().out
