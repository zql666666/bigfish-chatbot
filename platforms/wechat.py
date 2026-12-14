"""
微信适配器：企业微信（WeChat Work）官方接口。
说明：个人微信没有官方机器人 API，强行自动化违反服务条款且会封号，
因此这里用「企业微信」作为合规的「微信」通道。

- 发送：调用企业微信 message/send API（需 access_token）
- 接收：企业微信通过「回调 URL」把用户消息 POST 过来，
  需要你在企业微信后台配置回调，并提供一个公网 HTTP 服务。
  下面给出 verify_signature 用于校验，接收端可在 main 里挂一个
  轻量 HTTP 服务（Flask/FastAPI）把消息 publish 到总线。

最小接收示例（FastAPI）：
    @app.post("/wechat/callback")
    async def cb(request: Request):
        body = await request.body()
        # 1) 校验 msg_signature / timestamp / nonce
        # 2) AES 解密 body 得到 XML
        # 3) 解析出 Content、FromUserName
        # 4) await bus.publish("chat_message", {...})
"""
import time
import hashlib
import asyncio
import requests
from platforms.base import PlatformInterface


class WeChatWorkPlatform(PlatformInterface):
    def __init__(self, config: dict, bus, security) -> None:
        self.config = config
        self.bus = bus
        self.security = security
        self.access_token = None
        self.expires_at = 0

    def _ensure_token(self) -> str:
        if self.access_token and time.time() < self.expires_at:
            return self.access_token
        r = requests.get(
            "https://qyapi.weixin.qq.com/cgi-bin/gettoken",
            params={
                "corpid": self.config["corpid"],
                "corpsecret": self.config["corpsecret"],
            },
            timeout=10,
        )
        data = r.json()
        self.access_token = data["access_token"]
        self.expires_at = time.time() + data.get("expires_in", 7200) - 200
        return self.access_token

    async def connect(self) -> None:
        print("[WeChatWork] 已初始化（接收端需配置公网回调 URL）")

    async def send_message(self, target: str, content: str) -> None:
        token = self._ensure_token()
        url = f"https://qyapi.weixin.qq.com/cgi-bin/message/send?access_token={token}"
        payload = {
            "touser": target,
            "msgtype": "text",
            "agentid": int(self.config["agentid"]),
            "text": {"content": content},
        }
        requests.post(url, json=payload, timeout=10)

    async def run(self) -> None:
        # 接收端在外部 HTTP 服务，这里仅保活
        while True:
            await asyncio.sleep(3600)

    @staticmethod
    def verify_signature(token: str, msg_signature: str,
                         timestamp: str, nonce: str, echostr: str) -> bool:
        s = sorted([token, timestamp, nonce, echostr])
        sha = hashlib.sha1("".join(s).encode()).hexdigest()
        return sha == msg_signature
