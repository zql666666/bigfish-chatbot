"""
大肥鱼 入口。
职责：
  1. 读取 config.yaml
  2. 初始化 总线 / 模型路由 / 安全 / 调度 / 人设 / 记忆 / 工具
  3. 按配置加载平台适配器
  4. 注册插件
  5. 启动所有平台的长驻任务 -> 24h 待机
"""
import asyncio
import os
import sys
import yaml

# Windows 下 websockets 连关闭端口会有 Proactor 内部报错，切到 Selector 策略规避
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from core.bus import bus
from core.router import ModelRouter
from core.security import SecurityGuard
from core.scheduler import TaskScheduler
from core.persona import Persona
from core.memory import MemoryStore
from core.tools import build_registry
from core.media import MediaCache
from core.profiles import ProfileStore, PersonaResolver, apply_runtime_settings
from core.heat import HeatEngine
from core.delivery import Delivery
from core.proactive import ProactiveManager
from core.permissions import PermissionManager
from core.stickers import StickerLibrary
from core.auth import build_panel_auth

from platforms.qq import QQPlatform
from platforms.wechat import WeChatWorkPlatform
from platforms.bili import BilibiliPlatform
from platforms.douyin import DouyinPlatform
from platforms.telegram import TelegramPlatform

from plugins import chat as chat_plugin
from plugins import weather as weather_plugin
from plugins import active as active_plugin
from plugins import requests as requests_plugin


def load_config(path: str = "config.yaml") -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _build_seed_settings(config: dict) -> dict:
    """
    从 config.yaml 提取可作为面板热参数「首次默认值」的键值。

    只在 settings 表没有该键时写入（seed_settings 保证不覆盖已存的面板设置），
    这样 config.yaml 是「出厂默认」，面板改过的才是真持久化。
    """
    chat = config.get("chat", {}) or {}
    grp = chat.get("group", {}) or {}
    active = chat.get("active", {}) or {}
    delivery_cfg = chat.get("delivery", {}) or {}
    heat_cfg = chat.get("heat", {}) or {}
    perm_cfg = config.get("permissions", {}) or {}
    sticker_cfg = chat.get("stickers", {}) or {}
    code_cfg = config.get("code", {}) or {}
    return {
        "code.workspace_root": code_cfg.get("workspace_root", "data/workspaces"),
        "code.model": code_cfg.get("model", ""),
        "code.max_iterations": code_cfg.get("max_iterations", 14),
        "code.command_timeout": code_cfg.get("command_timeout", 120),
        "code.temperature": code_cfg.get("temperature", 0.2),
        "reply.default_probability": grp.get("random_reply_rate", 0.02),
        "reply.heat_bonus": grp.get("heat_bonus", 0.15),
        "reply.require_at": grp.get("require_at", False),
        "delivery.ack_rate": delivery_cfg.get("ack_rate", 0.22),
        "delivery.followup_rate": delivery_cfg.get("followup_rate", 0.10),
        "delivery.extra_split_rate": delivery_cfg.get("extra_split_rate", 0.35),
        "delivery.separator": delivery_cfg.get("separator", "---"),
        "delivery.min_part_len": delivery_cfg.get("min_part_len", 2),
        "proactive.enabled": active.get("enabled", False),
        "proactive.idle_minutes": active.get("idle_minutes", 180),
        "proactive.max_per_day": active.get("max_per_day", 6),
        "proactive.min_gap_minutes": active.get("min_gap_minutes", 90),
        "proactive.max_unanswered": active.get("max_unanswered", 3),
        "proactive.cooldown_minutes": active.get("cooldown_minutes", 360),
        "proactive.heat_threshold": active.get("heat_threshold", 0.05),
        "proactive.check_interval": active.get("check_interval", 60),
        "heat.half_life_minutes": heat_cfg.get("half_life_minutes", 30),
        "permissions.default": perm_cfg.get("default", "member"),
        "permissions.owners": perm_cfg.get("owners", []),
        "permissions.trusted_groups": perm_cfg.get("trusted_groups", []),
        "permissions.blocked_users": perm_cfg.get("blocked_users", []),
        "sticker.auto_save_rate": sticker_cfg.get("auto_save_rate", 0.35),
        "sticker.send_rate": sticker_cfg.get("send_rate", 0.12),
        "sticker.no_repeat_seconds": sticker_cfg.get("no_repeat_seconds", 300),
    }


