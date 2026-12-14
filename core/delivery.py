"""
拟人化投递层 —— 让它发消息的样子像人，而不像机器人。

真实的人发消息有几个特征，这里逐条模拟：

  1. **分多条发**：一句长话往往拆成 2~3 条连着发，而不是一大段糊上去。
  2. **有打字节奏**：每条之间有随机停顿，长回复等得久一点。
  3. **先来个"收到"**：思考型问题会先发个"我看看""等我查一下"，再发正文。
  4. **说完补一句**：正文发完，可能再补一条短的（"对了，还有…"）。
  5. **偶尔撤回重发**：说错了就撤回重打（这个需要平台支持 delete_msg）。

设计成一个独立模块，不侵入 chat 插件 —— chat 插件只管"生成什么"，
这里管"怎么发出去"。这样主动发言也能复用同一套拟人化逻辑。
"""
import asyncio
import random
import re
from typing import Any, Callable, Dict, List, Optional

# 思考型回复的前置"收到"语料
ACK_TEXTS = [
    "我看看",
    "等我查一下",
    "稍等",
    "让我瞅瞅",
    "查查看",
    "等下哈",
    "我寻思一下",
    "别急",
]

# 说完之后补一句的**引导语**（后面会跟实际内容，不会是空壳）
FOLLOWUP_TEXTS = [
    "对了，差点忘了",
    "还有个事",
    "补充一句",
    "哦对",
    "再补一句",
    "顺便一提",
]


