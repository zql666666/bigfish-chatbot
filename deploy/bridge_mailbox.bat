@echo off
setlocal
set "PYTHONIOENCODING=utf-8"
title BigFatFish Mailbox - KEEP THIS WINDOW OPEN

echo ============================================================
echo   BigFatFish MAILBOX  (single file, outbound-only relay)
echo   Keep this window OPEN. No tunnel endpoint needed anymore.
echo ============================================================
echo.

set "PY="
if exist "%~dp0..\venv\Scripts\python.exe" set "PY=%~dp0..\venv\Scripts\python.exe"
if not defined PY for /d %%D in ("C:\Users\Administrator\Desktop\*") do if exist "%%~fD\venv\Scripts\python.exe" set "PY=%%~fD\venv\Scripts\python.exe"
if not defined PY for /d %%D in ("C:\Users\Administrator\Desktop\*") do if exist "%%~fD\.venv\Scripts\python.exe" set "PY=%%~fD\.venv\Scripts\python.exe"
if not defined PY if exist "C:\bigfish\venv\Scripts\python.exe" set "PY=C:\bigfish\venv\Scripts\python.exe"
if not defined PY if exist "C:\Python311\python.exe" set "PY=C:\Python311\python.exe"
if not defined PY if exist "C:\Python312\python.exe" set "PY=C:\Python312\python.exe"
if not defined PY if exist "C:\Python310\python.exe" set "PY=C:\Python310\python.exe"
if not defined PY if exist "C:\Python39\python.exe" set "PY=C:\Python39\python.exe"
if not defined PY for /d %%D in ("C:\Users\Administrator\AppData\Local\Programs\Python\Python3*") do if exist "%%~fD\python.exe" set "PY=%%~fD\python.exe"
if not defined PY set "PY=python"

echo Python : %PY%
echo If the window closes immediately, Python was not found - run: where python
echo.
"%PY%" -c "import sys;p=sys.argv[1];s=open(p,encoding='utf-8',errors='replace').read();M='##BF_'+'MAILBOX_START##';N='##BF_'+'MAILBOX_END##';c=s.split(M)[1].split(N)[0];g={'__name__':'__main__','__file__':p};exec(compile(c,'mailbox','exec'),g)" "%~f0"
echo.
echo Mailbox stopped.
pause
exit /b

##BF_MAILBOX_START##
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BigFatFish mailbox - a tiny outbound-only command relay.

Why: the free Pinggy tunnel expires every 60 min and its hostname changes,
so SSH access keeps evaporating. This script only makes OUTBOUND HTTP calls
to a fixed ntfy.sh topic, so it works through any NAT with no port mapping.

Run it in the DESKTOP session (double-click bridge_mailbox.bat) and keep the
window open. It will:
  * poll a command topic and execute whitelisted, secret-protected commands
  * push the newest NapCat QR image as an attachment whenever it changes
  * reply with results on a separate topic
