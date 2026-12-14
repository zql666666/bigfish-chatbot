# -*- coding: utf-8 -*-
"""记忆库 / 学习能力自测。用临时库跑，不碰 data/memory.db。"""
import os
import sqlite3
import tempfile
import time
import unittest

from core.memory import MemoryStore, _fact_key, _similarity

OLD_SCHEMA = """
CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT NOT NULL,
                       role TEXT NOT NULL, content TEXT NOT NULL, ts REAL NOT NULL);
CREATE TABLE facts (id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL,
                    kind TEXT NOT NULL, content TEXT NOT NULL, ts REAL NOT NULL);
CREATE TABLE summaries (session TEXT PRIMARY KEY, content TEXT NOT NULL,
                        up_to INTEGER NOT NULL, ts REAL NOT NULL);
"""


def make_store(**over):
    d = tempfile.mkdtemp(prefix="bf_mem_")
    cfg = {"enabled": True, "db": os.path.join(d, "mem.db"),
           "history_turns": 5, "summarize_every": 4, "fact_limit": 10}
    cfg.update(over)
    return MemoryStore(cfg)


class TestSchemaMigration(unittest.TestCase):
    def test_fresh_db_has_all_columns(self):
        m = make_store()
        cols = {r["name"] for r in m._conn.execute("PRAGMA table_info(facts)")}
        for c in ("key", "confidence", "source", "hits", "superseded"):
            self.assertIn(c, cols)
        self.assertTrue(os.path.exists(m.db_path))

    def test_old_db_migrates_and_keeps_data(self):
        d = tempfile.mkdtemp(prefix="bf_mem_old_")
        p = os.path.join(d, "old.db")
        c = sqlite3.connect(p)
        c.executescript(OLD_SCHEMA)
        c.execute("INSERT INTO facts(owner,kind,content,ts) VALUES(?,?,?,?)",
                  ("u1", "fact", "我叫老王", time.time()))
        c.commit()
        c.close()
        m = MemoryStore({"enabled": True, "db": p})
        rows = m.facts("u1")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content"], "我叫老王")
        self.assertEqual(rows[0]["key"], "name")
        self.assertEqual(rows[0]["superseded"], 0)


class TestFactLearning(unittest.TestCase):
    def test_repeat_reinforces_not_duplicates(self):
        m = make_store()
        self.assertTrue(m.add_fact("u", "我叫老王", "fact", source="rule"))
        self.assertFalse(m.add_fact("u", "我叫老王", "fact", source="rule"))
        f = m.facts("u")
        self.assertEqual(len(f), 1)
        self.assertGreater(f[0]["confidence"], 0.55)

    def test_name_change_supersedes(self):
        m = make_store()
        m.add_fact("u", "我叫老王", "fact", source="rule")
        m.add_fact("u", "我叫老李", "fact", source="rule")
        active = m.facts("u")
        self.assertEqual(len(active), 1)
        self.assertIn("老李", active[0]["content"])
        self.assertEqual(len(m.all_facts()), 2)
        self.assertEqual(m.learning_stats("u")["superseded"], 1)
        self.assertEqual(m.corrections("u")[0]["before_text"], "我叫老王")

    def test_like_dislike_are_mutually_exclusive(self):
        m = make_store()
        m.add_fact("u", "我喜欢香菜", "preference", source="rule")
        m.add_fact("u", "我讨厌香菜", "preference", source="rule")
        self.assertEqual(len(m.facts("u")), 1)
        self.assertIn("讨厌", m.facts("u")[0]["content"])
        self.assertEqual(_fact_key("我喜欢香菜", "preference"), "like:香菜")
        self.assertEqual(_fact_key("我讨厌香菜", "preference"), "dislike:香菜")

    def test_different_likes_coexist(self):
        m = make_store()
        m.add_fact("u", "我喜欢猫", "preference", source="rule")
        m.add_fact("u", "我喜欢狗", "preference", source="rule")
        self.assertEqual(len(m.facts("u")), 2)

    def test_confirm_and_correct(self):
        m = make_store()
        m.add_fact("u", "我叫老王", "fact", source="rule")
        fid = m.facts("u")[0]["id"]
        self.assertTrue(m.confirm_fact(fid))
        self.assertEqual(m.facts("u")[0]["confidence"], 1.0)
        self.assertTrue(m.correct_fact(fid, "我叫王小明"))
        self.assertIn("王小明", m.facts("u")[0]["content"])
        self.assertEqual(len(m.facts("u")), 1)


