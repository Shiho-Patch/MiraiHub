"""Hot activation must never remove resources still used by open tabs."""
import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from admin import ui_updates as updates
from scripts.build_ui_update import build


def bundle(tmp_path, label, version=None, extra=None):
    files = {name: f'<script src="/admin/assets/{label}.js"></script>'.encode()
             for name in ('index.html', 'login.html', 'join.html')}
    files[f'assets/{label}.js'] = label.encode()
    files.update(extra or {})
    manifest = {'backend_version': version or updates.VERSION,
                'files': {name: hashlib.sha256(body).hexdigest() for name, body in files.items()}}
    path = tmp_path / f'{label}.zip'
    with zipfile.ZipFile(path, 'w') as archive:
        for name, body in files.items():
            archive.writestr(name, body)
        archive.writestr('ui-update.json', json.dumps(manifest))
    return path


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setenv('ADMIN_UI_UPDATE_DIR', str(tmp_path / 'store'))


def test_activation_retains_previous_assets_and_reset(tmp_path):
    default = tmp_path / 'default'
    default.mkdir()
    first = updates.activate(bundle(tmp_path, 'old'))
    old_root = updates.active_root(default)
    second = updates.activate(bundle(tmp_path, 'new'))
    assert first['active'] != second['active']
    assert (updates.active_root(default) / 'assets/new.js').read_bytes() == b'new'
    assert old_root in updates.asset_roots(default)
    assert (old_root / 'assets/old.js').read_bytes() == b'old'
    # Idempotent installation never rewrites a directory being served.
    assert updates.activate(bundle(tmp_path, 'new')) == second
    updates.reset()
    assert updates.active_root(default) == default
    assert old_root in updates.asset_roots(default)


@pytest.mark.parametrize('extra', [
    {'../outside.js': b'bad'}, {'C:/outside.js': b'bad'},
    {r'assets\outside.js': b'bad'}, {'backend.py': b'bad'},
])
def test_rejects_unsafe_files_without_changing_active(tmp_path, extra):
    updates.activate(bundle(tmp_path, 'good'))
    previous = updates.status()
    with pytest.raises(ValueError):
        updates.activate(bundle(tmp_path, 'bad', extra=extra))
    assert updates.status() == previous
    assert not list(updates.store().glob('staging-*'))


def test_rejects_incompatible_or_damaged_bundle(tmp_path):
    updates.activate(bundle(tmp_path, 'good'))
    previous = updates.status()
    with pytest.raises(ValueError, match='后端版本不匹配'):
        updates.activate(bundle(tmp_path, 'different', version='0.0.0'))
    path = bundle(tmp_path, 'damaged')
    with zipfile.ZipFile(path, 'a') as archive:
        archive.writestr('assets/damaged.js', b'tampered')
    with pytest.raises(ValueError):
        updates.activate(path)
    assert updates.status() == previous


def test_packaging_roundtrip_and_backend_upgrade_fallback(tmp_path, monkeypatch):
    source = tmp_path / 'dist'
    source.mkdir()
    for name in ('index.html', 'login.html', 'join.html'):
        (source / name).write_text('<p>UI</p>', encoding='utf-8')
    output = build(source, tmp_path / 'built.zip', updates.VERSION)
    updates.activate(output)
    assert updates.active_root(source) != source
    monkeypatch.setattr(updates, 'VERSION', '99.0.0')
    assert updates.active_root(source) == source


def test_asset_handler_serves_both_generations_and_blocks_traversal(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from admin import server
    default = tmp_path / 'default'
    default.mkdir()
    monkeypatch.setattr(server, 'UI_DIST', default)
    updates.activate(bundle(tmp_path, 'old'))
    old_path = server.ui_asset('old.js').path
    updates.activate(bundle(tmp_path, 'new'))
    assert Path(server.ui_asset('old.js').path) == Path(old_path)
    assert Path(server.ui_asset('new.js').path).read_bytes() == b'new'
    with pytest.raises(HTTPException) as error:
        server.ui_asset('../index.html')
    assert error.value.status_code == 404


def test_checksum_failure_keeps_pointer(tmp_path):
    updates.activate(bundle(tmp_path, 'good'))
    previous = updates.status()
    original = bundle(tmp_path, 'bad-hash')
    with zipfile.ZipFile(original) as archive:
        contents = {name: archive.read(name) for name in archive.namelist()}
    contents['assets/bad-hash.js'] = b'changed-after-packaging'
    with zipfile.ZipFile(original, 'w') as archive:
        for name, content in contents.items():
            archive.writestr(name, content)
    with pytest.raises(ValueError, match='校验失败'):
        updates.activate(original)
    assert updates.status() == previous


def test_release_checks_share_cache_and_force_refresh(monkeypatch):
    from admin.routers import releases
    calls = []
    class Service:
        def check(self):
            calls.append(1)
            return {'releases': [], 'error': ''}
    monkeypatch.setattr(releases, 'service', lambda: Service())
    monkeypatch.setattr(releases, '_RELEASES_CACHE', {'at': 0.0, 'data': None})
    releases._releases_cached()
    releases._releases_cached()
    assert len(calls) == 1
    releases._releases_cached(force=True)
    assert len(calls) == 2
