"""插件管理接口：列表 / 安装（zip）/ 卸载 / 启停 / 打包。

**装卸启停都要重启才生效**（平台包是进程级模块）。接口一律回
`restart_required: true`，由调用方决定何时 `python main.py --restart`。
"""
from __future__ import annotations

import logging
import pathlib
import tempfile

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse

from admin.security import require_admin

logger = logging.getLogger("admin.plugins")

router = APIRouter(prefix="/api/plugins", tags=["plugins"])

#: 上传体积上限（MB）。解压后还有 `plugin.MAX_TOTAL_BYTES` 兜底。
_MAX_UPLOAD_MB = 32


@router.get("")
def list_plugins(_: bool = Depends(require_admin)):
    from admin.platform import plugin

    return {"items": plugin.list_plugins()}


@router.post("/install")
async def install_plugin(file: UploadFile = File(...),
                         replace: bool = False,
                         override: bool = False,
                         _: bool = Depends(require_admin)):
    """上传 zip 安装插件。校验失败一律 400 并给出可读原因。

    `override=true` 允许**覆盖内建平台**（改了内建源码 → 打包 → 导入即更新）。
    """
    from admin.platform import plugin

    suffix = pathlib.PurePosixPath(file.filename or "plugin.zip").suffix.lower()
    if suffix != ".zip":
        raise HTTPException(400, "只接受 .zip 插件包")
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="plugin-upload-")) / "upload.zip"
    written = 0
    try:
        with open(tmp, "wb") as out:
            while True:
                chunk = await file.read(1 << 20)
                if not chunk:
                    break
                written += len(chunk)
                if written > _MAX_UPLOAD_MB * 1024 * 1024:
                    raise HTTPException(400, "安装包超过 %d MB" % _MAX_UPLOAD_MB)
                out.write(chunk)
        try:
            result = plugin.install_from_zip(tmp, replace=replace, override=override)
        except plugin.PluginError as exc:
            raise HTTPException(400, str(exc)) from exc
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return result


@router.post("/{plugin_id}/enable")
def enable_plugin(plugin_id: str, _: bool = Depends(require_admin)):
    from admin.platform import plugin

    try:
        return plugin.set_enabled(plugin_id, True)
    except plugin.PluginError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/{plugin_id}/disable")
def disable_plugin(plugin_id: str, _: bool = Depends(require_admin)):
    from admin.platform import plugin

    try:
        return plugin.set_enabled(plugin_id, False)
    except plugin.PluginError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.delete("/{plugin_id}")
def uninstall_plugin(plugin_id: str, force: bool = False,
                     _: bool = Depends(require_admin)):
    from admin.platform import plugin

    try:
        return plugin.uninstall(plugin_id, force=force)
    except plugin.PluginError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/{plugin_id}/pack")
def pack_plugin(plugin_id: str, _: bool = Depends(require_admin)):
    """把插件打成 zip 下载（分发 / 备份用）。"""
    from admin.platform import plugin

    tmpdir = pathlib.Path(tempfile.mkdtemp(prefix="plugin-pack-"))
    try:
        try:
            out = plugin.pack(plugin_id, tmpdir / ("%s.zip" % plugin_id))
        except plugin.PluginError as exc:
            raise HTTPException(400, str(exc)) from exc
        return FileResponse(str(out), filename="%s.zip" % plugin_id,
                            media_type="application/zip")
    finally:
        # FileResponse 在响应发出后才读文件，所以这里不能删；交给临时目录自己留着，
        # 由系统清理（体积很小：一次一个插件包）。
        logger.debug("打包目录保留给响应读取：%s", tmpdir)
