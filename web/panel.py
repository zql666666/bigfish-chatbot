"""
Web 管理面板 —— 大肥鱼的遥控器。

跑在独立端口（默认 8899），提供：
  · 记忆库管理：看/删长期记忆、清空会话、看统计
  · 角色卡管理：全局/群/用户三级人设卡片，可视化编辑
  · 热度与回复概率：看各群热度、调插话概率
  · 主动发言控制：开关、参数、看它什么时候闭嘴了
  · 运行时状态：当前模型、平台连接情况、在线会话

设计成一个 FastAPI 应用，由 main.py 用 uvicorn 起在后台线程里
（不阻塞 asyncio 主循环）。
"""
import asyncio
import json
import os
import shutil
import time
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from core.profiles import apply_runtime_settings
from core.coder import CodingAgent
from core.auth import COOKIE_NAME
from plugins.coder import _workspace_root as _ws_root

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(HERE, "static")

# 登录前也必须能访问的路径：页面骨架、静态资源、登录/状态接口
_PUBLIC_PATHS = {"/", "/favicon.ico", "/api/auth/login", "/api/auth/status"}


# ====================================================================== 请求体
class ProfileIn(BaseModel):
    scope: str = Field(..., description="global / group / user")
    scope_id: str = Field("", description="群号或用户ID，global 时留空")
    data: Dict[str, Any] = Field(default_factory=dict)


class SettingIn(BaseModel):
    key: str
    value: Any


class FactIn(BaseModel):
    owner: str
    content: str
    kind: str = "fact"


class SpeakIn(BaseModel):
    session: str
    topic: str = ""


class ResetIn(BaseModel):
    session: str


class PermIn(BaseModel):
    user_id: str
    level: str
    note: str = ""


class StickerIn(BaseModel):
    tags: List[str] = Field(default_factory=list)
    desc: str = ""
    mood: str = ""


class TagIn(BaseModel):
    tag: str
    color: str = ""


class LoginIn(BaseModel):
    username: str = ""
    password: str = ""


