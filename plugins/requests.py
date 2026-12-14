"""
好友申请 / 加群申请 / 入群邀请 处理模块。

OneBot 协议**不支持**机器人主动加好友或主动加入任意群，
但别人来加你好友、邀请大肥鱼入群、或申请进群时，会推送 `request` 事件。
本模块：
  1. 订阅总线上的 `qq_request` 事件，把待处理请求存进 RequestStore；
  2. 按 config 的 requests.* 规则自动同意/拒绝（默认全关，需手动开）；
  3. 提供 qq_list_pending_requests / qq_handle_friend_request /
     qq_handle_group_request 三个工具，由 AI 在对话里处理。

注意：store 直接挂在 QQPlatform 实例的 `pending_requests` 上，
这样工具（通过 ctx.request_store）和本模块（通过 qq 实例）共享同一份数据。
"""
from typing import Any, Dict, List, Optional


class RequestStore:
    """内存里的待处理请求表（进程内有效，重启清空）。"""

    def __init__(self) -> None:
        self._items: Dict[str, Dict[str, Any]] = {}

    def add(self, info: Dict[str, Any]) -> None:
        self._items[info["flag"]] = info

    def get(self, flag: str) -> Optional[Dict[str, Any]]:
        return self._items.get(flag)

    def remove(self, flag: str) -> None:
        self._items.pop(flag, None)

    def list(self) -> List[Dict[str, Any]]:
        # 按时间倒序，最新的在前
        return sorted(self._items.values(), key=lambda x: x.get("time", 0), reverse=True)

    def __len__(self) -> int:
        return len(self._items)


async def register(bus, qq_platform, config: dict, logger=print) -> Optional[RequestStore]:
    """
    订阅 qq_request 事件，按配置自动处理。
    返回创建好的 RequestStore（供 main.py 挂到 qq_platform.pending_requests）。
    """
    if qq_platform is None:
        logger("[requests] 未启用（没有 QQ 适配器）")
        return None

    req_cfg = (config or {}).get("requests", {}) or {}
    enabled = bool(req_cfg.get("enabled", False))
    auto_friends = bool(req_cfg.get("auto_approve_friends", False))
    auto_groups = bool(req_cfg.get("auto_approve_groups", False))
    auto_invites = bool(req_cfg.get("auto_approve_invites", False))  # 被邀请入群默认同意
    notify_owner = bool(req_cfg.get("notify_owner", True))
    owner_id = str(req_cfg.get("owner_id", "") or "")

    store = RequestStore()
    # 挂到 QQ 实例上，工具和本模块共享
    qq_platform.pending_requests = store

    if not enabled:
        logger("[requests] 申请处理未启用（config.yaml 的 requests.enabled=false）")
        # 仍订阅以便记录（不自动处理），但保持 store 可用
    else:
        logger(f"[requests] 申请处理已启用："
               f"好友自动同意={auto_friends} 加群申请自动同意={auto_groups} "
               f"入群邀请自动同意={auto_invites}")

    async def on_request(info: Dict[str, Any]) -> None:
        store.add(info)
        rtype = info.get("request_type")
        sub = info.get("sub_type")
        who = info.get("user_id")
        gid = info.get("group_id")
        comment = info.get("comment")
        scope = f"群 {gid}" if gid else "私聊"
        logger(f"[requests] 收到{ '好友申请' if rtype=='friend' else '加群/入群请求' }："
               f"QQ={who} ({scope}) 留言={comment!r} flag={info['flag']}")

        # 通知主人（私聊发一条）
        if notify_owner and owner_id and gid is None or (notify_owner and owner_id and rtype == "friend"):
            pass  # 通知逻辑见下方，简单起见只打印

        # ---- 自动处理 ----
        if not enabled:
            return
        try:
            if rtype == "friend" and auto_friends:
                await qq_platform.call_api("set_friend_add_request", {
                    "flag": info["flag"], "approve": True, "remark": "",
                })
                store.remove(info["flag"])
                logger(f"[requests] 已自动同意好友申请：QQ={who}")
            elif rtype == "group":
                do_auto = auto_invites if sub == "invite" else auto_groups
                if do_auto:
                    await qq_platform.call_api("set_group_add_request", {
                        "flag": info["flag"], "sub_type": sub or "add",
                        "approve": True, "reason": "",
                    })
                    store.remove(info["flag"])
                    logger(f"[requests] 已自动同意加群/入群请求：QQ={who} 群={gid}")
        except Exception as e:
            logger(f"[requests] 自动处理失败（已保留待人工处理）：{e}")

    bus.subscribe("qq_request", on_request)
    return store
