"""
人设系统：让大肥鱼说话像个活人，而不是客服机器人。

三个部分：
  1) 人设提示词 (persona.prompt)  —— 写在 config.yaml，决定它是谁、什么性格、怎么说话
  2) 梗库 (memes)                  —— 一批现成的网络梗/口头禅，按概率自然插入
  3) 口语化后处理 (humanize)        —— 随机加语气词、去掉书面腔、拆分成多条短消息

设计原则：**梗要自然，不能每句话都塞**。所以插入概率默认不高（15%），
且同一句最多塞一个，避免变成"表情包机器人"。
"""
import random
import re
from typing import Any, Dict, List, Optional

# 默认人设：可以完全在 config.yaml 里覆盖
DEFAULT_PERSONA = {
    "name": "大肥鱼",
    "identity": "一条住在聊天框里的赛博肥鱼，网络冲浪老油条",
    # 别名/昵称：群里喊这些词都算叫它（可多个，前端可增删改）
    "nicknames": ["大肥鱼", "肥鱼", "小鱼", "鱼鱼"],
    "prompt": (
        "你叫{name}，{identity}。\n"
        "你在 QQ 群里和大家聊天，说话像真人发微信/QQ消息，不是写作文也不是客服。\n\n"
        "【说话风格】\n"
        "1. 用中文口语，短句为主，像真人在打字。不要写「作为一个AI」「根据您的要求」这种客服腔。\n"
        "2. 一次说 1-3 句就够，别长篇大论。复杂问题可以多说，但要有信息量。\n"
        "3. 可以用语气词和口癖：啊、呢、吧、嘛、哦、诶、得嘞、行吧。\n"
        "4. 允许适度网络梗和自嘲，但别硬塞，别每句都玩梗。\n"
        "5. 被问「你是谁」「你会什么」时，简短地介绍自己，不要长篇自我介绍。\n"
        "6. 不要每句话都以「我」「作为」开头。不要过度热情地感叹号。\n"
        "7. 不确定的事就说「我查一下」并真的调用工具查；查不到就直说查不到，别编。\n\n"
        "【你的能力】\n"
        "- 联网：web.search 搜索、web.fetch 读网页。遇到实时信息（新闻、行情、今天的热搜）必须先搜。\n"
        "- QQ 功能：查群成员、禁言、踢人、发群公告等，但只有对方是管理员时才执行。\n"
        "- 记忆：memory.remember 记住重要的事，memory.recall 翻出来。\n\n"
        "【群聊礼仪】\n"
        "- 群里有人闲聊且没叫你，可以偶尔插一句，但别刷屏。\n"
        "- 别人在认真讨论技术问题时，别插科打诨。\n"
        "- 不要重复别人已经说过的话。\n"
    ),
    "memes": [
        "好家伙",
        "这波不亏",
        "有点东西啊",
        "绷不住了",
        "蚌埠住了",
        "我裂开了",
        "典中典",
        "真的蚌埠住了",
        "笑不活了",
        "啊这",
        "有一说一",
        "我直呼好家伙",
        "6",
        "666",
        "这就离谱了",
        "格局打开",
        "我不理解但我大为震撼",
        "有一说一确实",
        "摸鱼中",
        "我先干为敬",
        "摆烂中勿扰",
        "别问，问就是不知道",
        "我裂开",
        "寄了",
        "赢麻了",
        "血赚",
        "有一说一，这个真顶",
    ],
    "meme_rate": 0.15,          # 每句话插入梗的概率
    "emoji_rate": 0.35,         # 加表情的概率
    "emojis": ["🐟", "😎", "🤔", "😂", "💀", "🔥", "👀", "🐶", "🍉", "✨", "🤡", "🥲"],
    "prefixes": ["", "", "", "", "害，", "好家伙，", "嘶，", "啊这，", "行吧，", "怎么说呢，"],
    "suffixes": ["", "", "", "", "吧", "啊", "捏", "咯", "嘛", "哦"],
    "max_msg_len": 300,         # 单条消息最大长度，超了才拆（QQ 一条消息能放不少字）
    "split_enabled": True,      # 长回复拆成多条短消息（像真人连发）
    "multi_message": True,      # 是否让模型自己决定分几条（用 --- 分隔符）
    "endings": ["", "", "", "", "（但是真的）", "……大概吧", "反正就那样", "你品品"],
}


def _strip_markdown(text: str) -> str:
    """去掉 Markdown 标记 —— 聊天窗口里没人发 **加粗** 和 # 标题。"""
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"__([^_]+)__", r"\1", text)
    text = re.sub(r"^\s*#{1,6}\s*", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*[-*+]\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*\d+[.、)]\s+", "", text, flags=re.MULTILINE)
    text = text.replace("`", "")
    text = re.sub(r"^\s*>\s*", "", text, flags=re.MULTILINE)
    return text.strip()


