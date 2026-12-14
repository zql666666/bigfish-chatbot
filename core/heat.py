"""
热度引擎 —— 决定"它在群里话多话少"。

为什么需要热度？
  群里一个机器人如果每条消息都回，就是刷屏机器人；如果一条都不回，就是死号。
  真实的人类是**跟着群里的节奏走**的：群热的时候话多，冷的时候闭嘴。

热度的计算方式：
  1. 每收到一条消息，所在会话的热度 +1（有人说话 = 有热度）
  2. 热度按半衰期自然衰减（群里安静下来，热度就掉）
  3. 热度的 0~1 归一化值，用来放大/抑制「随机插话概率」

热度同时也是主动发言的门槛：
  群太冷（热度低）就不主动冒泡，免得在空群里自言自语。

数据落在内存 + SQLite（data/heat.db），重启后热度从 0 开始（合理：新的一天重新认识这群人）。
"""
import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS heat (
    session   TEXT PRIMARY KEY,
    score     REAL NOT NULL DEFAULT 0,
    updated   REAL NOT NULL DEFAULT 0
);
"""


class HeatEngine:
    """
    热度的存储与计算。

    score 是「原始计数」，不做衰减写入（避免频繁写库），
    读取时按 elapsed 时间做指数衰减，这样内存态和落盘态都准。
    """

    def __init__(self, cfg: Optional[dict] = None) -> None:
        cfg = cfg or {}
        self.half_life = float(cfg.get("half_life_minutes", 30)) * 60  # 秒
        self.gain = float(cfg.get("gain", 1.0))          # 每条消息加多少原始热度
        self.cap = float(cfg.get("cap", 100.0))          # 原始热度上限
        db_path = cfg.get("db", "data/heat.db")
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

    # ------------------------------------------------------------- 内部
    def _decayed(self, score: float, updated: float, now: float) -> float:
        """按半衰期做指数衰减。"""
        if score <= 0:
            return 0.0
        dt = max(0.0, now - updated)
        return score * (0.5 ** (dt / self.half_life))

    # ------------------------------------------------------------- 写入
    def bump(self, session: str, amount: float = 0.0) -> float:
        """会话热度上升（收到一条消息时调用），返回衰减后的归一化热度。"""
        if not session:
            return 0.0
        add = self.gain if amount <= 0 else amount
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT score, updated FROM heat WHERE session=?", (session,)
            ).fetchone()
            base = self._decayed(row["score"], row["updated"], now) if row else 0.0
            new_score = min(self.cap, base + add)
            self._conn.execute(
                "INSERT INTO heat(session, score, updated) VALUES(?,?,?) "
                "ON CONFLICT(session) DO UPDATE SET score=excluded.score, updated=excluded.updated",
                (session, new_score, now),
            )
            self._conn.commit()
        return self.normalize(new_score)

    def reset(self, session: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM heat WHERE session=?", (session,))
            self._conn.commit()

    # ------------------------------------------------------------- 读取
    def raw(self, session: str) -> float:
        """当前衰减后的原始热度（不归一化）。"""
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT score, updated FROM heat WHERE session=?", (session,)
            ).fetchone()
        if not row:
            return 0.0
        return self._decayed(row["score"], row["updated"], now)

    def normalize(self, raw_score: Optional[float] = None) -> float:
        """
        归一化到 0~1。

        曲线设计：原始热度 0 → 0，5 → 约 0.5，20+ → 接近 1。
        用 1 - exp(-x/6) 这种饱和曲线，避免群里刷屏后概率飙到 100%。
        """
        import math
        if raw_score is None:
            raw_score = 0.0
        return max(0.0, min(1.0, 1.0 - math.exp(-raw_score / 6.0)))

    def level(self, session: str) -> float:
        """某会话的归一化热度（0~1）。"""
        return self.normalize(self.raw(session))

    def label(self, session: str) -> str:
        """给面板看的文字描述。"""
        v = self.level(session)
        if v < 0.15:
            return "冷清"
        if v < 0.4:
            return "一般"
        if v < 0.7:
            return "活跃"
        return "火热"

    def all(self) -> List[Dict[str, Any]]:
        """列出所有会话的热度（面板用）。"""
        now = time.time()
        with self._lock:
            rows = self._conn.execute(
                "SELECT session, score, updated FROM heat ORDER BY score DESC"
            ).fetchall()
        out = []
        for r in rows:
            raw = self._decayed(r["score"], r["updated"], now)
            out.append({
                "session": r["session"],
                "raw": round(raw, 2),
                "level": round(self.normalize(raw), 4),
                "label": self.label(r["session"]),
                "updated": r["updated"],
            })
        return out
