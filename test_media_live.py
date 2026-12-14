"""
真实链路测试：模拟 OneBot 网关推消息，验证完整生产路径。

覆盖：QQPlatform 解析 -> 图片下载 -> chat 插件（人设+记忆+工具+多模态）-> 回复
消息格式全部取自 NapCat 真实日志。

用法： D:/python.exe test_media_live.py
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import websockets
import yaml

from core.bus import MessageBus
from core.router import ModelRouter
from core.security import SecurityGuard
from core.persona import Persona
from core.memory import MemoryStore
from core.tools import build_registry
from platforms.qq import QQPlatform
from plugins import chat as chat_plugin

# ---- NapCat 日志里的真实消息 ----
REAL_IMAGE = {
    "post_type": "message",
    "message_type": "private",
    "self_id": 3634201548,
    "sender": {"user_id": 10001, "nickname": "咫尺登匡庐"},
    "message": "[CQ:image,file=0EC194F0A64E410784401D95BB53A541.jpg,sub_type=0,"
               "url=https://multimedia.nt.qq.com.cn/download?appid=1406&fileid=EhTzX4Cl8mZdBBN7qf_skKC3Bp6poRiC5B0g_goov6TX54LhlwMyBHByb2RQgLsvWhBEmwGpqHZuu8GEGa4sn4GLegLSZ4IBAmd6&rkey=CAESMCS4miiLNSaBpU9b4PozuDyJVYnnrJ2t91u0kyYlhOmHo_osOKxonhK4xYe39MaRtQ,"
               "file_size=487938]",
    "raw_message": "同 raw",
    "message_id": 2025869478,
}

REAL_STICKER = {
    "post_type": "message",
    "message_type": "private",
    "self_id": 3634201548,
    "sender": {"user_id": 10001, "nickname": "咫尺登匡庐"},
    "message": "[CQ:image,summary=&#91;动画表情&#93;,file=77EFBDC651AD9F6561F3912DF089F989.jpg,sub_type=1,"
               "url=https://multimedia.nt.qq.com.cn/download?appid=1406&fileid=EhS54wdN_mZr_xj9b8W1DbZYGXB58RjT6AIg_goojIPEpYPhlwMyBHByb2RQgLsvWhAAdq9-REjtx9HO7TzmQLu5egKdRIIBAmd6&rkey=CAESMCS4miiLNSaBpU9b4PozuDyJVYnnrJ2t91u0kyYlhOmHo_osOKxonhK4xYe39MaRtQ,"
               "file_size=46163]",
    "raw_message": "同 raw",
    "message_id": 2025869480,
}

REAL_FACE = {
    "post_type": "message",
    "message_type": "private",
    "self_id": 3634201548,
    "sender": {"user_id": 10001, "nickname": "咫尺登匡庐"},
    "message": "今天状态不行[CQ:face,id=312,raw={\"faceText\":\"/变形\",\"faceType\":2}]",
    "raw_message": "同 raw",
    "message_id": 2025869481,
}

REPLIES = []


async def run():
    with open("config.yaml", "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    cfg["platforms"]["qq"]["ws_url"] = "ws://127.0.0.1:3997/"
    cfg["chat"]["memory"] = {"enabled": False}

    bus = MessageBus()
    router = ModelRouter(cfg["models"])
    security = SecurityGuard(cfg.get("security", {}))
    persona = Persona(cfg["chat"].get("persona", {}))
    memory = MemoryStore(cfg["chat"].get("memory", {}))

    gw_q = asyncio.Queue()

    async def mock_gateway(ws):
        await gw_q.put(ws)
        async for raw in ws:
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if data.get("action") == "send_msg":
                content = data.get("params", {}).get("message", "")
                REPLIES.append(content)
                print(f"  [QQ 收到回复] {content!r}")
            await ws.send(json.dumps({
                "status": "ok", "retcode": 0, "data": None, "echo": data.get("echo"),
            }))

    server = await websockets.serve(mock_gateway, "127.0.0.1", 3997)
    qq = QQPlatform(cfg["platforms"]["qq"], bus, security)
    tools = build_registry(cfg, qq_platform=qq, memory=memory, vision_router=router)

    # 注册真实的 chat 插件（人设/记忆/工具/多模态全在里面）
    await chat_plugin.register(bus, router, security, {"qq": qq}, cfg,
                              persona=persona, memory=memory, tools=tools)

    async def observer(msg):
        print(f"[总线] text={msg['text']!r} "
              f"images={len(msg.get('images') or [])} stickers={len(msg.get('stickers') or [])}")
    bus.subscribe("chat_message", observer)

    run_task = asyncio.create_task(qq.run())
    await asyncio.sleep(2)
    gw = await asyncio.wait_for(gw_q.get(), timeout=5)
    print("网关已连上大肥鱼 ✅")

    for label, evt in [("① 纯图片", REAL_IMAGE),
                       ("② 表情包", REAL_STICKER),
                       ("③ 文字+系统表情", REAL_FACE)]:
        print("\n" + "=" * 62)
        print(f"推送：{label}")
        print("=" * 62)
        REPLIES.clear()
        await gw.send(json.dumps(evt))
        await asyncio.sleep(14)

    run_task.cancel()
    server.close()
    await server.wait_closed()


if __name__ == "__main__":
    asyncio.run(run())
