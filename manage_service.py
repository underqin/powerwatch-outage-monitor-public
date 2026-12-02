#!/usr/bin/env python3
"""Manage a per-user macOS LaunchAgent; no root privileges needed."""
import argparse
import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path
from monitor.config import MAILBOX, ROOT

LABEL = "com.powerwatch.tpu-monitor"


def main():
    parser = argparse.ArgumentParser(description="PowerWatch macOS 后台服务")
    parser.add_argument("action", choices=["install", "uninstall", "status"])
    args = parser.parse_args()
    if sys.platform != "darwin":
        raise SystemExit("此脚本用于 macOS。Linux 可使用 deploy/powerwatch.service。")
    os.umask(0o077)
    path = Path.home() / "Library" / "LaunchAgents" / (LABEL + ".plist")
    domain = f"gui/{os.getuid()}"
    target = domain + "/" + LABEL
    if args.action == "status":
        result = subprocess.run(["launchctl", "print", target], capture_output=True, text=True)
        if result.returncode:
            print("后台服务未安装或未运行。")
        else:
            for line in result.stdout.splitlines():
                if any(key in line for key in ("state =", "pid =", "last exit code =", "program =")):
                    print(line.strip())
        return
    if path.exists():
        existing = plistlib.loads(path.read_bytes())
        if str(ROOT / "app.py") not in existing.get("ProgramArguments", []):
            raise SystemExit("同名后台服务属于其他目录，未修改。")
    if args.action == "uninstall":
        subprocess.run(["launchctl", "bootout", target], capture_output=True)
        path.unlink(missing_ok=True)
        print("已卸载后台服务；本地邮件记录与授权文件保留。")
        return
    logs = ROOT / "data" / "logs"
    logs.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "Label": LABEL, "ProgramArguments": [sys.executable, str(ROOT / "app.py")],
        "WorkingDirectory": str(ROOT), "RunAtLoad": True, "KeepAlive": True,
        "ThrottleInterval": 15, "StandardOutPath": str(logs / "service.log"),
        "StandardErrorPath": str(logs / "error.log"), "Umask": 0o077,
        "EnvironmentVariables": {"PYTHONUNBUFFERED": "1"}}
    if MAILBOX:
        document["EnvironmentVariables"]["POWERWATCH_MAILBOX"] = MAILBOX
    with path.open("wb") as stream:
        plistlib.dump(document, stream)
    os.chmod(path, 0o600)
    subprocess.run(["launchctl", "bootout", target], capture_output=True)
    # bootout completes asynchronously; launchd can briefly reject the same label.
    for attempt in range(5):
        result = subprocess.run(["launchctl", "bootstrap", domain, str(path)], capture_output=True, text=True)
        if result.returncode == 0:
            break
        if attempt < 4:
            time.sleep(0.5 * (attempt + 1))
    if result.returncode:
        raise SystemExit("启动后台服务失败：" + result.stderr.strip())
    print("后台服务已安装，登录后自动启动，进程退出后自动重启。")
    print("控制台：http://127.0.0.1:8765")


if __name__ == "__main__":
    main()
