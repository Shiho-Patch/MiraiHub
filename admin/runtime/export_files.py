"""Shared file saving used by native shells and local export endpoints."""
import os
import subprocess
import sys
import tempfile


def atomic_stream_save(target, source, expected_size=None):
    """Keep the old backup intact if reading or writing the new one fails."""
    fd, temporary = tempfile.mkstemp(prefix='.miraihub-export-', dir=target.parent)
    size = 0
    try:
        with os.fdopen(fd, 'wb') as output:
            while chunk := source.read(65536):
                output.write(chunk)
                size += len(chunk)
        if expected_size is not None and size != expected_size:
            raise OSError('导出下载未完成，请重新保存')
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)
    return file_result(target)


def file_result(target):
    return {'ok': True, 'path': str(target), 'directory': str(target.parent),
            'filename': target.name, 'size': target.stat().st_size}


def reveal_file(target):
    if not target.is_file():
        return False
    if os.name == 'nt':
        subprocess.Popen(['explorer.exe', '/select,', str(target)],
                         creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    elif sys.platform == 'darwin':
        subprocess.Popen(['open', '-R', str(target)])
    else:
        subprocess.Popen(['xdg-open', str(target.parent)])
    return True
