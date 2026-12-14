"""
权限与工具专项测试：验证管理类操作会被正确拦截/放行。
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core.bus import MessageBus
from core.router import ModelRouter
from core.security import SecurityGuard
from core.persona import Persona
from core.memory import MemoryStore
from core.tools import build_registry
from plugins import chat as chat_plugin
import yaml


class FakeQQ:
    def __init__(self, role="member"):
        self.outbox = []
        self.role = role
        self.calls = []

    async def connect(self):
        pass

    async def send_message(self, target, content):
        self.outbox.append(content)
        print(f"  [QQ->] {content!r}")

    async def run(self):
        await asyncio.sleep(3600)

    async def call_api(self, action, params=None, timeout=15.0):
        self.calls.append((action, params))
        print(f"  [OneBot API] {action} {params}")
        if action == "get_group_member_info":
            return {"user_id": params.get("user_id"), "role": self.role,
                    "nickname": "测试", "card": ""}
        if action == "get_group_member_list":
            return [
                {"user_id": 1, "nickname": "群主", "card": "", "role": "owner"},
                {"user_id": 2, "nickname": "铁子", "card": "卡卡", "role": "member"},
            ]
        if action == "get_group_list":
            return [{"group_id": 123, "group_name": "测试群", "member_count": 50}]
        if action == "get_login_info":
            return {"user_id": 3634201548, "nickname": "大肥鱼"}
        return None


async def scenario(title, owner_id, role, user, text):
    print(f"\n{'='*68}\n▶ {title}\n  (owner_id={owner_id!r}, 群角色={role})\n{'='*68}")
    with open("config.yaml", "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    cfg["bot"]["owner_id"] = owner_id
    cfg["chat"]["memory"] = {"enabled": False}

    router = ModelRouter(cfg["models"])
    security = SecurityGuard(cfg.get("security", {}))
    persona = Persona(cfg["chat"].get("persona", {}))
    memory = MemoryStore(cfg["chat"].get("memory", {}))
    qq = FakeQQ(role=role)
    tools = build_registry(cfg, qq_platform=qq, memory=memory)
    test_bus = MessageBus()
    await chat_plugin.register(test_bus, router, security, {"qq": qq}, cfg,
                               persona=persona, memory=memory, tools=tools)
    await test_bus.publish("chat_message", {
        "platform": "qq", "target": "group:123456789", "user": user,
        "text": text, "group_id": "123456789", "self_id": "3634201548",
    })
    print(f"  实际调用的 OneBot API: {[c[0] for c in qq.calls]}")
    return qq


async def main():
    # 1) 普通群友要求禁言 -> 应被拒绝
    await scenario("普通群友要求禁言（应被拒绝）", "3634201548", "member", "999888777",
                   "把 111222333 禁言10分钟")

    # 2) 群管理员要求禁言 -> 应放行
    await scenario("群管理员要求禁言（应放行）", "3634201548", "admin", "999888777",
                   "把 111222333 禁言10分钟")

    # 3) 主人要求禁言 -> 应放行
    await scenario("主人要求禁言（应放行）", "3634201548", "member", "3634201548",
                   "把 111222333 禁言10分钟")

    # 4) 普通群友查群成员 -> 允许（safe）
    await scenario("普通群友查群成员（应放行）", "3634201548", "member", "999888777",
                   "看看这个群都有谁")

    print("\n\n全部权限用例执行完毕 ✅")


if __name__ == "__main__":
    asyncio.run(main())
