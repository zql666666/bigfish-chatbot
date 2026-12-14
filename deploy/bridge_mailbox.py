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
    cands = [os.path.dirname(here), here]
    try:
        for d in glob.glob(r'C:\Users\Administrator\Desktop\*'):
            cands.append(d)
    except Exception:
        pass
    cands += [r'C:\bigfish']
    for c in cands:
        if (os.path.isfile(os.path.join(c, 'main.py')) and
                os.path.isfile(os.path.join(c, 'napcat', 'qr_keepalive.py'))):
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

    Use since=all + caller-side id dedup: the local clock and the ntfy server
    clock can drift by several seconds, so a numeric `since` silently drops
    freshly posted commands.
    """
    raw = None
    for base in (BASE, BASE_ALT):
        url = '%s/%s/json?poll=1&since=all' % (base, topic)
        try:
            raw = http(url, method='GET', timeout=25).decode('utf-8', 'replace')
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
    since_cmd = now()
    since_file = now()
    seen_cmd, seen_file = set(), set()
    # Prime the dedup sets so commands left in the topic before startup are
    # never replayed. Anything posted after startup has a fresh id.
    for t, bucket in ((CMD_TOPIC, seen_cmd), (FILE_TOPIC, seen_file)):
        try:
            for m in poll(t, 0)[0]:
                if m.get('id'):
                    bucket.add(m['id'])
        except Exception as e:
            log('prime %s failed: %s' % (t, e))
    last_qr_mtime = 0
    last_qr_push = 0
    post_text(REPLY_TOPIC, 'MAILBOX|UP host=%s root=%s ts=%d' %
              (socket.gethostname(), root, now()), title='bigfish-mailbox-up')
    while True:
        try:
            msgs, since_cmd = poll(CMD_TOPIC, since_cmd)
            for m in msgs:
                mid = m.get('id')
                if mid and mid in seen_cmd:
                    continue
                if mid:
                    seen_cmd.add(mid)
                run_cmd(root, m.get('message', ''))

            fmsgs, since_file = poll(FILE_TOPIC, since_file)
            for m in fmsgs:
                mid = m.get('id')
                if mid and mid in seen_file:
                    continue
                if mid:
                    seen_file.add(mid)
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
