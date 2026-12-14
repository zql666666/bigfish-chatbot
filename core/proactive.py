"""
主动发消息管理器 —— 让它会"自己冒泡"，但**不刷屏**。

核心诉求（用户原话）："可以加一个主动发消息的功能，但不要一直发，
比如主动发了几条消息没回复就停止"。

所以这里最重要的是**自限机制**，一共五道闸：

  1. **连发上限**：主动发消息后如果没人回，连续主动发言达到 N 条就闭嘴。
     这是用户明确要求的那一条 —— 发了没人理，说明这波没人想听，停。
  2. **冷却期**：闭嘴后进入冷却（比如 6 小时），期间一句话都不主动说。
  3. **每日上限**：一天最多主动说 M 次，防止夜里定时刷屏。
  4. **最小间隔**：两次主动发言之间至少隔 T 分钟。
  5. **空闲触发**：群里静默一段时间（没人说话）才考虑开口，而不是硬聊。

另外还看**热度**：群太冷清（热度低）就不主动冒泡，免得在空群里自言自语。

状态落在 SQLite（data/proactive.db），重启不丢 —— 否则重启一次就可能重新开始骚扰。
"""
import asyncio
import random
import time
from typing import Any, Callable, Dict, List, Optional

import os
import sqlite3
import threading

SCHEMA = """
CREATE TABLE IF NOT EXISTS proactive_state (
    session        TEXT PRIMARY KEY,
    last_speak_ts  REAL NOT NULL DEFAULT 0,   -- 上次主动发言时间
    last_user_ts   REAL NOT NULL DEFAULT 0,   -- 上次收到用户消息时间
    speak_count    INTEGER NOT NULL DEFAULT 0,-- 今日已主动发言次数
    day            TEXT NOT NULL DEFAULT '',   -- 计数所属日期
    pending_streak INTEGER NOT NULL DEFAULT 0, -- 连着发了没人回的次数
    cooldown_until REAL NOT NULL DEFAULT 0     -- 冷却到什么时候
);
"""


