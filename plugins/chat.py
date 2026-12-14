"""
核心对话插件 —— 大肥鱼的大脑。

一条消息进来会走这条流水线：

    群聊策略（要不要理你）
      → 人设 system prompt + 时间感 + 长期记忆 + 最近对话
      → 模型（可带工具：联网 / QQ 操作 / 记忆）
      → 工具循环（模型要工具 → 执行 → 回灌 → 再问）
      → 口语化后处理（加梗、加语气词、拆成多条）
      → 发送回 QQ

内置指令：
  !model            查看当前模型与可选列表
  !model <名称>     热切换模型（如 !model qwen3:14b）
  !memory           查看自己记住了什么
  !forget <关键词>  忘掉相关记忆
  !mem <内容>       手动记一条
  /help 或 帮助      显示帮助
  !reset            清空当前会话上下文
  !restart          重启大肥鱼（仅主人）
"""
import asyncio
import json
import random
import re
from typing import Any, Dict, List
from uuid import uuid4

from core.media import build_vision_content, describe_media
from core.stickers import detect_mood
from plugins import coder as coder_plugin


async def _send_sticker(plat, platforms, target: str, pick: Dict[str, Any]) -> bool:
    """
    发一张表情包。

    优先走 QQ 原生的发图（QQPlatform.send_image 之类），
    没有就退回 OneBot 的 send_msg + CQ:image。
    """
    path = pick.get("path")
    if not path:
        return False
    qq = platforms.get("qq")
    # 用平台自己的发图能力（支持本地文件）
    if qq is not None and hasattr(qq, "send_local_image"):
        try:
            await qq.send_local_image(target, path)
            return True
        except Exception:
            pass
    # 退回 OneBot send_msg + CQ 码
    try:
        if qq is not None and getattr(qq, "ws", None):
            await qq.ws.send(json.dumps({
                "action": "send_msg",
                "params": {"message": f"[CQ:image,file={path}]", **_target_params(target)},
                "echo": "echo-" + uuid4().hex[:8],
            }))
            return True
    except Exception:
        pass
    # 最后兜底：直接发文本
    try:
        await plat.send_message(target, pick.get("desc") or "🐟")
        return True
    except Exception:
        return False


def _target_params(target: str) -> Dict[str, Any]:
    """把 target 拆成 OneBot 的 group_id / user_id。"""
    if ":" in target:
        kind, chat_id = target.split(":", 1)
        if kind == "group":
            return {"group_id": int(chat_id)}
        return {"user_id": int(chat_id)}
    return {"user_id": int(target)}


def _format_reply(info: Dict[str, Any]) -> str:
    """把被引用的消息整理成一句话，塞进上下文让模型看得到。"""
    content = (info.get("content") or "").strip()
    if not content:
        return "〔对方引用了上一条消息，但内容没能取回（可能已撤回，或只有图片/表情包）〕"
    who = "你自己" if info.get("is_bot") else (info.get("nickname") or info.get("user_id") or "对方")
    return f"〔对方引用了{who}的话：「{content}」〕"

HELP_TEXT = """我是大肥鱼 🐟
· 直接发消息就行，咱正常聊
· 发图片我能看懂，发表情包我知道啥意思
· 问点新鲜事我会自己去搜
· !model 看当前模型清单（★当前）
· !model <名字> 切换模型（选择会记住，重启不丢）
· !model scan 把本机 Ollama 模型自动并入
· !model add <名> <地址> <模型id> 手动加一个
· !memory 看我记住了啥
· !mem <内容> 记一件事
· !forget <词> 忘掉某事
· !learn 看我学到了啥（把握度、口头禅、改过几次）
· !改 <旧词> = <新说法> 手动订正记错的事
· 直接说「不对，其实是…」「忘掉…」我也会自己改
· !reset 清空这段对话
· !restart 重启我自己（主人专用）
· !权限 看我的权限等级
· !权限 <QQ号> <等级> 改权限（主人专用）
· /存表情 收藏刚发来的表情包
· /表情库 看收藏的表情包
· !code <任务> 让我在沙箱里自己写代码（主人专用）
· !code @<工作空间> <任务> 在指定工作空间干活
· !code ls 看看都有哪些工作空间
· 群里的管理操作（禁言/踢人/公告）需要管理员身份"""