class Delivery:
    """负责把一段文本变成一串"像人发的"消息发出去。"""

    def __init__(self, cfg: Optional[dict] = None) -> None:
        cfg = cfg or {}
        self.enabled = bool(cfg.get("enabled", True))
        # 打字速度：每个字符算多少秒（越大越慢，越像在认真打字）
        self.typing_speed = float(cfg.get("typing_speed", 0.055))
        self.min_gap = float(cfg.get("min_gap", 0.6))        # 两条之间最小间隔
        self.max_gap = float(cfg.get("max_gap", 2.2))        # 两条之间最大间隔
        self.max_extra_split = int(cfg.get("max_extra_split", 4))  # 额外拆分上限
        # 先发"收到"的概率（较长的回复才用）
        self.ack_rate = float(cfg.get("ack_rate", 0.22))
        self.ack_min_len = int(cfg.get("ack_min_len", 60))   # 短回复不发"收到"
        # 说完补一句的概率
        self.followup_rate = float(cfg.get("followup_rate", 0.10))
        # 模型分条分隔符：模型用它标记"这里要断开，发成另一条"
        self.separator = str(cfg.get("separator", "---") or "").strip()
        # 只有「≤ min_part_len 个字符」的纯碎片段（如单独的"嗯"/"好"）
        # 才并入上一条；正常的 2~4 字短句（"好的""知道了""第一条"）保留独立一条。
        # ⚠️ 之前默认 4，会把正常的短消息误合并成"第一条第二条"这种粘连垃圾。
        self.min_part_len = int(cfg.get("min_part_len", 2))

    # ------------------------------------------------------------- 拆分
    def split(self, text: str, persona=None) -> List[str]:
        """
        把文本拆成多条。

        **优先级**：
        1. 模型自己给了 `---` 分隔符 —— 说明它想发几条，这是**主要路径**，
           拆出来的条数完全由模型决定。
        2. 模型没给分隔符，但内容超长 —— 兜底硬拆（persona.split_message）。
        3. 模型没给分隔符，内容不长但有多行 —— 也拆（真人一句话分两条发）。

        这一层不再做随机额外拆分 —— 拆不拆、拆几条由模型说了算，
        随机拆反而会让语义支离破碎。
        """
        if not text:
            return []

        # ---- 路径 1：模型的分隔符 ----
        if self.separator:
            from core.persona import Persona
            chunks = Persona.split_by_separator(text)
            if len(chunks) > 1:
                # 只把「纯碎」片段（≤ min_part_len 个字符，如单独的"嗯"/"好"）
                # 并入上一条；正常的 2~4 字短句保留为独立一条。
                # 注意：首条永远保留（真人第一条就是"好的"也很正常），
                # 只对后续过碎的片段做并入，避免"第一条第二条"这种粘连。
                merged: List[str] = []
                for c in chunks:
                    c = c.strip()
                    if not c:
                        continue
                    if merged and len(c) < self.min_part_len:
                        merged[-1] = merged[-1] + c
                    else:
                        merged.append(c)
                return merged or [text.strip()]

        # ---- 路径 2/3：兜底拆（超长或多行）----
        if persona is not None and hasattr(persona, "split_message"):
            parts = [p for p in persona.split_message(text) if p]
            if parts:
                return parts
        return [text]

    # ------------------------------------------------------------- 节奏
    async def _typing_delay(self, text: str) -> float:
        """按文本长度模拟打字耗时（有上下限，别太慢也别太快）。"""
        n = len(text)
        raw = n * self.typing_speed
        return max(self.min_gap, min(self.max_gap, raw))

    async def _gap(self) -> float:
        return random.uniform(self.min_gap, self.max_gap)

    # ------------------------------------------------------------- 发送
    async def send(
        self,
        plat: Any,
        target: str,
        text: str,
        persona=None,
        security=None,
        ack_rate: Optional[float] = None,
        followup_rate: Optional[float] = None,
        allow_ack: bool = True,
        allow_followup: bool = True,
    ) -> List[str]:
        """
        拟人化发送一条回复。

        返回实际发出去的消息列表（便于测试和日志）。
        """
        if not plat or not text:
            return []

        text = text.strip()
        if not text:
            return []

        sent: List[str] = []
        # 始终按模型的分隔符拆开：即使关闭了拟人化节奏，也不能把 `---`
        # 原样发到聊天里（否则用户会看到一堆横线）。
        parts = self.split(text, persona)
        if not self.enabled:
            for p in parts:
                await plat.send_message(target, p)
                sent.append(p)
            return sent

        # ---- 1. 前置"收到"气泡 ----
        # 注意：默认**不在这里发** ack。因为"我看看"如果后面没有正文，
        # 就成了话没说完的空壳（用户最反感这个）。
        # 需要"先说在忙"的场景，由 chat 插件在**真正调工具前**单独发
        # （Delivery.ack()），并保证之后一定有正文。
        ar = self.ack_rate if ack_rate is None else ack_rate
        if allow_ack and self.enabled and ar > 0 and len(text) >= self.ack_min_len:
            if random.random() < ar:
                ack = random.choice(ACK_TEXTS)
                await plat.send_message(target, ack)
                sent.append(ack)
                # 停顿久一点，像真的去查了
                await asyncio.sleep(random.uniform(1.2, 3.0))

        # ---- 2. 正文（分多条，带打字节奏）----
        for i, part in enumerate(parts):
            if i > 0:
                await asyncio.sleep(await self._gap())
            await plat.send_message(target, part)
            sent.append(part)

        # ---- 3. 补充一条（说完又想起一句）----
        # ⚠️ 关键：补充语不能单独成一条空壳（"对了，差点忘了"后面啥也没有，
        # 用户看到的就是"话没说完"）。必须把**正文的一部分**接在它后面，
        # 让这一条本身就是一个完整意思。
        fr = self.followup_rate if followup_rate is None else followup_rate
        if allow_followup and self.enabled and fr > 0 and parts:
            if random.random() < fr:
                # 把最后一条拆成两半：前一半 + 引导语 + 后一半
                last = parts[-1]
                if len(last) > 12:
                    # 切点要让**前半段也足够长**（>=15字），
                    # 否则前半段太短，看起来像"话说一半"
                    cut = max(len(last) // 2, 15)
                    # 尽量在标点处切，避免把词切开
                    m = re.search(r"[，。！？!?、；;]", last[cut:])
                    if m:
                        cut = cut + m.end()
                    head, tail = last[:cut].strip(), last[cut:].strip()
                    # 两段都得够长，否则不补（宁可少补也不要空壳）
                    if len(head) >= 12 and len(tail) >= 6:
                        parts[-1] = head
                        await asyncio.sleep(await self._gap())
                        extra = random.choice(FOLLOWUP_TEXTS) + tail
                        await plat.send_message(target, extra)
                        sent.append(extra)
                else:
                    # 太短就不补了，避免出现空壳
                    pass

        return sent

    async def send_stream(
        self,
        plat: Any,
        target: str,
        chunks: List[str],
        persona=None,
        security=None,
    ) -> List[str]:
        """
        连发多条（模型已经生成好几段的情况）。
        每条之间按打字节奏停顿。
        """
        sent: List[str] = []
        for i, c in enumerate(chunks):
            if not c or not c.strip():
                continue
            if i > 0:
                await asyncio.sleep(await self._gap())
            await plat.send_message(target, c.strip())
            sent.append(c.strip())
        return sent

    async def ack(
        self,
        plat: Any,
        target: str,
        reason: str = "",
    ) -> Optional[str]:
        """
        单独发一个"我看看"气泡。

        用途：模型要调工具、可能要花时间时，**先**告诉用户在忙。
        关键约定：**调用方必须保证之后一定会发正文**，
        否则这个气泡就成了"话没说完"的空壳（用户最讨厌这个）。
        """
        if not plat:
            return None
        ack = random.choice(ACK_TEXTS)
        if reason:
            ack = f"{ack}，{reason}"
        await plat.send_message(target, ack)
        return ack

    async def fallback_reply(
        self,
        plat: Any,
        target: str,
        persona=None,
    ) -> List[str]:
        """
        兜底：正文字段失败/为空时，发一句像样的回复。

        绝不能让用户对着空气等 —— 哪怕内容没生成出来，
        也要给一句人话收尾，不能就这么断掉。
        """
        if not plat:
            return []
        outs = [
            "……怎么说呢，我卡壳了，你再问一遍？",
            "唔，刚才脑子没转过来，你再说一次？",
            "额，这个我一时没接上话，重来一次？",
        ]
        text = random.choice(outs)
        if persona is not None:
            text = persona.humanize(text)
        await plat.send_message(target, text)
        return [text]

