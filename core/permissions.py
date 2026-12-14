"""
权限系统 —— 谁能让大肥鱼做什么。

现有实现的问题：
  - 只有 safe / admin / owner 三级，且"是不是管理员"每次都要去查 QQ 群接口
  - 没法按用户做精细授权（想让某个朋友也能禁言，但不能让另一个查群成员）
  - 配置只在 config.yaml 里写死，改一次得重启

这里做一层统一的权限服务：

  等级（从低到高）：
    guest    访客     只能用最基础的闲聊，默认不给工具
    member   成员     群成员/常客，能用查询类工具
    admin    管理员   能用管理类操作（禁言/踢人/公告）
    owner    主人     全部放行，还能改配置、看面板

  授权来源（就近原则）：
    1. 主人名单 bot.owner_id / bot.owners —— 永远最高权限
    2. 用户角色卡里的 permission 字段 —— 按 user:<id> 精确授权
    3. 群角色卡里的 permission 字段 —— 该群整体授权
    4. QQ 群实际角色（owner/admin）—— 动态查询
    5. 兜底默认等级 bot.permissions.default

用法：
    perm = PermissionManager(config, profiles)
    level = await perm.resolve(user_id, group_id, qq_platform)
    if perm.can(level, "admin"): ...
"""
import asyncio
import json
import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

# 等级定义：数值越大权限越高
LEVELS = {
    "guest": 0,
    "member": 1,
    "admin": 2,
    "owner": 3,
}
LEVEL_NAMES = {v: k for k, v in LEVELS.items()}

# 角色等级 -> 能用的工具等级
#   safe   谁都能用
#   member 需要 member 及以上
#   admin  需要 admin 及以上
#   owner  需要 owner
TOOL_REQUIREMENT = {
    "safe": "guest",
    "member": "member",
    "admin": "admin",
    "owner": "owner",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS permissions (
    user_id   TEXT PRIMARY KEY,
    level     TEXT NOT NULL,
    note      TEXT DEFAULT '',
    granted_by TEXT DEFAULT '',
    updated   REAL NOT NULL
);
"""


class PermissionManager:
    """权限判定中心。静态授权走数据库/配置，动态群角色走 QQ 接口。"""

    def __init__(self, cfg: Optional[dict] = None, profiles=None) -> None:
        cfg = cfg or {}
        self.profiles = profiles
        self.default_level = str(cfg.get("default", "member")).lower()
        if self.default_level not in LEVELS:
            self.default_level = "member"

        bot_cfg = cfg.get("_bot", {}) or {}
        owner = str(bot_cfg.get("owner_id", "") or "")
        owners = [str(o) for o in (bot_cfg.get("owners") or []) if str(o).strip()]
        if owner and owner not in owners:
            owners.insert(0, owner)
        self.owners: List[str] = owners

        # 群白名单：这些群默认按 member 起步
        self.trusted_groups = [str(g) for g in (cfg.get("trusted_groups") or [])]
        # 黑名单：这些用户一律 guest
        self.blocked_users = [str(u) for u in (cfg.get("blocked_users") or [])]

        db_path = cfg.get("db", "data/permissions.db")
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

        # 群角色缓存（QQ 查一次要网络请求，别每次都查）
        self._role_cache: Dict[str, tuple] = {}  # (group,user) -> (role, ts)
        self._role_ttl = float(cfg.get("role_cache_seconds", 60))

    # ------------------------------------------------------------- 静态授权
    def set_level(self, user_id: str, level: str, note: str = "",
                  granted_by: str = "") -> bool:
        """给某个用户设置权限等级。"""
        user_id = str(user_id).strip()
        level = str(level).lower().strip()
        if not user_id or level not in LEVELS:
            return False
        with self._lock:
            self._conn.execute(
                "INSERT INTO permissions(user_id, level, note, granted_by, updated) "
                "VALUES(?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
                "level=excluded.level, note=excluded.note, "
                "granted_by=excluded.granted_by, updated=excluded.updated",
                (user_id, level, note, granted_by, time.time()),
            )
            self._conn.commit()
        return True

    def get_level(self, user_id: str) -> Optional[str]:
        """查某个用户的静态授权等级（没有则 None）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT level FROM permissions WHERE user_id=?", (str(user_id),)
            ).fetchone()
        return row["level"] if row else None

    def delete_level(self, user_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM permissions WHERE user_id=?", (str(user_id),)
            )
            self._conn.commit()
            return cur.rowcount > 0

    def all_grants(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT user_id, level, note, granted_by, updated FROM permissions "
                "ORDER BY updated DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------- 判定
    async def resolve(self, user_id: str, group_id: str = "",
                      qq_platform=None) -> str:
        """
        解析用户当前的权限等级。

        优先级：主人 > 静态授权 > 角色卡 > QQ群角色 > 群白名单 > 默认
        """
        user_id = str(user_id or "").strip()
        gid = str(group_id or "").strip()

        # 1. 主人永远最高
        if user_id and user_id in self.owners:
            return "owner"

        # 2. 黑名单
        if user_id and user_id in self.blocked_users:
            return "guest"

        # 3. 静态授权（面板里设的）
        static = self.get_level(user_id)
        if static:
            return static

        # 4. 角色卡里的授权（user 卡 > group 卡）
        if self.profiles is not None:
            card = self.profiles.resolve_for(
                f"group:{gid}" if gid else "", user_id)
            lvl = card.get("permission")
            if lvl and str(lvl).lower() in LEVELS:
                return str(lvl).lower()

        # 5. QQ 群实际角色（动态）
        if gid and qq_platform is not None:
            role = await self._qq_role(user_id, gid, qq_platform)
            if role in ("owner", "admin"):
                return "admin"

        # 6. 群白名单
        if gid and gid in self.trusted_groups:
            return "member"

        # 7. 兜底
        return self.default_level

    async def _qq_role(self, user_id: str, group_id: str, qq) -> Optional[str]:
        """查用户在 QQ 群里的角色，带短 TTL 缓存。"""
        key = f"{group_id}:{user_id}"
        now = time.time()
        cached = self._role_cache.get(key)
        if cached and (now - cached[1]) < self._role_ttl:
            return cached[0]
        try:
            info = await qq.call_api("get_group_member_info", {
                "group_id": int(group_id),
                "user_id": int(user_id),
                "no_cache": False,
            })
            role = (info or {}).get("role")
        except Exception:
            role = None
        self._role_cache[key] = (role, now)
        return role

    def can(self, level: str, required: str) -> bool:
        """判断某等级是否满足要求。"""
        lv = LEVELS.get(str(level).lower(), 0)
        need = LEVELS.get(str(required).lower(), 0)
        return lv >= need

    def can_use_tool(self, level: str, tool_level: str) -> bool:
        """按工具要求的等级判定。"""
        need = TOOL_REQUIREMENT.get(str(tool_level).lower(), "guest")
        return self.can(level, need)

    def require_level(self, tool_level: str) -> str:
        """工具等级 -> 需要的人等级（给报错信息用）。"""
        return TOOL_REQUIREMENT.get(str(tool_level).lower(), "guest")

    # ------------------------------------------------------------- 面板
    def snapshot(self) -> Dict[str, Any]:
        """给 Web 面板用的权限总览。"""
        return {
            "default_level": self.default_level,
            "owners": self.owners,
            "trusted_groups": self.trusted_groups,
            "blocked_users": self.blocked_users,
            "levels": LEVELS,
            "grants": self.all_grants(),
        }
