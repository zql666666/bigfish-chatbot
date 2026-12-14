"""
core/coder.py —— 大肥鱼的「自主写代码」引擎。

让 AI 在一个**沙箱工作空间**里，自己规划、读写文件、跑命令、迭代调试，
直到把任务做完。整套流程由 LLM 驱动（OpenAI 工具调用），本模块负责：

  1. 一套被沙箱限制的「手脚」工具（列目录 / 读 / 写 / 搜索 / 跑命令 / 收工）
  2. 一个自治循环：把工具结果回灌给模型，直到模型宣布 finish 或到达迭代上限
  3. 安全护栏：工作空间越狱检查、危险命令拦截、可选命令白名单、运行超时

设计原则：
  · 所有文件操作都被锁死在 workspace 内，模型休想 `../` 越狱读到系统文件
  · run_command 默认走「黑名单 + 超时」模式，只在配置白名单时切换为白名单模式
  · 这套引擎只管「干活」，触发与回报交给 plugins/coder.py（聊天指令层）
"""
import asyncio
import json
import os
import re
import shlex
from typing import Any, Awaitable, Callable, Dict, List, Optional

# 默认禁令：无论何时都拦下的危险模式（正则，小写匹配）
DEFAULT_DENY = [
    r"\brm\s+-rf\b", r"\brd\s+/s\b", r"\brd\b.*\/s\b",
    r"\bdel\b\s+.*\/q\b", r"\bdel\b\s+.*\*", r"\bformat\b\s+[a-z]:",
    r"\bshutdown\b", r"\bhalt\b", r"\bmkfs\b", r">\s*/dev/",
    r"\breg\s+delete\b", r"\bnet\s+user\b", r"\bnet\s+localgroup\b",
    r"\bdd\b\s+if=", r":\(\)\s*\{.*\&\&", r"\bfork\s*bomb\b",
    r"\bcurl\b.*\|\s*(sh|bash|python)", r"\bwget\b.*\|\s*(sh|bash|python)",
    r"\bschtasks\b.*\/delete", r"\bregedit\b", r"shutdown\.exe",
]

SYSTEM_PROMPT = """你是一个**自主编程 Agent**，在一个被沙箱隔离的工作空间里完成任务。

你的工作方式：
1. 先理解任务，必要时用 list_dir / read_file / search_code 摸清工作空间现有内容。
2. 制定计划，然后动手：用 write_file 创建/修改文件、用 run_command 运行程序做验证。
3. 根据运行结果迭代：报错了就读日志、改代码、再跑，直到任务完成。
4. 完成后必须调用 finish 工具汇报结果；如果做不完，也调用 finish 说明卡在哪。

铁律：
- 所有文件读写都相对工作空间根目录，不要试图访问工作空间之外的路径（会被拦截）。
- run_command 在你当前工作空间目录执行；命令超时 120 秒会被杀。
- 不要执行破坏性命令（删库、格式化、关机等），系统也会拦截。
- 写代码要完整、能跑，不要留 TODO/占位；改完要跑测试验证。
- 优先用工作空间里已有的依赖和约定（先看有没有 requirements / package.json / README）。
- 用中文在 finish 里总结你做了什么、怎么验证的、还缺什么。
"""


