"""Set up QQ Mail in a local Windows console. No credentials in CLI arguments."""

import argparse
import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.connectors.qqmail_auth import PENDING, GmailError, Login, QQVault, configure


def main():
    parser = argparse.ArgumentParser(description="配置 TaskMind 的 QQ 邮箱只读连接")
    parser.add_argument(
        "--clear-pending", action="store_true", help="清除未绑定的授权码"
    )
    args = parser.parse_args()
    if args.clear_pending:
        QQVault().delete(PENDING)
        print("已清除待用凭据。已绑定的连接请在桌面端断开。")
        return
    if not sys.stdin.isatty():
        raise GmailError("请在本机交互式终端输入，不支持从文件或管道传入凭据。")
    address = input("QQ 邮箱地址或 QQ 号：").strip().lower()
    if address.isdigit():
        address += "@qq.com"
    code = getpass.getpass("QQ 邮箱客户端授权码（输入隐藏）：").strip().replace(" ", "")
    configure(Login(address, code))
    print("只读打开收件箱成功，凭据已存入 Windows。请在「设置 → 连接」连接 QQ 邮箱。")


if __name__ == "__main__":
    try:
        main()
    except GmailError as exc:
        raise SystemExit(str(exc)) from None
