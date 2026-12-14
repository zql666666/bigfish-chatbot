"""
模型路由：统一管理你提供的多个模型，支持运行时热切换。
走 OpenAI 兼容协议 —— 你本机 Ollama(11434) 即该协议，
也可接入任意 /v1 兼容端点（远程大模型、第三方代理等）。

新增：**工具调用（Function Calling）**。
带 tools 时会走「模型请求 → 模型要调工具 → 执行 → 回灌 → 再问」的循环，
让大肥鱼能联网、能操作 QQ，而不是只会说话。
"""
import json
from typing import Any, AsyncIterator, Dict, List, Optional


class ModelRouter:
    def __init__(self, config: Dict[str, Any], store=None) -> None:
        self.config = config or {}
        self.models: Dict[str, Dict] = self.config.get("list", {})
        self.active = self.config.get("active") or next(iter(self.models), None)
        # store：带 get_setting/set_setting 的对象（如 ProfileStore）。
        # 挂上后 set_active 会自动持久化、load_active 会在启动时读取，重启不丢。
        self.store = store
        if not self.models:
            raise ValueError("models.list 为空，请先在 config.yaml 配置至少一个模型")

    # ---- 查询/切换 ----
    def list_models(self) -> List[str]:
        return list(self.models.keys())

    def set_active(self, name: str, persist: bool = True) -> bool:
        if name not in self.models:
            return False
        self.active = name
        if persist and self.store is not None:
            try:
                self.store.set_setting("model.active", name)
            except Exception:
                pass
        return True

    def load_active(self) -> bool:
        """从持久化存储读回上次选择的模型（启动时调用）。"""
        if self.store is None:
            return False
        try:
            saved = self.store.get_setting("model.active")
        except Exception:
            return False
        if saved and saved in self.models:
            self.active = saved
            return True
        return False

    def get_spec(self, name: str = None) -> Dict:
        """拿某个模型的配置；不传则取当前激活的。"""
        name = name or self.active
        return self.models.get(name, {})

    def describe_models(self) -> List[Dict[str, Any]]:
        """给面板/指令用的可读列表：名字 + 模型id + 是否视觉 + 是否本地。"""
        out = []
        for name, spec in self.models.items():
            api_base = spec.get("api_base", "")
            out.append({
                "name": name,
                "model": spec.get("model", name),
                "api_base": api_base,
                "vision": bool(spec.get("vision", False)),
                "local": ("localhost" in api_base) or ("127.0.0.1" in api_base),
                "active": name == self.active,
            })
        return out

    # ---- 运行时增删（Ollama 自动发现 / 面板 / 聊天指令都会用到）----
    def add_model(self, name: str, spec: Dict[str, Any]) -> bool:
        """
        动态加入一个模型。name 为空或已存在则失败。
        spec 至少含 api_base / api_key / model。
        """
        name = (name or "").strip()
        if not name or not isinstance(spec, dict):
            return False
        if not spec.get("api_base") or not spec.get("model"):
            return False
        spec = dict(spec)
        spec.setdefault("vision", False)
        self.models[name] = spec
        return True

    def remove_model(self, name: str) -> bool:
        """删除一个模型。不能删掉最后一个，也不能删当前激活的（除非先换）。"""
        if name not in self.models:
            return False
        if len(self.models) <= 1:
            return False
        if name == self.active:
            # 先切到一个别的，再删
            other = next(iter(k for k in self.models if k != name), None)
            if other:
                self.active = other
        del self.models[name]
        return True

    # ---- Ollama 本地模型自动发现 ----
    @staticmethod
    def discover_ollama(base_url: str = "http://localhost:11434",
                         api_key: str = "ollama") -> List[Dict[str, Any]]:
        """
        调 Ollama 的 /api/tags 列出本机已拉取的模型。
        返回 [(name, model_id, is_code)]，is_code 命中常见代码模型关键字。
        """
        import json as _json
        import urllib.request
        try:
            req = urllib.request.Request(base_url.rstrip("/") + "/api/tags")
            with urllib.request.urlopen(req, timeout=8) as r:
                data = _json.loads(r.read().decode("utf-8", "replace"))
        except Exception:
            return []
        found = []
        code_kw = ("coder", "code", "starcoder", "deepseek-coder", "qwen2.5-coder",
                   "codegemma", "codellama")
        for m in data.get("models", []):
            mid = m.get("name") or m.get("model")
            if not mid:
                continue
            is_code = any(k in mid.lower() for k in code_kw)
            found.append({"name": mid, "model": mid, "is_code": is_code,
                          "api_base": base_url.rstrip("/") + "/v1", "api_key": api_key})
        return found

    def sync_ollama(self, base_url: str = "http://localhost:11434",
                    api_key: str = "ollama") -> List[str]:
        """
        把本机 Ollama 模型并入路由（不覆盖同名，避免重复）。
        返回本次新加入的模型名列表。
        """
        added = []
        for m in self.discover_ollama(base_url, api_key):
            if m["name"] not in self.models:
                # 本地 Ollama 的视觉能力不靠 config 声明，统一走非视觉（除非名字带 vl/vision）
                m["vision"] = ("vl" in m["name"].lower()) or ("vision" in m["name"].lower())
                if self.add_model(m["name"], m):
                    added.append(m["name"])
        return added

    # ---- 内部客户端 ----
    def _client(self, spec: Dict):
        import httpx
        from openai import AsyncOpenAI
        api_base = spec.get("api_base", "http://localhost:11434/v1")
        is_local = ("localhost" in api_base) or ("127.0.0.1" in api_base)
        if is_local:
            # 本地模型（Ollama）直连，绕开本机 HTTP 代理，避免被拐去代理报 502
            http_client = httpx.AsyncClient(proxy=None)
        else:
            # 外网模型（如 gemma-4）走默认代理（读取 HTTP_PROXY/HTTPS_PROXY 环境变量）
            http_client = httpx.AsyncClient()
        return AsyncOpenAI(
            base_url=api_base,
            api_key=spec.get("api_key", "ollama"),
            timeout=float(spec.get("timeout", 120.0)),
            http_client=http_client,
        )

    def _spec(self, name: str) -> Dict:
        spec = self.models.get(name)
        if not spec:
            raise ValueError(f"模型不存在: {name}")
        return spec

    # ---- 调用 ----
    async def chat(
        self,
        messages: List[Dict[str, str]],
        temperature: float = 0.7,
        max_tokens: int = 2048,
        model: str = None,
    ) -> str:
        name = model or self.active
        spec = self._spec(name)
        client = self._client(spec)
        resp = await client.chat.completions.create(
            model=spec.get("model", name),
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        return resp.choices[0].message.content or ""

    async def chat_vision(
        self,
        content: List[Dict[str, Any]],
        temperature: float = 0.7,
        max_tokens: int = 1024,
        model: str = None,
    ) -> str:
        """
        多模态调用：content 为 OpenAI vision 格式
        [{"type":"text",...}, {"type":"image_url","image_url":{"url":"data:image/..."}}]
        """
        name = model or self.active
        spec = self._spec(name)
        client = self._client(spec)
        resp = await client.chat.completions.create(
            model=spec.get("model", name),
            messages=[{"role": "user", "content": content}],
            temperature=temperature,
            max_tokens=max_tokens,
        )
        return resp.choices[0].message.content or ""

    def supports_vision(self, model: str = None) -> bool:
        """该模型是否配置为支持视觉。config 里可以显式写 vision: true/false。"""
        try:
            spec = self._spec(model or self.active)
        except ValueError:
            return False
        return bool(spec.get("vision", True))

    async def chat_stream(
        self,
        messages: List[Dict[str, str]],
        model: str = None,
    ) -> AsyncIterator[str]:
        name = model or self.active
        spec = self._spec(name)
        client = self._client(spec)
        stream = await client.chat.completions.create(
            model=spec.get("model", name),
            messages=messages,
            temperature=0.7,
            max_tokens=2048,
            stream=True,
        )
        async for chunk in stream:
            if chunk.choices and chunk.choices[0].delta.content:
                yield chunk.choices[0].delta.content

    # ---- 带工具的调用 ----
    async def complete_with_tools(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        model: str = None,
        temperature: float = 0.7,
        max_tokens: int = 2048,
    ) -> Dict[str, Any]:
        """
        只做「一次」补全（不跑内部工具循环），返回本轮的 (content, tool_calls)。

        调用方自己维护 messages（把 assistant 的 tool_calls 和 tool 结果都 append 回去），
        这样能完整保留工具往返的历史 —— 比 chat_with_tools 的副本式循环更适合做
        自主 Agent（多步记忆不丢）。
        """
        name = model or self.active
        spec = self._spec(name)
        client = self._client(spec)
        model_id = spec.get("model", name)
        resp = await client.chat.completions.create(
            model=model_id,
            messages=messages,
            tools=tools,
            tool_choice="auto",
            temperature=temperature,
            max_tokens=max_tokens,
        )
        msg = resp.choices[0].message
        calls = getattr(msg, "tool_calls", None) or []
        return {
            "content": (msg.content or ""),
            "tool_calls": [
                {
                    "id": c.id,
                    "name": c.function.name,
                    "arguments": c.function.arguments,
                }
                for c in calls
            ],
        }

    async def chat_with_tools(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        tool_executor=None,
        model: str = None,
        temperature: float = 0.7,
        max_tokens: int = 2048,
        max_rounds: int = 6,
        tool_choice: str = "auto",
    ) -> Dict[str, Any]:
        """
        走完整工具循环。

        返回 dict:
          {"content": 最终回复文本,
           "rounds": 循环轮数,
           "tool_calls": [{"name":..., "args":..., "result":...}]}

        tool_executor: async (name, args) -> str，把工具结果以文本回灌给模型。
        """
        name = model or self.active
        spec = self._spec(name)
        client = self._client(spec)
        model_id = spec.get("model", name)
        used: List[Dict[str, Any]] = []
        msgs: List[Dict[str, Any]] = list(messages)

        for round_no in range(max_rounds):
            resp = await client.chat.completions.create(
                model=model_id,
                messages=msgs,
                tools=tools,
                tool_choice=tool_choice,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            msg = resp.choices[0].message
            calls = getattr(msg, "tool_calls", None)

            if not calls:
                return {
                    "content": (msg.content or "").strip(),
                    "rounds": round_no + 1,
                    "tool_calls": used,
                }

            # 把模型的 assistant 回合原样回灌（保留 tool_calls）
            msgs.append({
                "role": "assistant",
                "content": msg.content or "",
                "tool_calls": [
                    {
                        "id": c.id,
                        "type": "function",
                        "function": {
                            "name": c.function.name,
                            "arguments": c.function.arguments,
                        },
                    }
                    for c in calls
                ],
            })

            for c in calls:
                fname = c.function.name
                try:
                    args = json.loads(c.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}
                if tool_executor is None:
                    result = f"[错误] 工具 {fname} 不可用"
                else:
                    result = await tool_executor(fname, args)
                used.append({"name": fname, "args": args, "result": result})
                # 回灌工具结果 —— 必须是字符串，不能是 None
                msgs.append({
                    "role": "tool",
                    "tool_call_id": c.id,
                    "content": str(result),
                })

        # 跑满轮次还没收敛，让模型基于现有信息给个总结
        try:
            resp = await client.chat.completions.create(
                model=model_id,
                messages=msgs,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            return {
                "content": (resp.choices[0].message.content or "").strip(),
                "rounds": max_rounds,
                "tool_calls": used,
            }
        except Exception:
            return {
                "content": "（工具调用轮次用完了，我先歇会儿）",
                "rounds": max_rounds,
                "tool_calls": used,
            }
