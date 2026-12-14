"""
记忆系统：大肥鱼的"脑子"，四层结构，全部落 SQLite 磁盘（进程重启不丢）。

  1) 短期上下文 (messages)
     原始对话流水，按 session（群/私聊）取最近 N 轮喂回模型。

  2) 长期记忆 (facts) —— 带「学习」能力
     · 每条有 key / confidence / source / hits / superseded
     · 重复提到 = 强化（置信度上升），说法变了 = 更正（旧的标记被取代）
     · 按与当前这句话的相关度挑选，而不是傻乎乎取最近 20 条
     · 支持否定/纠正/遗忘意图："不对，我叫…"、"忘掉…"

  3) 会话摘要 (summaries)
     老消息滚动压缩成一段，避免上下文无限膨胀。
     maybe_summarize() 做抽取式摘要；summarize_async() 可让模型来写。

  4) 语言习惯 (phrases)
     学会这个人常说的话/口头禅，回话时作为风格线索喂给模型。

数据文件默认 data/memory.db（config.yaml 的 chat.memory.db 可改）。
老库会自动迁移：缺的列逐个 ALTER TABLE 补上，历史数据不丢。
"""
import math
import os
import re
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    session TEXT NOT NULL,
    role    TEXT NOT NULL,
    content TEXT NOT NULL,
    ts      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_msg_session ON messages(session, id);

CREATE TABLE IF NOT EXISTS facts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    owner       TEXT NOT NULL,
    kind        TEXT NOT NULL,
    content     TEXT NOT NULL,
    ts          REAL NOT NULL,
    key         TEXT NOT NULL DEFAULT '',
    confidence  REAL NOT NULL DEFAULT 0.6,
    source      TEXT NOT NULL DEFAULT 'rule',
    hits        INTEGER NOT NULL DEFAULT 0,
    last_used   REAL,
    superseded  INTEGER NOT NULL DEFAULT 0,
    revised_ts  REAL
);
CREATE INDEX IF NOT EXISTS idx_fact_owner ON facts(owner);

