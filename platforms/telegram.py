"""
Telegram 适配器：仅需一个 Bot Token（@BotFather 申请），无需任何网关。
通过 Bot API 长轮询（getUpdates）接收消息，sendMessage 发送。

target 约定：Telegram 的 chat_id（字符串）。对话插件会直接用它回发。
注意：Telegram 单条消息上限 4096 字符，超长会被截断（可在插件层做分段）。
"""
import asyncio
import httpx
from platforms.base import PlatformInterface


class TelegramPlatform(PlatformInterface):
    def __init__(self, config: dict, bus, security) -> None:
        self.config = config
        self.bus = bus
        self.security = security
        self.token = config["token"]
        self.timeout = int(config.get("poll_timeout", 30))
        self.offset = 0
        self.client = httpx.AsyncClient(timeout=self.timeout + 10)

    def _url(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self.token}/{method}"

    async def connect(self) -> None:
        r = await self.client.get(self._url("getMe"))
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram getMe 失败: {data}")
        print(f"[Telegram] 已连接，bot: @{data['result'].get('username')}")

    async def send_message(self, target: str, content: str) -> None:
        # Telegram 文本上限 4096，超出截断
        content = content[:4096]
        await self.client.post(self._url("sendMessage"), json={
            "chat_id": target,
            "text": content,
        })
        self.security.anti_ban_delay()

    async def run(self) -> None:
        while True:
            try:
                r = await self.client.get(self._url("getUpdates"), params={
                    "offset": self.offset,
                    "timeout": self.timeout,
                })
                data = r.json()
                for upd in data.get("result", []):
                    self.offset = upd["update_id"] + 1
                    msg = upd.get("message")
                    if msg and msg.get("text"):
                        await self.bus.publish("chat_message", {
                            "platform": "telegram",
                            "target": str(msg["chat"]["id"]),
                            "user": str(msg["from"]["id"]),
                            "text": msg["text"],
                            "raw": upd,
                        })
            except Exception as e:
                print(f"[Telegram] 轮询出错: {e}")
                await asyncio.sleep(5)
