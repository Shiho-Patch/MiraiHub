"""插件命令行：`python -m admin.plugin_cli <命令>`。

    python -m admin.plugin_cli list
    python -m admin.plugin_cli install path/to/qwenwork.zip [--replace]
    python -m admin.plugin_cli uninstall <id> [--force]
    python -m admin.plugin_cli enable <id>
    python -m admin.plugin_cli disable <id>
    python -m admin.plugin_cli pack <id> [out.zip]

装卸启停**都要重启才生效**（`python main.py --restart`）。
"""
from __future__ import annotations

import argparse
import json
import sys


def _print(items) -> None:
    print(json.dumps(items, ensure_ascii=False, indent=2, default=str))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m admin.plugin_cli")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="列出内建 + 已安装插件")
    install = sub.add_parser("install", help="从 zip 安装插件")
    install.add_argument("zip")
    install.add_argument("--replace", action="store_true")
    install.add_argument("--override", action="store_true",
                         help="允许覆盖同名的内建平台（改完内建源码 → 打包 → 导入即更新）")
    uninstall = sub.add_parser("uninstall", help="卸载插件")
    uninstall.add_argument("id")
    uninstall.add_argument("--force", action="store_true")
    for name in ("enable", "disable"):
        node = sub.add_parser(name, help="%s插件" % ("启用" if name == "enable" else "停用"))
        node.add_argument("id")
    pack = sub.add_parser("pack", help="把插件打成 zip")
    pack.add_argument("id")
    pack.add_argument("out", nargs="?")
    restore = sub.add_parser("restore-purge", help="从卸载快照恢复模型配置与定时任务")
    restore.add_argument("snapshot")

    args = parser.parse_args(argv)
    from admin.platform import plugin

    try:
        if args.command == "list":
            _print(plugin.list_plugins())
        elif args.command == "install":
            _print(plugin.install_from_zip(args.zip, replace=args.replace,
                                           override=args.override))
        elif args.command == "uninstall":
            _print(plugin.uninstall(args.id, force=args.force))
        elif args.command in ("enable", "disable"):
            _print(plugin.set_enabled(args.id, args.command == "enable"))
        elif args.command == "pack":
            print(str(plugin.pack(args.id, args.out)))
        elif args.command == "restore-purge":
            _print(plugin.restore_purge(args.snapshot))
    except plugin.PluginError as exc:
        print("❌ %s" % exc, file=sys.stderr)
        return 2
    if getattr(args, "command", "") not in ("list", "pack", "restore-purge"):
        print("提示：安装/启停要重启才生效 —— python main.py --restart", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
