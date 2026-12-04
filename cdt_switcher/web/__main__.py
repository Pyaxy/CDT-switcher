"""CLI entrypoint for `python -m cdt_switcher.web` utilities."""

from __future__ import annotations

import argparse
import getpass
import sys

from .auth import hash_password


def _cmd_hash_password(use_stdin: bool) -> int:
    if use_stdin:
        raw = sys.stdin.readline()
        password = raw.rstrip("\r\n")
        if not password:
            print("错误：标准输入未提供密码。", file=sys.stderr)
            return 1
    else:
        try:
            password = getpass.getpass("输入 Web UI 密码: ")
            confirm = getpass.getpass("再次输入以确认: ")
        except (EOFError, KeyboardInterrupt):
            print("\n已取消。", file=sys.stderr)
            return 1
        if not password:
            print("错误：密码不能为空。", file=sys.stderr)
            return 1
        if password != confirm:
            print("错误：两次输入的密码不一致。", file=sys.stderr)
            return 1
    print(hash_password(password))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m cdt_switcher.web",
        description="CDT-switcher Web UI 管理工具",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p_hash = sub.add_parser(
        "hash-password",
        help="生成适用于 config.yaml web_ui.password 的 scrypt 密码哈希",
    )
    p_hash.add_argument(
        "--stdin",
        action="store_true",
        help="从标准输入读取单行密码（适用于脚本或非交互式环境）",
    )
    args = parser.parse_args(argv)
    if args.command == "hash-password":
        return _cmd_hash_password(args.stdin)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
