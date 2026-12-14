"""
表情包库 —— 会收藏、会打标签、会看心情发。

三件事：
  1. **自动收藏**：群里出现的表情包，没见过的按概率存下来
     （seen 表记录已见过的，重复的不再存，避免刷屏式收藏）
  2. **标签体系**：每个表情包可以打标签（开心/无语/嘲讽/可爱/震惊…），
     标签存 SQLite，前端可增删改、按标签查
  3. **按情绪发送**：判断当前对话的情绪（开心/无语/嘲讽/难过/平静…），
     从对应标签的表情包里随机挑一个发出去，像真人会来一张图

数据落 SQLite（data/stickers.db），重启不丢。
图片文件仍在 data/media/stickers/。
"""
import hashlib
import json
import os
import random
import re
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS stickers (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    file     TEXT UNIQUE NOT NULL,     -- 文件名（相对 stickers 目录）
    hash     TEXT NOT NULL,            -- 图片内容哈希，用于去重
    tags     TEXT DEFAULT '[]',        -- JSON 数组
    desc     TEXT DEFAULT '',          -- 文字描述/含义
    mood     TEXT DEFAULT '',          -- 主导情绪（自动识别）
    owner    TEXT DEFAULT '',          -- 谁发的
    usage    INTEGER DEFAULT 0,       -- 被发过几次
    created  REAL NOT NULL,
    used_at  REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS seen (
    hash   TEXT PRIMARY KEY,
    ts     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sticker_tags (
    tag    TEXT PRIMARY KEY,
    color  TEXT DEFAULT ''
);
"""

# ------------------------------------------------------------------ 情绪标签
# 情绪 -> 该情绪下的标签。发图时按情绪挑标签，再从标签里随机挑图。
MOOD_TAGS: Dict[str, List[str]] = {
    "happy":   ["开心", "开心", "大笑", "庆祝", "可爱", "点赞"],
    "funny":   ["搞笑", "沙雕", "无语", "离谱", "苦笑"],
    "speechless": ["无语", "白眼", "震惊", "离谱", "疑惑"],
    "angry":   ["生气", "愤怒", "暴躁", "无语"],
    "sad":     ["难过", "委屈", "哭", " emo", "叹气"],
    "cool":    ["酷", "点赞", "帅", "鱼"],
    "confused": ["疑惑", "问号", "迷惑", "懵"],
    "sleepy":  ["睡觉", "困", "摸鱼", "发呆"],
    "shy":     ["害羞", "脸红", "可爱"],
}

# 预设标签（首次启动建库时写入，用户可在面板里改）
DEFAULT_TAGS = [
    "开心", "大笑", "搞笑", "沙雕", "无语", "白眼", "震惊", "离谱",
    "疑惑", "问号", "懵", "生气", "愤怒", "委屈", "难过", "哭",
    "叹气", "可爱", "害羞", "脸红", "点赞", "酷", "帅", "睡觉",
    "困", "摸鱼", "发呆", "鱼", "猫", "狗", "苦笑", "疑问", "生气",
]

# 情绪识别关键词（看回复文本判断当前心情）
MOOD_KEYWORDS: Dict[str, List[str]] = {
    "happy":    ["哈哈", "哈哈哈", "笑死", "太棒", "厉害", "爽", "开心", "爱了", "牛", "666", "好耶"],
    "funny":    ["笑不活", "蚌埠", "绷不住", "离谱", "典", "好家伙", "这波", "绝了", "有内味"],
    "speechless": ["无语", "离谱", "什么鬼", "啊这", "不理解", "迷惑", "？？", "???", "什么情况"],
    "angry":    ["气死", "离谱", "过分", "烦", "滚", "无语了", "退钱", "差评"],
    "sad":      ["难过", "伤心", "哭", "累", "emo", "委屈", "唉", "想哭", "不容易"],
    "confused": ["不懂", "啥", "为什么", "怎么", "?", "？", "迷惑", "懵", "啥意思"],
    "sleepy":   ["困", "睡", "摸鱼", "划水", "躺", "累了"],
    "shy":      ["害羞", "脸红", "别说了", "过奖"],
    "cool":     ["帅", "酷", "稳", "拿捏", "漂亮", "牛"],
}


def detect_mood(text: str) -> str:
    """
    从文本猜情绪。返回 MOOD_TAGS 的 key，找不到就返回 "neutral"。

    简单关键词匹配 —— 够用且快。命中词最多的那个情绪胜出。
    """
    if not text:
        return "neutral"
    t = str(text).lower()
    best, best_score = "neutral", 0
    for mood, words in MOOD_KEYWORDS.items():
        score = sum(1 for w in words if w.lower() in t)
        if score > best_score:
            best, best_score = mood, score
    return best


class StickerLibrary:
    """表情包库：存储、标签、检索、按情绪挑选。"""

    def __init__(self, cfg: Optional[dict] = None) -> None:
        cfg = cfg or {}
        self.root = os.path.abspath(cfg.get("root", "data/media/stickers"))
        os.makedirs(self.root, exist_ok=True)
        db_path = cfg.get("db", "data/stickers.db")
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
        # 注意：_seed_tags() 内部会自己加锁，必须在锁区**外面**调用，
        # 否则会二次加锁死锁（threading.Lock 不可重入）
        self._seed_tags()

        # 自动收藏概率
        self.auto_save_rate = float(cfg.get("auto_save_rate", 0.35))
        # 主动发图概率（每次回复后有机会甩一张图）
        self.send_rate = float(cfg.get("send_rate", 0.12))
        # 同一个人多久内不重复发同一张（秒）
        self.no_repeat_seconds = float(cfg.get("no_repeat_seconds", 300))
        self._last_sent: Dict[str, float] = {}   # file -> ts

    def _seed_tags(self) -> None:
        with self._lock:
            have = {r["tag"] for r in self._conn.execute("SELECT tag FROM sticker_tags")}
            for t in DEFAULT_TAGS:
                if t not in have:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO sticker_tags(tag, color) VALUES(?,?)", (t, ""))
            self._conn.commit()

    # ------------------------------------------------------------- 标签管理
    def add_tag(self, tag: str, color: str = "") -> bool:
        tag = str(tag).strip()
        if not tag:
            return False
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO sticker_tags(tag, color) VALUES(?,?)", (tag, color))
            self._conn.commit()
        return True

    def delete_tag(self, tag: str) -> bool:
        """删标签，同时从所有表情包上摘掉这个标签。"""
        with self._lock:
            cur = self._conn.execute("DELETE FROM sticker_tags WHERE tag=?", (tag,))
            rows = self._conn.execute(
                "SELECT id, tags FROM stickers").fetchall()
            for r in rows:
                try:
                    tags = json.loads(r["tags"]) or []
                except json.JSONDecodeError:
                    tags = []
                if tag in tags:
                    tags.remove(tag)
                    self._conn.execute("UPDATE stickers SET tags=? WHERE id=?",
                                       (json.dumps(tags, ensure_ascii=False), r["id"]))
            self._conn.commit()
            return cur.rowcount > 0

    def all_tags(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT t.tag, t.color, COUNT(s.id) n FROM sticker_tags t "
                "LEFT JOIN stickers s ON t.tag IN (SELECT value FROM json_each(s.tags)) "
                "GROUP BY t.tag ORDER BY n DESC, t.tag"
            ).fetchall()
        return [{"tag": r["tag"], "color": r["color"], "count": r["n"]} for r in rows]

    # ------------------------------------------------------------- 表情包管理
    def _hash_file(self, path: str) -> str:
        h = hashlib.md5()
        try:
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(8192), b""):
                    h.update(chunk)
        except OSError:
            return ""
        return h.hexdigest()[:16]

    def add(self, src_path: str, owner: str = "", tags: Optional[List[str]] = None,
            desc: str = "", mood: str = "") -> Optional[Dict[str, Any]]:
        """
        把一个图片存进表情包库。

        返回 {id, file, path, tags, ...}，重复或失败返回 None。
        """
        if not src_path or not os.path.exists(src_path):
            return None
        try:
            with open(src_path, "rb") as f:
                data = f.read()
        except OSError:
            return None
        if not data:
            return None
        content_hash = hashlib.md5(data).hexdigest()[:16]

        with self._lock:
            dup = self._conn.execute(
                "SELECT * FROM stickers WHERE hash=?", (content_hash,)
            ).fetchone()
            if dup:
                return None
            ext = os.path.splitext(src_path)[1].lower() or ".jpg"
            fname = f"{content_hash}{ext}"
            dest = os.path.join(self.root, fname)
            try:
                with open(dest, "wb") as d:
                    d.write(data)
            except OSError:
                return None
            now = time.time()
            cur = self._conn.execute(
                "INSERT INTO stickers(file, hash, tags, desc, mood, owner, created) "
                "VALUES(?,?,?,?,?,?,?)",
                (fname, content_hash, json.dumps(list(tags or []), ensure_ascii=False),
                 desc, mood, str(owner), now),
            )
            self._conn.commit()
            sid = cur.lastrowid
        return self.get(sid)

    def set_tags(self, sticker_id: int, tags: List[str]) -> bool:
        tags = [str(t).strip() for t in (tags or []) if str(t).strip()]
        for t in tags:
            self.add_tag(t)
        with self._lock:
            cur = self._conn.execute(
                "UPDATE stickers SET tags=? WHERE id=?",
                (json.dumps(tags, ensure_ascii=False), sticker_id))
            self._conn.commit()
            return cur.rowcount > 0

    def set_mood(self, sticker_id: int, mood: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE stickers SET mood=? WHERE id=?", (mood, sticker_id))
            self._conn.commit()
            return cur.rowcount > 0

    def set_desc(self, sticker_id: int, desc: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE stickers SET desc=? WHERE id=?", (desc, sticker_id))
            self._conn.commit()
            return cur.rowcount > 0

    def delete(self, sticker_id: int) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT file FROM stickers WHERE id=?", (sticker_id,)).fetchone()
            if not row:
                return False
            self._conn.execute("DELETE FROM stickers WHERE id=?", (sticker_id,))
            self._conn.commit()
        try:
            p = os.path.join(self.root, row["file"])
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass
        return True

    def get(self, sticker_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM stickers WHERE id=?", (sticker_id,)).fetchone()
        return self._row_to_dict(row) if row else None

    def _row_to_dict(self, row) -> Dict[str, Any]:
        try:
            tags = json.loads(row["tags"]) or []
        except json.JSONDecodeError:
            tags = []
        fname = row["file"]
        return {
            "id": row["id"],
            "file": fname,
            "path": os.path.join(self.root, fname),
            "url": f"/api/stickers/file/{row['id']}",
            "tags": tags,
            "desc": row["desc"],
            "mood": row["mood"],
            "owner": row["owner"],
            "usage": row["usage"],
            "created": row["created"],
        }

    def list(self, tag: str = "", keyword: str = "", limit: int = 200) -> List[Dict[str, Any]]:
        """列表（可按标签/关键词过滤）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM stickers ORDER BY created DESC LIMIT ?",
                (max(1, min(limit, 1000)),)
            ).fetchall()
        out = []
        for r in rows:
            d = self._row_to_dict(r)
            if tag and tag not in d["tags"]:
                continue
            if keyword and keyword.lower() not in (d["desc"] or "").lower():
                continue
            out.append(d)
        return out

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            n = self._conn.execute("SELECT COUNT(*) c FROM stickers").fetchone()["c"]
            seen = self._conn.execute("SELECT COUNT(*) c FROM seen").fetchone()["c"]
            tags = self._conn.execute("SELECT COUNT(*) c FROM sticker_tags").fetchone()["c"]
        return {"stickers": n, "seen": seen, "tags": tags}

    # ------------------------------------------------------------- 自动收藏
    def mark_seen(self, content_hash: str) -> bool:
        """标记"见过了"。返回 True 表示这是第一次见。"""
        if not content_hash:
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT hash FROM seen WHERE hash=?", (content_hash,)).fetchone()
            if row:
                return False
            self._conn.execute(
                "INSERT OR REPLACE INTO seen(hash, ts) VALUES(?,?)",
                (content_hash, time.time()))
            self._conn.commit()
            return True

    def maybe_collect(self, img: Dict[str, Any], owner: str = "",
                      mood: str = "") -> Optional[Dict[str, Any]]:
        """
        见到一个表情包时调用。

        逻辑：**只要表情包库里还没有，就有概率收录**（auto_save_rate，默认 35%）。
        已经成功收录进库的（按内容哈希去重）跳过；没收录过的**每次出现都重新掷骰子**，
        所以热门表情包不会因为「第一次没摇中」就永远错过。
        （不再用 seen 表做一次性拦截——那会导致热门表情包只判断一次就再没机会。）
        """
        path = img.get("path")
        if not path or not os.path.exists(path):
            return None
        content_hash = self._hash_file(path)
        if not content_hash:
            return None
        # 已经在表情包库里了（之前成功收录过）-> 跳过，不重复存
        with self._lock:
            dup = self._conn.execute(
                "SELECT id FROM stickers WHERE hash=?", (content_hash,)).fetchone()
        if dup:
            return None
        # 没收录过 -> 每次出现都给一次概率机会
        if random.random() > self.auto_save_rate:
            return None
        tags = list(MOOD_TAGS.get(mood, []))[:2] if mood else []
        return self.add(path, owner=owner, tags=tags, mood=mood)

    # ------------------------------------------------------------- 按情绪挑图
    def pick(self, mood: str = "neutral", tag: str = "",
             avoid_repeat: bool = True) -> Optional[Dict[str, Any]]:
        """
        按情绪挑一个表情包。

        1. 优先找「情绪标签」下的图
        2. 找不到就找「主导情绪字段」匹配的
        3. 还找不到就随便给一个
        """
        candidates: List[Dict[str, Any]] = []
        if tag:
            candidates = self.list(tag=tag, limit=200)
        if not candidates and mood:
            wanted = MOOD_TAGS.get(mood, [])
            for t in wanted:
                found = self.list(tag=t, limit=50)
                if found:
                    candidates = found
                    break
        if not candidates and mood:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT * FROM stickers WHERE mood=? ORDER BY usage ASC LIMIT 50",
                    (mood,)).fetchall()
            candidates = [self._row_to_dict(r) for r in rows]
        if not candidates:
            candidates = self.list(limit=100)

        if not candidates:
            return None

        # 避免短时间内重复发同一张
        now = time.time()
        if avoid_repeat:
            fresh = [c for c in candidates
                     if (now - self._last_sent.get(c["file"], 0)) > self.no_repeat_seconds]
            if fresh:
                candidates = fresh

        choice = random.choice(candidates)
        self._last_sent[choice["file"]] = now
        with self._lock:
            self._conn.execute(
                "UPDATE stickers SET usage=usage+1, used_at=? WHERE id=?",
                (now, choice["id"]))
            self._conn.commit()
        return choice