async def register(bus, router, security, platforms, config, persona=None, memory=None,
                   tools=None, profiles=None, heat=None, delivery=None, proactive=None,
                   resolver=None, perm=None, sticker_lib=None):
    """注册对话处理器。persona/memory/tools 可选，缺省则降级为最简模式。"""
    bot_cfg = config.get("bot", {}) or {}
    owner_id = str(bot_cfg.get("owner_id", "") or "")
    chat_cfg = config.get("chat", {}) or {}
    persona_cfg = chat_cfg.get("persona", {}) or {}
    group_cfg = chat_cfg.get("group", {}) or {}
    memory_cfg = chat_cfg.get("memory", {}) or {}

    # 群聊策略参数（这些是"全局默认"，实际每条消息还会叠加角色卡里的覆盖）
    reply_in_group = bool(group_cfg.get("reply_in_group", True))
    require_at = bool(group_cfg.get("require_at", False))
    keywords = group_cfg.get("keywords", ["大肥鱼", "肥鱼"])
    random_reply_rate = float(group_cfg.get("random_reply_rate", 0.02))
    max_rounds = int(chat_cfg.get("max_tool_rounds", 6))
    temperature = float(chat_cfg.get("temperature", 0.85))

    def _setting(key, default):
        """热参数：面板改过的优先，否则用 config.yaml 的默认值。"""
        if profiles is None:
            return default
        v = profiles.get_setting(key, None)
        return default if v is None else v

    async def on_message(msg):
        plat = platforms.get(msg["platform"])
        if not plat:
            return

        # ---- 表情包自动收藏：群/私聊都收，且不依赖后面要不要回 ----
        # 放在最前面：避免被「空文本 return」「群里没@就 return」跳过，
        # 保证私聊里的表情包也一定进入收录流程。
        if sticker_lib is not None and msg.get("stickers"):
            try:
                mood = detect_mood(msg.get("text") or "")
                for st in msg["stickers"]:
                    got = sticker_lib.maybe_collect(
                        st, owner=str(msg.get("user", "")), mood=mood)
                    if got:
                        print(f"[sticker] 已收藏表情包 {got['file']} 标签={got['tags']}")
            except Exception as e:
                print(f"[sticker] 自动收藏失败: {e}")

        text = (msg.get("text") or "").strip()
        if not text:
            return

        user = str(msg.get("user", ""))
        target = msg["target"]
        is_group = target.startswith("group:")
        session = f"{msg['platform']}:{target}"

        # ---- 解析本次对话生效的角色卡（群卡 / 用户卡覆盖全局卡）----
        card = profiles.resolve_for(target, user) if profiles else {}
        cur_persona = persona
        if resolver is not None:
            cur_persona = resolver.get(target, user)

        # 有人说话了 -> 热度上升 + 解除主动发言的连发计数
        if heat is not None:
            heat.bump(session)
        if proactive is not None:
            proactive.on_user_message(session)

        # ---- 解析这个人的权限等级 ----
        user_level = "guest"
        if perm is not None:
            try:
                user_level = await perm.resolve(
                    user, str(msg.get("group_id", "") or ""), platforms.get("qq"))
            except Exception as e:
                print(f"[chat] 权限解析失败: {e}")
                user_level = "guest"

        # 卡片里的覆盖优先于全局配置
        cur_require_at = card.get("require_at", require_at)
        cur_reply_rate = float(card.get("reply_probability",
                            _setting("reply.default_probability", random_reply_rate)))
        cur_keywords = keywords

        # ============================================== 指令（优先级最高）
        if text.startswith("!model"):
            parts = text.split()
            sub = parts[1] if len(parts) > 1 else ""
            # ---- 列出 + 当前 ----
            if sub in ("", "ls", "list", "当前", "now"):
                lines = ["🤖 模型清单（★=当前）："]
                for m in router.describe_models():
                    tag = []
                    if m["active"]:
                        tag.append("★")
                    tag.append("👁" if m["vision"] else "📝")
                    if m["local"]:
                        tag.append("🖥本地")
                    lines.append(f"  {' '.join(tag)} {m['name']}  →  {m['model']}  @ {m['api_base']}")
                await plat.send_message(target, "\n".join(lines))
                return
            # ---- 扫描并加入本机 Ollama 模型（仅主人）----
            if sub == "scan":
                if not perm.can(user_level, "owner"):
                    await plat.send_message(target, "🔒 只有主人能扫描/管理模型")
                    return
                # 从已有本地模型里推断 Ollama 地址，否则用默认
                ob = "http://localhost:11434"
                for s in router.models.values():
                    ab = s.get("api_base", "")
                    if ("localhost" in ab or "127.0.0.1" in ab) and ab.endswith("/v1"):
                        ob = ab[:-3]
                        break
                added = router.sync_ollama(ob)
                if added:
                    await plat.send_message(
                        target, f"✅ 已把本机 Ollama 模型并入：{', '.join(added)}\n"
                                f"用 `!model <名字>` 切换")
                else:
                    await plat.send_message(
                        target, "没发现新的 Ollama 模型（可能没启动，或都已收录）。"
                                "确认 Ollama 在跑：`ollama list`")
                return
            # ---- 手动添加模型（仅主人）----
            if sub == "add" and len(parts) >= 4:
                if not perm.can(user_level, "owner"):
                    await plat.send_message(target, "🔒 只有主人能添加模型")
                    return
                name, api_base, model_id = parts[2], parts[3], parts[4] if len(parts) > 4 else parts[3]
                vision = bool(parts[5]) if len(parts) > 5 else False
                ok = router.add_model(name, {
                    "api_base": api_base, "api_key": "ollama", "model": model_id,
                    "vision": vision,
                })
                await plat.send_message(
                    target, (f"✅ 已添加 {name}（{model_id}）" if ok
                             else "❌ 添加失败：名字不为空、且 api_base + model 必填"))
                return
            # ---- 删除模型（仅主人，不能删最后一个）----
            if sub == "rm" and len(parts) >= 3:
                if not perm.can(user_level, "owner"):
                    await plat.send_message(target, "🔒 只有主人能删除模型")
                    return
                ok = router.remove_model(parts[2])
                await plat.send_message(
                    target, (f"🗑️ 已删除 {parts[2]}" if ok
                             else "❌ 删不了：模型不存在、是最后一个、或正在用（先换一个）"))
                return
            # ---- 切换模型（支持模糊匹配）----
            name = parts[1]
            if name not in router.models:
                # 模糊：前缀或包含匹配
                cand = [n for n in router.models if name.lower() in n.lower()]
                if len(cand) == 1:
                    name = cand[0]
                elif len(cand) > 1:
                    await plat.send_message(
                        target, f"❌ 匹配到多个：{', '.join(cand)}，写精确点")
                    return
                else:
                    await plat.send_message(
                        target, f"❌ 没这个模型：{parts[1]}\n能用的：{', '.join(router.list_models())}")
                    return
            ok = router.set_active(name)
            if ok:
                spec = router.get_spec(name)
                vis = "（带视觉）" if spec.get("vision") else ""
                await plat.send_message(
                    target, f"✅ 已切换到 {name}{vis}\n这个选择会记住，重启也不丢。")
            else:
                await plat.send_message(target, f"❌ 切换失败：{name}")
            return

        # ============================================== 自主写代码（主人专用）
        if text.startswith("!code") or text.startswith("!工作"):
            handled = await coder_plugin.dispatch(text, plat, target, {
                "router": router, "config": config, "perm": perm,
                "user_level": user_level, "owner_id": owner_id, "user": user,
            })
            if handled:
                return

        if text in ("/help", "帮助", "/菜单", "？", "?"):
            await plat.send_message(target, HELP_TEXT)
            return

        if text.startswith("!memory") or text.startswith("!记忆"):
            if not memory:
                await plat.send_message(target, "我脑子还没接上记忆模块 😅")
                return
            facts = memory.facts(user)
            if not facts:
                await plat.send_message(target, "还没记住你啥呢，说点我听听？")
            else:
                lines = "\n".join(f"· {f['content']}" for f in facts)
                await plat.send_message(target, f"我记得这些：\n{lines}")
            return

        if text.startswith("!forget") or text.startswith("!忘掉"):
            if not memory:
                await plat.send_message(target, "记忆模块没接上，忘不了 😅")
                return
            kw = text.split(maxsplit=1)
            if len(kw) < 2:
                await plat.send_message(target, "要忘掉啥？`!forget 关键词`")
                return
            n = memory.forget(user, kw[1])
            await plat.send_message(target, f"🗑️ 忘了 {n} 条" if n else "没找到相关的")
            return

        if text.startswith("!mem") or text.startswith("!记住"):
            if not memory:
                await plat.send_message(target, "记忆模块没接上 😅")
                return
            body = text.split(maxsplit=1)
            if len(body) < 2:
                await plat.send_message(target, "要记什么？`!mem 内容`")
                return
            memory.add_fact(user, body[1], "fact", source="manual")
            await plat.send_message(target, f"🧠 记住了：{body[1]}")
            return

        if text.startswith("!learn") or text.startswith("!学了啥") or text.startswith("!学习"):
            st = memory.learning_stats(user)
            top = [p["text"] for p in memory.phrases(user, limit=5)
                   if p["count"] >= 2]
            lines = [
                "🧠 我学的东西：",
                f"· 记住 {st['facts']} 条（平均把握 {st['avg_confidence']:.2f}，被用到 {st['total_hits']} 次）",
                f"· 改过 {st['corrections']} 次，作废 {st['superseded']} 条旧说法，写了 {st['summaries']} 段聊天摘要",
            ]
            if top:
                lines.append(f"· 学会你爱说：{'、'.join(top)}")
            lines.append("· 说「不对，…」我会改，「忘掉…」我会删，「!改 关键词 = 新说法」能手动订正")
            await plat.send_message(target, "\n".join(lines))
            return

        if text.startswith("!改") or text.startswith("!订正"):
            body = text.split(maxsplit=1)
            if len(body) < 2 or ("=" not in body[1] and "：" not in body[1]):
                await plat.send_message(target, "格式：`!改 老王 = 我叫老李`")
                return
            sep = "=" if "=" in body[1] else "："
            kw, new = [x.strip() for x in body[1].split(sep, 1)]
            hit = next((f for f in memory.facts(user) if kw in f["content"]), None)
            if not hit or not new:
                await plat.send_message(target, "没找到对应的记忆，或新说法是空的")
                return
            memory.correct_fact(hit["id"], new)
            await plat.send_message(target, f"✏️ 改过来了：{new}")
            return

        if text.startswith("!reset") or text.startswith("/new"):
            if memory:
                memory.clear_session(session)
            await plat.send_message(target, "清了，重新来过 🫧")
            return

        # ---- 重启大肥鱼（仅主人）----
        if text.startswith("!restart") or text.startswith("!重启"):
            if not perm.can(user_level, "owner"):
                await plat.send_message(target, "🔒 只有主人能让我重启")
                return
            await plat.send_message(target, "🔄 大肥鱼重启中…")
            # 等消息真正发出去（WebSocket 缓冲 flush），再原地替换进程
            await asyncio.sleep(1.2)
            import os
            import sys
            sys.stdout.flush()
            sys.stderr.flush()
            os.execv(sys.executable, [sys.executable] + sys.argv)
            return

        # ---- 权限相关指令 ----
        # 注意：必须先判 `!权限列表`，否则会被 `!权限` 前缀吃掉
        if text.startswith("!权限列表") or text.startswith("!permlist"):
            if not perm:
                await plat.send_message(target, "权限模块没接上 😅")
                return
            if not perm.can(user_level, "owner"):
                await plat.send_message(target, "只有主人能看权限列表 🔒")
                return
            grants = perm.all_grants()
            if not grants:
                await plat.send_message(target, "还没单独授权过谁")
                return
            lines = "\n".join(
                f"· {g['user_id']} → {g['level']}"
                + (f"（{g['note']}）" if g.get("note") else "")
                for g in grants
            )
            await plat.send_message(target, f"权限列表：\n{lines}")
            return

        if text.startswith("!权限") or text.startswith("!perm"):
            if not perm:
                await plat.send_message(target, "权限模块没接上 😅")
                return
            parts = text.split()
            if len(parts) == 1:
                await plat.send_message(
                    target,
                    f"你的权限等级：{user_level}\n"
                    f"等级说明：guest < member < admin < owner"
                )
                return
            # 设置权限：!权限 <QQ号> <等级>
            if len(parts) >= 3:
                if not perm.can(user_level, "owner"):
                    await plat.send_message(target, "只有主人能改权限 🔒")
                    return
                target_user = parts[1]
                level = parts[2].lower()
                from core.permissions import LEVELS
                if level not in LEVELS:
                    await plat.send_message(
                        target, f"没这个等级：{level}\n"
                                f"可选：{'、'.join(LEVELS.keys())}")
                    return
                perm.set_level(target_user, level, granted_by=user)
                await plat.send_message(target, f"✅ {target_user} 的权限设为 {level}")
                return

        # ---- 表情包收藏 ----
        if text in ("/存表情", "存表情", "!存表情"):
            stickers = msg.get("stickers") or []
            if not stickers:
                await plat.send_message(target, "你得先发个表情包给我呀 🙃")
                return
            qq_plat = platforms.get("qq")
            saved = []
            if qq_plat and hasattr(qq_plat, "media"):
                for s in stickers:
                    r = qq_plat.media.save_sticker(s, user)
                    if r:
                        saved.append(r["label"])
            if saved:
                await plat.send_message(target, f"存好了：{'、'.join(saved)} 🖼")
            else:
                await plat.send_message(target, "没存上，可能是下载失败了")
            return

        if text in ("/表情库", "表情库", "!表情库"):
            qq_plat = platforms.get("qq")
            items = qq_plat.media.list_stickers() if qq_plat and hasattr(qq_plat, "media") else []
            if not items:
                await plat.send_message(target, "表情库还是空的，发个表情包再存 🫙")
            else:
                names = "、".join(i["name"] for i in items[-20:])
                await plat.send_message(target, f"存了 {len(items)} 个：\n{names}")
            return

        # ============================================== 群聊策略：要不要理
        if is_group and not reply_in_group:
            return
        if is_group:
            at_me = f"@{msg.get('self_id', '')}" in text or "[@全体成员]" in text
            # 点名判定：@它 / 喊它的任意一个别名 / 命中配置关键词
            names = list(cur_keywords)
            if cur_persona is not None and cur_persona.nicknames:
                names += cur_persona.nicknames
            hit_kw = any(k and k in text for k in names)
            if not (at_me or hit_kw):
                # 没点名：按「回复概率」决定要不要插话
                # 概率 = 基础概率 + 热度加成（群越热它话越多）
                prob = cur_reply_rate
                if heat is not None:
                    bonus = float(card.get("heat_bonus",
                                           _setting("reply.heat_bonus", 0.15)))
                    prob += heat.level(session) * bonus
                prob = max(0.0, min(1.0, prob))
                if cur_require_at or random.random() > prob:
                    return
                text = re.sub(r"\[CQ:[^\]]+\]", "", text).strip()

        # 去掉 CQ 码残留
        text = re.sub(r"\[CQ:[^\]]+\]", "", text).strip()
        # 纯表情包/纯图片时 text 可能只剩占位描述，保留它做上下文
        if not text and msg.get("has_media"):
            text = "(对方发来了图片或表情包)"

        # 用户真正打的字（不含图片/表情包占位）
        plain = (msg.get("plain_text") or "").strip()

        # 媒体说明（"一张图片" / "一个表情包"）
        media_note = ""
        if msg.get("segments"):
            media_note = describe_media(msg["segments"])
        elif msg.get("has_media"):
            media_note = "图片或表情包"

        # 用户自己真正说的字（不含引用前缀），只用于事实抽取，避免把引用内容当事实
        user_words = plain or text

        # ---- 引用/回复：让模型看得到对方引用了哪条消息 ----
        # 注意要在"群聊策略判定"之后再做，否则被引用的话里若含昵称/关键词会误触发
        reply_info = msg.get("reply_to") or {}
        reply_note = ""
        if reply_info:
            reply_note = _format_reply(reply_info)
            if reply_note:
                text = f"{reply_note}\n{text}" if text else reply_note
                if plain:
                    plain = f"{reply_note}\n{plain}"

        # 表情包自动收藏已在 on_message 最前面统一处理（群/私聊、无论是否回复都收），
        # 这里不再重复。

        # ============================================== 组装上下文
        ctx_extra = cur_persona.time_context() if cur_persona else ""
        if is_group:
            gid = target.split(":")[-1]
            ctx_extra += f"\n你现在在 QQ 群里（群号 {gid}）"
            # 关键：把真实群号明确告诉模型，否则它会瞎编一个群号
            # （实测模型问"群里多少人"时会编 123456789，导致查询失败）
            ctx_extra += (
                f"\n当前群的群号是 {gid}。"
                f"如果要查这个群的信息（人数、成员、公告等），"
                f"group_id 参数就填 {gid}，不要自己编别的数字。"
            )
        # 权限信息：让模型知道对方能干什么，避免反复尝试被拒的操作
        if user_level == "owner":
            ctx_extra += "\n对方是主人（最高权限），所有操作都能执行"
        elif user_level == "admin":
            ctx_extra += "\n对方是管理员，可以执行群管理操作（禁言/踢人/公告）"
        elif user_level == "member":
            ctx_extra += "\n对方是普通成员，只能用查询类功能，管理操作会被拒"
        else:
            ctx_extra += "\n对方权限很低（访客），管理类操作一律会被拒，别尝试"
        if user and owner_id and user == owner_id:
            ctx_extra += "\n对方是主人（管理员），管理类操作可以执行"
        elif is_group:
            ctx_extra += "\n对方是普通群友，禁言/踢人这类操作会被权限系统拒绝，别硬试"

        # 把已加入的群列表也告诉模型（私聊里问"我那些群多少人也"也能答）
        qq_plat = platforms.get("qq")
        if qq_plat is not None and hasattr(qq_plat, "call_api"):
            try:
                glist = await qq_plat.call_api("get_group_list", {})
                if glist:
                    items = "；".join(
                        f"{g.get('group_name')}(群号{g.get('group_id')}，{g.get('member_count')}人)"
                        for g in glist[:10] if isinstance(g, dict))
                    ctx_extra += f"\n你加入的群：{items}"
            except Exception:
                pass

        # 角色卡可以额外挂一句"打招呼"，让它像被点到名那样先应一声
        greeting = card.get("greeting", "")
        if greeting and random.random() < 0.5:
            try:
                await plat.send_message(target, str(greeting))
                await asyncio.sleep(random.uniform(0.3, 0.8))
            except Exception:
                pass

        sys_prompt = (cur_persona.build_prompt(ctx_extra) if cur_persona
                      else "你是一个乐于助人的中文助手，说话简洁自然。")

        msgs: List[Dict[str, Any]] = [{"role": "system", "content": sys_prompt}]

        if memory:
            # 长期记忆 + 最近对话：按当前这句话挑相关记忆，不是无脑取最近 N 条
            msgs.extend(memory.build_context(
                session, user, memory_cfg.get("max_context_chars"), query=user_words))
            # 学习：遗忘意图 / 纠正 / 新事实 / 口头禅
            # 用 user_words，避免把"引用了别人的话"误抽成自己的事实
            memory.learn(user, user_words)

        # ---- 图片 / 表情包：走多模态 ----
        images = list(msg.get("images") or [])
        stickers = list(msg.get("stickers") or [])
        all_media = images + stickers
        if all_media and router.supports_vision():
            # 让模型自己看图：content 用 OpenAI vision 数组格式
            hint = plain
            if not hint:
                if stickers and not images:
                    hint = "看看这个表情包"
                else:
                    hint = "看看这张图"
            # 把人设也塞进图片描述的提示里，避免模型突然变成写作模式
            vision_hint = (
                f"{sys_prompt}\n\n"
                f"现在对方发来了{'一张图' if images else '一个表情包'}（{media_note}）。"
                f"对方说的话是：{plain or '（没打字）'}\n\n"
                f"用你自己的话简短回应，1-2 句就好，别列细节、别分点。"
            )
            content = build_vision_content(vision_hint, all_media, max_images=3)
            msgs.append({"role": "user", "content": content})
            # 记忆里只存用户打的字，别把占位描述写进去
            text = plain or text
        elif all_media:
            # 当前模型不支持视觉：如实说明，别假装看见了
            msgs.append({"role": "user", "content": text})
            await plat.send_message(
                target,
                f"（当前模型 {router.active} 看不了图，换成 gemma-4 就能认了）"
            )
            return
        else:
            msgs.append({"role": "user", "content": text})

        # ============================================== 调用模型（带工具）
        # ack 已经发过没有（两阶段：先说我看看，有结果了再发正文）
        ack_sent = False
        try:
            if tools and tools.specs:
                async def executor(name, args):
                    nonlocal ack_sent
                    # 第一次调工具前先告诉用户在忙（但**保证之后会有正文**）
                    if not ack_sent and delivery is not None:
                        ack_sent = True
                        try:
                            await delivery.ack(plat, target)
                            await asyncio.sleep(random.uniform(0.8, 1.8))
                        except Exception:
                            pass
                    return await tools.execute(name, args, {
                        "owner": user,
                        "owner_id": owner_id,
                        "session": session,
                        "platform": msg["platform"],
                        "target": target,
                        "group_id": msg.get("group_id", ""),
                        "qq_platform": platforms.get("qq"),
                        "request_store": getattr(platforms.get("qq"), "pending_requests", None),
                        "media": all_media,
                        "msg": msg,
                        "perm": perm,
                        "user_level": user_level,
                    })

                result = await router.chat_with_tools(
                    msgs,
                    tools=tools.openai_schema(),
                    tool_executor=executor,
                    temperature=temperature,
                    max_rounds=max_rounds,
                )
                answer = result["content"]
                used = result["tool_calls"]
                if used:
                    names = ", ".join(t["name"] for t in used)
                    print(f"[chat] 使用工具: {names}")
            else:
                answer = await router.chat(msgs, temperature=temperature)
                used = []
        except Exception as e:
            print(f"[chat] 模型调用失败: {e}")
            # 失败也要给个收尾，不能就这么断掉（用户最讨厌话说一半没了）
            if delivery is not None:
                await delivery.fallback_reply(plat, target, persona=cur_persona)
            else:
                await plat.send_message(target, "⚠️ 出错了，我卡住了，你再问一遍？")
            return

        answer = (answer or "").strip()
        if not answer:
            # 空回复也要兜底，不能让 ack 气泡孤零零挂着
            print("[chat] 模型返回空内容，走兜底回复")
            if delivery is not None:
                await delivery.fallback_reply(plat, target, persona=cur_persona)
            else:
                await plat.send_message(target, "……（我卡住了）")
            return

        # ============================================== 口语化 + 发送
        if cur_persona:
            answer = cur_persona.humanize(answer)

        answer = security.filter_content(answer)

        # 用拟人化投递层发送：分多条、带打字节奏
        # allow_ack=False：ack 已经由上面的 executor 在调工具前单独发过了，
        # 这里再发一次会变成两个"我看看"，而且第一个可能后面没正文
        sent_parts: List[str] = []
        if delivery is not None:
            sent_parts = await delivery.send(
                plat, target, answer, persona=cur_persona, security=security,
                ack_rate=_setting("delivery.ack_rate", 0.22),
                followup_rate=_setting("delivery.followup_rate", 0.10),
                allow_ack=False,
            )
        else:
            # 没有 delivery 层时的兜底发送：同样要按模型的分隔符 `---` 拆开，
            # 否则 humanize 重新插入的 `---` 会被原样发到聊天里（用户看到一堆横线）。
            if cur_persona is not None and getattr(cur_persona, "SEPARATOR", None):
                raw_parts = cur_persona.split_by_separator(answer)
            else:
                raw_parts = [answer]
            parts: List[str] = []
            for rp in raw_parts:
                rp = rp.strip()
                if not rp:
                    continue
                if cur_persona is not None:
                    parts.extend(cur_persona.split_message(rp))
                else:
                    parts.append(rp)
            for i, part in enumerate(parts):
                if not part.strip():
                    continue
                await plat.send_message(target, part)
                sent_parts.append(part)
                if i < len(parts) - 1:
                    await asyncio.sleep(random.uniform(0.4, 1.1))

        # ---- 按情绪甩一张表情包（像真人会来张图）----
        if sticker_lib is not None:
            try:
                mood = detect_mood(answer)
                s_rate = float(_setting("sticker.send_rate", sticker_lib.send_rate))
                if random.random() < s_rate:
                    pick = sticker_lib.pick(mood=mood)
                    if pick:
                        await _send_sticker(plat, platforms, target, pick)
                        sent_parts.append(f"[表情包: {','.join(pick['tags']) or pick['desc'] or '随便一张'}]")
            except Exception as e:
                print(f"[sticker] 发图失败: {e}")

        # ============================================== 写入记忆
        # 每条分开存，这样上下文里能看出"这是连发的几条"，
        # 也方便在 Web 面板里核对实际发了多少条
        if memory:
            memory.add_message(session, "user", text)
            if sent_parts:
                for p in sent_parts:
                    memory.add_message(session, "assistant", p[:500])
            else:
                memory.add_message(session, "assistant", answer[:500])
            # 老消息攒够了就压成摘要（让模型写，模型不可用自动回退抽取式）
            try:
                await memory.summarize_async(session, router)
            except Exception as e:
                print(f"[memory] 摘要失败（不影响对话）：{type(e).__name__}: {e}")

    bus.subscribe("chat_message", on_message)
    # 暴露 handler，方便测试脚本直接驱动（不依赖总线）
    globals()["_HANDLER"] = on_message


# B站动态播报：把动态实时转发到 QQ（若已配置目标）
async def register_bili_relay(bus, platforms, config):
    async def on_dynamic(d):
        plat = platforms.get("qq")
        if not plat:
            return
        target = config.get("scheduler", {}).get("tasks", [{}])
        # 简单示例：转发到配置里第一个 qq 群目标（如有）
        for t in target:
            if t.get("platform") == "qq" and str(t.get("target", "")).startswith("group"):
                await plat.send_message(t["target"], f"📢 B站新动态：{d.get('dynamic_id')}")
                break
    bus.subscribe("bili_dynamic", on_dynamic)