class ProactiveManager:
    """主动发言的状态机 + 触发器。"""

    def __init__(self, cfg: Optional[dict] = None) -> None:
        cfg = cfg or {}
        self.enabled = bool(cfg.get("enabled", False))
        self.groups: List[str] = [str(g) for g in (cfg.get("groups") or [])]
        self.platform = str(cfg.get("platform", "qq"))
        """主动发言走哪个平台。会话键统一为 "<platform>:<target>"，
        和 chat 插件里 heat/proactive 用的键完全一致，否则状态对不上。"""
        self.idle_minutes = float(cfg.get("idle_minutes", 180))
        self.max_per_day = int(cfg.get("max_per_day", 6))
        self.min_gap_minutes = float(cfg.get("min_gap_minutes", 90))
        # ---- 自限相关的三个关键参数 ----
        self.max_unanswered = int(cfg.get("max_unanswered", 3))
        """主动发了几条没人回就停（用户明确要求的行为）。"""
        self.cooldown_minutes = float(cfg.get("cooldown_minutes", 360))
        """闭嘴后的冷却期，期间绝不主动发言。"""
        self.check_interval = float(cfg.get("check_interval", 300))
        """多久检查一次该不该冒泡（秒）。"""
        self.heat_threshold = float(cfg.get("heat_threshold", 0.05))
        """热度低于这个值不主动冒泡（群太冷清就别自言自语）。"""
        self.topics: List[str] = list(cfg.get("topics") or [])
        self.require_words: List[str] = list(cfg.get("require_words") or [])
        self.exclude_words: List[str] = list(cfg.get("exclude_words") or [])
        self.enabled_groups: List[str] = [str(g) for g in (cfg.get("enabled_groups") or [])]

        db_path = cfg.get("db", "data/proactive.db")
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

        # 回调：由 main.py 注入
        self._on_speak: Optional[Callable] = None
        self._heat = None
        self._running = False

    # ------------------------------------------------------------- 注入依赖
    def set_heat(self, heat_engine) -> None:
        self._heat = heat_engine

    def set_speak_handler(self, handler: Callable) -> None:
        """
        handler(target, topic) -> awaitable
        由 main.py 注入真正生成并发送消息的逻辑（走模型 + 拟人化投递）。
        """
        self._on_speak = handler

    # ------------------------------------------------------------- 状态读写
    def _state(self, session: str) -> Dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM proactive_state WHERE session=?", (session,)
            ).fetchone()
        if not row:
            return {
                "session": session, "last_speak_ts": 0.0, "last_user_ts": 0.0,
                "speak_count": 0, "day": "", "pending_streak": 0, "cooldown_until": 0.0,
            }
        return dict(row)

    def _save(self, session: str, **kw) -> None:
        cur = self._state(session)
        cur.update(kw)
        with self._lock:
            self._conn.execute(
                "INSERT INTO proactive_state(session, last_speak_ts, last_user_ts, "
                "speak_count, day, pending_streak, cooldown_until) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(session) DO UPDATE SET last_speak_ts=excluded.last_speak_ts, "
                "last_user_ts=excluded.last_user_ts, speak_count=excluded.speak_count, "
                "day=excluded.day, pending_streak=excluded.pending_streak, "
                "cooldown_until=excluded.cooldown_until",
                (session, cur["last_speak_ts"], cur["last_user_ts"], cur["speak_count"],
                 cur["day"], cur["pending_streak"], cur["cooldown_until"]),
            )
            self._conn.commit()

    # ------------------------------------------------------------- 事件回调
    def on_user_message(self, session: str) -> None:
        """
        收到用户消息时调用。

        关键：**把连发计数清零**。用户回了，就说明这个话题有人接，
        之前的"没人理"作废，可以继续正常互动。
        """
        st = self._state(session)
        self._save(
            session,
            last_user_ts=time.time(),
            pending_streak=0,
            # 用户回话了，冷却也可以提前解除（说明人还在）
            cooldown_until=0.0 if st["cooldown_until"] > 0 else st["cooldown_until"],
        )

    # ------------------------------------------------------------- 判定
    def can_speak(self, session: str, now: Optional[float] = None) -> tuple:
        """
        判断现在能不能主动发言。

        返回 (是否可以, 原因)。原因用于日志和面板展示。
        """
        now = now or time.time()
        if not self.enabled:
            return False, "未启用"
        st = self._state(session)

        # 闸 1：连发上限 —— 发了没人回就停
        # 放在冷却检查前面：达到上限正是"触发冷却"的原因，
        # 先报这个更准确（用户关心的就是"发了没人回"这件事）
        if st["pending_streak"] >= self.max_unanswered:
            return False, f"已连发 {st['pending_streak']} 条没人回，停止主动发言"

        # 闸 2：冷却期
        if st["cooldown_until"] > now:
            left = (st["cooldown_until"] - now) / 60
            return False, f"冷却中（还剩 {left:.0f} 分钟）"

        # 闸 3：每日上限
        today = time.strftime("%Y-%m-%d")
        count = st["speak_count"] if st["day"] == today else 0
        if count >= self.max_per_day:
            return False, f"今日已主动发言 {count} 次，达上限"

        # 闸 4：最小间隔
        if st["last_speak_ts"] and (now - st["last_speak_ts"]) < self.min_gap_minutes * 60:
            left = (self.min_gap_minutes * 60 - (now - st["last_speak_ts"])) / 60
            return False, f"距上次主动发言才 {left:.0f} 分钟"

        # 闸 5：空闲触发 —— 群里最近有人说话就不插嘴
        if st["last_user_ts"] and (now - st["last_user_ts"]) < self.idle_minutes * 60:
            left = (self.idle_minutes * 60 - (now - st["last_user_ts"])) / 60
            return False, f"群里 {left:.0f} 分钟内还有人在说话"

        # 闸 6：热度门槛 —— 太冷的群不自言自语
        if self._heat is not None:
            lvl = self._heat.level(session)
            if lvl < self.heat_threshold:
                return False, f"群热度太低（{self._heat.label(session)}）"

        return True, "可以发言"

    def mark_spoke(self, session: str) -> None:
        """标记「刚刚主动发了一条」。连发计数 +1，超限就进冷却。"""
        now = time.time()
        st = self._state(session)
        today = time.strftime("%Y-%m-%d")
        count = (st["speak_count"] if st["day"] == today else 0) + 1
        streak = st["pending_streak"] + 1
        cooldown = st["cooldown_until"]
        if streak >= self.max_unanswered:
            # 连发了 N 条还没人回 —— 闭嘴，进入冷却
            cooldown = now + self.cooldown_minutes * 60
            print(f"[proactive] {session} 连发 {streak} 条没人回，停止主动发言，"
                  f"冷却 {self.cooldown_minutes:.0f} 分钟")
        self._save(
            session,
            last_speak_ts=now,
            speak_count=count,
            day=today,
            pending_streak=streak,
            cooldown_until=cooldown,
        )

    # ------------------------------------------------------------- 面板数据
    def snapshot(self) -> List[Dict[str, Any]]:
        """所有会话的主动发言状态（面板用）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM proactive_state ORDER BY last_speak_ts DESC"
            ).fetchall()
        now = time.time()
        out = []
        for r in rows:
            d = dict(r)
            d["cooldown_left_min"] = max(0, (d["cooldown_until"] - now) / 60)
            d["can_speak"], d["reason"] = self.can_speak(d["session"], now)
            out.append(d)
        return out

    def reset_streak(self, session: str) -> None:
        """手动清掉某会话的连发计数和冷却（面板上的"解除禁言"按钮）。"""
        self._save(session, pending_streak=0, cooldown_until=0.0)

    def set_enabled(self, enabled: bool, groups: Optional[List[str]] = None) -> None:
        self.enabled = bool(enabled)
        if groups is not None:
            self.groups = [str(g) for g in groups]

    # ------------------------------------------------------------- 主循环
    async def run(self) -> None:
        """定期检查各群是否该冒泡。"""
        self._running = True
        print(f"[proactive] 主动发言管理器启动：群 {self.groups}，"
              f"空闲 {self.idle_minutes:.0f} 分钟触发，连发 {self.max_unanswered} 条没人回就停，"
              f"冷却 {self.cooldown_minutes:.0f} 分钟")
        while self._running:
            try:
                await asyncio.sleep(self.check_interval)
                await self._check_all()
            except asyncio.CancelledError:
                break
            except Exception as e:
                print(f"[proactive] 循环出错: {e}")

    async def _check_all(self) -> None:
        if not self.enabled or not self.groups:
            return
        for gid in self.groups:
            # 会话键格式必须和 chat 插件里一致： "<platform>:<target>"
            # （chat 插件用的是 f"{msg['platform']}:{target}"，target 形如 group:123）
            session = f"{self.platform}:group:{gid}"
            ok, reason = self.can_speak(session)
            if not ok:
                continue
            topic = random.choice(self.topics) if self.topics else "今天摸鱼摸得怎么样"
            try:
                if self._on_speak:
                    await self._on_speak(session, topic)
                    self.mark_spoke(session)
                    print(f"[proactive] 已主动发言 -> {session}（{reason}）")
            except Exception as e:
                print(f"[proactive] 主动发言失败 {session}: {e}")
