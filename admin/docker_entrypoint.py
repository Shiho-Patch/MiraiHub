"""Docker Compose 启动辅助：初始化持久化的 Marvis QIMEI 默认配置。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

DEFAULT_QIMEI_CONFIG = Path("/data/marvis/qimei-config.json")
TEMPLATE_QIMEI_CONFIG = (
    Path(__file__).resolve().parent
    / "platform" / "marvis" / "core" / "qimei_default.json"
)


def prepare_qimei_config(destination: Path = DEFAULT_QIMEI_CONFIG) -> bool:
    """只在目标不存在时复制默认模板，并限制配置文件权限。"""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(destination), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False

    try:
        with os.fdopen(fd, "wb") as output:
            output.write(TEMPLATE_QIMEI_CONFIG.read_bytes())
            output.flush()
            os.fsync(output.fileno())
        os.chmod(destination, 0o600)
    except BaseException:
        try:
            destination.unlink()
        except OSError:
            pass
        raise
    return True


def main() -> None:
    configured = (os.environ.get("QIMEI_PYTHON_GENERATOR_CONFIG") or "").strip()
    if not configured or Path(configured) == DEFAULT_QIMEI_CONFIG:
        prepare_qimei_config()

    if len(sys.argv) < 2:
        raise SystemExit("Docker entrypoint requires a command")
    os.execvp(sys.argv[1], sys.argv[1:])


if __name__ == "__main__":
    main()
