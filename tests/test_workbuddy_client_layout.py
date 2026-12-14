"""WorkBuddy 5.13 的路径兼容（#191）—— 登录态目录 / 主程序定位 / 进程名。

三件事在用户眼里是三个 bug，在代码里是同一处：

    · 「扫描本机账号」扫出旧账号        → 默认目录还指着 5.12 的旧路径
    · 报「未在安装目录中找到客户端」    → 找程序时只认旧 exe 名
    · 客户端开着却说没在运行            → 进程探测只比 `WorkBuddy.exe`

这里逐个钉住：真实布局（版本化安装、新旧目录并存、升级存根）都按现场形状造，
不靠 mock 掉被测函数本身。
"""
from __future__ import annotations

import os
import json
from pathlib import Path
from unittest import mock

import pytest

from admin import client_paths
from admin.config import settings
from admin.platform.workbuddy.core import client_session
from admin.platform.workbuddy.core.credential_codec import _workbuddy_executable
from admin.platform.workbuddy.core.wb_install import (_WorkBuddyInstall, find_app_exe,
                                                      layout_resources, version_dirs)


# ---------------------------------------------------------------------------
# 主程序定位
# ---------------------------------------------------------------------------

def _touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    return path


def test_versioned_install_prefers_newest_app_exe(tmp_path):
    """5.13 的版本化布局：多个版本目录时取版本号最大的那个。"""
    _touch(tmp_path / "versions" / "5.13.0" / "WorkBuddy-app.exe")
    newest = _touch(tmp_path / "versions" / "5.13.1" / "WorkBuddy-app.exe")
    _touch(tmp_path / "WorkBuddy.exe")            # 原生启动器，不能抢在前面

    assert find_app_exe(tmp_path) == newest


def test_version_order_is_numeric(tmp_path):
    """`5.9.0` 与 `5.13.1`：按数字比，不是按字符串比。"""
    _touch(tmp_path / "versions" / "5.9.0" / "WorkBuddy-app.exe")
    newest = _touch(tmp_path / "versions" / "5.13.1" / "WorkBuddy-app.exe")

    assert find_app_exe(tmp_path) == newest


def test_upgrade_stub_is_ignored(tmp_path):
    """`.5.13.2.stub` 是升级存根（只有 `WorkBuddy.exe`），不能当主程序。"""
    _touch(tmp_path / "versions" / ".5.13.2.stub" / "WorkBuddy.exe")
    real = _touch(tmp_path / "versions" / "5.13.1" / "WorkBuddy-app.exe")

    assert find_app_exe(tmp_path) == real
    assert [p.name for p in version_dirs(tmp_path)] == ["5.13.1"]


def test_install_dir_may_already_be_a_version_dir(tmp_path):
    """后台把安装目录填成 `<install>\\versions\\5.13.1` 时也要能找到。"""
    exe = _touch(tmp_path / "WorkBuddy-app.exe")

    assert find_app_exe(tmp_path) == exe


def test_root_app_exe_beats_native_launcher(tmp_path):
    """根目录同时有 `WorkBuddy-app.exe` 与 `WorkBuddy.exe` 时取前者。"""
    app = _touch(tmp_path / "WorkBuddy-app.exe")
    _touch(tmp_path / "WorkBuddy.exe")

    assert find_app_exe(tmp_path) == app


def test_legacy_flat_install_still_works(tmp_path):
    """5.12 及以前只有扁平布局，行为不变。"""
    legacy = _touch(tmp_path / "WorkBuddy.exe")
    assert find_app_exe(tmp_path) == legacy

    other = tmp_path / "ai"
    _touch(other / "WorkBuddyAI.exe")
    assert find_app_exe(other).name == "WorkBuddyAI.exe"


def test_legacy_name_inside_version_dir_is_last_resort(tmp_path):
    """版本目录里只放了旧名字时仍能命中（旧版布局的残余形态）。"""
    legacy = _touch(tmp_path / "versions" / "5.12.0" / "WorkBuddy.exe")

    assert find_app_exe(tmp_path) == legacy


def test_missing_install_returns_none(tmp_path):
    assert find_app_exe(tmp_path) is None
    assert find_app_exe(None) is None
    assert version_dirs(None) == []


# ---------------------------------------------------------------------------
# 安装目录发现（版本化布局）
# ---------------------------------------------------------------------------