# ====================================================================== 应用
def create_app(ctx: Dict[str, Any]) -> FastAPI:
    """
    ctx 里需要这些 key：
      memory, profiles, heat, proactive, router, platforms, config, persona_resolver
    可选：auth（core.auth.PanelAuth）；不传则保持无鉴权（仅建议本机绑定时使用）。
    """
    app = FastAPI(title="大肥鱼 控制台", version="1.0",
                  docs_url=None, redoc_url=None, openapi_url=None)
    auth = ctx.get("auth")

    @app.middleware("http")
    async def auth_guard(request: Request, call_next):
        """除了页面骨架和登录接口，所有 API（含写操作）都要有效会话。"""
        if not auth or not auth.enabled:
            return await call_next(request)
        path = request.url.path
        public = path in _PUBLIC_PATHS or path.startswith("/static/")
        if not public and not auth.check(auth.token_from_request(request)):
            return JSONResponse({"detail": "未登录或会话已过期"}, status_code=401)
        return await call_next(request)

    # ------------------------------------------------------------ 登录
    @app.get("/api/auth/status")
    async def auth_status(request: Request):
        return {
            "enabled": bool(auth and auth.enabled),
            "authenticated": bool(auth and auth.check(auth.token_from_request(request))),
            "username": auth.username if auth else "",
        }

    @app.post("/api/auth/login")
    async def auth_login(body: LoginIn, response: Response):
        if not auth or not auth.enabled:
            return {"ok": True, "msg": "鉴权未开启"}
        token = auth.login(body.username, body.password)
        if not token:
            raise HTTPException(401, "用户名或密码不对")
        response.set_cookie(
            COOKIE_NAME, token,
            max_age=int(auth.session_hours * 3600),
            httponly=True, samesite="lax", path="/",
        )
        return {"ok": True, "username": auth.username}

    @app.post("/api/auth/logout")
    async def auth_logout(request: Request, response: Response):
        if auth:
            auth.logout(auth.token_from_request(request))
        response.delete_cookie(COOKIE_NAME, path="/")
        return {"ok": True}

    def _memory():
        m = ctx.get("memory")
        if not m:
            raise HTTPException(500, "记忆模块未启用")
        return m

    def _profiles():
        p = ctx.get("profiles")
        if not p:
            raise HTTPException(500, "角色卡模块未启用")
        return p

    def _heat():
        h = ctx.get("heat")
        if not h:
            raise HTTPException(500, "热度模块未启用")
        return h

    # ------------------------------------------------------------ 概览
    @app.get("/api/status")
    async def status():
        router = ctx.get("router")
        platforms = ctx.get("platforms") or {}
        plat_info = []
        for name, p in platforms.items():
            connected = bool(getattr(p, "ws", None))
            plat_info.append({
                "name": name,
                "connected": connected,
                "self_id": str(getattr(p, "self_id", "") or ""),
            })
        prov = ctx.get("proactive")
        return {
            "bot": (ctx.get("config") or {}).get("bot", {}),
            "model": getattr(router, "active", ""),
            "models": getattr(router, "list_models", lambda: [])(),
            "platforms": plat_info,
            "proactive": {
                "enabled": getattr(prov, "enabled", False),
                "groups": getattr(prov, "groups", []),
                "max_unanswered": getattr(prov, "max_unanswered", 0),
                "cooldown_minutes": getattr(prov, "cooldown_minutes", 0),
                "max_per_day": getattr(prov, "max_per_day", 0),
            },
            "server_time": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    # ------------------------------------------------------------ 角色卡
    @app.get("/api/profiles")
    async def list_profiles():
        store = _profiles()
        return {
            "cards": store.list(),
            "fields": _profile_field_schema(),
        }

    @app.post("/api/profiles")
    async def save_profile(body: ProfileIn):
        store = _profiles()
        if body.scope not in ("global", "group", "user"):
            raise HTTPException(400, "scope 只能是 global / group / user")
        if body.scope != "global" and not body.scope_id:
            raise HTTPException(400, "group / user 必须指定 scope_id")
        data = store.upsert(body.scope, body.scope_id, body.data)
        _invalidate()
        return {"ok": True, "data": data}

    @app.delete("/api/profiles/{scope}/{scope_id}")
    async def delete_profile(scope: str, scope_id: str):
        store = _profiles()
        ok = store.delete(scope, scope_id)
        _invalidate()
        return {"ok": ok}

    @app.get("/api/profiles/effective")
    async def effective_profiles(target: str = Query(...), user: str = Query("")):
        """看某个会话实际生效的人设（合并后的结果）。"""
        store = _profiles()
        resolver = ctx.get("persona_resolver")
        card = store.resolve_for(target, user)
        out = {"card": card}
        if resolver:
            p = resolver.get(target, user)
            out["name"] = p.name
            out["meme_rate"] = p.meme_rate
            out["emoji_rate"] = p.emoji_rate
            out["max_msg_len"] = p.max_msg_len
            out["split_enabled"] = p.split_enabled
            out["prompt_preview"] = p.build_prompt()[:600]
        return out

    def _profile_field_schema():
        from core.profiles import FIELD_SPECS
        return [
            {"key": k, "type": v["type"], "label": v["label"], "hint": v.get("hint", "")}
            for k, v in FIELD_SPECS.items()
        ]

    def _invalidate():
        resolver = ctx.get("persona_resolver")
        if resolver:
            resolver.invalidate()

    # ------------------------------------------------------------ 记忆库
    @app.get("/api/memory/stats")
    async def memory_stats():
        m = _memory()
        with m._lock:
            msg_count = m._conn.execute("SELECT COUNT(*) c FROM messages").fetchone()["c"]
            fact_count = m._conn.execute("SELECT COUNT(*) c FROM facts").fetchone()["c"]
            owner_rows = m._conn.execute(
                "SELECT owner, COUNT(*) c FROM facts GROUP BY owner ORDER BY c DESC"
            ).fetchall()
        try:
            learning = m.learning_stats()
        except Exception:
            learning = {}
        return {
            "messages": msg_count,
            "facts": fact_count,
            "owners": [{"owner": r["owner"], "count": r["c"]} for r in owner_rows],
            "learning": learning,
        }

    @app.get("/api/memory/facts")
    async def list_facts(owner: str = Query(""), keyword: str = Query(""),
                         limit: int = Query(200), include_old: int = Query(0)):
        m = _memory()
        with m._lock:
            sql = "SELECT * FROM facts"
            args: List[Any] = []
            where = []
            if not include_old:
                where.append("superseded=0")
            if owner:
                where.append("owner=?")
                args.append(owner)
            if keyword:
                where.append("content LIKE ?")
                args.append(f"%{keyword}%")
            if where:
                sql += " WHERE " + " AND ".join(where)
            sql += " ORDER BY confidence DESC, ts DESC LIMIT ?"
            args.append(max(1, min(limit, 1000)))
            rows = m._conn.execute(sql, args).fetchall()
        return {"facts": [dict(r) for r in rows]}

    # ------------------------------------------------------------ 学习
    @app.get("/api/memory/learning")
    async def learning_overview(owner: str = Query("")):
        m = _memory()
        return {
            "stats": m.learning_stats(owner),
            "phrases": m.phrases(owner, limit=30),
            "corrections": m.corrections(owner, limit=30),
        }

    class CorrectIn(BaseModel):
        content: str

    @app.post("/api/memory/facts/{fact_id}/confirm")
    async def confirm_fact(fact_id: int):
        m = _memory()
        return {"ok": m.confirm_fact(fact_id)}

    @app.post("/api/memory/facts/{fact_id}/correct")
    async def correct_fact(fact_id: int, body: CorrectIn):
        m = _memory()
        ok = m.correct_fact(fact_id, body.content)
        if not ok:
            raise HTTPException(400, "订正失败（内容太短或记录不存在）")
        return {"ok": True}

    @app.post("/api/memory/prune")
    async def prune_memory(days: float = Query(30)):
        m = _memory()
        return {"ok": True, "removed": m.prune(days=days)}

    @app.post("/api/memory/facts")
    async def add_fact(body: FactIn):
        m = _memory()
        ok = m.add_fact(body.owner, body.content, body.kind)
        return {"ok": ok, "msg": "已记住" if ok else "已经记过了"}

    @app.delete("/api/memory/facts/{fact_id}")
    async def delete_fact(fact_id: int):
        m = _memory()
        with m._lock:
            cur = m._conn.execute("DELETE FROM facts WHERE id=?", (fact_id,))
            m._conn.commit()
        return {"ok": cur.rowcount > 0}

    @app.get("/api/memory/sessions")
    async def list_sessions():
        m = _memory()
        with m._lock:
            rows = m._conn.execute(
                "SELECT session, COUNT(*) c, MAX(ts) last FROM messages "
                "GROUP BY session ORDER BY last DESC"
            ).fetchall()
        return {"sessions": [dict(r) for r in rows]}

    @app.get("/api/memory/messages")
    async def list_messages(session: str = Query(...), limit: int = Query(100)):
        m = _memory()
        with m._lock:
            rows = m._conn.execute(
                "SELECT id, role, content, ts FROM messages WHERE session=? "
                "ORDER BY id DESC LIMIT ?",
                (session, max(1, min(limit, 500))),
            ).fetchall()
        return {"messages": [dict(r) for r in reversed(rows)]}

    @app.delete("/api/memory/sessions/{session:path}")
    async def clear_session(session: str):
        m = _memory()
        n = m.clear_session(session)
        return {"ok": True, "deleted": n}

    # ------------------------------------------------------------ 热度
    @app.get("/api/heat")
    async def heat_list():
        h = _heat()
        return {"heat": h.all()}

    @app.delete("/api/heat/{session:path}")
    async def heat_reset(session: str):
        h = _heat()
        h.reset(session)
        return {"ok": True}

    # ------------------------------------------------------------ 主动发言
    @app.get("/api/proactive")
    async def proactive_state():
        p = ctx.get("proactive")
        if not p:
            raise HTTPException(500, "主动发言模块未启用")
        return {
            "config": {
                "enabled": p.enabled,
                "groups": p.groups,
                "idle_minutes": p.idle_minutes,
                "max_per_day": p.max_per_day,
                "min_gap_minutes": p.min_gap_minutes,
                "max_unanswered": p.max_unanswered,
                "cooldown_minutes": p.cooldown_minutes,
                "check_interval": p.check_interval,
                "heat_threshold": p.heat_threshold,
                "topics": p.topics,
            },
            "states": p.snapshot(),
        }

    @app.post("/api/proactive/config")
    async def proactive_config(body: SettingIn):
        """改主动发言参数。键名如 proactive.max_unanswered。"""
        p = ctx.get("proactive")
        store = _profiles()
        store.set_setting(body.key, body.value)
        _apply_settings()
        return {"ok": True}

    @app.post("/api/proactive/reset")
    async def proactive_reset(body: ResetIn):
        p = ctx.get("proactive")
        p.reset_streak(body.session)
        return {"ok": True}

    @app.post("/api/proactive/speak")
    async def proactive_speak(body: SpeakIn):
        """手动触发一次主动发言（不等空闲）。"""
        p = ctx.get("proactive")
        handler = getattr(p, "_on_speak", None)
        if not handler:
            raise HTTPException(500, "主动发言处理器未就绪")
        topic = body.topic or (p.topics[0] if p.topics else "今天摸鱼摸得怎么样")
        await handler(body.session, topic)
        p.mark_spoke(body.session)
        return {"ok": True}

    # ------------------------------------------------------------ 权限
    @app.get("/api/permissions")
    async def list_permissions():
        p = ctx.get("perm")
        if not p:
            raise HTTPException(500, "权限模块未启用")
        return p.snapshot()

    @app.post("/api/permissions")
    async def set_permission(body: PermIn):
        p = ctx.get("perm")
        if not p:
            raise HTTPException(500, "权限模块未启用")
        from core.permissions import LEVELS
        lvl = body.level.lower().strip()
        if lvl not in LEVELS:
            raise HTTPException(400, f"等级必须是 {'/'.join(LEVELS.keys())}")
        ok = p.set_level(body.user_id, lvl, note=body.note, granted_by="web")
        if not ok:
            raise HTTPException(400, "设置失败")
        return {"ok": True, "user_id": body.user_id, "level": lvl}

    @app.delete("/api/permissions/{user_id}")
    async def delete_permission(user_id: str):
        p = ctx.get("perm")
        if not p:
            raise HTTPException(500, "权限模块未启用")
        return {"ok": p.delete_level(user_id)}

    # ------------------------------------------------------------ 表情包
    def _stickers():
        s = ctx.get("sticker_lib")
        if not s:
            raise HTTPException(500, "表情包模块未启用")
        return s

    @app.get("/api/stickers")
    async def list_stickers(tag: str = Query(""), keyword: str = Query(""),
                            limit: int = Query(200)):
        s = _stickers()
        return {
            "stickers": s.list(tag=tag, keyword=keyword, limit=limit),
            "stats": s.stats(),
            "tags": s.all_tags(),
        }

    @app.get("/api/stickers/file/{sticker_id}")
    async def sticker_file(sticker_id: int):
        """返回表情包图片本身（前端预览用）。"""
        from fastapi.responses import FileResponse
        s = _stickers()
        item = s.get(sticker_id)
        if not item or not os.path.exists(item["path"]):
            raise HTTPException(404, "表情包不存在")
        return FileResponse(item["path"])

    @app.post("/api/stickers/tags")
    async def add_sticker_tag(body: TagIn):
        s = _stickers()
        return {"ok": s.add_tag(body.tag, body.color)}

    @app.delete("/api/stickers/tags/{tag}")
    async def delete_sticker_tag(tag: str):
        s = _stickers()
        return {"ok": s.delete_tag(tag)}

    # 注意：下面这些带 {sticker_id} 的路由必须排在 /tags 之后，
    # 否则 FastAPI 会把 "tags" 当成 sticker_id 解析（路由按声明顺序匹配）
    @app.post("/api/stickers/{sticker_id}")
    async def update_sticker(sticker_id: int, body: StickerIn):
        s = _stickers()
        if body.tags:
            s.set_tags(sticker_id, body.tags)
        if body.desc:
            s.set_desc(sticker_id, body.desc)
        if body.mood:
            s.set_mood(sticker_id, body.mood)
        return {"ok": True, "sticker": s.get(sticker_id)}

    @app.delete("/api/stickers/{sticker_id}")
    async def delete_sticker(sticker_id: int):
        s = _stickers()
        return {"ok": s.delete(sticker_id)}

    # ------------------------------------------------------------ 通用设置
    @app.get("/api/settings")
    async def get_settings():
        store = _profiles()
        return {"settings": store.all_settings()}

    @app.post("/api/settings")
    async def set_settings(body: SettingIn):
        store = _profiles()
        store.set_setting(body.key, body.value)
        _apply_settings()
        return {"ok": True}

    def _apply_settings():
        """把面板改的热参数同步到运行时对象（复用 core.profiles.apply_runtime_settings）。"""
        apply_runtime_settings(
            _profiles(),
            proactive=ctx.get("proactive"),
            delivery=ctx.get("delivery"),
            heat=ctx.get("heat"),
            perm=ctx.get("perm"),
            sticker_lib=ctx.get("sticker_lib"),
        )

    # ------------------------------------------------------------ 模型管理
    class ModelAction(BaseModel):
        action: str = "switch"      # switch | scan | add | remove
        name: str = ""
        api_base: str = ""
        model: str = ""
        vision: bool = False

    @app.get("/api/models")
    async def get_models():
        router = ctx.get("router")
        if not router:
            raise HTTPException(500, "模型路由未启用")
        return {"active": router.active, "models": router.describe_models()}

    @app.post("/api/models")
    async def model_action(body: ModelAction):
        router = ctx.get("router")
        if not router:
            raise HTTPException(500, "模型路由未启用")
        a = body.action
        if a == "switch":
            name = body.name.strip()
            if name not in router.models:
                cand = [n for n in router.models if name.lower() in n.lower()]
                if len(cand) == 1:
                    name = cand[0]
                elif len(cand) > 1:
                    raise HTTPException(400, f"匹配到多个：{', '.join(cand)}")
                else:
                    raise HTTPException(400, f"没这个模型：{name}")
            if not router.set_active(name):
                raise HTTPException(400, "切换失败")
            return {"ok": True, "active": router.active}
        if a == "scan":
            ob = "http://localhost:11434"
            for s in router.models.values():
                ab = s.get("api_base", "")
                if ("localhost" in ab or "127.0.0.1" in ab) and ab.endswith("/v1"):
                    ob = ab[:-3]
                    break
            added = router.sync_ollama(ob)
            return {"ok": True, "added": added, "models": router.list_models()}
        if a == "add":
            if not body.name or not body.api_base or not body.model:
                raise HTTPException(400, "name / api_base / model 都要填")
            if not router.add_model(body.name, {
                "api_base": body.api_base, "api_key": "ollama",
                "model": body.model, "vision": bool(body.vision),
            }):
                raise HTTPException(400, "添加失败（名字重复或必填缺失）")
            return {"ok": True, "models": router.list_models()}
        if a == "remove":
            if not router.remove_model(body.name):
                raise HTTPException(400, "删不了：不存在 / 最后一个 / 正在用（先换一个）")
            return {"ok": True, "active": router.active, "models": router.list_models()}
        raise HTTPException(400, f"未知 action：{a}")

    # ------------------------------------------------------------ 自主写代码 / 工作空间
    @app.get("/api/workspaces")
    async def list_workspaces():
        root = _ws_root(ctx.get("config", {}) or {})
        os.makedirs(root, exist_ok=True)
        items = []
        try:
            for d in sorted(os.listdir(root)):
                dp = os.path.join(root, d)
                if not os.path.isdir(dp):
                    continue
                n_files = 0
                for _, _, fns in os.walk(dp):
                    n_files += len(fns)
                items.append({"name": d, "files": n_files})
        except Exception as e:
            raise HTTPException(500, f"列工作空间失败：{e}")
        return {"root": root, "workspaces": items}

    @app.post("/api/workspaces")
    async def create_workspace(body: dict):
        root = _ws_root(ctx.get("config", {}) or {})
        name = (body.get("name") or "").strip().lstrip("@")
        task = (body.get("task") or "").strip()
        if not name or "/" in name or "\\" in name or name in (".", ".."):
            raise HTTPException(400, "工作空间名字不合法")
        ws_path = os.path.join(root, name)
        os.makedirs(ws_path, exist_ok=True)
        if task:
            code_cfg = (ctx.get("config", {}) or {}).get("code", {}) or {}
            router = ctx.get("router")
            model = _pick_panel_model(router, code_cfg)
            log_path = os.path.join(ws_path, "_runs", f"{int(time.time())}.log")
            agent = CodingAgent(
                router, ws_path, task,
                model=model,
                max_iterations=int(code_cfg.get("max_iterations", 14)),
                command_timeout=int(code_cfg.get("command_timeout", 120)),
                report=_panel_reporter(log_path),
                temperature=float(code_cfg.get("temperature", 0.2)),
            )
            asyncio.create_task(_panel_run_agent(agent, log_path))
            return {"ok": True, "name": name, "started": True, "log": log_path}
        return {"ok": True, "name": name, "started": False}

    @app.delete("/api/workspaces/{name}")
    async def delete_workspace(name: str):
        if name in (".", ".."):
            raise HTTPException(400, "非法名字")
        root = _ws_root(ctx.get("config", {}) or {})
        path = os.path.join(root, name)
        if not os.path.isdir(path):
            raise HTTPException(404, "工作空间不存在")
        try:
            shutil.rmtree(path)
        except Exception as e:
            raise HTTPException(500, f"删除失败：{e}")
        return {"ok": True}

    @app.get("/api/workspaces/{name}/tree")
    async def workspace_tree(name: str):
        root = _ws_root(ctx.get("config", {}) or {})
        ws = os.path.join(root, name)
        if not os.path.isdir(ws):
            raise HTTPException(404, "工作空间不存在")
        files = []
        for dp, dns, fns in os.walk(ws):
            dns[:] = [d for d in dns if d not in
                      (".git", "__pycache__", "node_modules", ".venv", "_runs")]
            for fn in fns:
                fp = os.path.join(dp, fn)
                rel = os.path.relpath(fp, ws)
                try:
                    sz = os.path.getsize(fp)
                except Exception:
                    sz = 0
                files.append({"path": rel, "size": sz})
        log = ""
        runs_dir = os.path.join(ws, "_runs")
        if os.path.isdir(runs_dir):
            logs = sorted(os.listdir(runs_dir))
            if logs:
                with open(os.path.join(runs_dir, logs[-1]), encoding="utf-8",
                          errors="replace") as f:
                    log = f.read()[-6000:]
        return {"name": name, "files": files, "log": log}

    def _pick_panel_model(router, code_cfg):
        m = code_cfg.get("model")
        if m and router and m in router.models:
            return m
        if router:
            for n in router.models:
                if "coder" in n.lower() or "code" in n.lower():
                    return n
            return router.active
        return None

    def _panel_reporter(log_path):
        async def report(msg):
            try:
                d = os.path.dirname(log_path)
                if d:
                    os.makedirs(d, exist_ok=True)
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(msg + "\n")
            except Exception:
                pass
        return report

    async def _panel_run_agent(agent, log_path):
        try:
            await agent.run()
        except Exception as e:
            try:
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(f"💥 写代码流程崩了：{type(e).__name__}: {e}\n")
            except Exception:
                pass

    # ------------------------------------------------------------ 静态页
    if os.path.isdir(STATIC_DIR):
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

        @app.get("/")
        async def index():
            return FileResponse(os.path.join(STATIC_DIR, "index.html"))

    return app