class CodingAgent:
    def __init__(
        self,
        router,
        workspace: str,
        task: str,
        *,
        model: str = None,
        max_iterations: int = 14,
        allowed_commands: Optional[List[str]] = None,
        deny_commands: Optional[List[str]] = None,
        command_timeout: int = 120,
        report: Callable[[str], Any] = None,
        temperature: float = 0.2,
    ) -> None:
        self.router = router
        self.workspace = os.path.abspath(os.path.realpath(workspace))
        self.task = task
        self.model = model
        self.max_iterations = max(1, min(max_iterations, 40))
        self.allow = [a.strip().lower() for a in (allowed_commands or []) if a.strip()]
        self.deny = list(deny_commands or []) + DEFAULT_DENY
        self.command_timeout = command_timeout
        self.report = report or (lambda m: None)
        self.temperature = temperature
        self._finished = False
        self._success = False
        self._summary = ""
        self._no_tool_streak = 0
        os.makedirs(self.workspace, exist_ok=True)

    # -------------------------------------------------- 安全护栏
    def _in_jail(self, path: str) -> bool:
        try:
            real = os.path.abspath(os.path.realpath(path))
            return real == self.workspace or real.startswith(self.workspace + os.sep)
        except Exception:
            return False

    def _safe_path(self, path: str):
        """把用户给的路径规整到 workspace 内；越狱一律返回 None。"""
        if not path:
            return self.workspace
        p = path if os.path.isabs(path) else os.path.join(self.workspace, path)
        p = os.path.abspath(os.path.realpath(p))
        return p if self._in_jail(p) else None

    def _rel(self, path: str) -> str:
        try:
            return os.path.relpath(path, self.workspace)
        except Exception:
            return path

    async def _report(self, msg: str) -> None:
        try:
            r = self.report(msg)
            if asyncio.iscoroutine(r):
                await r
        except Exception:
            pass

    # -------------------------------------------------- 工具实现
    async def _t_list_dir(self, args):
        path = self._safe_path(args.get("path", ""))
        if not path:
            return "[越狱拦截] 不允许访问工作空间之外的路径"
        if not os.path.isdir(path):
            return f"[错误] 目录不存在：{self._rel(path)}"
        try:
            items = sorted(os.listdir(path))
        except Exception as e:
            return f"[错误] 列目录失败：{e}"
        if not items:
            return f"📁 目录为空：{self._rel(path)}"
        out = []
        for it in items[:300]:
            full = os.path.join(path, it)
            out.append(("📁" if os.path.isdir(full) else "📄") + " " + it)
        rel = self._rel(path)
        return f"📁 {('.' if rel == '.' else rel)}（{len(out)} 项）：\n" + "\n".join(out)

    async def _t_read_file(self, args):
        path = self._safe_path(args.get("path", ""))
        if not path:
            return "[越狱拦截] 不允许读取工作空间之外的文件"
        if not os.path.isfile(path):
            return f"[错误] 文件不存在：{self._rel(path)}"
        limit = int(args.get("limit", 6000))
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                data = f.read()
        except Exception as e:
            return f"[错误] 读取失败：{e}"
        if len(data) > limit:
            return (data[:limit] + f"\n…（截断，共 {len(data)} 字；用 limit 参数读更多）")
        return data

    async def _t_write_file(self, args):
        path = self._safe_path(args.get("path", ""))
        if not path:
            return "[越狱拦截] 不允许写入工作空间之外的文件"
        content = args.get("content", "")
        try:
            d = os.path.dirname(path)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            return f"✅ 已写入 {self._rel(path)}（{len(content)} 字）"
        except Exception as e:
            return f"[错误] 写入失败：{e}"

    async def _t_search_code(self, args):
        pattern = (args.get("pattern") or "").lower()
        if not pattern:
            return "[错误] 缺少 pattern"
        exts_filter = args.get("ext")
        results = []
        for root, dirs, files in os.walk(self.workspace):
            dirs[:] = [d for d in dirs if d not in
                       (".git", "__pycache__", "node_modules", "venv", ".venv", ".idea", ".vscode")]
            for fn in files:
                if len(results) >= 60:
                    break
                if exts_filter:
                    if not any(fn.lower().endswith(e) for e in exts_filter.split(",")):
                        continue
                fp = os.path.join(root, fn)
                try:
                    with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                        for i, line in enumerate(f, 1):
                            if pattern in line.lower():
                                results.append(f"{self._rel(fp)}:{i}: {line.rstrip()[:200]}")
                                if len(results) >= 60:
                                    break
                except Exception:
                    continue
        if not results:
            return f"没找到匹配「{pattern}」的内容"
        return f"匹配到 {len(results)} 处（前 60）：\n" + "\n".join(results)

    async def _t_run_command(self, args):
        cmd = (args.get("command") or "").strip()
        if not cmd:
            return "[错误] 缺少 command"
        low = cmd.lower()
        for bad in self.deny:
            try:
                if re.search(bad, low):
                    return f"[安全拦截] 该命令被禁止（命中规则 {bad}）：{cmd}"
            except Exception:
                pass
        if self.allow:
            try:
                head = os.path.basename(shlex.split(cmd)[0] if cmd else "")
            except Exception:
                head = ""
            if head.lower() not in self.allow:
                return f"[白名单拦截] 只允许运行：{', '.join(self.allow)}"
        try:
            proc = await asyncio.create_subprocess_shell(
                cmd, cwd=self.workspace,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=self.command_timeout)
            text = (out or b"").decode("utf-8", "replace")
            rc = proc.returncode
            clip = text[-3000:] if len(text) > 3000 else text
            return ((f"（退出码 {rc}）\n{clip}") if clip.strip()
                    else f"（退出码 {rc}，无输出）")
        except asyncio.TimeoutError:
            return f"[超时] 命令执行超过 {self.command_timeout} 秒，被强制终止"
        except Exception as e:
            return f"[执行失败] {type(e).__name__}: {e}"

    async def _t_finish(self, args):
        self._finished = True
        self._success = bool(args.get("success", True))
        self._summary = (args.get("summary") or "").strip()
        return "已记录完成状态。"

    # -------------------------------------------------- 工具注册表
    TOOL_DEFS = [
        {
            "name": "list_dir",
            "description": "列出工作空间里某个目录的内容（不传 path 就是根目录）。用来摸清现有文件结构。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "目录路径，相对工作空间根目录，可空"},
                },
            },
        },
        {
            "name": "read_file",
            "description": "读取工作空间里某个文件的完整内容。path 相对根目录。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径，相对根目录"},
                    "limit": {"type": "integer", "description": "最多读多少字，默认 6000"},
                },
                "required": ["path"],
            },
        },
        {
            "name": "write_file",
            "description": "在工作空间里创建或覆盖一个文件。content 是完整文件内容。会按需创建父目录。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径，相对根目录"},
                    "content": {"type": "string", "description": "完整文件内容"},
                },
                "required": ["path", "content"],
            },
        },
        {
            "name": "search_code",
            "description": "在工作空间里全文搜索关键字，返回 路径:行号: 内容。用来定位代码/配置。",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "要搜的关键字（不区分大小写）"},
                    "ext": {"type": "string", "description": "只搜这些后缀，逗号分隔，如 .py,.md（可空）"},
                },
                "required": ["pattern"],
            },
        },
        {
            "name": "run_command",
            "description": "在工作空间目录里执行一条 shell 命令（Windows 用 cmd）。用来安装依赖、运行程序、跑测试做验证。",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "要执行的命令"},
                },
                "required": ["command"],
            },
        },
        {
            "name": "finish",
            "description": "任务完成（或做不下去）时调用，汇报结果。success 写是否达成，summary 用中文总结做了什么、怎么验证的、还缺什么。",
            "parameters": {
                "type": "object",
                "properties": {
                    "success": {"type": "boolean", "description": "任务是否达成"},
                    "summary": {"type": "string", "description": "中文总结"},
                },
            },
        },
    ]

    def _openai_schemas(self):
        return [{"type": "function", "function": {
            "name": t["name"], "description": t["description"],
            "parameters": t["parameters"],
        }} for t in self.TOOL_DEFS]

    async def _exec_tool(self, name: str, arguments: str) -> str:
        try:
            args = json.loads(arguments or "{}")
        except json.JSONDecodeError:
            args = {}
        handler = {
            "list_dir": self._t_list_dir,
            "read_file": self._t_read_file,
            "write_file": self._t_write_file,
            "search_code": self._t_search_code,
            "run_command": self._t_run_command,
            "finish": self._t_finish,
        }.get(name)
        if not handler:
            return f"[工具错误] 不存在：{name}"
        # 进度回报：简短说明正在做什么
        await self._report(f"⚙️ 调用 {name}({_brief(args)})")
        try:
            result = await handler(args)
        except Exception as e:
            result = f"[工具异常] {type(e).__name__}: {e}"
        return str(result)

    # -------------------------------------------------- 主循环
    async def run(self) -> Dict[str, Any]:
        msgs: List[Dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
        msgs.append({
            "role": "user",
            "content": (
                f"任务：{self.task}\n\n"
                f"工作空间根目录：{self.workspace}\n"
                f"请先列一下目录，再开始干活。完成后务必调用 finish。"
            ),
        })
        await self._report(f"🛠️ 已在工作空间 [{os.path.basename(self.workspace)}] 启动，开始干活…")

        schema = self._openai_schemas()
        for step in range(self.max_iterations):
            if self._finished:
                break
            try:
                resp = await self.router.complete_with_tools(
                    msgs, schema, model=self.model, temperature=self.temperature)
            except Exception as e:
                await self._report(f"⚠️ 模型调用出错：{type(e).__name__}: {e}")
                break

            content = resp["content"] or ""
            calls = resp["tool_calls"] or []

            # 把本轮 assistant 回合（含 tool_calls）回灌，保持完整记忆
            asst = {"role": "assistant", "content": content}
            if calls:
                asst["tool_calls"] = [{
                    "id": c["id"], "type": "function",
                    "function": {"name": c["name"], "arguments": c["arguments"]},
                } for c in calls]
            msgs.append(asst)

            if not calls:
                # 没调工具：要么是最终汇报（应走 finish），要么是思考中断
                self._no_tool_streak += 1
                if content.strip():
                    await self._report("💬 " + content.strip()[:300])
                if self._finished or self._no_tool_streak >= 2:
                    # 连续两轮不调工具，视作结束
                    if not self._finished:
                        self._finished = True
                        self._success = bool(content.strip())
                        self._summary = content.strip()[:800]
                    break
                continue
            else:
                self._no_tool_streak = 0

            # 执行工具并把结果回灌
            for c in calls:
                if self._finished:
                    break
                result = await self._exec_tool(c["name"], c.get("arguments", ""))
                msgs.append({
                    "role": "tool", "tool_call_id": c["id"],
                    "content": result[:4000],  # 工具结果截断，避免撑爆上下文
                })

        # 收尾：汇报工作空间现状
        tree = self._tree()
        if not self._finished:
            self._finished = True
            self._success = False
            self._summary = f"在 {self.max_iterations} 步内没调用 finish，先交个半成品。"
        final = (
            f"{'✅ 任务完成' if self._success else '⚠️ 任务收尾'}：\n"
            f"{self._summary}\n\n📂 工作空间 [{os.path.basename(self.workspace)}] 文件树：\n{tree}"
        )
        await self._report(final)
        return {
            "success": self._success,
            "summary": self._summary,
            "finished": True,
            "workspace": self.workspace,
            "tree": tree,
        }

    def _tree(self, max_files: int = 60) -> str:
        lines = []
        count = [0]

        def walk(d, prefix=""):
            if count[0] >= max_files:
                return
            try:
                items = sorted(os.listdir(d))
            except Exception:
                return
            for it in items:
                if it in (".git", "__pycache__", "node_modules", ".venv", "venv",
                          ".idea", ".vscode"):
                    continue
                if count[0] >= max_files:
                    return
                full = os.path.join(d, it)
                count[0] += 1
                if os.path.isdir(full):
                    lines.append(prefix + "📁 " + it)
                    walk(full, prefix + "  ")
                else:
                    lines.append(prefix + "📄 " + it)

        walk(self.workspace)
        if count[0] >= max_files:
            lines.append("…（还有更多，未在预览中展开）")
        return "\n".join(lines) if lines else "（空）"


def _brief(args: Dict[str, Any]) -> str:
    if not isinstance(args, dict):
        return ""
    for k in ("path", "command", "pattern"):
        if k in args and args[k]:
            v = str(args[k])
            return (v[:40] + "…") if len(v) > 40 else v
    return ""
