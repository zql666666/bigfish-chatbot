#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
push_to_server.py - 通过 ntfy 信箱把本地改动推到远程服务器并重启 bigfish。

前置条件（必须先用人工完成）：
  1. 服务器上已运行 bridge_mailbox.bat（双击 / 右键管理员，保持窗口开着）。
     它会回 `MAILBOX|UP host=ser522255886944`，本脚本据此确认通道在线。
  2. 本机可访问 ntfy.sh（走系统代理即可）。

流程：
  1. 发 STATUS，等服务器 bridge 回执；若不是服务器（误成本机）则中止。
  2. 逐个把 8 个改动文件以附件形式 PUT 到文件主题，标题 WRITE|<相对路径>。
  3. 校验每个 FILE_OK 回执。
  4. 发 RESTART_BOT，校验 rc=0。
  5. 发 STATUS 出最终报告。

用法：python deploy/push_to_server.py
"""
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)  # 项目根 E:/大肥鱼

BASE = "https://ntfy.sh"
CMD_TOPIC = "bigfish-cmd-7x9k2q"
FILE_TOPIC = "bigfish-file-7x9k2q"
REPLY_TOPIC = "bigfish-reply-7x9k2q"
SECRET = "BF7X9K2Q-20261105"
LOCAL_HOST_HINT = "LAPTOP-QR7J24TE"  # 本机 hostname，误推时识别用
SERVER_HOST_HINT = "ser522255886944"

# ---- 要同步的文件：本地 git 跟踪的全部源码/配置，排除运行时与大目录 ----
# 注意：config.yaml 故意排除——云端保留自己的模型 api_key / web.auth 等密钥，
#       不要被本地 config（含本地 api_key 与随机面板密码）覆盖。
def _collect_sync_files():
    import subprocess as _sp
    try:
        out = _sp.run(["git", "ls-files"], capture_output=True, text=True, cwd=ROOT)
        tracked = [l.strip() for l in out.stdout.splitlines() if l.strip()]
    except Exception:
        tracked = []
    skip_prefixes = ("data/", "napcat/", "models/", "venv/", "__pycache__/",
                     ".workbuddy/", "logs/")
    skip_names = ("config.yaml", "OpenSSH-Win64.zip", "docker-compose.yml",
                  "Dockerfile", ".gitignore")
    skip_ext = (".pyc", ".zip", ".png", ".jpg", ".gif", ".jpeg")
    files = []
    for f in tracked:
        if f.startswith(skip_prefixes) or f in skip_names:
            continue
        if f.endswith(skip_ext) or f.startswith("test_"):
            continue
        files.append(f)
    # 兜底：若 git 不可用（云端无仓库 / 本地未初始化），退回显式列表
    if not files:
        files = [
            "main.py", "core/router.py", "core/auth.py", "core/memory.py",
            "core/tools.py", "core/coder.py", "plugins/chat.py",
            "plugins/coder.py", "web/panel.py", "web/static/index.html",
            "start_bigfish.bat", "启动大肥鱼.bat", "stop_bigfish.bat",
            "deploy/supervise.ps1", "README.md", "config.example.yaml",
        ]
    return files


FILES = _collect_sync_files()


def curl(args, timeout=60):
    cmd = ["curl", "-s", "-m", str(timeout), "-A", "bf-push"] + args
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 10)
        return r.stdout
    except Exception as e:
        return "ERR:" + repr(e)


def post_msg(topic, body, timeout=20):
    return curl(["-X", "POST", "--data-binary", body, BASE + "/" + topic], timeout)


def put_file(relpath, local_path, timeout=90):
    title = "WRITE%7C" + relpath.replace("\\", "/")  # %7C = '|'
    return curl(["-T", local_path, BASE + "/" + FILE_TOPIC + "?title=" + title], timeout)


def get_replies():
    # poll=1 立即返回缓存；since=1h 用服务端相对时间，避免 since=all 把整个
    # backlog 流式吐回来（曾让一次查询挂满 25s）。相对时间不受本地时钟漂移影响。
    raw = curl([BASE + "/" + REPLY_TOPIC + "/json?poll=1&since=1h"], 25)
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


def main():
    print("=" * 60)
    print("BigFatFish -> server deploy  (root=%s)" % ROOT)
    print("=" * 60)

    # ---- 1) 确认 bridge 在线且是服务器 ----
    t0 = int(time.time())
    post_msg(CMD_TOPIC, SECRET + "|STATUS")
    print("[1/5] STATUS 已发，等待服务器回执 ...")
    seen = set()
    host = None
    deadline = t0 + 18
    while time.time() < deadline:
        for m in get_replies():
            mid = m.get("id")
            if mid in seen:
                continue
            seen.add(mid)
            t = int(m.get("time", 0))
            if t < t0:
                continue
            msg = m.get("message", "")
            if "host=" in msg:
                host = msg.split("host=")[1].split()[0]
                print("      回执 host=%s | %s" % (host, msg[:160]))
        if host:
            break
        time.sleep(2.5)

    if not host:
        print("✗ 没有收到任何 bridge 回执。请确认服务器上的 bridge_mailbox.bat 正在运行。")
        sys.exit(2)
    if LOCAL_HOST_HINT in host:
        print("✗ 通道回的是本机 (%s)，不是服务器。请在【服务器】上运行 bridge_mailbox.bat。" % host)
        sys.exit(3)
    print("✓ 通道在线，目标主机=%s" % host)

    # ---- 2) 推送 8 个文件 ----
    print("[2/5] 推送 %d 个文件 ..." % len(FILES))
    ok_files = set()
    t_push = int(time.time())
    for rel in FILES:
        local = os.path.join(ROOT, rel)
        if not os.path.isfile(local):
            print("  ✗ 本地缺失: %s （跳过）" % rel)
            continue
        size = os.path.getsize(local)
        resp = put_file(rel, local)
        if resp.startswith("ERR:") or ("HTTP" in resp and "200" not in resp):
            print("  ✗ 上传失败 %s : %s" % (rel, resp[:120]))
            continue
        print("  ↑ 已发 %-28s %6d B" % (rel, size))
        time.sleep(1.0)

    # 校验 FILE_OK
    print("[3/5] 校验 FILE_OK 回执 ...")
    fseen = set()
    deadline = int(time.time()) + 25
    while time.time() < deadline and len(ok_files) < len(FILES):
        for m in get_replies():
            mid = m.get("id")
            if mid in fseen:
                continue
            fseen.add(mid)
            t = int(m.get("time", 0))
            if t < t_push:
                continue
            msg = m.get("message", "")
            if msg.startswith("FILE_OK|"):
                rel = msg.split("|")[1].replace("\\", "/")
                ok_files.add(rel)
                print("  ✓ %s" % rel)
            elif msg.startswith("FILE_REJECT") or msg.startswith("FILE_FAIL") or msg.startswith("FILE_ERROR"):
                print("  ✗ %s" % msg[:160])
        time.sleep(2.0)

    missing = [f for f in FILES if f not in ok_files]
    if missing:
        print("✗ 以下文件未确认落盘，中止重启以免半成品上线：%s" % missing)
        sys.exit(4)
    print("✓ 8 个文件全部落盘")

    # ---- 4) 重启 bigfish ----
    print("[4/5] 发送 RESTART_BOT ...")
    tr = int(time.time())
    post_msg(CMD_TOPIC, SECRET + "|RESTART_BOT")
    rseen = set()
    restart_ok = False
    deadline = tr + 25
    while time.time() < deadline:
        for m in get_replies():
            mid = m.get("id")
            if mid in rseen:
                continue
            rseen.add(mid)
            t = int(m.get("time", 0))
            if t < tr:
                continue
            msg = m.get("message", "")
            if msg.startswith("RESTART_BOT|"):
                print("  %s" % msg[:200])
                restart_ok = "rc=0" in msg
        if restart_ok:
            break
        time.sleep(2.0)
    if not restart_ok:
        print("✗ 重启回执未确认 rc=0，请到服务器手动检查 bigfish 任务。")
        sys.exit(5)
    print("✓ bigfish 已重启")

    # ---- 5) 最终 STATUS ----
    print("[5/5] 最终 STATUS 报告 ...")
    ts = int(time.time())
    post_msg(CMD_TOPIC, SECRET + "|STATUS")
    sseen = set()
    deadline = ts + 15
    while time.time() < deadline:
        for m in get_replies():
            mid = m.get("id")
            if mid in sseen:
                continue
            sseen.add(mid)
            t = int(m.get("time", 0))
            if t < ts:
                continue
            msg = m.get("message", "")
            if "host=" in msg:
                print("  " + msg)
        time.sleep(2.0)
    print("=" * 60)
    print("完成。若 port3001=CLOSED，说明 NapCat 未起；需服务器桌面会话手动启动并扫码。")


if __name__ == "__main__":
    main()
