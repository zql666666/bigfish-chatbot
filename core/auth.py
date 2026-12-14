"""
Web 控制台登录鉴权。

设计取舍：
  · 不引入任何第三方依赖，用标准库 PBKDF2-HMAC-SHA256 存密码散列。
  · 密码绝不写进 config.yaml（那会被提交进 git），优先级为：
        环境变量 BIGFISH_PANEL_PASSWORD
        > config.yaml 的 web.auth.password（显式填写时）
        > data/panel_auth.json（首次自动生成，已在 .gitignore 里）
  · 首次启用且没给密码时，自动生成随机密码，写进 panel_auth.json，
    并把明文**只在启动日志里打印一次**，之后任何人（包括代码）都读不到。
  · 会话令牌只存内存，重启即失效，需要重新登录。

对外主要接口：PanelAuth.verify / login / check / logout。
"""
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from typing import Optional

COOKIE_NAME = "bf_session"
_ITERATIONS = 200_000


def _pbkdf2(password: str, salt_hex: str) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), _ITERATIONS
    ).hex()


class PanelAuth:
    def __init__(self, cfg: Optional[dict] = None, data_dir: str = "data") -> None:
        cfg = cfg or {}
        self.enabled = bool(cfg.get("enabled", True))
        self.username = str(cfg.get("username") or "admin")
        self.session_hours = max(0.1, float(cfg.get("session_hours", 24)))
        self._lock = threading.Lock()
        self._sessions: dict[str, float] = {}
        self._salt = ""
        self._hash = ""
        self._source = "file"
        # 首次自动生成的明文，只给启动日志打印一次用
        self.initial_password: YOUR_PASSWORD = None

        if not os.path.isabs(data_dir):
            data_dir = os.path.join(os.getcwd(), data_dir)
        self.data_dir = data_dir
        self.auth_file = os.path.join(data_dir, "panel_auth.json")

        env_pw = os.environ.get("BIGFISH_PANEL_PASSWORD")
        cfg_pw = str(cfg.get("password") or "")
        configured = env_pw or cfg_pw
        if configured:
            self._source = "env" if env_pw else "config"
            self._salt = secrets.token_hex(16)
            self._hash = _pbkdf2(configured, self._salt)
        else:
            self._load_or_create()

    # -------------------------------------------------------------- 密码文件
    def _load_or_create(self) -> None:
        os.makedirs(self.data_dir, exist_ok=True)
        if os.path.exists(self.auth_file):
            try:
                with open(self.auth_file, "r", encoding="utf-8") as f:
                    obj = json.load(f)
                salt, digest = obj["salt"], obj["hash"]
                # 校验一下字段合法，避免坏文件把面板锁死
                if len(salt) >= 16 and len(digest) == 64:
                    self._salt, self._hash = salt, digest
                    self.username = obj.get("username") or self.username
                    return
            except Exception:
                pass  # 文件坏了就重建
        pw = secrets.token_urlsafe(12)
        self._salt = secrets.token_hex(16)
        self._hash = _pbkdf2(pw, self._salt)
        self.initial_password = pw
        self._save()

    def _save(self) -> None:
        tmp = self.auth_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"username": self.username, "salt": self._salt,
                       "hash": self._hash, "hint": "改密码请删掉本文件后重启，或用环境变量 BIGFISH_PANEL_PASSWORD"},
                      f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.auth_file)

    # -------------------------------------------------------------- 鉴权
    def verify(self, username: str, password: str) -> bool:
        if not self.enabled:
            return True
        if not hmac.compare_digest(str(username or ""), self.username):
            # 用户名不对也做一次 pbkdf2，避免用响应时间探测用户名
            _pbkdf2(password or "", self._salt or "00" * 16)
            return False
        return hmac.compare_digest(_pbkdf2(password or "", self._salt), self._hash)

    def login(self, username: str, password: str) -> Optional[str]:
        if not self.verify(username, password):
            return None
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._prune_locked()
            self._sessions[token] = time.time() + self.session_hours * 3600
        return token

    def check(self, token: Optional[str]) -> bool:
        if not self.enabled:
            return True
        if not token:
            return False
        with self._lock:
            self._prune_locked()
            exp = self._sessions.get(token)
            return bool(exp and exp > time.time())

    def logout(self, token: Optional[str]) -> None:
        if not token:
            return
        with self._lock:
            self._sessions.pop(token, None)

    def _prune_locked(self) -> None:
        now = time.time()
        for k in [k for k, v in self._sessions.items() if v <= now]:
            self._sessions.pop(k, None)

    # -------------------------------------------------------------- 工具
    @staticmethod
    def token_from_request(request) -> Optional[str]:
        """Cookie 优先；脚本调用可用 Authorization: Bearer <token>。"""
        tok = request.cookies.get(COOKIE_NAME)
        if tok:
            return tok
        hdr = request.headers.get("authorization", "")
        if hdr.lower().startswith("bearer "):
            return hdr[7:].strip()
        return None

    def describe(self) -> dict:
        return {
            "enabled": self.enabled,
            "username": self.username,
            "session_hours": self.session_hours,
            "password_source": self._source,
        }


def build_panel_auth(config: dict):
    """从主配置构造鉴权对象，并把一次性密码打印出来。"""
    web_cfg = (config or {}).get("web", {}) or {}
    auth_cfg = web_cfg.get("auth", {}) or {}
    auth = PanelAuth(auth_cfg, data_dir="data")
    if auth.enabled:
        if auth.initial_password:
            YOUR_PASSWORD"[web] 🔐 控制台鉴权已开启，首次自动生成的密码（只显示这一次）：")
            print(f"[web]     用户：{auth.username}")
            print(f"[web]     密码：{auth.initial_password}")
            print(f"[web]     已存到 {auth.auth_file}（不会进 git）。")
            print("[web]     想换成自己的密码：设环境变量 BIGFISH_PANEL_PASSWORD 后重启，"
                  "或在 config.yaml 的 web.auth.password 里填。")
        else:
            print(f"[web] 🔐 控制台鉴权已开启（用户 {auth.username}）")
    else:
        print("[web] ⚠️ 控制台鉴权未开启，请勿把 host 改成 0.0.0.0")
    return auth
