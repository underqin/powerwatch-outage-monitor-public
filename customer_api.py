#!/usr/bin/env python3
"""Configure or run the customer API independently of the local admin UI."""
import argparse
from pathlib import Path
from monitor.config import ROOT
from monitor.customer_api import create_customer_api_server, init_settings, rotate_token
from monitor.store import Store


def main():
    parser = argparse.ArgumentParser(description="PowerWatch 客户告警查询 API")
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("init", "rotate-token", "serve"):
        command = commands.add_parser(name)
        command.add_argument("--data-dir", type=Path, default=ROOT / "data")
        if name in ("init", "serve"):
            command.add_argument("--port", type=int, default=8766 if name == "init" else None)
            command.add_argument("--bind", default="127.0.0.1" if name == "init" else None)
        if name == "init":
            command.add_argument("--enable", action="store_true")
            command.add_argument("--allowed-host", action="append")
    args = parser.parse_args()
    try:
        if args.action == "init":
            path = init_settings(args.data_dir, enabled=args.enable, bind=args.bind,
                                 port=args.port, allowed_hosts=args.allowed_host)
            print(f"客户 API 配置已保存：{path}\n令牌仅保存在此私有文件中。")
            return
        if args.action == "rotate-token":
            path = rotate_token(args.data_dir)
            print(f"客户 API 令牌已更换：{path}\n运行中的接口会在下一次请求使用新令牌；游标不变。")
            return
        store = Store(args.data_dir / "monitor.sqlite3", alert_priorities=("P0",),
                      notification_priorities=("P0",))
        try:
            server = create_customer_api_server(store, args.data_dir, port=args.port, bind=args.bind)
            print(f"客户 API 已启动，监听 {server.server_address[0]}:{server.server_port}；仅支持已鉴权的 GET 请求。", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                server.server_close()
        finally:
            store.db.close()
    except (ValueError, OSError):
        parser.exit(1, "客户 API 未启动或配置未修改，请检查端口和私有配置。\n")


if __name__ == "__main__":
    main()