CREATE TABLE IF NOT EXISTS summaries (
    session TEXT PRIMARY KEY,
    content TEXT NOT NULL,
    up_to   INTEGER NOT NULL,
    ts      REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS phrases (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    owner  TEXT NOT NULL,
    text   TEXT NOT NULL,
    count  INTEGER NOT NULL DEFAULT 1,
    ts     REAL NOT NULL,
    UNIQUE(owner, text)
);
CREATE INDEX IF NOT EXISTS idx_phrase_owner ON phrases(owner, count);

CREATE TABLE IF NOT EXISTS corrections (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    owner       TEXT NOT NULL,
    raw         TEXT NOT NULL,
    before_text TEXT,
    after_text  TEXT,
    ts          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_corr_owner ON corrections(owner, ts);
"""

# 老版本 facts 表没有的列 -> 逐个补，保证从旧库平滑升级
_FACT_COLUMNS = {
    "key": "TEXT NOT NULL DEFAULT ''",
    "confidence": "REAL NOT NULL DEFAULT 0.6",
    "source": "TEXT NOT NULL DEFAULT 'rule'",
    "hits": "INTEGER NOT NULL DEFAULT 0",
    "last_used": "REAL",
    "superseded": "INTEGER NOT NULL DEFAULT 0",
    "revised_ts": "REAL",
}

# 不同来源的可信度起点
_SOURCE_CONFIDENCE = {
    "rule": 0.55,        # 正则兜底抽出来的，最不确定
    "model": 0.70,       # 模型主动 remember
    "manual": 0.90,      # 用户 !mem / 面板手填
    "correction": 0.95,  # 用户明确纠正过
    "confirm": 1.00,     # 用户在面板里点过「确认」
}

# ------------------------------------------------------------------ 抽取规则
# (正则, 类型, 清洗模板)。模板 None = 直接用匹配到的整句
_FACT_RULES = [
    (re.compile(r"我(?:的)?(?:名字)?(?:叫|是)\s*([^\s，。！？,!?]{1,12})"), "fact", "我叫{name}"),
    (re.compile(r"^\s*叫我\s*([^\s，。！？,!?]{1,12})"), "fact", "他叫我{name}"),
    (re.compile(r"我(?:在|住)([一-龥]{2,8})(?:市|区|县)"), "fact", None),
    (re.compile(r"我(?:今年)?\s*(\d{1,2})\s*岁"), "fact", None),
    (re.compile(r"我(?:的)?生日是?\s*([^\s，。！？,!?]{2,20})"), "fact", None),
    (re.compile(r"我(?:的)?(?:职业|工作)是\s*([^\s，。！？,!?]{2,20})"), "fact", None),
    (re.compile(r"我(?:是|在)(?:一|个)?([^\s，。！？,!?]{2,15})(?:的)?(?:学生|工程师|老师|程序员)"), "fact", None),
    (re.compile(r"我(?:不喜欢|讨厌|受不了|不爱吃|不吃|不喝)\s*([^\s，。！？,!?]{1,20})"), "preference", None),
    (re.compile(r"我(?:喜欢|爱吃|最喜欢|爱看|爱喝|爱)\s*([^\s，。！？,!?]{1,20})"), "preference", None),
    # 一句话里逗号后省略主语：「我叫阿鱼，喜欢喝咖啡，不喜欢香菜」
    (re.compile(r"(?:^|[，,、;；])\s*((?:不)?喜欢|爱(?:吃|喝|看)?|讨厌|受不了)\s*([^\s，。！？,!?]{1,20})"),
     "preference", lambda m: "我" + m.group(1) + m.group(2)),
    (re.compile(r"我(?:在|正在)(?:做|学|写|看|搞|忙)\s*([^\s，。！？,!?]{2,25})"), "event", None),
    (re.compile(r"(?:记住|记一下|别忘了)\s*[，,:：]?\s*([^\s。！？!?]{2,40})"), "commitment", None),
    (re.compile(r"以后(?:都)?([^\s。！？!?]{2,30})"), "commitment", None),
]

# 主题键：同一个 key 的新说法会取代旧说法（而不是越攒越矛盾）
_KEY_RULES = [
    (re.compile(r"(?:我叫|我的名字叫|我的名字是|名字是|叫我|用户叫|他叫我)\s*([^\s，。！？,!?]{1,12})"),
     lambda m: "name"),
    (re.compile(r"(?:今年)?\s*\d{1,2}\s*岁"), lambda m: "age"),
    (re.compile(r"生日(?:是)?\s*[^\s，。！？,!?]{2,20}"), lambda m: "birthday"),
    (re.compile(r"我(?:在|住)[一-龥]{2,8}(?:市|区|县)"), lambda m: "city"),
    (re.compile(r"我(?:不喜欢|讨厌|受不了|不爱吃|不吃|不喝)\s*([^\s，。！？,!?]{1,20})"),
     lambda m: "dislike:" + _head(m.group(1), 8)),
    (re.compile(r"我(?:喜欢|爱吃|最喜欢|爱看|爱喝|爱)\s*([^\s，。！？,!?]{1,20})"),
     lambda m: "like:" + _head(m.group(1), 8)),
    (re.compile(r"我(?:在|正在)(?:做|学|写|看|搞|忙)\s*([^\s，。！？,!?]{2,25})"), lambda m: "doing"),
    (re.compile(r"(?:记住|记一下|别忘了)\s*[，,:：]?\s*([^\s。！？!?]{2,40})"),
     lambda m: "commit:" + _head(m.group(1), 12)),
    (re.compile(r"以后(?:都)?([^\s。！？!?]{2,30})"), lambda m: "commit:" + _head(m.group(1), 12)),
]

# 纠正 / 遗忘意图（优先级高于普通抽取）
_CORRECTION = re.compile(
    r"^\s*(?:我|你|诶|哎|额|啊)?\s*"
    r"(?:不对|不是|错了|记错了|搞错了|其实|更正一下|纠正一下|说错了|应该是)"
    r"\s*[，,:：]?\s*(?:说的是|是|叫)?\s*(.{2,60})"
)
_FORGET = re.compile(r"(?:忘掉|删掉|清掉|别记了|别记|不用记)\s*[，,:：]?\s*([^\s，。！？,!?]{1,30})")
_PHRASE_HINT = re.compile(r"(?:我的)?(?:口头禅|常说|老说|习惯说|爱说)\s*(?:是|：|:)?\s*([^\s，。！？,!?]{2,12})")

# 疑问句不该被当成事实抽走（"我叫什么名字"是在问，不是在陈述）
_QUESTION_MARKERS = ("?", "？", "吗", "呢", "什么", "谁", "哪", "怎么", "为什么", "多少")
_NOISE = {
    "记住了", "记住了啊", "记住", "记一下", "别忘了", "我", "你", "啊", "嗯",
    "哦", "吧", "了", "的", "什么", "谁", "啥", "是", "在", "有",
}
# 这些短句太泛，不值得当成"这个人的口头禅"
_PHRASE_STOP = {"好的", "好吧", "嗯嗯", "哈哈", "哈哈哈哈", "收到", "知道了", "哦哦",
                "行吧", "可以", "没事", "随便", "谢谢", "在吗", "是的", "对", "不是",
                "怎么了", "干嘛", "你好", "早安", "晚安", "来了", "OK", "ok"}

_PHRASE_CLEAN = re.compile(r"^[\s，。！？!?,、~～\d]+|[\s，。！？!?,、~～]+$")


def _head(s: str, n: int) -> str:
    return "".join(ch for ch in s if ch.isalnum())[:n]


def _grams(s: str) -> set:
    """中文/英文通用的字符二元组，用来算相关度和相似度。"""
    s = "".join(ch for ch in s.lower() if ch.isalnum())
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _looks_like_question(text: str) -> bool:
    return any(m in text for m in _QUESTION_MARKERS)


def _fact_key(content: str, kind: str) -> str:
    for pat, make in _KEY_RULES:
        m = pat.search(content)
        if m:
            try:
                k = make(m)
                if k:
                    return str(k)
            except Exception:
                continue
    return kind + ":" + _head(content, 12)


def _conflict_keys(key: str) -> List[str]:
    """喜欢/讨厌同一个东西是互斥的，更正时要一起处理。"""
    out = [key]
    for a, b in (("like:", "dislike:"), ("dislike:", "like:")):
        if key.startswith(a):
            out.append(b + key[len(a):])
    return out


def _similarity(a: str, b: str) -> float:
    ga, gb = _grams(a), _grams(b)
    if not ga or not gb:
        return 1.0 if a == b else 0.0
    inter = len(ga & gb)
    jac = inter / len(ga | gb)
    # 完全相同或有明显包含关系时给高分
    if a.strip() == b.strip():
        return 1.0
    if a in b or b in a:
        jac = max(jac, 0.85)
    return jac


class MemoryStore:
    """线程安全的记忆存储（同步 SQLite + asyncio 单线程调用，最简单够用）。"""

    def __init__(self, cfg: Optional[dict] = None) -> None:
        cfg = cfg or {}
        self.enabled = cfg.get("enabled", True)
        self.history_turns = int(cfg.get("history_turns", 20))
        self.max_context_chars = int(cfg.get("max_context_chars", 4000))
        self.fact_limit = int(cfg.get("fact_limit", 20))
        self.auto_extract = bool(cfg.get("auto_extract", True))
        self.summarize_every = int(cfg.get("summarize_every", 30))
        learn = cfg.get("learning", {}) or {}
        self.learning_enabled = bool(learn.get("enabled", True))
        self.reinforce_step = float(learn.get("reinforce_step", 0.12))
        self.min_confidence = float(learn.get("min_confidence", 0.30))
        self.decay_half_life_days = float(learn.get("decay_half_life_days", 90))
        self.auto_summarize = bool(learn.get("auto_summarize", True))
        self.summary_max_chars = int(learn.get("summary_max_chars", 1200))
        self.phrase_min_count = int(learn.get("phrase_min_count", 2))
        db_path = cfg.get("db", "data/memory.db")
        if not os.path.isabs(db_path):
            db_path = os.path.join(os.getcwd(), db_path)
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self.db_path = db_path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._migrate_locked()
            self._conn.commit()

    def _migrate_locked(self) -> None:
        """老库补列 + 回填主题键。依赖新列的索引必须等补完列再建，
        否则旧库会在 executescript 阶段就报 no such column。"""
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(facts)")}
        for name, decl in _FACT_COLUMNS.items():
            if name not in cols:
                self._conn.execute(f"ALTER TABLE facts ADD COLUMN {name} {decl}")
        rows = self._conn.execute(
            "SELECT id, content, kind FROM facts WHERE key IS NULL OR key=''"
        ).fetchall()
        for r in rows:
            self._conn.execute("UPDATE facts SET key=? WHERE id=?",
                               (_fact_key(r["content"], r["kind"]), r["id"]))
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_fact_key ON facts(owner, key, superseded)"
        )

    # ------------------------------------------------------------------ 写入
    def add_message(self, session: str, role: str, content: str) -> None:
        if not self.enabled or not content:
            return
        with self._lock:
            self._conn.execute(
                "INSERT INTO messages(session, role, content, ts) VALUES(?,?,?,?)",
                (session, role, content, time.time()),
            )
            self._conn.commit()

    def add_fact(self, owner: str, content: str, kind: str = "fact",
                 source: str = "manual", confidence: Optional[float] = None) -> bool:
        """
        写一条长期记忆。同一个主题（key）已有记录时：
          · 说法基本一致 -> 强化置信度，不重复入库（返回 False）
          · 说法变了     -> 把旧的标记 superseded，写入新的（这就是「学习更正」）
        """
        if not self.enabled or not owner or not content:
            return False
        content = content.strip()[:200]
        if len(content) < 2:
            return False
        key = _fact_key(content, kind)
        conf = float(confidence) if confidence is not None else _SOURCE_CONFIDENCE.get(source, 0.6)
        keys = _conflict_keys(key)
        now = time.time()
        with self._lock:
            placeholders = ",".join("?" for _ in keys)
            old = self._conn.execute(
                f"SELECT id, content, confidence, hits, source FROM facts "
                f"WHERE owner=? AND superseded=0 AND key IN ({placeholders})",
                (owner, *keys),
            ).fetchall()
            for r in old:
                sim = _similarity(r["content"], content)
                if sim >= 0.72:
                    # 重复提及 = 更确信；来源升级也抬一点
                    bump = self.reinforce_step
                    if _SOURCE_CONFIDENCE.get(source, 0) > _SOURCE_CONFIDENCE.get(r["source"], 0):
                        bump += 0.10
                    self._conn.execute(
                        "UPDATE facts SET confidence=?, ts=?, source=CASE WHEN ? > confidence THEN ? ELSE source END "
                        "WHERE id=?",
                        (min(1.0, r["confidence"] + bump), now, conf, source, r["id"]),
                    )
                    self._conn.commit()
                    return False
            # 同学科不同说法：旧的退场
            if old:
                self._conn.execute(
                    f"UPDATE facts SET superseded=1, revised_ts=? "
                    f"WHERE owner=? AND superseded=0 AND key IN ({placeholders})",
                    (now, owner, *keys),
                )
                self._conn.execute(
                    "INSERT INTO corrections(owner, raw, before_text, after_text, ts) VALUES(?,?,?,?,?)",
                    (owner, content, old[0]["content"], content, now),
                )
            self._conn.execute(
                "INSERT INTO facts(owner, kind, content, ts, key, confidence, source) "
                "VALUES(?,?,?,?,?,?,?)",
                (owner, kind, content, now, key, conf, source),
            )
            self._conn.commit()
        return True

    def set_summary(self, session: str, content: str, up_to: int) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO summaries(session, content, up_to, ts) VALUES(?,?,?,?) "
                "ON CONFLICT(session) DO UPDATE SET content=excluded.content, "
                "up_to=excluded.up_to, ts=excluded.ts",
                (session, content[:self.summary_max_chars], up_to, time.time()),
            )
            self._conn.commit()

    def note_used(self, ids: List[int]) -> None:
        """这些事实被喂给模型了 —— 记一次命中，用于相关性排序。"""
        if not ids:
            return
        with self._lock:
            self._conn.executemany(
                "UPDATE facts SET hits=hits+1, last_used=? WHERE id=?",
                [(time.time(), int(i)) for i in ids],
            )
            self._conn.commit()

    def bump_phrase(self, owner: str, text: str) -> bool:
        """记一次这个人的短句/口头禅。返回是否是第一次学到。"""
        if not self.enabled or not self.learning_enabled or not owner:
            return False
        text = _PHRASE_CLEAN.sub("", (text or "").strip())
        if not (2 <= len(text) <= 12) or text in _PHRASE_STOP:
            return False
        if any(ch in text for ch in "，。！？!?,、:：;；"):
            return False
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT count FROM phrases WHERE owner=? AND text=?", (owner, text)
            ).fetchone()
            if row:
                self._conn.execute(
                    "UPDATE phrases SET count=count+1, ts=? WHERE owner=? AND text=?",
                    (now, owner, text),
                )
            else:
                self._conn.execute(
                    "INSERT INTO phrases(owner, text, count, ts) VALUES(?,?,1,?)",
                    (owner, text, now),
                )
            self._conn.commit()
            return row is None

    # ------------------------------------------------------------------ 读取
    def history(self, session: str, limit: Optional[int] = None) -> List[Dict[str, str]]:
        limit = limit or self.history_turns
        with self._lock:
            rows = self._conn.execute(
                "SELECT role, content FROM messages WHERE session=? ORDER BY id DESC LIMIT ?",
                (session, limit),
            ).fetchall()
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

    def message_count(self, session: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) c FROM messages WHERE session=?", (session,)
            ).fetchone()
        return row["c"] if row else 0

    def facts(self, owner: str, limit: Optional[int] = None,
              include_superseded: bool = False) -> List[Dict[str, Any]]:
        """按「置信度 + 新鲜度」排序的长期记忆（旧接口，保持兼容）。"""
        limit = limit or self.fact_limit
        where = "owner=?" if include_superseded else "owner=? AND superseded=0"
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM facts WHERE {where} "
                "ORDER BY confidence DESC, ts DESC LIMIT ?",
                (owner, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def relevant_facts(self, owner: str, query: str = "",
                       limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """
        按「跟当前这句话有多大关系」挑记忆，而不是无脑取最近 N 条。
        得分 = 字面相关度 + 置信度 + 用过几次 + 新鲜度 - 久未提及的衰减。
        """
        limit = limit or self.fact_limit
        qg = _grams(query or "")
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM facts WHERE owner=? AND superseded=0", (owner,)
            ).fetchall()
        now = time.time()
        scored = []
        for r in rows:
            d = dict(r)
            g = _grams(d["content"])
            overlap = len(qg & g) / max(1, len(qg)) if qg else 0.0
            jac = len(qg & g) / max(1, len(qg | g)) if qg else 0.0
            age_days = max(0.0, (now - d["ts"]) / 86400)
            decay = 0.5 ** (age_days / max(1.0, self.decay_half_life_days))
            recency = 1.0 / (1.0 + age_days / 30)
            score = (1.5 * overlap + 0.8 * jac
                     + 0.9 * float(d["confidence"])
                     + 0.12 * math.log1p(int(d["hits"] or 0))
                     + 0.25 * recency)
            score *= (0.6 + 0.4 * decay)
            d["_score"] = round(score, 4)
            scored.append(d)
        scored.sort(key=lambda x: x["_score"], reverse=True)
        return scored[:limit]

    def get_summary(self, session: str) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT content FROM summaries WHERE session=?", (session,)
            ).fetchone()
        return row["content"] if row else ""

    def sessions(self) -> List[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT session FROM messages ORDER BY session"
            ).fetchall()
        return [r["session"] for r in rows]

    def all_facts(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM facts ORDER BY ts DESC").fetchall()
        return [dict(r) for r in rows]

    def phrases(self, owner: str = "", limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            sql = "SELECT owner, text, count, ts FROM phrases"
            args: List[Any] = []
            if owner:
                sql += " WHERE owner=?"
                args.append(owner)
            sql += " ORDER BY count DESC, ts DESC LIMIT ?"
            args.append(max(1, min(limit, 200)))
            rows = self._conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def corrections(self, owner: str = "", limit: int = 30) -> List[Dict[str, Any]]:
        with self._lock:
            sql = "SELECT * FROM corrections"
            args: List[Any] = []
            if owner:
                sql += " WHERE owner=?"
                args.append(owner)
            sql += " ORDER BY ts DESC LIMIT ?"
            args.append(max(1, min(limit, 200)))
            rows = self._conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def learning_stats(self, owner: str = "") -> Dict[str, Any]:
        """给面板用的「它到底学了啥」总览。"""
        def scope(sql: str) -> tuple:
            if not owner:
                return sql, ()
            if " WHERE " in sql:
                return sql.replace(" WHERE ", " WHERE owner=? AND ", 1), (owner,)
            # 无 WHERE 的聚合语句，补一段
            if " GROUP BY " in sql:
                head, tail = sql.split(" GROUP BY ", 1)
                return head + " WHERE owner=? GROUP BY " + tail, (owner,)
            return sql + " WHERE owner=?", (owner,)

        with self._lock:
            q, a = scope("SELECT COUNT(*) c, AVG(confidence) av, SUM(hits) h "
                         "FROM facts WHERE superseded=0")
            facts = self._conn.execute(q, a).fetchone()
            q, a = scope("SELECT COUNT(*) c FROM facts WHERE superseded=1")
            superseded = self._conn.execute(q, a).fetchone()
            q, a = scope("SELECT COUNT(*) c FROM corrections")
            corr = self._conn.execute(q, a).fetchone()
            q, a = scope("SELECT COUNT(*) c FROM phrases")
            phr = self._conn.execute(q, a).fetchone()
            q, a = scope("SELECT source, COUNT(*) c FROM facts WHERE superseded=0 GROUP BY source")
            by_source = self._conn.execute(q, a).fetchall()
            summaries = self._conn.execute("SELECT COUNT(*) c FROM summaries").fetchone()
        return {
            "facts": facts["c"] or 0,
            "avg_confidence": round(float(facts["av"] or 0), 3),
            "total_hits": facts["h"] or 0,
            "superseded": superseded["c"] or 0,
            "corrections": corr["c"] or 0,
            "phrases": phr["c"] or 0,
            "summaries": summaries["c"] or 0,
            "by_source": {r["source"]: r["c"] for r in by_source},
        }

    # ------------------------------------------------------------------ 删除 / 订正
    def forget(self, owner: str, keyword: str) -> int:
        """按关键词删除某人的长期记忆，返回删除条数。"""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM facts WHERE owner=? AND content LIKE ?",
                (owner, f"%{keyword}%"),
            )
            self._conn.execute(
                "DELETE FROM phrases WHERE owner=? AND text LIKE ?",
                (owner, f"%{keyword}%"),
            )
            self._conn.commit()
            return cur.rowcount

    def clear_session(self, session: str) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM messages WHERE session=?", (session,))
            self._conn.execute("DELETE FROM summaries WHERE session=?", (session,))
            self._conn.commit()
            return cur.rowcount

    def delete_fact(self, fact_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM facts WHERE id=?", (fact_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def confirm_fact(self, fact_id: int) -> bool:
        """人在面板里点「这条没记错」-> 置信度拉满。"""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE facts SET confidence=1.0, source='confirm' WHERE id=?", (fact_id,)
            )
            self._conn.commit()
            return cur.rowcount > 0

    def correct_fact(self, fact_id: int, new_content: str) -> bool:
        """人工订正某条记忆：旧的标记被取代，新写法入库。"""
        new_content = (new_content or "").strip()[:200]
        if len(new_content) < 2:
            return False
        with self._lock:
            row = self._conn.execute("SELECT * FROM facts WHERE id=?", (fact_id,)).fetchone()
            if not row:
                return False
            now = time.time()
            self._conn.execute(
                "UPDATE facts SET superseded=1, revised_ts=? WHERE id=?", (now, fact_id)
            )
            self._conn.execute(
                "INSERT INTO corrections(owner, raw, before_text, after_text, ts) VALUES(?,?,?,?,?)",
                (row["owner"], new_content, row["content"], new_content, now),
            )
            self._conn.execute(
                "INSERT INTO facts(owner, kind, content, ts, key, confidence, source) "
                "VALUES(?,?,?,?,?,?,?)",
                (row["owner"], row["kind"], new_content, now,
                 _fact_key(new_content, row["kind"]), 1.0, "correction"),
            )
            self._conn.commit()
        return True

    def prune(self, days: float = 30, min_confidence: Optional[float] = None) -> Dict[str, int]:
        """清理垃圾记忆：被取代很久的、以及置信度过低又没被用过的。"""
        floor = self.min_confidence if min_confidence is None else min_confidence
        cutoff = time.time() - days * 86400
        with self._lock:
            a = self._conn.execute(
                "DELETE FROM facts WHERE superseded=1 AND revised_ts IS NOT NULL AND revised_ts<?",
                (cutoff,),
            ).rowcount
            b = self._conn.execute(
                "DELETE FROM facts WHERE superseded=0 AND confidence<? "
                "AND (hits IS NULL OR hits=0) AND ts<?",
                (floor, cutoff),
            ).rowcount
            self._conn.commit()
        return {"superseded_removed": a, "low_confidence_removed": b}

    # -------------------------------------------------------------- 学习入口
    def learn(self, owner: str, text: str) -> Dict[str, Any]:
        """
        从一条用户发言里学习。一次搞定：遗忘意图 / 纠正 / 新事实 / 口头禅。
        返回 {"added":[...], "corrected":bool, "forgotten":int, "phrases":[...]}
        """
        out: Dict[str, Any] = {"added": [], "corrected": False, "forgotten": 0, "phrases": []}
        if not self.enabled or not owner or not text:
            return out
        text = text.strip()
        if text.startswith("!"):          # 指令不算学习材料
            return out

        # 1) 明确要忘掉
        m = _FORGET.search(text)
        if m and not _looks_like_question(text):
            kw = re.sub(r"(吧|啊|呢|了|嘛|呀|哦|呗|哈|呗|一下|这个|那条)+$", "",
                        m.group(1).strip())
            if kw and kw not in _NOISE:
                out["forgotten"] = self.forget(owner, kw)

        # 2) 口头禅（显式教 + 短句重复）
        if self.learning_enabled:
            pm = _PHRASE_HINT.search(text)
            if pm:
                phrase = pm.group(1).strip()
                if phrase and self.bump_phrase(owner, phrase):
                    out["phrases"].append(phrase)
            elif 2 <= len(text) <= 12 and not any(c in text for c in "，。！？!?,、:：;；"):
                if self.bump_phrase(owner, text):
                    out["phrases"].append(text)

        # 3) 纠正语气：把旧说法换掉，再学新说法
        cm = _CORRECTION.search(text)
        correction = bool(cm) and not _looks_like_question(text)
        payload = cm.group(1).strip() if cm else text
        if correction:
            out["corrected"] = True
            # 纠正句里常常直接给新值，先把同主题的旧事实标记掉
            for pat, make in _KEY_RULES:
                mm = pat.search(payload)
                if mm:
                    try:
                        k = str(make(mm))
                    except Exception:
                        continue
                    keys = _conflict_keys(k)
                    ph = ",".join("?" for _ in keys)
                    with self._lock:
                        self._conn.execute(
                            f"UPDATE facts SET superseded=1, revised_ts=? "
                            f"WHERE owner=? AND superseded=0 AND key IN ({ph})",
                            (time.time(), owner, *keys),
                        )
                        self._conn.execute(
                            "INSERT INTO corrections(owner, raw, before_text, after_text, ts) "
                            "VALUES(?,?,?,?,?)",
                            (owner, text, None, payload, time.time()),
                        )
                        self._conn.commit()
                    break

        # 4) 常规抽取
        src = "correction" if correction else "rule"
        out["added"] = self._extract_into(owner, payload, src)
        return out

    def extract_facts(self, owner: str, text: str) -> List[str]:
        """兼容旧接口的规则抽取（内部改走 learn 的抽取部分）。"""
        if not self.enabled or not self.auto_extract or not text:
            return []
        if _looks_like_question(text) and "记住" not in text and "别忘" not in text:
            return []
        return self._extract_into(owner, text, "rule")

    def _extract_into(self, owner: str, text: str, source: str) -> List[str]:
        if _looks_like_question(text) and "记住" not in text and "别忘" not in text:
            return []
        added, seen = [], set()
        for pat, kind, fmt in _FACT_RULES:
            # finditer 而不是 search：一句话里「喜欢咖啡，不喜欢香菜」要两条都学到
            for m in pat.finditer(text):
                if callable(fmt):
                    content = fmt(m).strip()[:200]
                elif fmt:
                    content = fmt.format(name=m.group(1)).strip()[:200]
                else:
                    content = m.group(0).strip()[:200]
                if content in _NOISE or len(content) < 3 or content in seen:
                    continue
                seen.add(content)
                if self.add_fact(owner, content, kind, source=source):
                    added.append(content)
        return added

    # -------------------------------------------------------------- 会话摘要
    def _old_messages(self, session: str) -> List[Dict[str, Any]]:
        """取出「还没被摘要、且已经不在最近上下文窗口里」的老消息。"""
        with self._lock:
            s = self._conn.execute(
                "SELECT up_to FROM summaries WHERE session=?", (session,)
            ).fetchone()
            up_to = s["up_to"] if s else 0
            rows = self._conn.execute(
                "SELECT id, role, content FROM messages WHERE session=? AND id>? "
                "ORDER BY id ASC", (session, up_to),
            ).fetchall()
        rows = [dict(r) for r in rows]
        # 最近 history_turns 条仍作原文喂给模型，不参与压缩
        return rows[:-self.history_turns] if len(rows) > self.history_turns else []

    @staticmethod
    def _extractive_summary(items: List[Dict[str, Any]], cap: int = 900) -> str:
        """无模型依赖的抽取式摘要：挑有信息量的陈述句，去重后拼起来。"""
        picked, seen = [], set()
        for it in items:
            c = (it.get("content") or "").strip().replace("\n", " ")
            if it.get("role") != "user" or not (4 <= len(c) <= 120):
                continue
            if c[0] in "!/！" or "?" in c or "？" in c:
                continue
            k = _head(c, 16)
            if not k or k in seen:
                continue
            seen.add(k)
            picked.append(c[:80])
            if len(picked) >= 12:
                break
        return "；".join(picked)[:cap]

    def maybe_summarize(self, session: str) -> bool:
        """消息攒够了就压缩一次（抽取式，同步、零依赖）。返回是否真的写了摘要。"""
        if not self.enabled or not self.auto_summarize:
            return False
        items = self._old_messages(session)
        if len(items) < self.summarize_every:
            return False
        piece = self._extractive_summary(items)
        if not piece:
            return False
        old = self.get_summary(session)
        merged = (old + "；" + piece).strip("；")[-self.summary_max_chars:]
        self.set_summary(session, merged, items[-1]["id"])
        return True

    async def summarize_async(self, session: str, router, model: str = None) -> bool:
        """让模型把老消息写成一段连贯摘要；模型不可用/报错时回退到抽取式。"""
        if not self.enabled or not self.auto_summarize or router is None:
            return self.maybe_summarize(session)
        items = self._old_messages(session)
        if len(items) < self.summarize_every:
            return False
        transcript = "\n".join(
            f"{'用户' if i['role'] == 'user' else '大肥鱼'}：{i['content'][:160]}"
            for i in items[-60:]
        )
        old = self.get_summary(session)
        prompt = (
            "把下面这段旧对话压缩成一段不超过 200 字的中文摘要，只保留人物信息、偏好、"
            "约定和结论，不要寒暄、不要分点、不要加解释。\n"
            + (f"已有的更早摘要：{old}\n" if old else "")
            + f"旧对话：\n{transcript}\n摘要："
        )
        try:
            piece = (await router.chat(
                [{"role": "user", "content": prompt}],
                temperature=0.2, max_tokens=400, model=model,
            )).strip()
        except Exception:
            return self.maybe_summarize(session)
        if not piece:
            return self.maybe_summarize(session)
        merged = (old + "；" + piece).strip("；")[-self.summary_max_chars:]
        self.set_summary(session, merged, items[-1]["id"])
        return True

    # ------------------------------------------------------------------ 组装
    def build_context(self, session: str, owner: str,
                      char_budget: Optional[int] = None,
                      query: str = "") -> List[Dict[str, str]]:
        """把摘要 + 相关长期事实 + 语言习惯 + 最近对话 组装成模型 messages 片段。"""
        if not self.enabled:
            return []
        budget = char_budget if char_budget is not None else self.max_context_chars
        pieces: List[Dict[str, str]] = []

        summary = self.get_summary(session)
        if summary:
            pieces.append({"role": "system", "content": f"【之前聊过什么】{summary}"})

        facts = self.relevant_facts(owner, query) if self.learning_enabled else self.facts(owner)
        if facts:
            lines = "\n".join(f"- {f['content']}" for f in facts)
            pieces.append({"role": "system",
                           "content": f"【你记得关于这个人的事】\n{lines}"})
            self.note_used([f["id"] for f in facts if "id" in f])

        phrases = self.phrases(owner, limit=8) if self.learning_enabled else []
        phrases = [p for p in phrases if p["count"] >= self.phrase_min_count]
        if phrases:
            words = "、".join(p["text"] for p in phrases)
            pieces.append({"role": "system",
                           "content": f"【他平时爱这么说】{words}（自然一点，别硬套）"})

        hist = self.history(session)
        used, keep = 0, []
        for m in reversed(hist):
            c = len(m["content"])
            if used + c > budget and keep:
                break
            keep.append(m)
            used += c
        keep.reverse()
        pieces.extend(keep)
        return pieces


# ---------------------------------------------------------------------- 工具
def build_memory_tools(store: MemoryStore) -> List[Dict[str, Any]]:
    """
    给模型用的长期记忆工具定义（保留兼容）。
    注意：真正注册进 core/tools.py 的名字带 `memory.` 前缀，见 build_registry。
    """
    return [
        {
            "name": "memory.remember",
            "description": "把一条关于用户的长期事实存进记忆（偏好、约定、称呼、重要信息）。只在信息确实有价值时调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "要记住的内容"},
                    "kind": {
                        "type": "string",
                        "enum": ["fact", "preference", "commitment", "event"],
                        "description": "fact=事实 preference=偏好 commitment=约定 event=近况",
                    },
                },
                "required": ["content"],
            },
        },
        {
            "name": "memory.recall",
            "description": "查询自己已经记住的关于这个用户的信息。",
            "parameters": {
                "type": "object",
                "properties": {"keyword": {"type": "string", "description": "关键词，留空则返回全部"}},
            },
        },
        {
            "name": "memory.forget",
            "description": "用户要求忘掉某件事、或明确说之前记错了时，删掉相关记忆。",
            "parameters": {
                "type": "object",
                "properties": {"keyword": {"type": "string", "description": "要忘掉的关键词"}},
                "required": ["keyword"],
            },
        },
        {
            "name": "memory.correct",
            "description": "用户纠正了之前记过的信息时，用这条把旧说法改成新说法。",
            "parameters": {
                "type": "object",
                "properties": {
                    "old": {"type": "string", "description": "记错的内容（或能定位它的关键词）"},
                    "content": {"type": "string", "description": "正确的新内容"},
                },
                "required": ["old", "content"],
            },
        },
    ]
