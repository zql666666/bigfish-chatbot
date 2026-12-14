"""
QQ 适配器：通过 OneBot v11 协议接入。
前置条件：本机运行一个 OneBot 实现（推荐 NapCat / go-cqhttp / LLOneBot），
它会在 ws_url 暴露 WebSocket 端点，本适配器连上去收发消息。

为让大肥鱼能"24h 待机"，这里做了断线/未启动的自动重连：
网关没起或中途断开时持续重试，不会把整个进程拖崩。

- 接收：监听 post_type=message 事件，归一化后 publish 到总线
- 接收：监听 post_type=request 事件（好友申请 / 加群申请 / 入群邀请），publish 到总线
- 发送：调用 send_msg API（群/私聊自动区分）
- 通用 API：call_api(action, params) 让 AI 直接用 QQ 的原生能力
  （查群成员、禁言、踢人、撤回、发群公告、拉好友列表、点赞、处理申请...）
"""
import json
import asyncio
import time
from uuid import uuid4
import websockets
from platforms.base import PlatformInterface
from core.media import (
    parse_cq, segments_to_text, extract_images, describe_media,
    MediaCache, IMAGE_SUBTYPE,
)


class QQPlatform(PlatformInterface):
    def __init__(self, config: dict, bus, security, media_cache=None) -> None:
        self.config = config
        self.bus = bus
        self.security = security
        self.ws = None
        self.self_id = None
        self.reconnect_delay = 3
        # action -> Future 的挂起表，用于 call_api 等待 OneBot 回执
        self._pending: dict = {}
        # 图片本地缓存（QQ 的 rkey 链接临时有效，收到就要抓下来）
        self.media = media_cache or MediaCache()
        # 是否启用图片识别（关掉则只传文字描述，省流量）
        self.vision_enabled = bool(config.get("vision", True))
        self.max_images = int(config.get("max_images", 3))
        # 是否去取回"被引用的消息"原文（让模型看得到对方引用了啥）
        self.fetch_reply = bool(config.get("fetch_reply", True))
        # 短期记忆缓存：把最近看到的消息按 message_id 存下来，
        # 有人引用时先翻缓存（瞬间命中、零 API 依赖），缓存没有才 fallback 到 get_msg。
        # 这能从根上解决 NapCat 的 get_msg 拿不到早前消息导致"看不见引用"的问题。
        self._recent: dict = {}
        self._recent_cap = 400
        # 消息处理 worker 队列（见 run()：避免处理消息时阻塞 WebSocket 读循环）
        self._queue = None

    def _ws_url(self) -> str:
        url = self.config["ws_url"]
        token = self.config.get("access_token")
        if token:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}access_token={token}"
        return url

    async def connect(self) -> None:
        # QQ 网关是纯本机回环，必须绕开任何 HTTP 代理，否则会被代理拒绝(502)
        import os
        os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
        os.environ.setdefault("no_proxy", "127.0.0.1,localhost")
        self.ws = await websockets.connect(self._ws_url(), proxy=None)
        print(f"[QQ] 已连接 OneBot 网关: {self._ws_url()}")

    async def send_message(self, target: str, content: str) -> None:
        if not self.ws:
            print("[QQ] 未连接，无法发送")
            return
        # target 形如 "group:123" / "private:10001"
        if ":" in target:
            kind, chat_id = target.split(":", 1)
        else:
            kind, chat_id = "private", target
        payload = {
            "action": "send_msg",
            "params": {"message": content},
            # 注意：echo 不能写成 f"echo-{id(payload)}"，
            # 字典字面量求值时 payload 尚未绑定 -> UnboundLocalError
            "echo": "echo-" + uuid4().hex[:8],
        }
        if kind == "group":
            payload["params"]["group_id"] = int(chat_id)
        else:
            payload["params"]["user_id"] = int(chat_id)
        await self.ws.send(json.dumps(payload))
        self.security.anti_ban_delay()

    async def send_group_msg(self, group_id: str, content: str, at_qq: str = None) -> None:
        """群发消息，可选 @ 某人（OneBot CQ 码格式）。"""
        if not self.ws:
            print("[QQ] 未连接，无法发送")
            return
        message = content
        if at_qq:
            message = f"[CQ:at,qq={at_qq}] {content}"
        await self.ws.send(json.dumps({
            "action": "send_group_msg",
            "params": {"group_id": int(group_id), "message": message},
            "echo": "echo-" + uuid4().hex[:8],
        }))
        self.security.anti_ban_delay()

    async def send_local_image(self, target: str, path: str) -> None:
        """
        发送**本地图片文件**（表情包库里的图）。

        OneBot 的 send_msg 接受 CQ:image 的 file 参数传本地路径。
        """
        if not self.ws:
            raise RuntimeError("QQ 网关未连接")
        if ":" in target:
            kind, chat_id = target.split(":", 1)
        else:
            kind, chat_id = "private", target
        payload = {
            "action": "send_msg",
            "params": {"message": f"[CQ:image,file={path}]"},
            "echo": "echo-" + uuid4().hex[:8],
        }
        if kind == "group":
            payload["params"]["group_id"] = int(chat_id)
        else:
            payload["params"]["user_id"] = int(chat_id)
        await self.ws.send(json.dumps(payload))

    async def call_api(self, action: str, params: dict = None, timeout: float = 15.0):
        """
        调用任意 OneBot v11 API 并等待回执。
        回执格式: {"status":"ok","retcode":0,"data":...,"echo":"..."}
        失败时抛 RuntimeError，data 里带 OneBot 的错误信息。
        """
        if not self.ws:
            raise RuntimeError("QQ 网关未连接")
        echo = "echo-" + uuid4().hex[:8]
        fut = asyncio.get_event_loop().create_future()
        self._pending[echo] = fut
        await self.ws.send(json.dumps({
            "action": action,
            "params": params or {},
            "echo": echo,
        }))
        try:
            resp = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            raise RuntimeError(f"OneBot API {action} 超时({timeout}s)") from None
        finally:
            self._pending.pop(echo, None)
        if resp.get("status") == "failed" or resp.get("retcode", 0) != 0:
            raise RuntimeError(f"OneBot API {action} 失败: {resp.get('message') or resp.get('retcode')}")
        return resp.get("data")

    async def run(self) -> None:
        # 自动重连：网关未起 / 中途断线都持续重试，不拖垮进程
        while True:
            try:
                await self.connect()
            except Exception as e:
                print(f"[QQ] 连接 OneBot 失败，{self.reconnect_delay}s 后重试: {e}")
                await asyncio.sleep(self.reconnect_delay)
                continue
            # 消息处理放到独立 worker，避免处理消息（模型调用 / call_api 取引用消息）
            # 时阻塞 WebSocket 读循环 —— 否则在 on_message 里调 call_api 会卡死（回执读不到）。
            self._queue = asyncio.Queue()
            worker = asyncio.create_task(self._worker())
            try:
                async for raw in self.ws:
                    try:
                        data = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    # API 回执：唤醒对应的 call_api 调用方（读循环不被阻塞，才能读到回执）
                    echo = data.get("echo")
                    if echo and echo in self._pending:
                        fut = self._pending[echo]
                        if not fut.done():
                            fut.set_result(data)
                        continue
                    if "post_type" in data:
                        await self._queue.put(data)
            except Exception as e:
                print(f"[QQ] 连接中断，正在重连: {e}")
            finally:
                worker.cancel()
                try:
                    await worker
                except (asyncio.CancelledError, Exception):
                    pass
                try:
                    await self.ws.close()
                except Exception:
                    pass
                await asyncio.sleep(self.reconnect_delay)

    async def _worker(self) -> None:
        """顺序处理消息，但独立于读循环，使 call_api 能正常拿到回执。"""
        while True:
            data = await self._queue.get()
            try:
                await self._handle_event(data)
            except Exception as e:
                print(f"[QQ] 处理消息出错: {e}")
            finally:
                self._queue.task_done()

    async def _fetch_quoted(self, msg_id: int) -> dict:
        """
        取回被引用的原始消息，让模型看得到对方引用了什么。

        优先级：
          1. 本地短期记忆缓存（秒级命中，零 API 依赖，覆盖"引用最近消息"最常见场景）
          2. OneBot get_msg（兜底，能拿到更早/跨会话的消息，但 NapCat 缓存缺失时会失败）
        任一失败都返回含 id 的空壳，不影响主流程。
        """
        mid = str(msg_id)
        cached = self._recent.get(mid)
        if cached and cached.get("content"):
            return {
                "message_id": msg_id,
                "user_id": cached.get("user_id", ""),
                "nickname": cached.get("nickname", ""),
                "content": cached["content"],
                "is_bot": cached.get("is_bot", False),
            }
        try:
            data = await self.call_api("get_msg", {"message_id": msg_id}, timeout=8)
            if not data:
                return {"message_id": msg_id, "content": None}
            raw = data.get("message", "")
            if isinstance(raw, list):
                segs = [
                    {"type": s.get("type"), "data": dict(s.get("data", {}) or {})}
                    for s in raw
                ]
                content = segments_to_text(segs)
            else:
                content = segments_to_text(parse_cq(raw or ""))
            content = (content or "").strip() or "(只有图片/表情包，无文字)"
            sender = data.get("sender", {}) or {}
            uid = str(sender.get("user_id", "") or "")
            return {
                "message_id": msg_id,
                "user_id": uid,
                "nickname": sender.get("nickname") or "",
                "content": content[:300],
                "is_bot": uid == str(self.self_id or ""),
            }
        except Exception as e:
            print(f"[QQ] 取引用消息 {msg_id} 失败: {e}")
            return {"message_id": msg_id, "content": None}

    async def _handle_event(self, data: dict) -> None:
        pt = data.get("post_type")
        if pt == "message":
            await self._handle_message(data)
        elif pt == "request":
            await self._handle_request(data)
        # 忽略 notice / meta_event 等
        return

    async def _handle_message(self, data: dict) -> None:
        raw_msg = data.get("message", "")
        raw_message = data.get("raw_message", "") or ""

        # 统一成结构化消息段：
        #   - messagePostFormat=array 时 message 是段数组
        #   - messagePostFormat=string 时 message 是带 CQ 码的字符串（当前配置）
        segments = []
        if isinstance(raw_msg, list):
            for seg in raw_msg:
                t = seg.get("type")
                d = dict(seg.get("data", {}) or {})
                if t == "text":
                    d["text"] = d.get("text", "")
                segments.append({"type": t, "data": d})
        else:
            segments = parse_cq(raw_msg)

        # 文本内容（图片/表情包等非文本段转成可读描述）
        text = segments_to_text(segments)
        # 只保留真正的文字输入（不含图片/表情包占位），多模态时用它做提示
        plain_text = "".join(
            seg.get("data", {}).get("text", "")
            for seg in segments if seg.get("type") == "text"
        ).strip()

        sender = data.get("sender", {}).get("user_id")
        if data.get("message_type") == "group":
            target = f"group:{data.get('group_id')}"
        else:
            target = f"private:{sender}"
        if data.get("self_id"):
            self.self_id = data["self_id"]

        # ---- 引用/回复：QQ 一键引用会变成段首的 [CQ:reply,id=xxx] ----
        # 先抽出被引用消息的 id（稍后需要 self.self_id 才能判断引用的是不是自己）
        quoted_id = None
        for seg in segments:
            if seg.get("type") == "reply":
                rid = seg.get("data", {}).get("id")
                if rid:
                    try:
                        quoted_id = int(str(rid))
                    except (TypeError, ValueError):
                        pass
                break

        # ---- 把本条消息存进短期记忆缓存（供后续被引用时秒级取回）----
        msg_id = data.get("message_id")
        if msg_id is not None:
            sender_info = data.get("sender", {}) or {}
            self._recent[str(msg_id)] = {
                "content": (plain_text or text)[:400],
                "user_id": str(sender or ""),
                "nickname": sender_info.get("nickname") or "",
                "is_bot": str(sender) == str(self.self_id or ""),
            }
            # 简单修剪，避免无限增长（删最旧的 1/4）
            if len(self._recent) > self._recent_cap:
                drop = max(1, self._recent_cap // 4)
                for _ in range(drop):
                    self._recent.pop(next(iter(self._recent)), None)

        # 取回被引用的原文，让模型"看得到"对方引用了什么
        # （best-effort：取不到也不影响主流程）
        reply_to = None
        if self.fetch_reply and quoted_id is not None and self.ws:
            reply_to = await self._fetch_quoted(quoted_id)

        # ---- 图片 / 表情包：下载到本地并转 base64 ----
        images: list = []
        stickers: list = []
        img_infos = extract_images(segments)
        if img_infos and self.vision_enabled:
            for info in img_infos:
                if not info.get("url"):
                    continue
                got = await asyncio.to_thread(self.media.fetch, info["url"], info.get("file", ""))
                if not got:
                    continue
                got["sub_type"] = info["sub_type"]
                got["summary"] = info.get("summary", "")
                got["is_sticker"] = info["is_sticker"]
                got["kind_label"] = IMAGE_SUBTYPE.get(info["sub_type"], "图片")
                if info["is_sticker"]:
                    stickers.append(got)
                else:
                    images.append(got)

        # 拼一段给模型看的人类可读摘要
        media_note = describe_media(segments)
        if media_note:
            text = f"{text} {media_note}".strip() if text else media_note

        await self.bus.publish("chat_message", {
            "platform": "qq",
            "target": target,
            "user": str(sender),
            "text": text,
            "plain_text": plain_text,
            "raw_text": raw_message or raw_msg,
            "segments": segments,
            "images": images,
            "stickers": stickers,
            "has_media": bool(images or stickers),
            "group_id": str(data.get("group_id", "")),
            "self_id": str(self.self_id or ""),
            "reply_to": reply_to,
            "raw": data,
        })

    async def _handle_request(self, data: dict) -> None:
        """处理好友申请 / 加群申请 / 入群邀请事件（post_type=request）。

        注意：OneBot 协议**不支持**机器人"主动加好友"或"主动加入任意群"，
        只能被动处理别人发来的请求。这里把请求归一化后发布到总线，
        交给 requests 模块（可自动同意/拒绝，或供 AI 通过工具处理）。
        """
        rtype = data.get("request_type")  # "friend" 或 "group"
        flag = data.get("flag")
        if not flag:
            return
        info = {
            "flag": str(flag),
            "request_type": rtype,
            "sub_type": str(data.get("sub_type", "") or ""),  # group: add=申请加群 / invite=被邀请
            "user_id": str(data.get("user_id", "")),
            "group_id": str(data.get("group_id", "")) if data.get("group_id") else "",
            "comment": str(data.get("comment", "") or ""),
            "time": time.time(),
        }
        await self.bus.publish("qq_request", info)