def _start_web_panel(web_cfg: dict, ctx: dict) -> None:
    """
    在后台线程里跑 FastAPI 控制台。

    用线程而不是 asyncio task，是因为 uvicorn 会自己建事件循环，
    放后台线程最省事，也不会跟主循环抢同一个 loop。
    """
    import threading

    host = web_cfg.get("host", "127.0.0.1")
    port = int(web_cfg.get("port", 8899))
    open_browser = bool(web_cfg.get("open_browser", True))

    # 安全闸：面板一旦绑到非本机地址就必须有鉴权，否则整台机器的配置
    # （含模型 key、记忆、权限）会裸奔在公网
    auth = ctx.get("auth")
    _loopback = {"127.0.0.1", "localhost", "::1"}
    if host not in _loopback and not (auth and auth.enabled):
        print(f"[web] ⚠️ 面板绑定 {host}（非本机）却没开鉴权，已拒绝启动控制台。")
        print("[web]    请在 config.yaml 里设 web.auth.enabled: true 后再试。")
        return

    try:
        import uvicorn
        from web.panel import create_app
    except ImportError as e:
        print(f"[web] 缺少依赖（fastapi/uvicorn），控制台未启动: {e}")
        print("[web] 装一下：pip install fastapi uvicorn")
        return

    # 本机有 HTTP 代理，探测本机端口必须绕开，否则会被代理回 502
    os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
    os.environ.setdefault("no_proxy", "127.0.0.1,localhost")

    try:
        app = create_app(ctx)
    except Exception as e:
        print(f"[web] 控制台创建失败，未启动: {type(e).__name__}: {e}")
        return

    url = f"http://{'localhost' if host in ('0.0.0.0', '127.0.0.1') else host}:{port}"

    def _serve():
        # 先起服务器，等它真正监听上了再开浏览器
        try:
            uvicorn.run(app, host=host, port=port, log_level="warning",
                        access_log=False)
        except Exception as e:
            print(f"[web] 控制台异常退出: {type(e).__name__}: {e}")

    t = threading.Thread(target=_serve, daemon=True, name="bigfish-web")
    t.start()

    # 等服务器起来（最多 10 秒），再开浏览器
    def _wait_and_open():
        import time
        import urllib.request
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for _ in range(100):  # 最多等 10 秒
            time.sleep(0.1)
            if not t.is_alive():
                print("[web] 控制台启动失败，浏览器未打开")
                return
            try:
                with opener.open(url, timeout=1):
                    break
            except Exception:
                continue
        else:
            print(f"[web] 控制台启动超时，浏览器未打开（可手动访问 {url}）")
            return
        if open_browser:
            _open_browser(url)

    threading.Thread(target=_wait_and_open, daemon=True, name="bigfish-web-open").start()
    print(f"[web] 控制台已启动 -> {url}")
    if open_browser:
        print("[web] 启动后会自动打开浏览器（关掉请设 web.open_browser: false）")


def _open_browser(url: str) -> None:
    """用系统默认浏览器打开 URL。失败不影响主程序。"""
    try:
        import webbrowser
        webbrowser.open(url, new=2)
        print(f"[web] 已打开浏览器 -> {url}")
    except Exception as e:
        print(f"[web] 自动打开浏览器失败（手动访问 {url} 即可）: {e}")


