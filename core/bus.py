"""
轻量级异步事件总线。
平台适配器把收到的消息 publish 到总线，插件通过 subscribe 消费。
这样做平台与功能彻底解耦：新增平台不影响插件，新增插件不影响平台。
"""
import asyncio
from typing import Any, Callable, Dict, List


class MessageBus:
    def __init__(self) -> None:
        self._handlers: Dict[str, List[Callable]] = {}

    def subscribe(self, event_type: str, handler: Callable) -> None:
        self._handlers.setdefault(event_type, []).append(handler)

    async def publish(self, event_type: str, payload: Any) -> None:
        for handler in self._handlers.get(event_type, []):
            try:
                if asyncio.iscoroutinefunction(handler):
                    await handler(payload)
                else:
                    handler(payload)
            except Exception as e:  # 单个处理器出错不应拖垮整个总线
                print(f"[bus] handler error on '{event_type}': {e}")


# 全局单例总线
bus = MessageBus()
