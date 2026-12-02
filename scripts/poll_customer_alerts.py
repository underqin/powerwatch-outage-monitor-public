#!/usr/bin/env python3
"""Read-only local API example: no Gmail, model, or notification channel calls."""
import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from monitor.customer_api import load_settings
from monitor.http_client import NoRedirect


class ReadError(Exception):
    def __init__(self, status=0):
        self.status = status
        super().__init__(f"HTTP {status}" if status else "本机接口连接失败或响应无效")


class LocalClient:
    def __init__(self, directory):
        self.directory = directory
        # Local queries must not send credentials through a system proxy.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def get(self, path):
        config = load_settings(self.directory)
        if not config["enabled"]:
            raise ValueError("本地客户 API 未启用")
        url = f"http://127.0.0.1:{config['port']}" + path
        request = urllib.request.Request(url, headers={"Authorization": "Bearer " + config["token"]})
        try:
            with self.opener.open(request, timeout=10) as response:
                value = json.load(response)
            if not isinstance(value, dict):
                raise ValueError
            return value
        except urllib.error.HTTPError as error:
            error.close()
            raise ReadError(error.code) from None
        except (urllib.error.URLError, OSError, ValueError):
            raise ReadError() from None


def fetch_alerts(client, cursor=None):
    """Finish every page before committing the caller's next polling cursor."""
    items, visited = [], set()
    while True:
        query = {"limit": 100}
        if cursor is not None:
            query["cursor"] = cursor
        page = client.get("/v1/alerts?" + urlencode(query))
        rows, next_cursor, more = page.get("items"), page.get("next_cursor"), page.get("has_more")
        if (not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows)
                or not isinstance(next_cursor, str) or not next_cursor or type(more) is not bool):
            raise ReadError()
        items.extend(rows)
        if not more:
            return items, next_cursor
        if next_cursor == cursor or next_cursor in visited:
            raise ReadError()  # Invalid pages must not cause an infinite busy loop.
        visited.add(next_cursor)
        cursor = next_cursor


def show_alerts(items, mode, round_number, *, full_json=False):
    timestamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    label = "历史告警" if mode == "history" else "本轮取到的告警"
    print(f"\n[{timestamp} 北京时间] 第 {round_number} 轮，{label}：{len(items)} 条", flush=True)
    if full_json:
        print(json.dumps(items, ensure_ascii=False, indent=2), flush=True)
        return
    for index, alert in enumerate(items, 1):
        duration = alert.get("duration_minutes")
        print(f"{index}. {alert.get('title')}  [{alert.get('id')}]", flush=True)
        print("   开始：" + (alert.get("start_time") or "尚未提供")
              + "；结束：" + (alert.get("end_time") or "尚未提供")
              + "；时长：" + (str(duration) + " 分钟" if duration is not None else "尚未提供"), flush=True)
        print("   region：" + ("、".join(alert.get("regions", [])) or "未提供")
              + "；zone：" + ("、".join(alert.get("zones", [])) or "未提供")
              + "；cell：" + ("、".join(alert.get("cells", [])) or "未提供"), flush=True)


def run(client, *, mode="history", interval=5, cycles=0, full_json=False):
    cursor, round_number, last_success = None, 0, False
    print(f"只读本地测试：{mode} 模式，每 {interval:g} 秒查询；Ctrl+C 停止。"
          "时间字段为 UTC（Z）；不会发送客户通知。", flush=True)
    while cycles == 0 or round_number < cycles:
        started = time.monotonic()
        round_number += 1
        last_success = False
        try:
            items, next_cursor = fetch_alerts(client, cursor if mode == "incremental" else None)
            show_alerts(items, mode, round_number, full_json=full_json)
            if mode == "incremental":
                cursor = next_cursor
            last_success = True
        except ReadError as error:
            print(f"第 {round_number} 轮查询失败（{error}），保留原游标。", file=sys.stderr, flush=True)
            if error.status and error.status < 500:
                print("请核对服务、鉴权或游标后重新运行；未跳过积压告警。", file=sys.stderr, flush=True)
                return 1
        if cycles and round_number >= cycles:
            break
        # No overlapping requests. If a request is slow, start the next round
        # after at least one second instead of creating a busy retry loop.
        time.sleep(max(1, interval - (time.monotonic() - started)))
    return 0 if last_success else 1


def main():
    parser = argparse.ArgumentParser(description="每 5 秒只读查询本地 PowerWatch 告警 API")
    parser.add_argument("--mode", choices=("history", "incremental"), default="history",
                        help="history 每轮查看全部历史；incremental 首轮历史、后续只新增")
    parser.add_argument("--interval", type=float, default=5, help="轮询间隔秒数，默认 5")
    parser.add_argument("--cycles", type=int, default=0, help="查询轮数；0 持续运行直到 Ctrl+C")
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data",
                        help="含 customer_api.json 的私有目录，默认使用本项目 data")
    parser.add_argument("--json", action="store_true", help="显示完整告警 JSON 字段")
    args = parser.parse_args()
    if not 1 <= args.interval <= 3600 or args.cycles < 0:
        parser.error("interval 必须为 1–3600 秒，cycles 不能为负数")
    try:
        return run(LocalClient(args.data_dir), mode=args.mode, interval=args.interval,
                   cycles=args.cycles, full_json=args.json)
    except KeyboardInterrupt:
        print("\n已停止只读查询。", flush=True)
        return 0
    except (ValueError, OSError):
        print("本地 API 配置无法读取，请检查私有配置；未输出令牌。", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