async def main():
    config = load_config()

    security = SecurityGuard(config.get("security", {}))
    router = ModelRouter(config.get("models", {}))
    chat_cfg = config.get("chat", {}) or {}

    # ---------- 平台适配器 ----------
    platforms = {}
    p_cfg = config.get("platforms", {})
    media_cache = MediaCache()
    if p_cfg.get("qq", {}).get("enabled"):
        platforms["qq"] = QQPlatform(p_cfg["qq"], bus, security, media_cache=media_cache)
    if p_cfg.get("wechat_work", {}).get("enabled"):
        platforms["wechat_work"] = WeChatWorkPlatform(p_cfg["wechat_work"], bus, security)
    if p_cfg.get("bilibili", {}).get("enabled"):
        platforms["bilibili"] = BilibiliPlatform(p_cfg["bilibili"], bus, security)
    if p_cfg.get("douyin", {}).get("enabled"):
        platforms["douyin"] = DouyinPlatform(p_cfg["douyin"], bus, security)
    if p_cfg.get("telegram", {}).get("enabled"):
        platforms["telegram"] = TelegramPlatform(p_cfg["telegram"], bus, security)

    if not platforms:
        print("[!] 没有启用任何平台，请到 config.yaml 把对应 enabled 设为 true")

    # ---------- 人设 / 记忆 ----------
    persona = Persona(chat_cfg.get("persona", {}))
    memory = MemoryStore(chat_cfg.get("memory", {}))
    if memory.enabled:
        print(f"[memory] 记忆已启用 -> {memory.db_path}")

    # ---------- 角色卡（global / group / user 三级）----------
    profiles = ProfileStore(chat_cfg.get("profiles", {}))
    resolver = PersonaResolver(chat_cfg.get("persona", {}), profiles)
    print(f"[profiles] 角色卡存储 -> {profiles.db_path}（{len(profiles.list())} 张卡）")

    # ---------- 热度引擎 ----------
    heat = HeatEngine(chat_cfg.get("heat", {}))
    print(f"[heat] 热度引擎已启用（半衰期 {heat.half_life/60:.0f} 分钟）")

    # ---------- 拟人化投递 ----------
    delivery = Delivery(chat_cfg.get("delivery", {}))

    # ---------- 表情包库（自动收藏 + 标签 + 按情绪发）----------
    sticker_lib = StickerLibrary(chat_cfg.get("stickers", {}))
    print(f"[sticker] 表情包库已启用 -> {sticker_lib.db_path}"
          f"（{sticker_lib.stats()['stickers']} 张，自动收藏率 "
          f"{sticker_lib.auto_save_rate:.0%}）")

    # ---------- 主动发言管理器 ----------
    proactive = ProactiveManager(chat_cfg.get("active", {}))
    proactive.set_heat(heat)

    # ---------- 权限系统（不同用户不同权限）----------
    perm_cfg = dict(config.get("permissions", {}) or {})
    perm_cfg["_bot"] = config.get("bot", {}) or {}
    perm = PermissionManager(perm_cfg, profiles=profiles)
    print(f"[perm] 权限系统已启用：默认等级 {perm.default_level}，"
          f"主人 {perm.owners or '未设置'}")

    # ---------- 热参数持久化：让面板改过的设置重启也不丢 ----------
    # 1) 首次启动把 config.yaml 的值作为默认值写进 settings 表
    #    （已存在面板设置的不覆盖，保证面板改过的才是真持久化）
    profiles.seed_settings(_build_seed_settings(config))
    # 2) 把 DB 里持久化的设置套用到运行时对象，启动即生效、重启不回退
    apply_runtime_settings(profiles, proactive=proactive, delivery=delivery,
                          heat=heat, perm=perm, sticker_lib=sticker_lib)

    # ---- 模型选择持久化：把路由接到 settings 表，并读回上次激活的模型 ----
    router.store = profiles
    if router.load_active():
        print(f"[model] 已恢复上次激活模型 -> {router.active}")
    else:
        print(f"[model] 当前模型 -> {router.active}")

    # ---------- 工具（QQ 工具需要绑定已创建的 QQ 适配器）----------
    tools = build_registry(config, qq_platform=platforms.get("qq"), memory=memory,
                           vision_router=router)
    if tools.specs:
        print(f"[tools] 已加载 {len(tools.specs)} 个工具: "
              + ", ".join(s["name"] for s in tools.specs))

    # ---------- 插件 ----------
    await chat_plugin.register(bus, router, security, platforms, config,
                               persona=persona, memory=memory, tools=tools,
                               profiles=profiles, heat=heat, delivery=delivery,
                               proactive=proactive, resolver=resolver, perm=perm,
                               sticker_lib=sticker_lib)
    await chat_plugin.register_bili_relay(bus, platforms, config)
    await weather_plugin.register(bus, router, security, platforms, config)
    await active_plugin.register(bus, router, security, platforms, config,
                                  memory=memory, personas=resolver,
                                  profiles=profiles, proactive=proactive,
                                  delivery=delivery)

    # ---------- 好友/加群申请处理 ----------
    # 该模块会在 QQ 实例上挂 pending_requests 存储，并订阅 qq_request 事件。
    # 工具（qq_list/handle_*_request）通过 ctx.request_store 读写同一份数据。
    await requests_plugin.register(bus, platforms.get("qq"), config)

    # ---------- 定时任务 ----------
    sched = TaskScheduler(config.get("scheduler", {}), bus)
    if config.get("scheduler", {}).get("enabled"):
        sched.start()

        async def on_task(task):
            plat = platforms.get(task.get("platform"))
            if plat and task.get("target"):
                await plat.send_message(task["target"], task["message"])
        bus.subscribe("scheduled_task", on_task)

    # ---------- Web 管理面板 ----------
    web_cfg = config.get("web", {}) or {}
    if web_cfg.get("enabled", True):
        panel_auth = build_panel_auth(config)
        _start_web_panel(web_cfg, {
            "memory": memory, "profiles": profiles, "heat": heat,
            "proactive": proactive, "delivery": delivery, "perm": perm,
            "sticker_lib": sticker_lib,
            "router": router, "platforms": platforms, "config": config,
            "persona_resolver": resolver,
            "auth": panel_auth,
        })

    # ---------- 启动各平台长驻监听 ----------
    tasks = [asyncio.create_task(p.run()) for p in platforms.values()]

    print("🐟 大肥鱼已启动，24h 待机中（Ctrl+C 退出）...")
    try:
        await asyncio.gather(*tasks)
    finally:
        sched.shutdown()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n大肥鱼已停止。")
