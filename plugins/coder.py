"""
plugins/coder.py —— 「!code」自主写代码指令接入层。

把聊天里的 !code 指令翻译成对 core.coder.CodingAgent 的调用：
  · !code <任务>              在默认工作空间 scratch 里让 AI 自己写代码
  · !code @<名字> <任务>      在指定工作空间里干活（可跨会话持续）
  · !code ls                  看看都有哪些工作空间
  · !code rm @<名字>          删掉某个工作空间
  · !code / !工作             看帮助

特点：
  · 仅主人可用（要执行代码，必须最高权限）
  · 真正干活在后台 asyncio 任务里跑，不阻塞机器人其它消息
  · 进度/结果通过回调回报到原会话（带简单节流）
"""
import asyncio
import os
import shutil
import time
from typing import Any, Dict, Optional

from core.coder import CodingAgent


def _workspace_root(config: dict) -> str:
    code_cfg = (config or {}).get("code", {}) or {}
    root = code_cfg.get("workspace_root", "data/workspaces")
    if not os.path.isabs(root):
        # 相对 config.yaml 所在目录
        root = os.path.join(os.path.dirname(os.path.abspath("config.yaml")), root)
    return os.path.abspath(root)


def _pick_model(router, config: dict) -> Optional[str]:
    code_cfg = (config or {}).get("code", {}) or {}
    m = code_cfg.get("model")
    if m and m in router.models:
        return m
    # 自动挑一个名字带 coder/code 的本地模型，否则用当前激活
    for name in router.models:
        if "coder" in name.lower() or "code" in name.lower():
            return name
    return router.active


async def dispatch(text: str, plat, target: str, ctx: dict) -> bool:
    """
    处理 !code / !工作 指令。返回 True 表示已处理（chat.py 应直接 return）。
    未授权/语法错误等也在内部回复，同样返回 True。
    """
    router = ctx.get("router")
    config = ctx.get("config", {}) or {}
    perm = ctx.get("perm")
    user_level = ctx.get("user_level", "guest")
    owner_id = str(ctx.get("owner_id", "") or "")

    body = text.split(maxsplit=1)[1] if " " in text else ""

    # ---- 权限：执行代码必须主人 ----
    is_owner = (perm is not None and perm.can(user_level, "owner")) or \
               (owner_id and str(ctx.get("user", "")) == owner_id)
    if not is_owner:
        await plat.send_message(target, "🔒 自主写代码会执行命令，只有主人能触发。"
                                      "先让主人用 `!权限 <你的QQ> owner` 给你授权。")
        return True

    root = _workspace_root(config)

    # ---- 列表 ----
    if body in ("", "ls", "list", "帮助", "help", "?"):
        return await _list_workspaces(plat, target, root)

    # ---- 删除 ----
    if body.startswith("rm ") or body.startswith("删除 "):
        name = body.split(maxsplit=1)[1].strip().lstrip("@")
        return await _remove_workspace(plat, target, root, name)

    # ---- 派活：解析 @工作空间名（可选）----
    task = body
    ws_name = "scratch"
    if task.startswith("@"):
        # @名字 后面跟任务
        rest = task[1:].split(maxsplit=1)
        ws_name = rest[0].strip() or "scratch"
        task = rest[1].strip() if len(rest) > 1 else ""

    if not task:
        await plat.send_message(
            target,
            "📝 用法：\n"
            "· !code <任务描述>              在默认空间 scratch 里写代码\n"
            "· !code @<空间名> <任务描述>    在指定空间干活\n"
            "· !code ls                      看现有空间\n"
            "· !code rm @<空间名>            删一个空间\n\n"
            "例：!code @我的小工具 写一个把 CSV 转 JSON 的 python 脚本")
        return True

    # 确保工作空间目录存在
    ws_path = os.path.join(root, ws_name)
    os.makedirs(ws_path, exist_ok=True)

    code_cfg = config.get("code", {}) or {}
    model = _pick_model(router, config)
    agent = CodingAgent(
        router,
        ws_path,
        task,
        model=model,
        max_iterations=int(code_cfg.get("max_iterations", 14)),
        allowed_commands=code_cfg.get("allowed_commands") or None,
        deny_commands=code_cfg.get("deny_commands") or None,
        command_timeout=int(code_cfg.get("command_timeout", 120)),
        report=_make_reporter(plat, target, model),
        temperature=float(code_cfg.get("temperature", 0.2)),
    )

    await plat.send_message(
        target,
        f"🚀 收到！我将在工作空间 [@{ws_name}] 里自主干活\n"
        f"🤖 用的模型：{model}\n"
        f"📋 任务：{task}\n\n"
        f"（后台运行中，过程和结果会陆续发回来；这一步可能要几分钟）")

    # 后台跑，不阻塞机器人
    asyncio.create_task(_run_agent(agent, plat, target, ws_name))
    return True


async def _run_agent(agent: CodingAgent, plat, target: str, ws_name: str):
    try:
        result = await agent.run()
        verdict = "✅ 完成" if result.get("success") else "⚠️ 收尾"
        await plat.send_message(
            target,
            f"{verdict} · 工作空间 [@{ws_name}]\n"
            f"{result.get('summary', '')[:1200]}\n\n"
            f"想看/改产物可以 `!code ls` 或直接进服务器目录 "
            f"data/workspaces/{ws_name}")
    except Exception as e:
        await plat.send_message(target, f"💥 写代码流程崩了：{type(e).__name__}: {e}")
    finally:
        # 把循环里可能残留的协程异常吞掉，避免 asyncio 报错刷屏
        pass


def _make_reporter(plat, target: str, model: str):
    last = [0.0]

    async def report(msg: str):
        now = time.time()
        # 节流：非收尾消息 3 秒内只发一次
        if now - last[0] < 3 and not msg.startswith(("✅", "⚠️", "📂", "💥")):
            return
        last[0] = now
        try:
            # 长消息按 1500 字切几段发，避免单条过长
            for i in range(0, len(msg), 1500):
                await plat.send_message(target, msg[i:i + 1500])
        except Exception:
            pass

    return report


async def _list_workspaces(plat, target: str, root: str) -> bool:
    os.makedirs(root, exist_ok=True)
    try:
        items = sorted(
            d for d in os.listdir(root)
            if os.path.isdir(os.path.join(root, d))
        )
    except Exception as e:
        await plat.send_message(target, f"[错误] 列工作空间失败：{e}")
        return True
    if not items:
        await plat.send_message(
            target, "📂 还没有任何工作空间。发 `!code <任务>` 就会自动建一个 scratch。")
        return True
    lines = ["📂 现有工作空间："] + [f"· @{it}" for it in items]
    lines.append("\n用 `!code @<名字> <任务>` 在某个空间里继续干活（跨会话保留）。")
    await plat.send_message(target, "\n".join(lines))
    return True


async def _remove_workspace(plat, target: str, root: str, name: str) -> bool:
    if not name:
        await plat.send_message(target, "要删哪个？`!code rm @<名字>`")
        return True
    if name in ("scratch",):
        await plat.send_message(target, "scratch 是默认空间，不能删（内容可手动清）。")
        return True
    path = os.path.join(root, name)
    if not os.path.isdir(path):
        await plat.send_message(target, f"没有这个工作空间：@{name}")
        return True
    try:
        shutil.rmtree(path)
        await plat.send_message(target, f"🗑️ 已删除工作空间 @{name}")
    except Exception as e:
        await plat.send_message(target, f"[错误] 删除失败：{e}")
    return True
