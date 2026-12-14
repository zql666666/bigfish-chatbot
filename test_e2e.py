"""
端到端联调（进程内）：直接驱动 chat 插件，验证
  1) 人设口语化（梗/语气词/拆条）
  2) 工具联网（真实调 Bing 搜索）
  3) 记忆持久化（跨会话记事实）
  4) 工具调用循环（模型 -> 工具 -> 回灌 -> 最终回复）

用法： D:/python.exe test_e2e.py
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core.bus import bus
from core.router import ModelRouter
from core.security import SecurityGuard
from core.persona import Persona
from core.memory import MemoryStore
from core.tools import build_registry
from plugins import chat as chat_plugin
import yaml


class FakeQQ:
    """假的 QQ 平台，把收到的消息收集起来。"""
    def __init__(self):
        self.outbox = []

    async def connect(self):
        pass

    async def send_message(self, target, content):
        self.outbox.append(content)
        print(f"  [QQ->] {content!r}")

    async def run(self):
        await asyncio.sleep(3600)

    async def call_api(self, action, params=None, timeout=15.0):
        return {"mock": action, "params": params}


async def run_case(title, cfg_patch, msgs, persona_cfg=None):
    print(f"\n{'='*70}\n▶ {title}\n{'='*70}")
    with open("config.yaml", "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    cfg["chat"] = persona_cfg or cfg.get("chat", {})
    cfg["chat"].update(cfg_patch.get("chat", {}))
    cfg["tools"] = cfg_patch.get("tools", cfg.get("tools", {}))

    router = ModelRouter(cfg["models"])
    security = SecurityGuard(cfg.get("security", {}))
    persona = Persona(cfg["chat"].get("persona", {}))
    memory = MemoryStore(cfg["chat"].get("memory", {}))
    qq = FakeQQ()
    tools = build_registry(cfg, qq_platform=qq, memory=memory)
    print(f"  工具: {[s['name'] for s in tools.specs]}")

    # 用干净的 bus，避免多次注册互相干扰
    from core.bus import MessageBus
    test_bus = MessageBus()
    await chat_plugin.register(test_bus, router, security, {"qq": qq}, cfg,
                               persona=persona, memory=memory, tools=tools)

    for m in msgs:
        print(f"\n  [用户] {m}")
        await test_bus.publish("chat_message", m)
    return qq, memory


async def main():
    # ---------- 用例 1：联网 + 工具调用循环 ----------
    qq, memory = await run_case(
        "用例1：联网搜索（真实调 Bing + gemma-4 工具循环）",
        {},
        [{
            "platform": "qq", "target": "group:123456789", "user": "999888777",
            "text": "帮我搜一下今天有什么大新闻，随便说说就行",
            "group_id": "123456789", "self_id": "3634201548",
        }],
    )

    # ---------- 用例 2：记忆（第一次说名字，第二次问它记不记得）----------
    qq2, memory2 = await run_case(
        "用例2：长期记忆（跨消息记住名字）",
        {},
        [
            {"platform": "qq", "target": "private:999888777", "user": "999888777",
             "text": "我叫老王，记住了啊", "self_id": "3634201548"},
            {"platform": "qq", "target": "private:999888777", "user": "999888777",
             "text": "我叫什么名字？", "self_id": "3634201548"},
            {"platform": "qq", "target": "private:999888777", "user": "999888777",
             "text": "!memory", "self_id": "3634201548"},
        ],
    )

    # ---------- 用例 3：人格 + 口语化 ----------
    qq3, _ = await run_case(
        "用例3：人格与口语化（你是谁）",
        {},
        [{"platform": "qq", "target": "private:999888777", "user": "999888777",
          "text": "你是谁啊？能干啥？", "self_id": "3634201548"}],
    )

    print("\n\n全部用例执行完毕 ✅")


if __name__ == "__main__":
    asyncio.run(main())
