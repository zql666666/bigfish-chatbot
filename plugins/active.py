"""
主动搭话插件 —— 包装 core/proactive.ProactiveManager。

真正的状态机和自限逻辑都在 core/proactive.py 里（连发几次没人回就停、
冷却、每日上限、空闲触发、热度门槛）。这里只负责：
  1. 把 manager 接进总线，收到消息时通知它（用于清零连发计数）
  2. 注入"怎么生成并发送主动发言"的处理器
  3. 启动后台检查循环

为什么要"发了没人回就停"：
  主动发言最招人烦的就是自说自话。这里连着发 N 次（默认 3 次）没人理，
  就判定这个话题/这个人当前不想听，立刻闭嘴并进入冷却（默认 6 小时）。
"""
import asyncio
import random
from typing import Any, Dict, List

from core.proactive import ProactiveManager


def _pick(lst: List[str]) -> str:
    return random.choice(lst) if lst else ""


async def register(bus, router, security, platforms, config, memory=None,
                   personas=None, profiles=None, proactive=None, delivery=None):
    """
    personas: PersonaResolver，用来按会话取对应的人设
    proactive: 已经在 main.py 里建好的 ProactiveManager（不传就自己建）
    """
    chat_cfg = config.get("chat", {}) or {}
    active_cfg = chat_cfg.get("active", {}) or {}

    mgr = proactive
    if mgr is None:
        # 没传进来才从 config 兜底（正常由 main.py 建好并套用过 DB 设置）
        mgr = ProactiveManager(active_cfg)
        mgr.enabled = bool(active_cfg.get("enabled", False))
        mgr.groups = [str(g) for g in (active_cfg.get("groups") or [])]
        mgr.idle_minutes = float(active_cfg.get("idle_minutes", 180))
        mgr.max_per_day = int(active_cfg.get("max_per_day", 6))
        mgr.min_gap_minutes = float(active_cfg.get("min_gap_minutes", 90))
        mgr.max_unanswered = int(active_cfg.get("max_unanswered", 3))
        mgr.cooldown_minutes = float(active_cfg.get("cooldown_minutes", 360))
        mgr.check_interval = float(active_cfg.get("check_interval", 300))
        mgr.heat_threshold = float(active_cfg.get("heat_threshold", 0.05))
        mgr.topics = list(active_cfg.get("topics") or [])
    # 注意：mgr 已包含 config + DB 面板设置（main.py 启动时已套用），这里不要再覆盖，
    # 否则面板里改的 proactive.enabled / proactive.groups 会被 config.yaml 冲掉。

    # 始终启动后台循环；循环内部按 enabled / groups 自限（未启用或没配群只是空转）。
    # 这样面板里临时打开开关 / 加监控群无需重启即可生效。
    asyncio.create_task(mgr.run())

    if not mgr.enabled:
        print("[active] 主动搭话已注册但当前未启用（面板打开 proactive.enabled 即可，无需重启）")
    elif not mgr.groups:
        print("[active] 主动搭话已启用但未配置监控群（面板填写 proactive.groups 即可，无需重启）")
    else:
        print(f"[active] 主动搭话已启用：监控群 {mgr.groups}，空闲 {mgr.idle_minutes:.0f} 分钟触发，"
              f"连发 {mgr.max_unanswered} 条没人回就停，冷却 {mgr.cooldown_minutes:.0f} 分钟，"
              f"每天最多 {mgr.max_per_day} 次")

    async def speak(session: str, topic: str):
        """生成一条主动发言并发送（走和正常对话一样的拟人化投递）。"""
        platform_name, target = session.split(":", 1)
        plat = platforms.get(platform_name)
        if not plat:
            return
        persona = None
        if personas is not None:
            persona = personas.get(target, "")

        prompt = (
            f"群里已经 {int(mgr.idle_minutes)} 分钟没人说话了（群 {target}）。\n"
            f"你现在想主动冒个泡，说一句跟这个话题有关的话：{topic}\n\n"
            f"要求：\n"
            f"1. 口语化，像真人随手发的一条 QQ 消息\n"
            f"2. 简短，1-2 句，别长篇大论\n"
            f"3. 别问问题刷存在感，别太正式，别写「大家好我是」这种开场白\n"
            f"4. 不要 Markdown，不要分点罗列"
        )
        answer = await router.chat(
            [{"role": "user", "content": prompt}],
            temperature=0.95,
            max_tokens=120,
        )
        answer = (answer or "").strip()
        if not answer:
            return
        if persona is not None:
            answer = persona.humanize(answer)
        answer = security.filter_content(answer)
        if delivery is not None:
            await delivery.send(plat, target, answer, persona=persona, security=security)
        else:
            await plat.send_message(target, answer)

    mgr.set_speak_handler(speak)

    # 收到消息 -> 通知 manager（清零连发计数）
    async def on_chat(msg):
        target = msg.get("target", "")
        if not target:
            return
        mgr.on_user_message(f"{msg['platform']}:{target}")

    bus.subscribe("chat_message", on_chat)
    # 后台循环已在上方启动（asyncio.create_task(mgr.run())），此处无需重复。
