#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
takeover.py - 云电脑 bridge 上线后的一键接管（在本地运行）。

前置：云电脑上已运行 bridge_mailbox.bat（粘贴 deploy/云端一键启动命令.txt 里那条命令）。

用法：
    python deploy/takeover.py              # 等 300 秒上线
    python deploy/takeover.py --wait 600   # 等 10 分钟

流程：
  1. 反复发 STATUS，直到收到云端的新鲜回执（并排除本机误报）
  2. 把 git 跟踪的全部源码以附件推过去（故意排除 config.yaml，保住云端密钥）
  3. 逐个校验 FILE_OK
  4. 发 START_NAPCAT + RESTART_BOT
  5. 从二维码主题抓最新图片，存到 logs/cloud_qr.png
  6. 发最终 STATUS，报告 3001 / python 进程 / 项目根
"""
import argparse
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BASE = "https://ntfy.sh"
CMD = "bigfish-cmd-7x9k2q"
FILE = "bigfish-file-7x9k2q"
REPLY = "bigfish-reply-7x9k2q"
QR = "bigfish-qr-7x9k2q"
SECRET = "BF7X9K2Q-20261105"
LOCAL_HOST = "LAPTOP-QR7J24TE"
QR_OUT = os.path.join(ROOT, "logs", "cloud_qr.png")


def curl(args, timeout=45):
    try:
        r = subprocess.run(["curl", "-s", "-m", str(timeout), "-A", "bf-takeover"] + args,
                           capture_output=True, text=True, errors="replace",
                           timeout=timeout + 8)
        return r.stdout
    except Exception as e:
        return "ERR:" + repr(e)


def post(topic, body):
    return curl(["-X", "POST", "--data-binary", body, BASE + "/" + topic], 20)


def msgs(topic, since="1h"):
    """Read cached messages without streaming (poll=1) or clock-drift issues."""
    raw = curl([BASE + "/" + topic + "/json?poll=1&since=" + since], 25)
    out = []
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            m = json.loads(line)
        except Exception:
            continue
        if m.get("event") == "message":
            out.append(m)
    return out


def collect_files():
    r = subprocess.run(["git", "ls-files"], capture_output=True, text=True, cwd=ROOT)
    tracked = [l.strip() for l in r.stdout.splitlines() if l.strip()]
    skip_p = ("data/", "napcat/", "models/", "venv/", "__pycache__/", ".workbuddy/", "logs/")
    skip_n = ("config.yaml", "OpenSSH-Win64.zip", "docker-compose.yml", "Dockerfile", ".gitignore")
    skip_e = (".pyc", ".zip", ".png", ".jpg", ".gif", ".jpeg")
    files = [f for f in tracked
             if not f.startswith(skip_p) and f not in skip_n
             and not f.endswith(skip_e) and not f.startswith("test_")]
    if not files:
        files = ["main.py", "core/router.py", "core/auth.py", "core/memory.py",
                 "core/tools.py", "core/coder.py", "plugins/chat.py",
                 "plugins/coder.py", "web/panel.py", "web/static/index.html",
                 "deploy/bridge_mailbox.bat", "deploy/supervise.ps1"]
    return files


def wait_online(seconds):
    print("[1/6] 等待云电脑上线（最多 %d 秒，反复发 STATUS 探测）..." % seconds, flush=True)
    deadline = time.time() + seconds
    seen = set()
    while time.time() < deadline:
        t_send = int(time.time())
        post(CMD, SECRET + "|STATUS")
        for _ in range(3):
            time.sleep(3)
            for m in msgs(REPLY):
                mid = m.get("id")
                if mid in seen:
                    continue
                seen.add(mid)
                if int(m.get("time", 0)) < t_send - 2:
                    continue
                msg = m.get("message", "")
                if "STATUS|" not in msg and "MAILBOX|UP" not in msg:
                    continue
                if "host=" not in msg:
                    continue
                host = msg.split("host=")[1].split()[0].rstrip("|")
                if LOCAL_HOST in host:
                    print("    (跳过本机回执)", flush=True)
                    continue
                print("    ✓ 云端在线:", msg[:200], flush=True)
                return host
        print("    仍未上线，继续等待 ...", flush=True)
    return None


def push_files(files):
    print("[2/6] 推送 %d 个源码文件（不覆盖云端 config.yaml）..." % len(files), flush=True)
    t_push = int(time.time())
    for rel in files:
        local = os.path.join(ROOT, rel)
        if not os.path.isfile(local):
            print("    ✗ 本地缺失", rel, flush=True)
            continue
        title = "WRITE%7C" + rel.replace("\\", "/")
        curl(["-T", local, BASE + "/" + FILE + "?title=" + title], 60)
        print("    ↑", rel, flush=True)
        time.sleep(0.7)
    print("[3/6] 校验 FILE_OK 回执 ...", flush=True)
    ok, seen = set(), set()
    deadline = time.time() + 60
    while time.time() < deadline and len(ok) < len(files):
        for m in msgs(REPLY):
            mid = m.get("id")
            if mid in seen:
                continue
            seen.add(mid)
            if int(m.get("time", 0)) < t_push - 2:
                continue
            msg = m.get("message", "")
            if msg.startswith("FILE_OK|"):
                ok.add(msg.split("|")[1].replace("\\", "/"))
            elif msg.startswith("FILE_REJECT") or msg.startswith("FILE_ERROR"):
                print("    ✗", msg[:140], flush=True)
        time.sleep(2.5)
    missing = [f for f in files if f not in ok]
    print("    ✓ 已确认落盘 %d/%d" % (len(ok), len(files)), flush=True)
    return missing


def start_services():
    print("[4/6] 启动 NapCat 并重启大肥鱼 ...", flush=True)
    for cmd in ("START_NAPCAT", "RESTART_BOT"):
        post(CMD, SECRET + "|" + cmd)
        time.sleep(3)
    for m in msgs(REPLY)[-15:]:
        msg = m.get("message", "")
        if msg.startswith(("START_NAPCAT|", "RESTART_BOT|", "CMD_ERROR|")):
            print("   ", msg[:180], flush=True)


def fetch_qr():
    print("[5/6] 抓取云端登录二维码 ...", flush=True)
    os.makedirs(os.path.dirname(QR_OUT), exist_ok=True)
    hits = [m for m in msgs(QR, "6h") if m.get("attachment")]
    if not hits:
        print("    (暂无二维码，NapCat 可能还没生成)", flush=True)
        return False
    m = max(hits, key=lambda x: x.get("time", 0))
    url = m["attachment"]["url"]
    try:
        subprocess.run(["curl", "-s", "-m", "40", "-o", QR_OUT, url], timeout=50)
        size = os.path.getsize(QR_OUT) if os.path.exists(QR_OUT) else 0
        print("    ✓ 二维码已保存:", QR_OUT, size, "bytes", flush=True)
        return size > 800
    except Exception as e:
        print("    ✗ 下载失败:", e, flush=True)
        return False


def final_status():
    print("[6/6] 最终状态 ...", flush=True)
    t = int(time.time())
    post(CMD, SECRET + "|STATUS")
    deadline = time.time() + 25
    seen = set()
    while time.time() < deadline:
        for m in msgs(REPLY):
            mid = m.get("id")
            if mid in seen:
                continue
            seen.add(mid)
            if int(m.get("time", 0)) < t - 2:
                continue
            msg = m.get("message", "")
            if "STATUS|" in msg:
                print("   ", msg[:300], flush=True)
                return
        time.sleep(3)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--wait", type=int, default=300, help="等待上线的秒数")
    a = ap.parse_args()
    print("=" * 64)
    print("大肥鱼 → 云电脑 一键接管")
    print("=" * 64)
    host = wait_online(a.wait)
    if not host:
        print("\n✗ 云端未上线。请先在云电脑桌面粘贴那条一键命令，并保持黑窗口开着。")
        sys.exit(2)
    files = collect_files()
    missing = push_files(files)
    if missing:
        print("✗ 以下文件未确认落盘，中止启动以免半成品上线:", missing)
        sys.exit(3)
    start_services()
    has_qr = fetch_qr()
    final_status()
    print("=" * 64)
    if has_qr:
        print("二维码:", QR_OUT, "→ 用手机 QQ 扫码")
    print("若 port3001=CLOSED，先扫码登录 NapCat，QQ 会自动连上。")
    print("=" * 64)


if __name__ == "__main__":
    main()
