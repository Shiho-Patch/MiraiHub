"""Native export saving: bounded streaming, chosen destinations, tracked reveal."""
import re
import urllib.parse
import urllib.request
from pathlib import Path
from admin.runtime.export_files import atomic_stream_save, file_result, reveal_file


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("导出下载地址发生变化，请重新导出")


def choose_export(window, filename):
    import webview
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', str(filename))[:120]
    if Path(name).suffix.lower() not in ('.info', '.json', '.jsonl', '.csv', '.txt'):
        raise ValueError("不支持的导出文件类型")
    selected = window.create_file_dialog(webview.FileDialog.SAVE, save_filename=name)
    if not selected:
        return None
    return Path(selected[0] if isinstance(selected, (list, tuple)) else selected).resolve()


def save_account_export(controller, token, filename):
    if not controller._is_local_console_url():
        return {'ok': False, 'error': '只允许本地工作台导出文件'}
    if not re.fullmatch(r'[a-f0-9]{32}', str(token)):
        return {'ok': False, 'error': '导出文件标识无效'}
    generation = controller.current_generation
    if generation is None or not generation.ready or not controller._confirm_ready(generation):
        return {'ok': False, 'error': '本地服务未就绪，请稍后重试'}
    try:
        target = choose_export(controller.window, filename)
        if target is None:
            return {'ok': False, 'cancelled': True}
        if controller.current_generation is not generation or not controller._confirm_ready(generation):
            return {'ok': False, 'error': '本地服务已重启，请重新导出'}
        request = urllib.request.Request(
            'http://127.0.0.1:%d/api/accounts/export-download?%s' % (
                generation.port, urllib.parse.urlencode({'token': token})),
            headers={'X-Admin-Token': controller._local_shell_token()})
        # Never send shell credentials through a proxy or follow a redirect.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        with opener.open(request, timeout=30) as response:
            length = response.headers.get('Content-Length')
            result = atomic_stream_save(target, response, int(length) if length else None)
        remember_export(controller, target)
        return result
    except Exception:
        return {'ok': False, 'error': '文件保存失败，请检查导出是否过期或更换保存位置后重试'}


def remember_export(controller, target):
    paths = getattr(controller, '_saved_export_paths', [])
    paths = [path for path in paths if path != str(target)]
    controller._saved_export_paths = (paths + [str(target)])[-20:]


def reveal_export(controller, path):
    if not controller._is_local_console_url():
        return {'ok': False, 'opened': False}
    if str(path) not in getattr(controller, '_saved_export_paths', []):
        return {'ok': False, 'opened': False}
    try:
        return {'ok': True, 'opened': reveal_file(Path(path))}
    except OSError:
        return {'ok': False, 'opened': False}
