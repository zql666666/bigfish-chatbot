"""
图片 / 表情包识别测试。

用 NapCat 日志里抓到的**真实消息格式**做测试：
  1. 普通图片  [CQ:image,file=xxx.jpg,sub_type=0,url=...]
  2. 动画表情包 [CQ:image,summary=[动画表情],file=xxx.jpg,sub_type=1,url=...]
  3. 系统表情  [CQ:face,id=312,raw={...faceText:"/变形"...}]
  4. 戳一戳    [CQ:image,summary=[在],file=xxx.jpg,sub_type=7,url=...]

同时验证：CQ 码解析、图片下载、base64 转换、多模态调用。

用法： D:/python.exe test_media.py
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
from core.media import parse_cq, segments_to_text, extract_images, MediaCache
from plugins import chat as chat_plugin
import yaml

# ---- NapCat 日志里的真实消息 ----
REAL_IMAGE = (
    "[CQ:image,file=0EC194F0A64E410784401D95BB53A541.jpg,sub_type=0,"
    "url=https://multimedia.nt.qq.com.cn/download?appid=1406&fileid=EhTzX4Cl8mZdBBN7qf_skKC3Bp6poRiC5B0g_goov6TX54LhlwMyBHByb2RQgLsvWhBEmwGpqHZuu8GEGa4sn4GLegLSZ4IBAmd6&rkey=CAESMCS4miiLNSaBpU9b4PozuDyJVYnnrJ2t91u0kyYlhOmHo_osOKxonhK4xYe39MaRtQ,"
    "file_size=487938]"
)
REAL_STICKER = (
    "[CQ:image,summary=&#91;动画表情&#93;,file=77EFBDC651AD9F6561F3912DF089F989.jpg,sub_type=1,"
    "url=https://multimedia.nt.qq.com.cn/download?appid=1406&fileid=EhS54wdN_mZr_xj9b8W1DbZYGXB58RjT6AIg_goojIPEpYPhlwMyBHByb2RQgLsvWhAAdq9-REjtx9HO7TzmQLu5egKdRIIBAmd6&rkey=CAESMCS4miiLNSaBpU9b4PozuDyJVYnnrJ2t91u0kyYlhOmHo_osOKxonhK4xYe39MaRtQ,"
    "file_size=46163]"
)
REAL_FACE = (
    "[CQ:face,id=312,raw={\"faceIndex\":312,\"faceText\":\"/变形\",\"faceType\":2,\"packId\":null,"
    "\"stickerId\":null,\"sourceType\":null,\"stickerType\":null,\"resultId\":null}]"
)
REAL_POKE = (
    "[CQ:image,summary=&#91;在&#93;,file=618A55B35153EE5189F4E752E45761C2.jpg,sub_type=7,"
    "url=https://multimedia.nt.qq.com.cn/download?appid=1406&fileid=EhTDHnlP_Oe4eqQTmvmo7hNzflMgwRjrcSD-CijrkIj_guGXAzIEcHJvZFCAuy9aEAhdV3dZRPKAq0hKBoUWGhV6AiBrggECZ3o&rkey=CAESMCS4miiLNSaBpU9b4PozuDyJVYnnrJ2t91u0kyYlhOmHo_osOKxonhK4xYe39MaRtQ,"
    "file_size=14571]"
)


class FakeQQ:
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
        return {}


def test_parse():
    print("=" * 70)
    print("① CQ 码解析")
    print("=" * 70)
    for name, raw in [("普通图片", REAL_IMAGE), ("表情包", REAL_STICKER),
                      ("系统表情", REAL_FACE), ("戳一戳", REAL_POKE)]:
        segs = parse_cq(raw)
        txt = segments_to_text(segs)
        imgs = extract_images(segs)
        print(f"\n{name}:")
        print(f"  段数     : {len(segs)} -> {[s['type'] for s in segs]}")
        print(f"  文本描述 : {txt!r}")
        for im in imgs:
            print(f"  图片     : sub_type={im['sub_type']} sticker={im['is_sticker']} "
                  f"size={im['file_size']} url={'有' if im['url'] else '无'}")
    # 混合消息
    mixed = "你看这个[CQ:image,file=a.jpg,sub_type=0,url=http://x/y.jpg]还有这个[CQ:face,id=344,raw={}]"
    print(f"\n混合消息: {segments_to_text(parse_cq(mixed))!r}")


async def test_download():
    print("\n" + "=" * 70)
    print("② 图片下载 + base64 转换")
    print("=" * 70)
    cache = MediaCache()
    for name, raw in [("普通图片", REAL_IMAGE), ("表情包", REAL_STICKER), ("戳一戳", REAL_POKE)]:
        imgs = extract_images(parse_cq(raw))
        if not imgs:
            continue
        got = await asyncio.to_thread(cache.fetch, imgs[0]["url"], imgs[0]["file"])
        if got:
            print(f"  {name}: OK  {got['mime']} {got['size']}B  "
                  f"base64长度={len(got['data_url'])}  -> {os.path.basename(got['path'])}")
        else:
            print(f"  {name}: 下载失败")


async def test_vision():
    print("\n" + "=" * 70)
    print("③ 端到端：把图片喂给模型")
    print("=" * 70)
    with open("config.yaml", "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    cfg["chat"]["memory"] = {"enabled": False}

    router = ModelRouter(cfg["models"])
    security = SecurityGuard(cfg.get("security", {}))
    persona = Persona(cfg["chat"].get("persona", {}))
    memory = MemoryStore(cfg["chat"].get("memory", {}))
    qq = FakeQQ()
    tools = build_registry(cfg, qq_platform=qq, memory=memory, vision_router=router)
    print(f"  工具: {[s['name'] for s in tools.specs]}")
    print(f"  当前模型 {router.active} 支持视觉: {router.supports_vision()}")

    cache = MediaCache()
    test_bus = MessageBus()
    await chat_plugin.register(test_bus, router, security, {"qq": qq}, cfg,
                               persona=persona, memory=memory, tools=tools)

    # 模拟适配器处理好的消息（含已下载的 base64）
    cases = [
        ("普通图片", REAL_IMAGE, "这图里是啥"),
        ("表情包", REAL_STICKER, "这表情包啥意思"),
        ("系统表情", REAL_FACE, "这人发的是啥表情"),
    ]
    for name, raw, ask in cases:
        print(f"\n  --- {name} ---")
        segs = parse_cq(raw)
        imgs = []
        for info in extract_images(segs):
            got = await asyncio.to_thread(cache.fetch, info["url"], info.get("file", ""))
            if got:
                got["kind_label"] = "表情包" if info["is_sticker"] else "图片"
                imgs.append(got)
        plain = "".join(s.get("data", {}).get("text", "")
                        for s in segs if s.get("type") == "text").strip()
        await test_bus.publish("chat_message", {
            "platform": "qq", "target": "private:10001", "user": "10001",
            "text": plain or segments_to_text(segs),
            "plain_text": plain,
            "images": [i for i in imgs if i["kind_label"] == "图片"],
            "stickers": [i for i in imgs if i["kind_label"] == "表情包"],
            "has_media": bool(imgs),
            "self_id": "3634201548",
        })


async def main():
    test_parse()
    await test_download()
    await test_vision()
    print("\n\n全部媒体测试执行完毕 ✅")


if __name__ == "__main__":
    asyncio.run(main())
