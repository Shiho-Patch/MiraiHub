"""后台「设置 → 运行配置」的读写接口（require_admin）。"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from admin.db import get_db
from admin.runtime_settings import save, snapshot
from admin.security import require_admin

router = APIRouter(prefix="/api/runtime-config", tags=["runtime-config"],
                   dependencies=[Depends(require_admin)])


class UpdateIn(BaseModel):
    updates: dict[str, object]


@router.get("")
def read_config():
    return {"fields": snapshot(), "paths": runtime_paths()}


def runtime_paths():
    import os
    import sys
    from pathlib import Path
    from sqlalchemy.engine import make_url
    from admin.config import settings
    from desktop.common import DESKTOP_DATA_ENV, DESKTOP_ENV

    base = Path(os.environ.get(DESKTOP_DATA_ENV) or Path.cwd()).resolve()
    url = make_url(settings.DATABASE_URL)
    return {
        "executable": str(Path(sys.executable).resolve()),
        "data_directory": str(base),
        "env_file": str(base / ".env"),
        "database": str(Path(url.database).resolve()) if url.drivername.startswith("sqlite") and url.database else url.render_as_string(hide_password=True),
        "qimei_config": os.environ.get("QIMEI_PYTHON_GENERATOR_CONFIG", ""),
        "qimei_state": os.environ.get("QIMEI_SNAPSHOT_PATH") or os.environ.get("QIMEI_STATE_DIR", ""),
        "can_change_database": os.environ.get(DESKTOP_ENV) == "1",
    }


class DatabasePathIn(BaseModel):
    path: str


@router.put("/database-path")
def change_database_path(payload: DatabasePathIn):
    import os
    import json
    from pathlib import Path
    from desktop.common import DESKTOP_DATA_ENV, DESKTOP_ENV, atomic_json

    if os.environ.get(DESKTOP_ENV) != "1":
        raise HTTPException(400, "仅桌面版支持切换本机数据库")
    target = Path(payload.path.strip()).expanduser()
    if not target.is_absolute() or target.suffix.lower() not in (".db", ".sqlite", ".sqlite3"):
        raise HTTPException(400, "请输入数据库文件的绝对路径（.db / .sqlite / .sqlite3）")
    target = target.resolve()
    source = Path(runtime_paths()["database"])
    if target == source:
        return {"ok": True, "restart": False, "path": str(target)}
    # Existing databases are never overwritten or silently selected.
    if target.exists():
        raise HTTPException(409, "目标文件已存在，请使用一个新的文件名；原数据库保留")
    target.parent.mkdir(parents=True, exist_ok=True)
    base = Path(os.environ[DESKTOP_DATA_ENV])
    file = base / "config.json"
    config = json.loads(file.read_text(encoding="utf-8"))
    config["database_path"] = str(target)
    config["database_migrate_from"] = str(source)
    atomic_json(file, config)
    return {"ok": True, "restart": True, "path": str(target)}


@router.post("/reload-env")
def reload_env(db: Session = Depends(get_db)):
    import os
    from pathlib import Path
    from dotenv import dotenv_values
    from admin import runtime_settings as runtime
    from desktop.common import DESKTOP_DATA_ENV

    base = Path(os.environ.get(DESKTOP_DATA_ENV) or Path(__file__).resolve().parents[2])
    values = dotenv_values(base / ".env")
    pending = {}
    for attr in runtime.ENV_FIELDS:
        raw = values.get(attr)
        if raw is None:
            continue
        try:
            value = runtime._coerce(runtime.BY_ATTR[attr], raw)
        except (ValueError, TypeError):
            raise HTTPException(400, ".env 配置无效：" + attr) from None
        pending[attr] = value
    for attr, value in pending.items():
        runtime._ENV_DEFAULTS[attr] = value
        runtime._set_value(attr, value)
    runtime.apply_overrides(db)
    return {"fields": runtime.snapshot(), "paths": runtime_paths()}


@router.put("")
def write_config(payload: UpdateIn, db: Session = Depends(get_db)):
    result = save(db, payload.updates)
    result["fields"] = snapshot()
    return result
