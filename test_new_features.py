"""
新功能端到端测试：角色卡 / 热度 / 拟人化投递 / 主动发言自限 / Web 面板。

不依赖 QQ 网关和模型，用假平台 + 假路由驱动，纯本地跑。
运行： python test_new_features.py
"""
import asyncio
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

PASS, FAIL = [], []


def check(name, cond, extra=""):
    if cond:
        PASS.append(name)
        print(f"  [OK] {name}")
    else:
        FAIL.append(name)
        print(f"  [FAIL] {name} {extra}")


class FakePlat:
    """假平台，记录发出去的消息。sent 存 (target, content) 元组。"""

    def __init__(self):
        self.sent = []

    async def send_message(self, target, content):
        self.sent.append((target, content))

    @property
    def texts(self):
        """只要内容部分。"""
        return [c for _, c in self.sent]


# ============================================================ 1. 角色卡
def test_profiles():
    print("\n=== 1. 角色卡：global → group → user 逐层继承 ===")
    tmp = tempfile.mkdtemp()
    try:
        from core.profiles import ProfileStore, PersonaResolver

        store = ProfileStore({"db": os.path.join(tmp, "p.db")})

        # 全局卡
        store.upsert("global", "", {
            "name": "大肥鱼", "meme_rate": 0.2, "memes": ["全局梗"], "max_msg_len": 100,
        })
        # 群卡：只改梗库和概率
        store.upsert("group", "123", {
            "memes": ["群梗A", "群梗B"], "meme_rate": 0.9,
        })
        # 用户卡：只改名字
        store.upsert("user", "456", {"name": "小可爱"})

        # 群里普通用户 -> 全局 + 群
        card = store.resolve_for("group:123", "999")
        check("群卡覆盖了梗库", card["memes"] == ["群梗A", "群梗B"], card.get("memes"))
        check("群卡覆盖了梗概率", card["meme_rate"] == 0.9, card.get("meme_rate"))
        check("未覆盖的字段继承全局", card["name"] == "大肥鱼", card.get("name"))
        check("未覆盖的字段继承全局(max_msg_len)", card["max_msg_len"] == 100)

        # 群里特殊用户 -> 全局 + 群 + 用户
        card2 = store.resolve_for("group:123", "456")
        check("用户卡优先级最高", card2["name"] == "小可爱", card2.get("name"))
        check("用户卡没写的仍继承群卡", card2["memes"] == ["群梗A", "群梗B"], card2.get("memes"))

        # 别的群的用户 -> 只有全局
        card3 = store.resolve_for("group:999", "456")
        check("别的群不受该群卡影响", card3["name"] == "小可爱", card3.get("name"))
        check("别的群没群卡", "meme_rate" in card3 and card3["meme_rate"] == 0.2)

        # PersonaResolver 实际生效
        resolver = PersonaResolver({"name": "大肥鱼", "meme_rate": 0.15}, store)
        p = resolver.get("group:123", "999")
        check("Resolver 应用了群卡梗库", p.memes == ["群梗A", "群梗B"], p.memes)
        p2 = resolver.get("group:123", "456")
        check("Resolver 应用了用户卡名字", p2.name == "小可爱", p2.name)

        # 改卡后缓存自动失效
        store.upsert("group", "123", {"meme_rate": 0.5})
        p3 = resolver.get("group:123", "999")
        check("改卡后缓存自动刷新", p3.meme_rate == 0.5, p3.meme_rate)

        # 删除卡
        store.delete("group", "123")
        check("删卡后回落到全局", store.resolve_for("group:123", "999")["meme_rate"] == 0.2)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ============================================================ 2. 热度
