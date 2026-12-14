"""
B站适配器：监控指定 UP 主的新动态，发布到总线。
用途示例：UP 主发新动态时，大肥鱼自动在 QQ 群播报。
（如需私信/评论互动，需对应 API + 登录态，按需扩展）
"""
import asyncio
import requests
from platforms.base import PlatformInterface


class BilibiliPlatform(PlatformInterface):
    def __init__(self, config: dict, bus, security) -> None:
        self.config = config
        self.bus = bus
        self.security = security
        self.session = requests.Session()
        if config.get("cookie"):
            self.session.headers.update({"Cookie": config["cookie"]})
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Referer": "https://space.bilibili.com/",
        })

    async def connect(self) -> None:
        print("[Bilibili] 动态监控已初始化")

    async def send_message(self, target: str, content: str) -> None:
        print("[Bilibili] 发送消息：暂未实现（需对应 API）")

    async def run(self) -> None:
        uid = self.config.get("uid")
        interval = int(self.config.get("poll_interval", 30))
        last = None
        while True:
            try:
                if uid:
                    url = (
                        "https://api.vc.bilibili.com/dynamic_svr/v1/dynamic_svr/"
                        f"space_history?host_uid={uid}&offset_dynamic_id=0"
                    )
                    r = self.session.get(url, timeout=10).json()
                    cards = r.get("data", {}).get("cards", [])
                    if cards:
                        newest = cards[0]["desc"]["dynamic_id"]
                        if last and newest != last:
                            await self.bus.publish("bili_dynamic", {
                                "platform": "bilibili",
                                "dynamic_id": newest,
                                "text": cards[0].get("card", ""),
                            })
                        last = newest
            except Exception as e:
                print(f"[Bilibili] 轮询出错: {e}")
            await asyncio.sleep(interval)