def test_versioned_layout_locates_resources_dir(tmp_path):
    """5.13 安装根目录**没有** `resources/`，asar 在 `versions/<ver>/resources/`。

    只探测 `<install>/resources/app.asar` 的结果是「客户端明明装在这台机器上，
    却一直报未发现安装目录」，版本退化成兜底值。
    """
    version_dir = tmp_path / "versions" / "5.12.3"
    asar = _touch(version_dir / "resources" / "app.asar")
    _touch(tmp_path / "WorkBuddy.exe")

    assert layout_resources(tmp_path) == asar.parent
    assert layout_resources(version_dir) == asar.parent          # 后台填的是版本目录
    assert layout_resources(tmp_path / "nope") is None


def test_versioned_layout_picks_newest_resources(tmp_path):
    """装了两个版本时，用版本号最大的那一份。"""
    _touch(tmp_path / "versions" / "5.9.0" / "resources" / "app.asar")
    newest = _touch(tmp_path / "versions" / "5.13.1" / "resources" / "app.asar")
    _touch(tmp_path / "versions" / ".5.13.2.stub" / "resources" / "app.asar")

    assert layout_resources(tmp_path) == newest.parent


def test_flat_layout_still_wins_when_present(tmp_path):
    """扁平布局（≤5.12）行为不变。"""
    flat = _touch(tmp_path / "resources" / "app.asar")
    _touch(tmp_path / "versions" / "5.13.1" / "resources" / "app.asar")

    assert layout_resources(tmp_path) == flat.parent


def test_explicit_install_dir_accepts_versioned_layout(tmp_path, monkeypatch):
    """用户把安装根目录填进 WORKBUDDY_INSTALL_DIR 时，版本化布局也要认出元数据。"""
    version_dir = tmp_path / "versions" / "5.12.3"
    _touch(version_dir / "resources" / "app.asar")
    _touch(version_dir / "WorkBuddy-app.exe")
    (version_dir / "resources" / "install-manifest.json").write_text(
        json.dumps({"appVersion": "5.12.3"}), encoding="utf-8")
    monkeypatch.setenv("WORKBUDDY_INSTALL_DIR", str(tmp_path))
    monkeypatch.delenv("WORKBUDDY_ASAR_PATH", raising=False)

    wb = _WorkBuddyInstall()
    data = wb.refresh()

    assert data["install_dir"] == tmp_path
    assert data["asar"] == version_dir / "resources" / "app.asar"
    assert data["desktop_version"] == "5.12.3"
    assert wb.is_version_dynamic() is True


def test_credential_codec_uses_the_same_rule(tmp_path):
    """凭证解码器不再自己维护一份名字表，直接吃统一结果。"""
    exe = _touch(tmp_path / "versions" / "5.13.1" / "WorkBuddy-app.exe")

    assert _workbuddy_executable(tmp_path) == exe
    assert _workbuddy_executable(None) is None


# ---------------------------------------------------------------------------
# 登录态目录
# ---------------------------------------------------------------------------

@pytest.fixture()
def clean_auth_config(monkeypatch):
    """把显式配置清空，让断言只反映自动探测。"""
    monkeypatch.setattr(settings, "CLIENT_AUTH_DIR", "", raising=False)
    monkeypatch.delenv(client_paths.ENV_CLIENT_AUTH_DIR, raising=False)


def test_new_auth_dir_wins_when_both_exist(tmp_path, monkeypatch, clean_auth_config):
    """5.13 的新旧目录并存：必须选新目录，旧目录里是上一个账号。"""
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    fresh = tmp_path / "home" / ".workbuddy" / "auth"
    legacy = tmp_path / "local" / "CodeBuddyExtension" / "Data" / "Public" / "auth"
    _touch(fresh / "workbuddy-desktop.info")
    _touch(legacy / "workbuddy-desktop.info")      # 旧账号残留

    assert client_paths.auth_dir() == fresh


def test_legacy_auth_dir_is_fallback(tmp_path, monkeypatch, clean_auth_config):
    """只有旧目录（还留在 5.12 的机器）：回退，不能直接报不存在。"""
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    legacy = tmp_path / "local" / "CodeBuddyExtension" / "Data" / "Public" / "auth"
    _touch(legacy / "workbuddy-desktop.info")

    assert client_paths.auth_dir() == legacy