"""
import glob
import json
import os
import socket
import ssl
import subprocess
import sys
import time
import traceback
import urllib.request

# Some campus/enterprise networks do TLS interception with an expired MITM
# certificate. This relay carries no secrets beyond the shared command token,
# so we tolerate that instead of dying on certificate verification.
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

BASE = 'https://ntfy.sh'
BASE_ALT = 'http://ntfy.sh'
CMD_TOPIC = 'bigfish-cmd-7x9k2q'
FILE_TOPIC = 'bigfish-file-7x9k2q'
REPLY_TOPIC = 'bigfish-reply-7x9k2q'
QR_TOPIC = 'bigfish-qr-7x9k2q'
SECRET = 'BF7X9K2Q-20261105'
POLL_SEC = 5


def now():
    return int(time.time())


def log(msg):
    print('[%s] %s' % (time.strftime('%H:%M:%S'), msg), flush=True)


def find_root():
    here = os.path.dirname(os.path.abspath(__file__))
    cands = [here, os.path.dirname(here)]
    for pat in (r'C:\Users\Administrator\Desktop\*',
                r'C:\Users\Administrator\Desktop\*\*',
                r'C:\*', r'D:\*'):
        try:
            cands += glob.glob(pat)
        except Exception:
            pass
    cands += [r'C:\bigfish', r'C:\Users\Administrator\Desktop\大肥鱼']
    seen = set()
    for c in cands:
        if not c or c in seen:
            continue
        seen.add(c)
        if os.path.isfile(os.path.join(c, 'main.py')) and \
                os.path.isfile(os.path.join(c, 'deploy', 'bridge_mailbox.bat')):
            return c
    for c in cands:
        if c and os.path.isfile(os.path.join(c, 'main.py')):
            return c
    return None


def http(url, data=None, method=None, timeout=20):
    if method is None:
        method = 'POST' if data is not None else 'GET'
    req = urllib.request.Request(url, data=data, method=method)
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        return r.read()


def post_text(topic, text, title=None, timeout=15):
    from urllib.parse import quote
    tail = ('?title=' + quote(title)) if title else ''
    for base in (BASE, BASE_ALT):
        try:
            http(base + '/' + topic + tail, data=text.encode('utf-8'),
                 method='POST', timeout=timeout)
            return True
        except Exception as e:
            log('POST via %s failed: %s' % (base, e))
    return False


def reply(text):
    post_text(REPLY_TOPIC, 'MAILBOX|' + text, title='bigfish-reply')


def poll(topic, since=0):
    """Return (messages, newest_epoch).

    Use a SERVER-SIDE relative window (since=1h) instead of since=all.
    since=all makes ntfy stream the whole backlog, which took ~25s on a busy
    topic and delayed the first command by half a minute. A relative window is
    immune to local/server clock drift, tiny, and returns immediately.
    Caller-side id dedup plus a startup timestamp guard prevent replays.
    """
    raw = None
    for base in (BASE, BASE_ALT):
        url = '%s/%s/json?poll=1&since=1h' % (base, topic)
        try:
            raw = http(url, method='GET', timeout=12).decode('utf-8', 'replace')
            break
        except Exception as e:
            log('poll %s via %s failed: %s' % (topic, base, e))
    if raw is None:
        return [], since
    out, newest = [], since
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith('{'):
            continue
        try:
            m = json.loads(line)
        except Exception:
            continue
        if m.get('event') != 'message':
            continue
        t = int(m.get('time', 0))
        if t > newest:
            newest = t
        out.append(m)
    return out, newest


def find_qr(root):
    pats = [
        os.path.join(root, 'napcat', 'OneKey', 'NapCat.52230.Shell',
                     'versions', '*', 'resources', 'app', 'napcat', 'cache', 'qrcode.png'),
        os.path.join(root, 'napcat', 'OneKey', '*', 'versions', '*',
                     'resources', 'app', 'napcat', 'cache', 'qrcode.png'),
        os.path.join(root, 'napcat', '扫码登录.png'),
    ]
    hits = []
    for p in pats:
        hits += glob.glob(p)
    if not hits:
        return None
    return max(hits, key=lambda f: os.path.getmtime(f))


def push_qr(path, tag='QR'):
    try:
        data = open(path, 'rb').read()
        if len(data) < 800:
            log('QR too small (%d bytes) - placeholder, skip' % len(data))
            return False
        from urllib.parse import quote
        tail = '/%s?filename=qr.png&title=%s' % (
            QR_TOPIC, quote('%s-%d' % (tag, now())))
        for base in (BASE, BASE_ALT):
            try:
                http(base + tail, data=data, method='PUT', timeout=25)
                log('QR pushed: %d bytes (%s) via %s' % (len(data), tag, base))
                return True
            except Exception as e:
                log('QR push via %s failed: %s' % (base, e))
        return False
    except Exception as e:
        log('QR push failed: %s' % e)
        return False


def download_attachment(m):
    att = m.get('attachment') or {}
    u = att.get('url')
    if not u:
        return None
    for candidate in (u, u.replace('https://', 'http://')):
        try:
            return http(candidate, method='GET', timeout=30)
        except Exception:
            continue
    return None


def status_text(root):
    parts = ['host=' + socket.gethostname(), 'root=' + str(root)]
    try:
        r = subprocess.run(['schtasks', '/Query', '/TN', 'bigfish', '/FO', 'LIST'],
                           capture_output=True, text=True, errors='replace', timeout=15)
        parts.append('bigfish_task_rc=%d' % r.returncode)
    except Exception as e:
        parts.append('task_err=%s' % e)
    try:
        r = subprocess.run(['tasklist', '/FI', 'IMAGENAME eq python.exe', '/FO', 'CSV', '/NH'],
                           capture_output=True, text=True, errors='replace', timeout=15)
        parts.append('python_count=%d' % r.stdout.count('python.exe'))
    except Exception:
        pass
    try:
        s = socket.socket()
        s.settimeout(1.0)
        parts.append('port3001=' + ('OPEN' if s.connect_ex(('127.0.0.1', 3001)) == 0 else 'CLOSED'))
        s.close()
    except Exception:
        pass
    q = find_qr(root)
    parts.append('qr=' + (str(os.path.getmtime(q)) if q else 'NONE'))
    return ' | '.join(parts)


def run_cmd(root, text):
    if not text.startswith(SECRET + '|'):
        return
    body = text[len(SECRET) + 1:]
    bits = body.split('|', 1)
    cmd = bits[0].strip().upper()
    arg = bits[1].strip() if len(bits) > 1 else ''
    log('CMD: %s %s' % (cmd, arg[:120]))
    try:
        if cmd == 'STATUS':
            reply('STATUS|' + status_text(root))
        elif cmd == 'QR':
            q = find_qr(root)
            reply('QR|' + ('PUSHED' if (q and push_qr(q, 'MANUAL')) else 'NO_QR'))
        elif cmd == 'RESTART_BOT':
            subprocess.run(['schtasks', '/End', '/TN', 'bigfish'], capture_output=True, timeout=20)
            time.sleep(2)
            r = subprocess.run(['schtasks', '/Run', '/TN', 'bigfish'],
                               capture_output=True, text=True, errors='replace', timeout=20)
            reply('RESTART_BOT|rc=%d|%s' % (r.returncode, (r.stdout or '').strip()[:200]))
        elif cmd == 'STOP_BOT' or cmd == 'START_BOT':
            act = '/End' if cmd == 'STOP_BOT' else '/Run'
            r = subprocess.run(['schtasks', act, '/TN', 'bigfish'],
                               capture_output=True, text=True, errors='replace', timeout=20)
            reply('%s|rc=%d|%s' % (cmd, r.returncode, (r.stdout or '').strip()[:200]))
        elif cmd == 'START_NAPCAT':
            py = os.path.join(root, 'venv', 'Scripts', 'python.exe')
            script = os.path.join(root, 'napcat', 'qr_keepalive.py')
            subprocess.Popen([py, '-u', script], cwd=os.path.join(root, 'napcat'),
                             creationflags=0x00000010)
            reply('START_NAPCAT|launched')
        elif cmd == 'REBOOT':
            subprocess.Popen(['shutdown', '/r', '/t', '15', '/c', 'bigfish mailbox reboot'])
            reply('REBOOT|scheduled in 15s')
        elif cmd == 'RUN':
            r = subprocess.run(arg, shell=True, cwd=root, capture_output=True,
                               text=True, errors='replace', timeout=120)
            reply('RUN|rc=%d|%s|%s' % (r.returncode,
                                       (r.stdout or '')[-1500:], (r.stderr or '')[-500:]))
        else:
            reply('UNKNOWN_CMD|' + cmd)
    except Exception as e:
        reply('CMD_ERROR|%s|%s' % (cmd, e))


def handle_file(root, m):
    title = m.get('title', '')
    if not title.startswith('WRITE|'):
        return
    rel = title.split('|', 1)[1].strip().replace('/', os.sep)
    if rel.startswith('..') or os.path.isabs(rel):
        reply('FILE_REJECT|unsafe path: ' + rel)
        return
    data = download_attachment(m)
    if not data:
        reply('FILE_FAIL|attachment download failed')
        return
    dest = os.path.join(root, rel)
    try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.isfile(dest):
            try:
                import shutil
                shutil.copy2(dest, dest + '.bak')
            except Exception:
                pass
        with open(dest, 'wb') as f:
            f.write(data)
        reply('FILE_OK|%s|%d bytes' % (rel, len(data)))
    except Exception as e:
        reply('FILE_ERROR|%s|%s' % (rel, e))


def main():
    root = find_root()
    log('=' * 60)
    log('BigFatFish MAILBOX starting. ROOT=%s' % root)
    log('secret-protected; command topic = %s' % CMD_TOPIC)
    log('=' * 60)
    startup = now()
    since_cmd = startup
    since_file = startup
    seen_cmd, seen_file = set(), set()
    last_qr_mtime = 0
    last_qr_push = 0
    post_text(REPLY_TOPIC, 'MAILBOX|UP host=%s root=%s ts=%d' %
              (socket.gethostname(), root, startup), title='bigfish-mailbox-up')
    log('Ready - commands are accepted immediately (no startup replay).')
    while True:
        try:
            msgs, since_cmd = poll(CMD_TOPIC, since_cmd)
            for m in msgs:
                mid = m.get('id')
                if mid and mid in seen_cmd:
                    continue
                if mid:
                    seen_cmd.add(mid)
                if int(m.get('time', 0)) < startup - 10:
                    continue  # leftover from before this run; dedup only
                run_cmd(root, m.get('message', ''))

            fmsgs, since_file = poll(FILE_TOPIC, since_file)
            for m in fmsgs:
                mid = m.get('id')
                if mid and mid in seen_file:
                    continue
                if mid:
                    seen_file.add(mid)
                if int(m.get('time', 0)) < startup - 10:
                    continue
                handle_file(root, m)

            if root:
                q = find_qr(root)
                if q:
                    mt = os.path.getmtime(q)
                    changed = mt != last_qr_mtime
                    due = now() - last_qr_push > 55
                    if (changed or due) and mt > last_qr_mtime - 1:
                        if push_qr(q, 'AUTO'):
                            last_qr_mtime = mt
                            last_qr_push = now()
        except KeyboardInterrupt:
            log('bye')
            return 0
        except Exception:
            log('loop error: ' + traceback.format_exc()[-400:])
        time.sleep(POLL_SEC)


if __name__ == '__main__':
    sys.exit(main())
##BF_MAILBOX_END##
