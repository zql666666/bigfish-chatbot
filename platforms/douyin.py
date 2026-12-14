"""
抖音适配器：扩展占位。
现状：抖音开放平台面向企业号，主要提供内容/数据管理能力，
没有「聊天机器人」式的官方收发消息接口。因此这里仅实现统一接口，
把扩展点留好 —— 未来可接入：
  - 抖音企业号开放平台能力
  - 第三方网关 / 自有采集服务
照着 base.PlatformInterface 实现 connect/send_message/run 即可。
"""
import asyncio
from platforms.base import PlatformInterface


class DouyinPlatform(PlatformInterface):
    def __init__(self, config: dict, bus, security) -> None:
        self.config = config
        self.bus = bus
        self.security = security

    async def connect(self) -> None:
        print("[Douyin] 占位适配器已加载（未启用实际收发）")

    async def send_message(self, target: str, content: str) -> None:
        raise NotImplementedError("抖音暂无官方聊天 API，等待扩展")

    async def run(self) -> None:
        print("[Douyin] 待扩展，监听循环中...")
        while True:
            await asyncio.sleep(3600)