def test_neither_dir_reports_the_new_path(tmp_path, monkeypatch, clean_auth_config):
    """两个都不存在时给出新路径：报错要指向当前版本该有的目录。"""
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))

    assert client_paths.auth_dir() == tmp_path / "home" / ".workbuddy" / "auth"
    assert [p.name for p in client_paths.auth_dir_candidates()] == ["auth", "auth"]


def test_explicit_config_still_wins_and_expands(tmp_path, monkeypatch):
    """显式配置优先，且 `%VAR%` 形式要展开（部署方就是这么写的）。"""
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(settings, "CLIENT_AUTH_DIR", r"%LOCALAPPDATA%\Custom\auth",
                        raising=False)
    monkeypatch.delenv(client_paths.ENV_CLIENT_AUTH_DIR, raising=False)

    assert client_paths.auth_dir() == tmp_path / "local" / "Custom" / "auth"
    assert client_paths.auth_dir_candidates() == [tmp_path / "local" / "Custom" / "auth"]


def test_env_only_config_is_honoured(tmp_path, monkeypatch):
    """进程启动后才 `set` 的环境变量也要生效（settings 是启动时的快照）。"""
    monkeypatch.setattr(settings, "CLIENT_AUTH_DIR", "", raising=False)
    monkeypatch.setenv(client_paths.ENV_CLIENT_AUTH_DIR, str(tmp_path / "explicit"))

    assert client_paths.auth_dir() == tmp_path / "explicit"


def test_all_consumers_share_one_resolution(tmp_path, monkeypatch, clean_auth_config):
    """三个消费方算出来必须是同一个目录 —— 之前是各抄一份默认值才漏改。"""
    from admin.routers import accounts

    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    fresh = tmp_path / "home" / ".workbuddy" / "auth"
    fresh.mkdir(parents=True)

    assert client_session.auth_dir() == fresh
    assert Path(accounts._client_auth_dir()) == fresh


# ---------------------------------------------------------------------------
# 进程探测
# ---------------------------------------------------------------------------

pytestmark_windows = pytest.mark.skipif(os.name != "nt", reason="tasklist 只在 Windows")


@pytestmark_windows
def test_detects_workbuddy_app_process():
    """5.13 常驻的是 `WorkBuddy-app.exe`，旧的 `WorkBuddy.exe` 也要认。"""
    stdout = (
        '"System Idle Process","0","Services","0","8 K"\r\n'
        '"WorkBuddy.exe","4242","Console","1","12,345 K"\r\n'
        '"WorkBuddy-app.exe","5151","Console","1","123,456 K"\r\n'
        '"notepad.exe","6006","Console","1","9,000 K"\r\n'
    )
    done = mock.Mock(stdout=stdout)
    with mock.patch.object(client_session.subprocess, "run", return_value=done) as run:
        rows = client_session._running_processes()
        seen = client_session.client_running()
        argv = run.call_args.args[0]

    assert [row["name"] for row in rows] == ["WorkBuddy.exe", "WorkBuddy-app.exe"]
    assert [row["pid"] for row in rows] == [4242, 5151]
    assert seen == [{"pid": 4242}, {"pid": 5151}]
    # 不带 /FI：一次取全量再按名字集合过滤，新旧进程名一起覆盖
    assert "/FI" not in argv


@pytestmark_windows
def test_only_the_running_client_is_stopped():
    """`_stop_client()` 关的是实际在跑的名字，不是写死的常量。"""
    stdout = '"WorkBuddy-app.exe","5151","Console","1","123,456 K"\r\n'
    running = mock.Mock(stdout=stdout)
    empty = mock.Mock(stdout="INFO: No tasks are running which match the specified criteria.\r\n")
    with mock.patch.object(client_session.subprocess, "run",
                           side_effect=[running, mock.Mock(), empty, empty]) as run:
        assert client_session._stop_client(timeout=0.2) is True

    killed = [call.args[0] for call in run.call_args_list if call.args[0][0] == "taskkill"]
    assert killed and all(args[-1] == "WorkBuddy-app.exe" for args in killed)


@pytestmark_windows
def test_stop_is_noop_when_client_not_running():
    empty = mock.Mock(stdout="")
    with mock.patch.object(client_session.subprocess, "run", return_value=empty) as run:
        assert client_session._stop_client(timeout=0.2) is True
    assert run.call_count == 1        # 只探测了一次，没调 taskkill