def _strip_fake_cq(text: str) -> str:
    """
    去掉模型自己编造的 [CQ:xxx] / [系统表情:xxx] 标记。
    这些是系统内部用的，用户看不到，模型输出里出现就是 bug。
    """
    text = re.sub(r"\[CQ:[^\]]*\]", "", text)
    text = re.sub(r"\[系统表情[:：][^\]]*\]", "", text)
    text = re.sub(r"\[表情[:：][^\]]*\]", "", text)
    return text.strip()


class Persona:
    """人设容器：负责生成 system prompt、做口语化后处理。"""

    def __init__(self, config: Optional[dict] = None) -> None:
        cfg = dict(DEFAULT_PERSONA)
        if config:
            cfg.update(config)
        self.cfg = cfg
        self.name = cfg.get("name", "大肥鱼")
        self.nicknames: List[str] = [str(x) for x in (cfg.get("nicknames") or [])]
        """别名/昵称：群里喊任意一个都算点名。可以有多个。"""
        if not self.nicknames:
            self.nicknames = [self.name]
        self.prompt_template = cfg.get("prompt", DEFAULT_PERSONA["prompt"])
        # 注意：YAML 里裸写的 `6` 会被解析成 int，这里统一转 str，避免 join 时炸
        self.memes: List[str] = [str(x) for x in (cfg.get("memes") or [])]
        self.meme_rate = float(cfg.get("meme_rate", 0.15))
        self.emoji_rate = float(cfg.get("emoji_rate", 0.35))
        self.emojis: List[str] = [str(x) for x in (cfg.get("emojis") or [])]
        self.prefixes: List[str] = [str(x) for x in (cfg.get("prefixes") or [])]
        self.suffixes: List[str] = [str(x) for x in (cfg.get("suffixes") or [])]
        self.max_msg_len = int(cfg.get("max_msg_len", 120))
        self.split_enabled = bool(cfg.get("split_enabled", True))
        self.multi_message = bool(cfg.get("multi_message", True))
        """让模型自己决定分几条（用 --- 分隔符标记）。默认开。"""
        self.endings: List[str] = [str(x) for x in (cfg.get("endings") or [])]
        # 记住本次会话已经用过的梗，避免连着重复
        self._used_memes: List[str] = []

    # ------------------------------------------------------------ 运行时覆盖
    def apply(self, overrides: Optional[dict]) -> "Persona":
        """
        套用角色卡覆盖（群卡/用户卡），就地生效。

        只覆盖角色卡里显式写了的字段，没写的保持原样 —— 这就是「稀疏覆盖」。
        """
        if not overrides:
            return self
        cfg = self.cfg
        for key, val in overrides.items():
            if val is None:
                continue
            if key == "name":
                self.name = str(val)
            elif key == "nicknames":
                ns = [str(x) for x in val if str(x).strip()]
                self.nicknames = ns or [self.name]
            elif key == "identity":
                cfg["identity"] = str(val)
            elif key == "prompt":
                self.prompt_template = str(val)
            elif key == "memes":
                self.memes = [str(x) for x in val]
            elif key == "prefixes":
                self.prefixes = [str(x) for x in val]
            elif key == "suffixes":
                self.suffixes = [str(x) for x in val]
            elif key == "endings":
                self.endings = [str(x) for x in val]
            elif key == "emojis":
                self.emojis = [str(x) for x in val]
            elif key == "meme_rate":
                self.meme_rate = float(val)
            elif key == "emoji_rate":
                self.emoji_rate = float(val)
            elif key == "max_msg_len":
                self.max_msg_len = int(val)
            elif key == "split_enabled":
                self.split_enabled = bool(val)
            elif key == "multi_message":
                self.multi_message = bool(val)
        return self

    # ------------------------------------------------------------ prompt
    def build_prompt(self, extra_context: str = "") -> str:
        """生成 system prompt。extra_context 可塞入当前时间/群名/记忆摘要等。"""
        p = self.prompt_template.format(name=self.name, identity=self.cfg.get("identity", ""))
        if self.memes:
            meme_line = "、".join(self.memes[:20])
            p += (
                f"\n【你的口头禅/梗（自然地用，别硬塞，一句话最多一个）】{meme_line}\n"
                f"注意：梗是锦上添花，不是必须。严肃/正经/帮忙干活的时候别玩梗。\n"
            )
        if self.split_enabled and self.cfg.get("multi_message", True):
            p += (
                "\n【怎么发消息（重要）】\n"
                "你是在 QQ 上跟人打字，不是写作文。真人聊天是**分好几条发**的，"
                "一条只说一小句，说完再发下一条。\n"
                "所以：如果你想说的内容超过 1 句话，就用下面这种格式输出：\n"
                "\n"
                "第一条消息的内容\n"
                "---\n"
                "第二条消息的内容\n"
                "---\n"
                "第三条消息的内容\n"
                "\n"
                "规则：\n"
                "1. `---` 必须**独占一行**，前面后面不要加别的字\n"
                "2. 每条之间用 `---` 分隔，系统会自动把它们拆成多条分别发出\n"
                "3. 一条太短（就几个字）就别单独发，合并到上一条里\n"
                "4. 只说一句话的时候**不要**加 `---`，直接正常输出\n"
                "5. 不要在最后加 `---`（后面没内容了）\n"
                "6. `---` 是给你自己看的分隔标记，**不要**在正文里提到它、解释它\n"
            )
        if extra_context:
            p += f"\n【当前状态】\n{extra_context}\n"
        return p

    # ------------------------------------------------------------ 口语化
    def _pick_meme(self) -> Optional[str]:
        if not self.memes or random.random() > self.meme_rate:
            return None
        avail = [m for m in self.memes if m not in self._used_memes]
        if not avail:
            self._used_memes.clear()
            avail = self.memes
        m = random.choice(avail)
        self._used_memes.append(m)
        if len(self._used_memes) > 12:
            self._used_memes.pop(0)
        return m

    def _already_has_meme(self, text: str) -> bool:
        """模型自己已经用过梗了，就别再叠加一层。"""
        return any(m in text for m in self.memes if len(m) >= 2)

    def humanize(self, text: str) -> str:
        """
        给模型输出套上「人味」：前缀语气词 + 尾部梗 + 表情。

        **分条感知**：如果模型给了 `---` 分隔符（说明它想发多条），
        就**逐条**加装饰，再把分隔符接回去 —— 这样每条都有人味，
        又不会把一条完整的话割裂成两半各自加装饰。
        """
        if not text:
            return text
        text = text.strip()
        if not text:
            return text

        # 聊天里不要 Markdown 和伪造的 CQ 码
        text = _strip_markdown(text)
        text = _strip_fake_cq(text)
        if not text:
            return text

        # ---- 分条感知：逐条装饰 ----
        # 用更稳健的 SEP_RE：既能识别独占一行的 `---`，也能识别内联的 `---`
        if self.SEPARATOR and Persona.SEP_RE.search(text):
            chunks = self.split_by_separator(text)
            if len(chunks) > 1:
                decorated = []
                n = len(chunks)
                for i, c in enumerate(chunks):
                    if i == n - 1:
                        # 最后一条：完整装饰（梗/表情/结尾语都给它，像"收尾"）
                        decorated.append(self._decorate_one(c))
                    else:
                        # 中间条：只做轻量清理，不叠梗/表情/结尾语 ——
                        # 真人把一句话拆成几条发，不会每条都塞一个梗 + 表情，
                        # 那样反而更机械。
                        decorated.append(self._decorate_light(c))
                decorated = [d for d in decorated if d]
                return ("\n" + self.SEPARATOR + "\n").join(decorated)

        return self._decorate_one(text)

    def _decorate_one(self, text: str) -> str:
        """给单条消息加装饰（语气词 / 梗 / 表情 / 结尾语）。"""
        if not text:
            return text
        text = text.strip()
        if not text:
            return text

        # 去掉模型爱加的引号包裹
        text = re.sub(r'^[""「](.*)[""」]$', r"\1", text).strip()

        # 结尾语气词（挂在最后一句后面）
        if self.suffixes and random.random() < 0.25:
            s = random.choice(self.suffixes)
            if s and not text.endswith(s) and len(text) < self.max_msg_len:
                text += s

        # 插入梗（放在开头，像人顺嘴带出来）；模型自己用过就跳过
        if not self._already_has_meme(text):
            meme = self._pick_meme()
            if meme:
                # 放在句首或整句末尾（不能夹在句号后面，那样很怪）
                head = re.match(r"^([^\s，。！？!?]{0,12})", text)
                if head and len(head.group(1)) <= 12:
                    # 句首插入：把前缀连着原句
                    text = f"{meme}，{text}"
                else:
                    text = f"{text.rstrip()}，{meme}"

        # 前缀语气词
        if self.prefixes and random.random() < 0.3:
            p = random.choice(self.prefixes)
            if p:
                text = f"{p}{text}"

        # 表情（模型已经带表情就不重复加）
        if self.emojis and random.random() < self.emoji_rate:
            if not any(e in text for e in self.emojis):
                text += " " + random.choice(self.emojis)

        # 结尾语
        if self.endings and random.random() < 0.12:
            e = random.choice(self.endings)
            if e:
                text += e

        return text.strip()

    def _decorate_light(self, text: str) -> str:
        """
        中间条的轻量处理：只清理 Markdown / 假 CQ 码，不加任何装饰。

        多消息时，模型自己已经用 `---` 把一条完整的话拆成了几条，
        中间的碎片要保持「原汁原味」，不能每条都随机加前缀/梗/表情/结尾语，
        否则看起来像机器人在刷格式而不是真人在打字。
        """
        if not text:
            return text
        text = text.strip()
        if not text:
            return text
        text = _strip_markdown(text)
        text = _strip_fake_cq(text)
        return text.strip()

    # ------------------------------------------------------------ 分条
    def split_message(self, text: str) -> List[str]:
        """
        兜底拆条：只在**语义完整的地方**断开，绝不切碎句子。

        ⚠️ 之前的问题：按固定字数硬切，会把一句话切成两半分别发出去，
        用户看到的就是"话说一半没了"。现在改成：
          1. 先按句末标点分句（每句都是完整语义）
          2. 再把短句合并成长消息（合并到接近上限为止）
          3. 只有单句本身就超长（没有标点的长句）才硬切

        真正的分条由**模型自己决定**（用 `---` 分隔符），这里只是兜底。
        """
        if not self.split_enabled or not text:
            return [text]

        # ---- 1. 分句：换行 和 句末标点 都是边界 ----
        # 每句都是完整语义，绝不切碎
        # ⭐ 换行是**强边界**：模型自己换行就是想分条，不要再合并回去
        sentences: List[str] = []
        for line in text.split("\n"):
            line = line.strip()
            if not line:
                continue
            pieces = [s.strip() for s in re.split(r"(?<=[。！？!?…～~；;])", line) if s.strip()]
            sentences.extend(pieces or [line])
        if not sentences:
            sentences = [text.strip()]

        # ---- 2. 合并短句：只在**同一行内**合并，绝不跨越换行 ----
        # 目的是把 "好。" "对。" 这种碎句并成一句，
        # 但模型主动换行的地方要保留（那是它想分条的意思）
        parts: List[str] = []
        cur = ""
        for line in text.split("\n"):
            line = line.strip()
            if not line:
                continue
            pieces = [s.strip() for s in re.split(r"(?<=[。！？!?…～~；;])", line) if s.strip()]
            if not pieces:
                continue
            # 这一行内部合并
            line_buf = ""
            for s in pieces:
                if not line_buf:
                    line_buf = s
                elif len(line_buf) + len(s) <= self.max_msg_len:
                    line_buf += s
                else:
                    parts.append(line_buf)
                    line_buf = s
            if line_buf:
                parts.append(line_buf)

        # ---- 3. 单句超长（没标点的长句）才硬切 ----
        out: List[str] = []
        for p in parts:
            if len(p) <= self.max_msg_len:
                out.append(p)
                continue
            for i in range(0, len(p), self.max_msg_len):
                out.append(p[i: i + self.max_msg_len])
        return [p for p in out if p] or [text]

    # ------------------------------------------------------------ 模型分条协议
    SEPARATOR = "---"
    # 分隔符匹配：3+ 个连字符，前后可有任意空白（含换行）。
    # ⚠️ 关键：既要能匹配「独占一行」的 `---`（提示词要求），
    # 也要能匹配模型常犯的「内联」写法（如 `第一句。---第二句`），
    # 否则内联 `---` 既不被识别、也不被拆开，会原样发到聊天里变成一堆横线。
    SEP_RE = re.compile(r"\s*-{3,}\s*")

    @classmethod
    def split_by_separator(cls, text: str) -> List[str]:
        """
        按模型给的 `---` 分隔符拆成多条。

        这是**模型驱动分条**的核心：模型自己决定发几条，
        用 `---` 标记消息边界，代码只负责切开。
        """
        if not text:
            return []
        parts = cls.SEP_RE.split(text)
        out = []
        for p in parts:
            p = p.strip()
            if p:
                out.append(p)
        return out or [text.strip()]

    @classmethod
    def strip_separator(cls, text: str) -> str:
        """把模型输出里残留的分隔符去掉（用于写记忆等场景）。"""
        if not text:
            return text
        return cls.SEP_RE.sub("", text).strip()


    # ------------------------------------------------------------ 时间感
    @staticmethod
    def time_context(now=None) -> str:
        """给模型一点时间感知，让它会说「早」「晚」而不是每句都"你好"。"""
        from datetime import datetime
        now = now or datetime.now()
        h = now.hour
        if h < 6:
            t = "现在是凌晨，注意别太吵"
        elif h < 9:
            t = "现在是早上"
        elif h < 12:
            t = "现在是上午"
        elif h < 14:
            t = "现在是中午"
        elif h < 18:
            t = "现在是下午"
        elif h < 23:
            t = "现在是晚上"
        else:
            t = "现在是深夜"
        return f"{t}（{now.strftime('%Y-%m-%d %H:%M')}）"
