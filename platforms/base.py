"""
平台适配器的统一抽象。任何新平台（Telegram / Discord / 微博 ...）
只要实现这三个方法，即可无缝接入大肥鱼。
"""
from abc import ABC, abstractmethod


class PlatformInterface(ABC):
    @abstractmethod
    async def connect(self) -> None:
        """建立连接 / 初始化鉴权。"""

    @abstractmethod
    async def send_message(self, target: str, content: str) -> None:
        """
        发送消息。
        target 约定格式：
          - QQ:      "group:123456" 或 "private:10001"
          - 企业微信:  userid 字符串
        """

    @abstractmethod
    async def run(self) -> None:
        """长驻运行：监听事件并 publish 到总线（阻塞直到退出）。"""
