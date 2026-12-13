"""Writable desktop QIMEI defaults; never copy a developer's account state."""
import os
from pathlib import Path

from desktop.common import ROOT


def configure_marvis(base: Path) -> None:
    import shutil

    target = base / "marvis" / "qimei-config.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        shutil.copyfile(ROOT / "admin/platform/marvis/core/qimei_default.json", target)
    defaults = {
        "QIMEI_PYTHON_GENERATOR_CONFIG": str(target),
        "QIMEI_PYTHON_GENERATOR_ENABLED": "1",
        "QIMEI_GEN_INPROCESS": "1",
        "MARVIS_USKEY_BACKEND": "local",
        "QIMEI_STATE_DIR": str(target.parent),
    }
    for name, value in defaults.items():
        if not os.environ.get(name):
            os.environ[name] = value
