"""
天气查询插件。

免费无 key 方案：wttr.in（`https://wttr.in/北京?format=j1`）
走本机代理可访问；不可用时降级为「查不出来」而不是抛错。

触发方式：
  · 群里直接说「天气 北京」「北京天气」→ 自动回复
  · 私聊发「/weather 北京」→ 只给自己发
"""
import re

CITY_RE = re.compile(r"(?:天气|weather)\s*([一-龥A-Za-z]{2,12})", re.I)


def _fetch_weather(city: str) -> str:
    import requests
    r = requests.get(
        f"https://wttr.in/{city}",
        params={"format": "j1"},
        headers={"User-Agent": "curl/8.0"},
        timeout=20,
    )
    r.raise_for_status()
    data = r.json()
    cur = data["current_condition"][0]
    area = (data.get("nearest_area") or [{}])[0]
    name = (area.get("areaName") or [{}])[0].get("value", city)
    desc = (cur.get("lang_zh") or cur.get("weatherDesc") or [{"value": "?"}])[0]["value"]
    temp = cur.get("temp_C", "?")
    feels = cur.get("FeelsLikeC", "?")
    hum = cur.get("humidity", "?")
    wind = cur.get("windspeedKmph", "?")
    return f"🌤 {name}：{desc}，{temp}℃（体感 {feels}℃），湿度 {hum}%，风速 {wind}km/h"


async def register(bus, router, security, platforms, config):
    """注册天气查询。走 chat_message 事件，但只处理含"天气"的短消息。"""
    import asyncio

    async def on_message(msg):
        text = (msg.get("text") or "").strip()
        if not text or len(text) > 40:
            return
        m = CITY_RE.search(text)
        if not m:
            return
        city = m.group(1)
        plat = platforms.get(msg["platform"])
        if not plat:
            return
        try:
            result = await asyncio.to_thread(_fetch_weather, city)
        except Exception as e:
            result = f"天气接口挂了，查不到{city}（{type(e).__name__}）"
        await plat.send_message(msg["target"], result)

    bus.subscribe("chat_message", on_message)