class TestLearningFromSpeech(unittest.TestCase):
    def test_question_not_learned(self):
        m = make_store()
        out = m.learn("u", "我叫什么名字来着？")
        self.assertEqual(out["added"], [])
        self.assertEqual(m.facts("u"), [])

    def test_correction_rewrites(self):
        m = make_store()
        m.learn("u", "我叫老王")
        out = m.learn("u", "不对，我叫老李")
        self.assertTrue(out["corrected"])
        self.assertEqual(len(m.facts("u")), 1)
        self.assertIn("老李", m.facts("u")[0]["content"])

    def test_forget_intent(self):
        m = make_store()
        m.add_fact("u", "我喜欢香菜", "preference", source="rule")
        out = m.learn("u", "忘掉香菜吧")
        self.assertGreaterEqual(out["forgotten"], 1)
        self.assertEqual(len(m.facts("u")), 0)

    def test_phrase_repetition(self):
        m = make_store()
        first = m.bump_phrase("u", "绝了")
        second = m.bump_phrase("u", "绝了")
        m.bump_phrase("u", "绝了")
        self.assertTrue(first)
        self.assertFalse(second)
        p = m.phrases("u")
        self.assertEqual(len(p), 1)
        self.assertEqual(p[0]["count"], 3)
        self.assertFalse(m.bump_phrase("u", "好的"))  # 停用词

    def test_explicit_phrase_hint(self):
        m = make_store()
        out = m.learn("u", "我的口头禅是绷不住了")
        self.assertIn("绷不住了", out["phrases"])

    def test_commands_not_learned(self):
        m = make_store()
        self.assertEqual(m.learn("u", "!mem 我叫老王")["added"], [])

    def test_multiple_facts_one_sentence(self):
        m = make_store()
        out = m.learn("u", "我叫阿鱼，喜欢喝咖啡，不喜欢香菜")
        self.assertGreaterEqual(len(out["added"]), 2)
        self.assertGreaterEqual(len(m.facts("u")), 2)


class TestRetrievalAndContext(unittest.TestCase):
    def test_relevant_facts_rank_by_query(self):
        m = make_store()
        for txt in ("我喜欢喝咖啡", "我家住武汉", "我在写毕业设计"):
            m.add_fact("u", txt, "preference", source="rule")
        ranked = m.relevant_facts("u", "今天想来杯咖啡", limit=1)
        self.assertIn("咖啡", ranked[0]["content"])

    def test_note_used_increments_hits(self):
        m = make_store()
        m.add_fact("u", "我喜欢喝咖啡", "preference", source="rule")
        fid = m.facts("u")[0]["id"]
        m.note_used([fid])
        self.assertEqual(m.facts("u")[0]["hits"], 1)

    def test_build_context_has_all_layers(self):
        m = make_store()
        m.add_fact("u", "我叫阿鱼", "fact", source="rule")
        for _ in range(3):
            m.bump_phrase("u", "绝了")
        m.maybe_summarize("s1")  # 还不够
        # history_turns=5 会保留最近 5 条原文，所以要多攒几条才会触发压缩
        for i in range(12):
            m.add_message("s1", "user", f"今天在忙项目第{i}阶段，进展还行")
        m.maybe_summarize("s1")
        ctx = m.build_context("s1", "u", query="我叫啥", char_budget=2000)
        blob = "\n".join(x["content"] for x in ctx)
        self.assertIn("你记得关于这个人的事", blob)
        self.assertIn("他平时爱这么说", blob)
        self.assertIn("之前聊过什么", blob)


class TestSummaries(unittest.TestCase):
    def test_extractive_summary_written(self):
        m = make_store()
        for i in range(12):
            m.add_message("s", "user", f"我在做第{i}个模块的设计")
        self.assertTrue(m.maybe_summarize("s"))
        self.assertTrue(m.get_summary("s"))
        self.assertGreater(m._conn.execute(
            "SELECT up_to FROM summaries WHERE session='s'").fetchone()["up_to"], 0)

    def test_no_summary_when_too_few(self):
        m = make_store()
        m.add_message("s", "user", "我在写代码")
        self.assertFalse(m.maybe_summarize("s"))

    def test_summary_not_reprocess_same_messages(self):
        m = make_store()
        for i in range(12):
            m.add_message("s", "user", f"我在做第{i}个模块的设计")
        m.maybe_summarize("s")
        first = m.get_summary("s")
        self.assertFalse(m.maybe_summarize("s"))
        self.assertEqual(m.get_summary("s"), first)


class TestHousekeeping(unittest.TestCase):
    def test_stats(self):
        m = make_store()
        m.add_fact("u", "我叫阿鱼", "fact", source="rule")
        m.add_fact("u", "我叫小鱼", "fact", source="rule")
        for _ in range(3):
            m.bump_phrase("u", "绝了")
        s = m.learning_stats()
        self.assertEqual(s["facts"], 1)
        self.assertEqual(s["superseded"], 1)
        self.assertEqual(s["phrases"], 1)
        self.assertIn("rule", s["by_source"])

    def test_prune_low_confidence(self):
        m = make_store()
        m.add_fact("u", "没啥用的碎片", "event", source="rule", confidence=0.1)
        with m._lock:
            m._conn.execute("UPDATE facts SET ts=? WHERE owner='u'", (time.time() - 100 * 86400,))
            m._conn.commit()
        r = m.prune(days=30, min_confidence=0.3)
        self.assertEqual(r["low_confidence_removed"], 1)

    def test_forget_and_clear(self):
        m = make_store()
        m.add_fact("u", "我喜欢香菜", "preference", source="rule")
        self.assertEqual(m.forget("u", "香菜"), 1)
        m.add_message("s", "user", "你好")
        self.assertEqual(m.clear_session("s"), 1)


class TestSimilarity(unittest.TestCase):
    def test_similarity(self):
        self.assertEqual(_similarity("我叫老王", "我叫老王"), 1.0)
        self.assertLess(_similarity("我叫老王", "我喜欢猫"), 0.5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
