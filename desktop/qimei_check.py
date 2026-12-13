"""Single controlled issuance diagnostic for the actual bundled interpreter."""
def run_check(output):
    import os
    import re
    from pathlib import Path
    from desktop.common import atomic_json, data_dir
    from desktop.marvis_config import configure_marvis

    os.environ["WORKBUDDY_DESKTOP"] = "1"
    configure_marvis(data_dir())
    try:
        from admin.platform.marvis.core import qimei_assign, qimei_generate
        config = qimei_generate.load_config(os.environ["QIMEI_PYTHON_GENERATOR_CONFIG"])
        value = qimei_assign.generate_real_qimei()
        ok = bool(re.fullmatch(r"[0-9a-f]{24}3000[0-9a-f]{8}", value))
        result = {"ok": ok, "app_key": config["app_key"], "qimei_shape_valid": ok,
                  "frozen": bool(getattr(__import__("sys"), "frozen", False))}
    except Exception as exc:
        result = {"ok": False, "error_type": type(exc).__name__, "error": str(exc)[:160]}
    atomic_json(Path(output), result)
    return 0 if result["ok"] else 1