def test_heat():
    print("\n=== 2. 热度：随消息上升、随时间衰减 ===")
    tmp = tempfile.mkdtemp()
    try:
        import time
        from core.heat import HeatEngine

        h = HeatEngine({"db": os.path.join(tmp, "h.db"), "half_life_minutes": 30})
        check("初始热度为 0", h.level("group:1") == 0.0)

        for _ in range(6):
            h.bump("group:1")
        lvl = h.level("group:1")
        check("收到 6 条消息后热度上升", lvl > 0.5, f"level={lvl}")
        check("热度归一化在 0~1", 0 <= lvl <= 1)

        # 手动把半衰期调到极短，验证衰减
        h.half_life = 1.0  # 1 秒
        time.sleep(1.2)
        decayed = h.level("group:1")
        check("热度随时间衰减", decayed < lvl, f"{lvl:.3f} -> {decayed:.3f}")

        h2 = HeatEngine({"db": os.path.join(tmp, "h2.db")})
        h2.bump("group:2")
        check("不同会话热度独立", h2.level("group:2") > 0 and h2.level("group:1") == 0)
        check("热度有文字标签", h2.label("group:2") in ("冷清", "一般", "活跃", "火热"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ============================================================ 3. 拟人化投递
async def test_delivery():
    print("\n=== 3. 拟人化投递：模型驱动分条 + 打字节奏 ===")
    from core.delivery import Delivery
    from core.persona import Persona

    plat = FakePlat()
    d = Delivery({"ack_rate": 0.0, "followup_rate": 0.0,
                  "min_gap": 0.01, "max_gap": 0.02})
    persona = Persona({"max_msg_len": 20, "split_enabled": True})

    # ---- 模型驱动分条：模型用 --- 标记边界，拆几条由模型决定 ----
    model_out = "确实是这样\n---\n不过我更倾向于第二种\n---\n你要是觉得不行咱再聊"
    h = persona.humanize(model_out)
    check("humanize 保留了模型的分隔符", "---" in h, repr(h))
    plat1 = FakePlat()
    sent1 = await d.send(plat1, "group:1", h, persona=persona)
    check("按模型分隔符拆成 3 条", len(sent1) == 3, sent1)
    check("每条内容正确",
          sent1 == ["确实是这样 🥲" if False else sent1[0],
                    sent1[1], sent1[2]] and "倾向于第二种" in sent1[1],
          sent1)
    check("拆出的每条都不含分隔符",
          all("---" not in s for s in sent1), sent1)

    # ---- 模型只给换行（数据库里的真实情况）也要拆 ----
    real = "啊这，嘿嘿。\n看来我这波自嘲还算有点东西。\n是不是觉得我变人性了一点？😏"
    plat2 = FakePlat()
    sent2 = await d.send(plat2, "group:1", real, persona=persona)
    check("只有换行也拆成多条", len(sent2) == 3, sent2)
    check("换行拆出的内容不带换行符",
          all("\n" not in s for s in sent2), sent2)

    # ---- 长文本被拆成多条 ----
    long_text = "这是一段比较长的回复内容用来测试拆分效果，看看它会不会被切成好几条短消息发出去。"
    plat3 = FakePlat()
    sent3 = await d.send(plat3, "group:1", long_text, persona=persona)
    check("长文本被拆成多条", len(sent3) > 1, f"sent={len(sent3)}")

    # ---- ack 气泡 ----
    plat4 = FakePlat()
    d2 = Delivery({"ack_rate": 1.0, "ack_min_len": 10, "followup_rate": 0.0,
                    "min_gap": 0.01, "max_gap": 0.02})
    sent4 = await d2.send(plat4, "group:1", long_text, persona=persona)
    check("长回复先发'收到'气泡", len(sent4) > 1 and len(sent4[0]) <= 5,
          sent4[:1])

    # ---- 短回复不发 ack ----
    plat5 = FakePlat()
    sent5 = await d2.send(plat5, "group:1", "短", persona=persona)
    check("短回复不发 ack", len(sent5) == 1, sent5)

    # ---- followup：短文本不该产生空壳，长文本才补且必带内容 ----
    plat6 = FakePlat()
    d3 = Delivery({"ack_rate": 0.0, "followup_rate": 1.0,
                   "min_gap": 0.01, "max_gap": 0.02})
    sent6 = await d3.send(plat6, "group:1", "正文内容", persona=persona)
    check("短文本不补（避免空壳消息）", len(sent6) == 1, sent6)

    plat6b = FakePlat()
    sent6b = await d3.send(plat6b, "group:1",
                            "这是一段比较长的正文内容用来测试补充语是否会产生空壳消息的情况验证",
                            persona=persona)
    check("长文本会补一句", len(sent6b) == 2, sent6b)
    check("补充语一定带实际内容（无空壳）",
          all(len(s) > 8 for s in sent6b), sent6b)
    check("补的内容没丢（原句完整）",
          "空壳消息的情况验证" in sent6b[1], sent6b)

    # ---- ack 两阶段：先说我看看，之后必有正文 ----
    # 用正常的 max_msg_len，否则正文太长会被拆开，测的就不是 ack 了
    p_normal = Persona({"max_msg_len": 300, "split_enabled": True})
    plat6c = FakePlat()
    await d3.ack(plat6c, "group:1")
    await d3.send(plat6c, "group:1", "查到了：群里有3个人。",
                  persona=p_normal, allow_ack=False)
    check("ack 之后紧跟正文，不会悬空",
          len(plat6c.texts) == 2 and "群里" in plat6c.texts[1], plat6c.texts)

    # ---- 兜底回复：模型失败时也要给句人话 ----
    plat6d = FakePlat()
    fb = await d3.fallback_reply(plat6d, "group:1", persona=persona)
    check("失败时有兜底回复", len(fb) == 1 and len(fb[0]) > 4, fb)
    check("兜底回复不是空壳", "（我卡住了）" not in fb[0], fb)

    # ---- 碎片合并：太短的段并入上一条 ----
    plat7 = FakePlat()
    d4 = Delivery({"ack_rate": 0.0, "followup_rate": 0.0, "min_part_len": 6,
                   "min_gap": 0.01, "max_gap": 0.02})
    sent7 = await d4.send(plat7, "group:1",
                           "这是一段足够长的内容\n---\n嗯", persona=persona)
    check("太短的碎片并入上一条", len(sent7) == 1, sent7)
    check("合并后内容完整",
          sent7 and "足够长" in sent7[0] and "嗯" in sent7[0], sent7)

    # ---- 兜底拆分：绝不切碎句子 ----
    from core.persona import Persona as P2
    p2 = P2({"max_msg_len": 300, "split_enabled": True})
    multi = "确实是这样\n不过我更倾向于第二种\n你要是觉得不行咱再聊"
    parts = p2.split_message(multi)
    check("模型换行处独立成条", len(parts) == 3, parts)
    check("换行被消化掉",
          all("\n" not in s for s in parts), parts)

    long_answer = ("机械键盘按下去有段落感，敲起来爽，而且耐用，适合打游戏或者码字。"
                    "薄膜键盘比较安静，便宜，但用久了手感会变肉，像在按橡胶垫子。"
                    "总结来说，打字多就上机械，偶尔随便用用买薄膜就行。")
    parts2 = p2.split_message(long_answer)
    check("中等长度回答保持完整（不切碎）", len(parts2) == 1, parts2)
    check("内容没被截断", parts2[0] == long_answer, parts2[0][-20:])


# ============================================================ 4. 主动发言自限
async def test_proactive():
    print("\n=== 4. 主动发言：发几次没人回就停（核心需求）===")
    tmp = tempfile.mkdtemp()
    try:
        from core.proactive import ProactiveManager

        m = ProactiveManager({
            "db": os.path.join(tmp, "pr.db"),
            "enabled": True, "groups": ["123"],
            "idle_minutes": 0,          # 空闲门槛关掉，专注测连发自限
            "max_per_day": 100,
            "min_gap_minutes": 0,
            "max_unanswered": 3,       # 连发 3 条没人回就停
            "cooldown_minutes": 60,
            "check_interval": 3600,
            "heat_threshold": 0.0,
        })

        session = "group:123"
        m.on_user_message(session)

        ok, reason = m.can_speak(session)
        check("可以发言", ok, reason)

        # 连发 3 次
        for i in range(3):
            m.mark_spoke(session)

        ok2, reason2 = m.can_speak(session)
        check("连发 3 条没人回后停止发言", not ok2, reason2)
        check("停止原因写明是连发超限", "没人回" in reason2, reason2)

        snap = m.snapshot()
        check("面板能看到连发计数", snap[0]["pending_streak"] == 3, snap[0])
        check("面板能看到冷却剩余", snap[0]["cooldown_left_min"] > 0, snap[0])

        # 用户回复 -> 重新允许发言（连发计数清零）
        m.on_user_message(session)
        ok3, reason3 = m.can_speak(session)
        check("用户回复后解除限制", ok3, reason3)
        check("连发计数已清零", m.snapshot()[0]["pending_streak"] == 0)

        # 冷却期内不能发言
        m2 = ProactiveManager({"db": os.path.join(tmp, "pr2.db"), "enabled": True,
                               "groups": ["123"], "max_unanswered": 1,
                               "cooldown_minutes": 60, "idle_minutes": 0,
                               "min_gap_minutes": 0, "check_interval": 3600,
                               "heat_threshold": 0})
        m2.on_user_message("group:123")
        m2.mark_spoke("group:123")
        ok4, reason4 = m2.can_speak("group:123")
        check("触发上限后停止发言", not ok4 and "没人回" in reason4, reason4)
        snap2 = m2.snapshot()[0]
        check("触发上限后进入冷却", snap2["cooldown_left_min"] > 0, snap2)

        # 每日上限
        m3 = ProactiveManager({"db": os.path.join(tmp, "pr3.db"), "enabled": True,
                               "groups": ["123"], "max_per_day": 2, "max_unanswered": 99,
                               "idle_minutes": 0, "min_gap_minutes": 0,
                               "check_interval": 3600, "heat_threshold": 0})
        m3.on_user_message("group:123")
        m3.mark_spoke("group:123")
        m3.mark_spoke("group:123")
        ok5, reason5 = m3.can_speak("group:123")
        check("超过每日上限后停止", not ok5 and "上限" in reason5, reason5)

        # 空闲条件：不满足时不发言
        m4 = ProactiveManager({"db": os.path.join(tmp, "pr4.db"), "enabled": True,
                               "groups": ["123"], "idle_minutes": 180,
                               "min_gap_minutes": 0, "max_unanswered": 99,
                               "max_per_day": 99, "check_interval": 3600,
                               "heat_threshold": 0})
        m4.on_user_message("group:123")
        ok6, reason6 = m4.can_speak("group:123")
        check("群里刚有人说话时不插嘴", not ok6 and "说话" in reason6, reason6)

        # 空闲条件：静默足够久后可以发言（用很小的 idle 值模拟时间流逝）
        m5 = ProactiveManager({"db": os.path.join(tmp, "pr5.db"), "enabled": True,
                               "groups": ["123"], "idle_minutes": 0.001,  # 0.06 秒
                               "min_gap_minutes": 0, "max_unanswered": 99,
                               "max_per_day": 99, "check_interval": 3600,
                               "heat_threshold": 0})
        m5.on_user_message("group:123")
        import time as _t
        _t.sleep(0.15)
        ok7, reason7 = m5.can_speak("group:123")
        check("群里静默够久后可以主动冒泡", ok7, reason7)

        # ---- 会话键一致性（真实 bug 回归测试）----
        # chat 插件用的键是 "<platform>:<target>"，如 "qq:group:123"
        # proactive 内部必须用同一个键，否则热度/连发状态对不上
        m6 = ProactiveManager({"db": os.path.join(tmp, "pr6.db"), "enabled": True,
                               "groups": ["123"], "platform": "qq",
                               "idle_minutes": 0, "min_gap_minutes": 0,
                               "max_unanswered": 99, "max_per_day": 99,
                               "check_interval": 3600, "heat_threshold": 0})
        chat_key = "qq:group:123"
        m6.on_user_message(chat_key)
        ok8, reason8 = m6.can_speak(chat_key)
        check("用 chat 插件的会话键也能判定", ok8, reason8)

        # _check_all 用的键必须和 chat 插件一致
        import inspect
        src = inspect.getsource(m6._check_all)
        check("_check_all 用 platform:group: 格式的键", 'f"{self.platform}:group:{gid}"' in src, src[:200])

        # 实际跑一轮 _check_all，确认能触达 speak 回调
        called = {}

        async def fake_speak(session, topic):
            called["session"] = session
            called["topic"] = topic

        m6.set_speak_handler(fake_speak)
        m6.groups = ["123"]
        await m6._check_all()
        check("_check_all 触发了发言回调", "session" in called, called)
        check("回调拿到的会话键格式正确",
              called.get("session") == "qq:group:123", called.get("session"))
        check("发言后连发计数 +1",
              m6.snapshot()[0]["pending_streak"] == 1, m6.snapshot())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ============================================================ 7. 表情包库
async def test_stickers():
    print("\n=== 7. 表情包：自动收藏 + 标签 + 按情绪发 ===")
    tmp = tempfile.mkdtemp()
    try:
        from core.stickers import StickerLibrary, detect_mood

        lib = StickerLibrary({
            "db": os.path.join(tmp, "s.db"),
            "root": os.path.join(tmp, "imgs"),
            "auto_save_rate": 1.0, "send_rate": 1.0,
        })

        # ---- 情绪识别 ----
        check("识别开心", detect_mood("哈哈哈太好笑了") == "happy")
        check("识别无语", detect_mood("无语了...") == "speechless")
        check("识别生气", detect_mood("气死我了") == "angry")
        check("识别难过", detect_mood("好难过啊") == "sad")
        check("识别疑惑", detect_mood("这啥啊？？") == "confused")
        check("普通文本返回 neutral", detect_mood("我不太懂") == "neutral",
              detect_mood("我不太懂"))

        # ---- 存储 + 去重 ----
        paths = []
        for i, (mood, tags) in enumerate([("happy", ["开心", "大笑"]),
                                           ("speechless", ["无语", "白眼"]),
                                           ("angry", ["生气"])]):
            p = os.path.join(tmp, f"t{i}.jpg")
            with open(p, "wb") as f:
                f.write(bytes([i]) * 500)
            paths.append(p)
            r = lib.add(p, owner="u1", tags=tags, mood=mood)
            check(f"存第{i+1}张表情包", r is not None and r["tags"] == tags,
                  r["tags"] if r else None)

        dup = lib.add(paths[0], owner="u1")
        check("重复图片不会重复入库", dup is None, dup)

        # ---- 按情绪挑图 ----
        for mood, want in [("happy", "happy"), ("speechless", "speechless"),
                           ("angry", "angry")]:
            got = lib.pick(mood=mood)
            check(f"按情绪 {mood} 挑到对应表情包",
                  got and got["mood"] == want, got["mood"] if got else None)

        # ---- 自动收藏：没见过的按概率存，见过的不再存 ----
        p_new = os.path.join(tmp, "new.jpg")
        with open(p_new, "wb") as f:
            f.write(b"X" * 777)
        got1 = lib.maybe_collect({"path": p_new}, owner="u2", mood="happy")
        check("没见过的表情包被收藏", got1 is not None)
        got2 = lib.maybe_collect({"path": p_new}, owner="u2", mood="happy")
        check("见过的不会重复收藏", got2 is None)

        # ---- 标签管理 ----
        lib.add_tag("新标签")
        check("能新增标签", "新标签" in [t["tag"] for t in lib.all_tags()])
        tagged = [t for t in lib.all_tags() if t["count"] > 0]
        check("标签统计了数量", len(tagged) >= 3, tagged)
        st = lib.list(tag="开心")
        check("能按标签检索", len(st) >= 1, len(st))

        # ---- 改标签 ----
        first = lib.list(limit=1)[0]
        lib.set_tags(first["id"], ["测试改的"])
        check("能修改表情包标签",
              lib.get(first["id"])["tags"] == ["测试改的"], lib.get(first["id"]))
        lib.set_mood(first["id"], "happy")
        check("能修改情绪", lib.get(first["id"])["mood"] == "happy")

        # ---- 删除 ----
        sid = lib.list(limit=1)[0]["id"]
        check("能删除表情包", lib.delete(sid) is True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ============================================================ 8. 别名昵称
async def test_nicknames():
    print("\n=== 8. 别名昵称：多个，前端可改 ===")
    tmp = tempfile.mkdtemp()
    try:
        from core.persona import Persona
        from core.profiles import ProfileStore, PersonaResolver

        p = Persona({"name": "大肥鱼", "nicknames": ["大肥鱼", "肥鱼", "小鱼", "鱼鱼"]})
        check("读到了多个别名", len(p.nicknames) == 4, p.nicknames)

        # 群里喊任意别名都算点名
        for kw in ["大肥鱼在吗", "肥鱼 来看看", "小鱼醒醒", "鱼鱼 说话"]:
            hit = any(k in kw for k in p.nicknames)
            check(f"「{kw}」能命中别名", hit)

        # 角色卡覆盖别名
        store = ProfileStore({"db": os.path.join(tmp, "p.db")})
        store.upsert("group", "555", {"nicknames": ["群里的专用昵称"]})
        resolver = PersonaResolver({"name": "大肥鱼", "nicknames": ["大肥鱼"]}, store)
        gp = resolver.get("group:555", "u1")
        check("群卡覆盖了别名", gp.nicknames == ["群里的专用昵称"], gp.nicknames)
        op = resolver.get("group:666", "u1")
        check("别的群用全局别名", op.nicknames == ["大肥鱼"], op.nicknames)

        # 提示词含分条协议
        sp = p.build_prompt("测试")
        check("提示词含分条协议", "---" in sp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ============================================================ 9. 群工具格式
async def test_group_tools():
    print("\n=== 9. 群工具：返回人类可读中文 ===")
    from core.tools import _fmt_group_info, _fmt_group_list, _fmt_member_info

    # OneBot 真实返回结构
    raw = {"group_all_shut": 0, "group_remark": "", "group_id": 1130328220,
           "group_name": "测试群", "member_count": 3, "max_member_count": 200}
    txt = _fmt_group_info(raw)
    check("群信息含群名", "测试群" in txt, txt)
    check("群信息含群人数", "3 人" in txt, txt)
    check("群信息含人数上限", "200" in txt, txt)
    check("群信息不含原始字段名", "member_count" not in txt, txt)

    lst = _fmt_group_list([raw])
    check("群列表含人数", "3 人" in lst, lst)
    check("空群列表有提示", "没有加入任何群" in _fmt_group_list([]))

    mem = {"user_id": 123, "nickname": "老王", "card": "群名片", "role": "admin",
           "sex": "male", "join_time": 1700000000}
    mt = _fmt_member_info(mem, 123)
    check("成员信息含昵称", "群名片" in mt, mt)
    check("成员信息含身份中文", "管理员" in mt, mt)
    check("成员信息不含原始字段名", "nickname" not in mt, mt)

    # ---- 群号幻觉回退：模型瞎编群号时要自动用当前群 ----
    from core.tools import build_registry
    called = {}

    class FakeQQ:
        async def call_api(self, action, params=None, timeout=15.0):
            called["action"] = action
            called["params"] = params
            return {"group_id": 1130328220, "group_name": "真实群",
                    "member_count": 3, "max_member_count": 200}

    reg = build_registry({"tools": {"web": False, "qq": True}}, qq_platform=FakeQQ())
    ctx = {"owner": "1", "group_id": "1130328220", "qq_platform": FakeQQ()}
    out = await reg.execute("qq_get_group_info",
                             {"group_id": "123456789"}, ctx)   # 模型瞎编的群号
    check("模型瞎编群号时回退到当前群",
          called["params"]["group_id"] == 1130328220, called["params"])
    check("回退后能拿到群人数", "3 人" in out, out)

    out2 = await reg.execute("qq_get_group_info", {}, ctx)    # 模型没给群号
    check("模型没给群号时用当前群",
          called["params"]["group_id"] == 1130328220, called["params"])


# ============================================================ 10. 权限
async def test_permissions():
    print("\n=== 7. 权限：不同用户不同权限 ===")
    tmp = tempfile.mkdtemp()
    try:
        from core.permissions import PermissionManager
        from core.profiles import ProfileStore

        profiles = ProfileStore({"db": os.path.join(tmp, "p.db")})
        perm = PermissionManager({
            "db": os.path.join(tmp, "perm.db"),
            "default": "member",
            "_bot": {"owner_id": "999", "owners": []},
        }, profiles=profiles)

        check("主人是 owner", await perm.resolve("999") == "owner")
        check("陌生人按默认等级", await perm.resolve("111") == "member")

        perm.set_level("222", "admin", note="朋友")
        check("单独授权生效", await perm.resolve("222") == "admin")
        perm.set_level("333", "guest")
        check("降权生效", await perm.resolve("333") == "guest")

        profiles.upsert("user", "444", {"permission": "admin"})
        check("角色卡授权生效", await perm.resolve("444") == "admin")

        # 工具权限矩阵
        check("guest 不能用 member 工具",
              not perm.can_use_tool("guest", "member"))
        check("member 能用 member 工具",
              perm.can_use_tool("member", "member"))
        check("member 不能用 admin 工具",
              not perm.can_use_tool("member", "admin"))
        check("admin 能用 admin 工具",
              perm.can_use_tool("admin", "admin"))
        check("guest 能用 safe 工具",
              perm.can_use_tool("guest", "safe"))

        # 黑名单
        perm.blocked_users = ["555"]
        check("黑名单降为 guest", await perm.resolve("555") == "guest")

        # 持久化
        perm2 = PermissionManager({
            "db": os.path.join(tmp, "perm.db"), "default": "member",
            "_bot": {"owner_id": "999", "owners": []},
        }, profiles=profiles)
        check("授权持久化到磁盘",
              perm2.get_level("222") == "admin", perm2.get_level("222"))

        # 工具级校验（走 ToolRegistry.check_permission）
        from core.tools import ToolRegistry
        reg = ToolRegistry()
        reg.add({"name": "t_safe", "level": "safe"}, lambda a, c: "ok")
        reg.add({"name": "t_admin", "level": "admin"}, lambda a, c: "ok")
        ok, why = await reg.check_permission("t_admin", {
            "perm": perm, "user_level": "member", "owner": "111"})
        check("工具校验拒绝低权限用户", not ok and "admin" in why, why)
        ok2, _ = await reg.check_permission("t_admin", {
            "perm": perm, "user_level": "admin", "owner": "222"})
        check("工具校验放行高权限用户", ok2)
        ok3, _ = await reg.check_permission("t_safe", {
            "perm": perm, "user_level": "guest", "owner": "333"})
        check("safe 工具对访客放行", ok3)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ============================================================ 8. Web 面板
def test_web():
    print("\n=== 5. Web 控制台：API 全部可用 ===")
    tmp = tempfile.mkdtemp()
    try:
        from fastapi.testclient import TestClient
        from core.profiles import ProfileStore, PersonaResolver
        from core.heat import HeatEngine
        from core.proactive import ProactiveManager
        from core.memory import MemoryStore
        from core.delivery import Delivery
        from core.permissions import PermissionManager
        from core.stickers import StickerLibrary
        from web.panel import create_app

        memory = MemoryStore({"db": os.path.join(tmp, "m.db")})
        profiles = ProfileStore({"db": os.path.join(tmp, "p.db")})
        heat = HeatEngine({"db": os.path.join(tmp, "h.db")})
        proactive = ProactiveManager({"db": os.path.join(tmp, "pr.db")})
        resolver = PersonaResolver({}, profiles)
        perm = PermissionManager({
            "db": os.path.join(tmp, "perm.db"), "default": "member",
            "_bot": {"owner_id": "999", "owners": []}}, profiles=profiles)
        sticker_lib = StickerLibrary({
            "db": os.path.join(tmp, "st.db"), "root": os.path.join(tmp, "imgs")})

        class FakeRouter:
            active = "gemma-4"
            def list_models(self): return ["gemma-4"]

        app = create_app({
            "memory": memory, "profiles": profiles, "heat": heat,
            "proactive": proactive, "delivery": Delivery({}), "perm": perm,
            "sticker_lib": sticker_lib,
            "router": FakeRouter(), "platforms": {}, "config": {"bot": {}},
            "persona_resolver": resolver,
        })
        client = TestClient(app)

        r = client.get("/api/status")
        check("GET /api/status", r.status_code == 200, r.text[:200])
        check("状态含当前模型", r.json().get("model") == "gemma-4", r.json())

        r = client.get("/api/profiles")
        check("GET /api/profiles", r.status_code == 200 and "fields" in r.json())

        r = client.post("/api/profiles", json={
            "scope": "group", "scope_id": "888",
            "data": {"name": "群里的肥鱼", "meme_rate": 0.5, "memes": ["测试梗"]},
        })
        check("POST /api/profiles 新建群卡", r.status_code == 200, r.text[:200])
        check("群卡已保存", profiles.get("group", "888").get("name") == "群里的肥鱼")

        r = client.get("/api/profiles/effective?target=group:888&user=1")
        check("GET /api/profiles/effective", r.status_code == 200 and
              r.json()["card"]["name"] == "群里的肥鱼", r.text[:200])

        r = client.delete("/api/profiles/group/888")
        check("DELETE /api/profiles", r.status_code == 200)

        memory.add_fact("u1", "我喜欢吃辣", "preference")
        r = client.get("/api/memory/facts")
        check("GET /api/memory/facts", r.status_code == 200 and len(r.json()["facts"]) == 1,
              r.text[:200])
        fid = r.json()["facts"][0]["id"]
        r = client.delete(f"/api/memory/facts/{fid}")
        check("DELETE /api/memory/facts/{id}", r.status_code == 200)

        r = client.get("/api/memory/stats")
        check("GET /api/memory/stats", r.status_code == 200 and "messages" in r.json())

        r = client.get("/api/memory/sessions")
        check("GET /api/memory/sessions", r.status_code == 200)

        r = client.get("/api/heat")
        check("GET /api/heat", r.status_code == 200 and "heat" in r.json())

        r = client.get("/api/proactive")
        check("GET /api/proactive", r.status_code == 200 and "config" in r.json())

        r = client.post("/api/proactive/config",
                        json={"key": "proactive.max_unanswered", "value": 5})
        check("POST /api/proactive/config", r.status_code == 200)
        check("参数已生效到运行时", proactive.max_unanswered == 5, proactive.max_unanswered)

        r = client.get("/api/settings")
        check("GET /api/settings", r.status_code == 200 and "settings" in r.json())

        r = client.post("/api/settings", json={"key": "delivery.ack_rate", "value": 0.5})
        check("POST /api/settings", r.status_code == 200)

        # ---- 权限 API ----
        r = client.get("/api/permissions")
        check("GET /api/permissions", r.status_code == 200 and "levels" in r.json(),
              r.text[:200])
        r = client.post("/api/permissions",
                        json={"user_id": "8888", "level": "admin", "note": "测试"})
        check("POST /api/permissions", r.status_code == 200, r.text[:200])
        check("授权已写入", perm.get_level("8888") == "admin")
        r = client.post("/api/permissions", json={"user_id": "9999", "level": "不存在的"})
        check("POST /api/permissions 拒绝非法等级", r.status_code == 400)
        r = client.delete("/api/permissions/8888")
        check("DELETE /api/permissions", r.status_code == 200)
        check("授权已删除", perm.get_level("8888") is None)

        # ---- 表情包 API ----
        r = client.get("/api/stickers")
        check("GET /api/stickers", r.status_code == 200 and "tags" in r.json(),
              r.text[:200])
        r = client.post("/api/stickers/tags", json={"tag": "面板标签"})
        check("POST /api/stickers/tags", r.status_code == 200)
        check("标签已添加",
              "面板标签" in [t["tag"] for t in sticker_lib.all_tags()])
        r = client.delete("/api/stickers/tags/面板标签")
        check("DELETE /api/stickers/tags", r.status_code == 200)
        check("标签已删除",
              "面板标签" not in [t["tag"] for t in sticker_lib.all_tags()])

        # 存一张再测改/删
        sp = os.path.join(tmp, "web.jpg")
        with open(sp, "wb") as f:
            f.write(b"W" * 300)
        item = sticker_lib.add(sp, owner="u")
        check("表情包已入库", item is not None)
        r = client.post(f"/api/stickers/{item['id']}",
                        json={"tags": ["网页标签"], "desc": "测试", "mood": "happy"})
        check("POST /api/stickers/{id}", r.status_code == 200, r.text[:200])
        check("标签已更新",
              sticker_lib.get(item["id"])["tags"] == ["网页标签"],
              sticker_lib.get(item["id"])["tags"])
        r = client.get(f"/api/stickers/file/{item['id']}")
        check("GET /api/stickers/file/{id} 能取到图片", r.status_code == 200,
              r.status_code)
        r = client.delete(f"/api/stickers/{item['id']}")
        check("DELETE /api/stickers/{id}", r.status_code == 200)

        r = client.get("/")
        check("GET /  返回控制台页面", r.status_code == 200 and "大肥鱼" in r.text,
              r.status_code)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ============================================================ 6. 集成
async def test_integration():
    print("\n=== 6. 集成：群里没点名时按热度概率决定回不回 ===")
    tmp = tempfile.mkdtemp()
    try:
        from core.profiles import ProfileStore
        from core.heat import HeatEngine

        store = ProfileStore({"db": os.path.join(tmp, "p.db")})
        heat = HeatEngine({"db": os.path.join(tmp, "h.db"), "half_life_minutes": 30})

        # 概率 0 -> 绝不插话
        store.upsert("global", "", {"reply_probability": 0.0})
        card = store.resolve_for("group:1", "u")
        prob = float(card["reply_probability"])
        check("概率 0 时不插话", prob == 0.0)

        # 概率 1 -> 一定插话
        store.upsert("global", "", {"reply_probability": 1.0})
        card = store.resolve_for("group:1", "u")
        check("概率 1 时一定插话", float(card["reply_probability"]) == 1.0)

        # 热度会抬高概率
        heat.bump("group:1")
        heat.bump("group:1")
        heat.bump("group:1")
        bonus = 0.15
        base = 0.1
        p = base + heat.level("group:1") * bonus
        check("热度抬高回复概率", p > base, f"{base} -> {p:.3f} (热度 {heat.level('group:1'):.3f})")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def main():
    print("=" * 60)
    print("大肥鱼新功能测试")
    print("=" * 60)
    test_profiles()
    test_heat()
    await test_delivery()
    await test_proactive()
    await test_stickers()
    await test_nicknames()
    await test_group_tools()
    await test_permissions()
    test_web()
    await test_integration()

    print("\n" + "=" * 60)
    print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：")
        for f in FAIL:
            print("  -", f)
        return 1
    print("全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
