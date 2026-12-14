"""
角色卡存储 —— 不同群、不同用户用不同的人设和不同的话痨程度。

作用域（三层，逐层继承，后者覆盖前者）：

    global              默认卡（config.yaml 的 chat.persona 兜底）
    group:<群号>        某个群的专属卡
    user:<QQ号>         某个用户的专属卡（优先级最高）

覆盖规则是**稀疏覆盖**：卡里没写的字段自动继承上层，写了的才生效。
所以在面板上改一张群卡时，不用把所有人设字段都抄一遍。

另外还存了一张 settings 键值表，用来放「可以随时改、不用重启」的热参数
（回复概率、热度加成、主动发言参数……），config.yaml 只做首次启动时的默认值。

数据落 SQLite（data/profiles.db），进程重启不丢。
"""
import json
import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles (
    scope      TEXT NOT NULL,
    scope_id   TEXT NOT NULL,
    data       TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (scope, scope_id)
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

# ------------------------------------------------------------------ 字段定义
# scope 用于决定这张卡对谁生效；类型用于校验前端传来的值。
FIELD_SPECS: Dict[str, Dict[str, Any]] = {
    "name":              {"type": "str",  "label": "名字",       "hint": "角色名，会代进 prompt 的 {name}"},
    "nicknames":         {"type": "list", "label": "别名昵称",   "hint": "群里喊任意一个都算点名。一行一个，可多个"},
    "identity":          {"type": "str",  "label": "身份",       "hint": "一句话身份描述，代进 {identity}"},
    "prompt":            {"type": "text", "label": "人设提示词", "hint": "留空则继承上层。写 {name} {identity} 会被替换"},
    "memes":             {"type": "list", "label": "梗库",       "hint": "一行一个，留空继承"},
    "prefixes":          {"type": "list", "label": "开头语气词", "hint": "一行一个"},
    "suffixes":          {"type": "list", "label": "结尾语气词", "hint": "一行一个"},
    "endings":           {"type": "list", "label": "结尾语",     "hint": "一行一个"},
    "emojis":            {"type": "list", "label": "表情",       "hint": "一行一个"},
    "meme_rate":         {"type": "num",  "label": "插梗概率",   "hint": "0~1，默认 0.15"},
    "emoji_rate":        {"type": "num",  "label": "加表情概率", "hint": "0~1，默认 0.35"},
    "max_msg_len":       {"type": "int",  "label": "单条字数上限","hint": "超过就拆成多条发，默认 120"},
    "split_enabled":     {"type": "bool", "label": "拆成多条发", "hint": "关掉就永远只发一条"},
    "reply_probability": {"type": "num",  "label": "回复概率",   "hint": "群里没点名时插话的概率 0~1"},
    "require_at":        {"type": "bool", "label": "必须@才回",  "hint": "开=true 时群里不点名一律不理"},
    "heat_bonus":        {"type": "num",  "label": "热度加成",   "hint": "热度对回复概率的放大系数，默认 0.15"},
    "proactive_enabled": {"type": "bool", "label": "允许主动冒泡","hint": "这个群/这个人允许它主动搭话"},
    "permission":        {"type": "str",  "label": "权限等级",   "hint": "guest/member/admin/owner，空=继承"},
    "greeting":          {"type": "str",  "label": "打招呼",     "hint": "被叫到时先发这句（可空）"},
    "notes":             {"type": "str",  "label": "备注",       "hint": "给自己看的备注"},
}

# 面板可热改的全局参数（config.yaml 只提供启动时的默认值）
DEFAULT_SETTINGS: Dict[str, Any] = {
    "reply.default_probability": 0.02,
    "reply.heat_bonus": 0.15,
    "reply.require_at": False,
    "delivery.ack_rate": 0.22,
    "delivery.followup_rate": 0.10,
    "delivery.extra_split_rate": 0.35,
    "proactive.enabled": False,
    "proactive.idle_minutes": 180,
    "proactive.max_per_day": 6,
    "proactive.min_gap_minutes": 90,
    "proactive.max_unanswered": 3,
    "proactive.cooldown_minutes": 360,
    "proactive.heat_threshold": 0.05,
    "proactive.check_interval": 60,
}


def _coerce(field: str, value: Any) -> Any:
    """按字段类型转换值，失败就返回 None（表示忽略这个字段）。"""
    spec = FIELD_SPECS.get(field)
    if not spec:
        return None
    t = spec["type"]
    try:
        if t == "str":
            return str(value)
        if t == "text":
            return str(value)
        if t == "list":
            if isinstance(value, list):
                return [str(x) for x in value if str(x).strip()]
            if isinstance(value, str):
                return [ln.strip() for ln in value.splitlines() if ln.strip()]
            return None
        if t == "num":
            return float(value)
        if t == "int":
            return int(float(value))
        if t == "bool":
            if isinstance(value, bool):
                return value
            return str(value).strip().lower() in ("1", "true", "yes", "on", "是")
    except (TypeError, ValueError):
        return None
    return None


class ProfileStore:
    """角色卡 + 热参数的 SQLite 存储（线程安全）。"""

    def __init__(self, cfg: Optional[dict] = None) -> None:
        cfg = cfg or {}
        db_path = cfg.get("db", "data/profiles.db")
        if not os.path.isabs(db_path):
            db_path = os.path.join(os.getcwd(), db_path)
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self.db_path = db_path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()
        # 每次写入 +1，PersonaResolver 靠它判断缓存要不要重建
        self.version = 0

    # ------------------------------------------------------------- 角色卡
    def get(self, scope: str, scope_id: str = "") -> Dict[str, Any]:
        """取一张卡（原始值，未合并）。没有就是空 dict。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT data FROM profiles WHERE scope=? AND scope_id=?",
                (scope, str(scope_id)),
            ).fetchone()
        if not row:
            return {}
        try:
            return json.loads(row["data"]) or {}
        except json.JSONDecodeError:
            return {}

    def upsert(self, scope: str, scope_id: str, patch: Dict[str, Any]) -> Dict[str, Any]:
        """新建或更新一张卡（稀疏合并：只改传了的字段）。"""
        scope = str(scope or "global")
        scope_id = str(scope_id or "")
        with self._lock:
            row = self._conn.execute(
                "SELECT data FROM profiles WHERE scope=? AND scope_id=?",
                (scope, scope_id),
            ).fetchone()
            try:
                data = json.loads(row["data"]) if row else {}
            except json.JSONDecodeError:
                data = {}
            if not isinstance(data, dict):
                data = {}
            for k, v in (patch or {}).items():
                if k not in FIELD_SPECS:
                    continue
                if v is None:
                    continue
                cv = _coerce(k, v)
                if cv is None:
                    continue
                if isinstance(cv, str) and not cv.strip() and k != "notes":
                    # 空字符串 = 清空该字段（对 prompt/memes 这类合理）
                    data[k] = cv if isinstance(cv, list) else ""
                else:
                    data[k] = cv
            now = time.time()
            self._conn.execute(
                "INSERT INTO profiles(scope, scope_id, data, created_at, updated_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(scope, scope_id) DO UPDATE SET "
                "data=excluded.data, updated_at=excluded.updated_at",
                (scope, scope_id, json.dumps(data, ensure_ascii=False), now, now),
            )
            self._conn.commit()
            self.version += 1
        return data

    def delete(self, scope: str, scope_id: str = "") -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM profiles WHERE scope=? AND scope_id=?",
                (str(scope), str(scope_id)),
            )
            self._conn.commit()
            if cur.rowcount:
                self.version += 1
                return True
        return False

    def list(self, scope: Optional[str] = None) -> List[Dict[str, Any]]:
        """列出所有卡（按作用域排序）。"""
        sql = "SELECT scope, scope_id, data, created_at, updated_at FROM profiles"
        args: List[Any] = []
        if scope:
            sql += " WHERE scope=?"
            args.append(scope)
        sql += " ORDER BY CASE scope WHEN 'global' THEN 0 WHEN 'group' THEN 1 ELSE 2 END, scope_id"
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        out = []
        for r in rows:
            try:
                data = json.loads(r["data"]) or {}
            except json.JSONDecodeError:
                data = {}
            out.append({
                "scope": r["scope"],
                "scope_id": r["scope_id"],
                "data": data,
                "updated_at": r["updated_at"],
            })
        return out

    def resolve(self, scopes: List[tuple]) -> Dict[str, Any]:
        """
        按顺序合并多张卡，后者覆盖前者。
        scopes 形如 [("global",""), ("group","123"), ("user","456")]
        """
        merged: Dict[str, Any] = {}
        for scope, scope_id in scopes:
            card = self.get(scope, scope_id)
            for k, v in card.items():
                if v is None:
                    continue
                if isinstance(v, str) and not v.strip():
                    continue  # 空串不算覆盖
                merged[k] = v
        return merged

    def resolve_for(self, target: str, user: str = "") -> Dict[str, Any]:
        """给定会话（group:123 / private:456）和用户，解析出最终生效的卡。"""
        scopes: List[tuple] = [("global", "")]
        gid = ""
        if target.startswith("group:"):
            gid = target.split(":", 1)[1]
            scopes.append(("group", gid))
        if user:
            scopes.append(("user", str(user)))
        return self.resolve(scopes)

    # ------------------------------------------------------------- 热参数
    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key=?", (key,)
            ).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return row["value"]

    def set_setting(self, key: str, value: Any) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO settings(key, value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value, ensure_ascii=False)),
            )
            self._conn.commit()
            self.version += 1

    def all_settings(self) -> Dict[str, Any]:
        out = dict(DEFAULT_SETTINGS)
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM settings").fetchall()
        for r in rows:
            try:
                out[r["key"]] = json.loads(r["value"])
            except json.JSONDecodeError:
                out[r["key"]] = r["value"]
        return out

    def seed_settings(self, mapping: Dict[str, Any]) -> None:
        """只写入「还没设过」的键（config.yaml 作为首次默认值）。"""
        with self._lock:
            have = {r["key"] for r in self._conn.execute("SELECT key FROM settings").fetchall()}
            for k, v in (mapping or {}).items():
                if k in have:
                    continue
                self._conn.execute(
                    "INSERT OR REPLACE INTO settings(key, value) VALUES(?,?)",
                    (k, json.dumps(v, ensure_ascii=False)),
                )
            self._conn.commit()


def apply_runtime_settings(store: "ProfileStore", *, proactive=None, delivery=None,
                          heat=None, perm=None, sticker_lib=None) -> None:
    """
    把 settings 表里持久化的热参数套用到运行时对象。

    在**两个时机**调用：
      1. 启动时（main.py）：让面板改过的参数重启也不丢
      2. 面板改参数时（web/panel.py）：立即生效，无需重启

    只覆盖参数类设置；groups/topics 这类只在 config.yaml 里配的不动。
    """
    s = store.all_settings()
    if proactive is not None:
        proactive.enabled = bool(s.get("proactive.enabled", proactive.enabled))
        proactive.idle_minutes = float(s.get("proactive.idle_minutes", proactive.idle_minutes))
        proactive.max_per_day = int(s.get("proactive.max_per_day", proactive.max_per_day))
        proactive.min_gap_minutes = float(s.get("proactive.min_gap_minutes", proactive.min_gap_minutes))
        proactive.max_unanswered = int(s.get("proactive.max_unanswered", proactive.max_unanswered))
        proactive.cooldown_minutes = float(s.get("proactive.cooldown_minutes", proactive.cooldown_minutes))
        proactive.check_interval = float(s.get("proactive.check_interval", proactive.check_interval))
        proactive.heat_threshold = float(s.get("proactive.heat_threshold", proactive.heat_threshold))
        if "proactive.groups" in s and isinstance(s["proactive.groups"], list):
            proactive.groups = [str(g) for g in s["proactive.groups"]]
    if delivery is not None:
        delivery.ack_rate = float(s.get("delivery.ack_rate", delivery.ack_rate))
        delivery.followup_rate = float(s.get("delivery.followup_rate", delivery.followup_rate))
        delivery.separator = str(s.get("delivery.separator", delivery.separator))
        delivery.min_part_len = int(s.get("delivery.min_part_len", delivery.min_part_len))
    if heat is not None:
        heat.half_life = float(s.get("heat.half_life_minutes", heat.half_life / 60)) * 60
    if perm is not None:
        if "permissions.default" in s:
            perm.default_level = str(s["permissions.default"])
        if "permissions.owners" in s:
            perm.owners = [str(x) for x in (s["permissions.owners"] or [])]
        if "permissions.trusted_groups" in s:
            perm.trusted_groups = [str(x) for x in (s["permissions.trusted_groups"] or [])]
        if "permissions.blocked_users" in s:
            perm.blocked_users = [str(x) for x in (s["permissions.blocked_users"] or [])]
    if sticker_lib is not None:
        if "sticker.auto_save_rate" in s:
            sticker_lib.auto_save_rate = float(s["sticker.auto_save_rate"])
        if "sticker.send_rate" in s:
            sticker_lib.send_rate = float(s["sticker.send_rate"])
        if "sticker.no_repeat_seconds" in s:
            sticker_lib.no_repeat_seconds = float(s["sticker.no_repeat_seconds"])


# ====================================================================== 人设解析器
class PersonaResolver:
    """
    按「会话 + 用户」解析出最终的人设实例，带缓存。

    群里所有人共用一张群卡，但某个用户可以有专属卡覆盖它。
    卡被改了（ProfileStore.version 变化）缓存自动失效。
    """

    def __init__(self, base_cfg: Optional[dict], store: ProfileStore) -> None:
        from core.persona import Persona
        self._Persona = Persona
        self.base_cfg = dict(base_cfg or {})
        self.store = store
        self._cache: Dict[str, Any] = {}
        self._version = -1

    def _build(self, target: str, user: str):
        card = self.store.resolve_for(target, user)
        persona = self._Persona(self.base_cfg)
        persona.apply(card)
        return persona

    def get(self, target: str, user: str = ""):
        if self.store.version != self._version:
            self._cache.clear()
            self._version = self.store.version
        key = f"{target}|{user}"
        p = self._cache.get(key)
        if p is None:
            p = self._build(target, user)
            self._cache[key] = p
        return p

    def invalidate(self) -> None:
        self._cache.clear()
        self._version = self.store.version
