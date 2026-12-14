"""
大肥鱼的"手脚"：工具（Tools / Function Calling）。

模型本身只会说话，联网、查网页、操作 QQ 都得靠工具。
本模块把工具定义成 OpenAI function schema 交给模型，模型返回 tool_calls，
由 chat 插件执行后把结果回灌，模型据此生成最终回复。

内置三组：
  1. web.search / web.fetch  —— 联网：搜新闻、查资料、读网页正文
  2. qq.*                   —— QQ 原生功能：查群成员、禁言、踢人、撤回、发群公告...
  3. memory.remember/recall —— 长期记忆

所有网络请求都走 requests（自动继承本机代理环境变量）。
"""
import asyncio
import json
import os
import re
import time
from typing import Any, Callable, Dict, List, Optional
from uuid import uuid4

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")


# ====================================================================== 联网
def _search_bing(query: str, count: int = 5) -> List[Dict[str, str]]:
    """Bing 网页搜索（走代理可用），解析 li.b_algo 结果。"""
    import requests
    from bs4 import BeautifulSoup

    r = requests.get(
        "https://www.bing.com/search",
        params={"q": query, "setlang": "zh-CN"},
        headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
        timeout=20,
    )
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "lxml")
    results = []
    for item in soup.select("li.b_algo")[: count * 2]:
        a = item.select_one("h2 a")
        if not a:
            continue
        title = a.get_text(strip=True)
        url = a.get("href", "")
        # Bing 会把结果包在 /ck/a? 里，尝试还原真实链接
        m = re.search(r"[?&]u=a1([A-Za-z0-9_\-]+)", url)
        if m:
            import base64
            import urllib.parse
            try:
                raw = m.group(1)
                raw += "=" * (-len(raw) % 4)
                url = base64.urlsafe_b64decode(raw).decode("utf-8", "ignore")
            except Exception:
                pass
        cap = item.select_one(".b_caption p")
        snippet = cap.get_text(strip=True) if cap else ""
        if url.startswith("http"):
            results.append({"title": title, "url": url, "snippet": snippet})
        if len(results) >= count:
            break
    return results


def _fetch_page(url: str, max_chars: int = 4000) -> Dict[str, Any]:
    """抓取网页并抽取正文（去脚本样式，压缩空白）。"""
    import requests
    from bs4 import BeautifulSoup

    r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"}, timeout=20)
    r.raise_for_status()
    if r.encoding in (None, "ISO-8859-1"):
        r.encoding = r.apparent_encoding
    soup = BeautifulSoup(r.text, "lxml")
    title = ""
    if soup.title and soup.title.string:
        title = soup.title.string.strip()
    for tag in soup(["script", "style", "noscript", "nav", "footer", "header", "aside", "form", "iframe"]):
        tag.decompose()
    # 优先取 article/main 正文容器
    node = None
    for sel in ("article", "main", "#content", ".article-content", ".post-content", "#main-content"):
        node = soup.select_one(sel)
        if node:
            break
    if not node:
        node = soup.body or soup
    text = " ".join(node.get_text(" ", strip=True).split())
    truncated = len(text) > max_chars
    return {
        "url": url,
        "title": title,
        "content": text[:max_chars],
        "truncated": truncated,
        "total_chars": len(text),
    }


# ====================================================================== QQ 功能
def _fmt_group_info(data: Any) -> str:
    """
    把 OneBot 的群信息转成**人类可读**的中文。

    为什么要转：OneBot 返回的是 `{"group_id":123,"group_name":"xx",
    "member_count":3,"max_member_count":200,...}` 这种原始字段，
    模型看到很难直接回答"群里有多少人"，容易答错或答不出来。
    转成中文后模型一眼就能读懂。
    """
    if not isinstance(data, dict):
        return f"群信息：{data}"
    name = data.get("group_name") or "（未命名）"
    gid = data.get("group_id", "?")
    members = data.get("member_count")
    maximum = data.get("max_member_count")
    remark = data.get("group_remark") or ""
    shut = data.get("group_all_shut")

    lines = [f"群名：{name}", f"群号：{gid}"]
    if members is not None:
        cnt = f"{members} 人"
        if maximum:
            cnt += f"（上限 {maximum} 人）"
        lines.append(f"群人数：{cnt}")
    if remark:
        lines.append(f"群备注：{remark}")
    if shut:
        lines.append("当前开启了全员禁言")
    if data.get("group_create_time"):
        import datetime
        try:
            ts = datetime.datetime.fromtimestamp(data["group_create_time"])
            lines.append(f"建群时间：{ts.strftime('%Y-%m-%d')}")
        except Exception:
            pass
    return "\n".join(lines)


def _fmt_member_info(data: Any, user_id: Any = "") -> str:
    """群成员资料转成可读中文。"""
    if not isinstance(data, dict):
        return f"成员资料：{data}"
    role_cn = {"owner": "群主", "admin": "管理员", "member": "普通成员"}
    name = (data.get("card") or data.get("nickname")
            or data.get("group_name") or str(user_id or "?"))
    lines = [
        f"昵称：{name}",
        f"QQ号：{data.get('user_id', user_id or '?')}",
        f"身份：{role_cn.get(data.get('role'), data.get('role') or '未知')}",
    ]
    if data.get("sex"):
        lines.append(f"性别：{data.get('sex')}")
    if data.get("age"):
        lines.append(f"年龄：{data.get('age')}")
    if data.get("join_time"):
        import datetime
        try:
            ts = datetime.datetime.fromtimestamp(data["join_time"])
            lines.append(f"入群时间：{ts.strftime('%Y-%m-%d')}")
        except Exception:
            pass
    if data.get("last_sent_time"):
        import datetime
        try:
            ts = datetime.datetime.fromtimestamp(data["last_sent_time"])
            lines.append(f"最后发言：{ts.strftime('%Y-%m-%d %H:%M')}")
        except Exception:
            pass
    titles = data.get("titles") or []
    if titles:
        lines.append(f"称号：{'、'.join(str(t) for t in titles)}")
    if data.get("level"):
        lines.append(f"等级：{data.get('level')}")
    return "\n".join(lines)


def _fmt_group_list(data: Any) -> str:
    """群列表转成可读中文。"""
    groups = data or []
    if not groups:
        return "当前没有加入任何群。"
    lines = [f"共加入了 {len(groups)} 个群："]
    for g in groups:
        if not isinstance(g, dict):
            lines.append(f"- {g}")
            continue
        name = g.get("group_name") or "（未命名）"
        gid = g.get("group_id", "?")
        cnt = g.get("member_count")
        cnt_s = f"{cnt} 人" if cnt is not None else "人数未知"
        lines.append(f"- {name}（群号 {gid}，{cnt_s}）")
    return "\n".join(lines)


def _fmt_stranger(data: Any, user_id: Any = "") -> str:
    """陌生人/任意 QQ 资料转成可读中文。"""
    if not isinstance(data, dict):
        return f"资料：{data}"
    name = data.get("nickname") or str(user_id or "?")
    lines = [f"QQ：{data.get('user_id', user_id or '?')}", f"昵称：{name}"]
    if data.get("sex"):
        lines.append(f"性别：{data.get('sex')}")
    if data.get("age"):
        lines.append(f"年龄：{data.get('age')}")
    if data.get("level"):
        lines.append(f"等级：{data.get('level')}")
    if data.get("sign"):
        lines.append(f"签名：{data.get('sign')}")
    if data.get("qid"):
        lines.append(f"QID：{data.get('qid')}")
    if data.get("login_days") is not None:
        lines.append(f"登录天数：{data.get('login_days')}")
    return "\n".join(lines)


def _fmt_honor(data: Any) -> str:
    """群荣誉信息（龙王、活跃分子、魅力之星等）转成可读中文。"""
    if not isinstance(data, dict):
        return f"荣誉信息：{data}"

    def _one(item):
        if not isinstance(item, dict):
            return "?"
        nm = item.get("nickname") or item.get("user_id") or "?"
        dc = item.get("day_count") or item.get("count") or ""
        return f"{nm}（{dc} 天）" if dc else str(nm)

    lines = [f"群 {data.get('group_id', '?')} 荣誉信息："]
    cur = data.get("current_talkative")
    if cur:
        lines.append(f"当前龙王（连续发言最长）：{_one(cur)}")
    for key, label in (
        ("talkative_list", "龙王历史"),
        ("performer_list", "群聊之火"),
        ("legend_list", "荣誉龙王"),
        ("active_list", "活跃分子"),
        ("emotion_list", "情绪达人"),
        ("show_list", "群聊之最"),
    ):
        lst = data.get(key) or []
        if lst:
            names = "、".join(_one(x) for x in lst[:5])
            lines.append(f"{label}：{names}")
    if len(lines) == 1:
        return f"群 {data.get('group_id', '?')} 暂时没有荣誉数据。"
    return "\n".join(lines)


def _fmt_group_files(data: Any) -> str:
    """群文件根目录转成可读中文。"""
    if not isinstance(data, dict):
        return f"群文件：{data}"
    files = data.get("files") or []
    folders = data.get("folders") or []
    if not files and not folders:
        return "群文件是空的。"
    lines = [f"群文件（{len(files)} 个文件、{len(folders)} 个文件夹）："]
    for f in folders[:20]:
        lines.append(f"[文件夹] {f.get('folder_name', '?')} (id={f.get('folder_id', '')})")
    for f in files[:20]:
        size = f.get("file_size") or 0
        try:
            size_s = f"{int(size)/1024:.1f} KB" if int(size) < 1024 * 1024 else f"{int(size)/1048576:.1f} MB"
        except (TypeError, ValueError):
            size_s = str(size)
        lines.append(f"[文件] {f.get('file_name', '?')} ({size_s}, id={f.get('file_id', '')})")
    return "\n".join(lines)


# 权限分级：
#   safe    —— 谁都能用（查信息、读群）
#   member  —— 需群成员身份
#   admin   —— 需管理员（禁言/踢人/改公告）
QQ_TOOL_SPECS = [
    {
        "name": "qq_get_login_info",
        "description": "获取当前登录的 QQ 机器人信息（QQ号、昵称）。",
        "parameters": {"type": "object", "properties": {}},
        "level": "safe",
    },
    {
        "name": "qq_get_friend_list",
        "description": "获取机器人的好友列表。",
        "parameters": {"type": "object", "properties": {}},
        "level": "safe",
    },
    {
        "name": "qq_get_group_list",
        "description": "获取机器人已加入的群列表（群号、群名、成员数）。",
        "parameters": {"type": "object", "properties": {}},
        "level": "safe",
    },
    {
        "name": "qq_get_group_info",
        "description": "获取指定群的信息：群名、成员数、创建时间等。",
        "parameters": {
            "type": "object",
            "properties": {"group_id": {"type": "string", "description": "群号"}},
            "required": ["group_id"],
        },
        "level": "safe",
    },
    {
        "name": "qq_get_group_member_info",
        "description": "查询群成员的资料：昵称、群名片、角色(owner/admin/member)、入群时间、称号。",
        "parameters": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
                "user_id": {"type": "string", "description": "要查询的 QQ 号"},
            },
            "required": ["group_id", "user_id"],
        },
        "level": "safe",
    },
    {
        "name": "qq_get_group_member_list",
        "description": "获取群成员列表（含昵称、群名片、角色）。群很大时只返回前若干名。",
        "parameters": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
                "limit": {"type": "integer", "description": "最多返回多少人，默认 50"},
            },
            "required": ["group_id"],
        },
        "level": "member",
    },
    {
        "name": "qq_get_group_info_by_id",
        "description": "通过群号快速查群名，用于识别群号对应的群。",
        "parameters": {
            "type": "object",
            "properties": {"group_id": {"type": "string", "description": "群号"}},
            "required": ["group_id"],
        },
        "level": "safe",
    },
    {
        "name": "qq_ban_member",
        "description": "禁言群成员。duration 单位为秒，最大 30 天(2592000)；传 0 表示解除禁言。需要管理员权限。",
        "parameters": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
                "user_id": {"type": "string", "description": "要禁言的 QQ 号"},
                "duration": {"type": "integer", "description": "禁言时长（秒），0=解除"},
            },
            "required": ["group_id", "user_id", "duration"],
        },
        "level": "admin",
    },
    {
        "name": "qq_kick_member",
        "description": "把群成员踢出群（reject_add_request=false 表示永久踢）。需要管理员权限。",
        "parameters": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
                "user_id": {"type": "string", "description": "要踢的 QQ 号"},
                "reject_add_request": {"type": "boolean", "description": "true=拉黑不再允许加群"},
            },
            "required": ["group_id", "user_id"],
        },
        "level": "admin",
    },
    {
        "name": "qq_set_group_card",
        "description": "修改群成员的群名片。需要管理员权限。",
        "parameters": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
                "user_id": {"type": "string", "description": "QQ 号"},
                "card": {"type": "string", "description": "新的群名片"},
            },
            "required": ["group_id", "user_id", "card"],
        },
        "level": "admin",
    },
    {
        "name": "qq_set_group_notice",
        "description": "发布/更新群公告。需要管理员权限。",
        "parameters": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
                "notice": {"type": "string", "description": "公告内容"},
            },
            "required": ["group_id", "notice"],
        },
        "level": "admin",
    },
    {
        "name": "qq_delete_msg",
        "description": "撤回一条自己发送过的消息（按 message_id）。",
        "parameters": {
            "type": "object",
            "properties": {"message_id": {"type": "string", "description": "消息 ID"}},
            "required": ["message_id"],
        },
        "level": "safe",
    },
    {
        "name": "qq_get_group_msg_history",
        "description": "读取群最近的聊天记录。想知道群里刚刚在聊什么、某人在说什么时用它。",
        "parameters": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
                "count": {"type": "integer", "description": "取最近多少条，默认 20"},
            },
            "required": ["group_id"],
        },
        "level": "member",
    },
    {
        "name": "qq_send_image",
        "description": "给用户发一张图片（可以是你刚下载的、或者一个公网图片 URL）。想让对方看到图时用。",
        "parameters": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "目标：group:群号 或 private:QQ号。不填则回当前会话"},
                "url": {"type": "string", "description": "公网图片 URL"},
                "path": {"type": "string", "description": "本地图片路径（比 url 优先）"},
            },
        },
        "level": "safe",
    },
    {
        "name": "qq_send_group_msg",
        "description": "在群里发一条消息（可 @ 某人）。想在群里单独说一句话时用。",
        "parameters": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
                "content": {"type": "string", "description": "消息内容"},
                "at_qq": {"type": "string", "description": "要 @ 的 QQ 号，可选"},
            },
            "required": ["group_id", "content"],
        },
        "level": "safe",
    },
    {
        "name": "qq_set_group_whole_ban",
        "description": "全员禁言/解除全员禁言。需要管理员权限。",
        "parameters": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
                "enable": {"type": "boolean", "description": "true=全员禁言 false=解除"},
            },
            "required": ["group_id", "enable"],
        },
        "level": "admin",
    },
    # ================================================================= 互动类
    {
        "name": "qq_send_like",
        "description": "给某个好友点赞（QQ 名片赞）。只能给好友点，且 QQ 有频率上限（每天每好友几次），times 建议 1~10。",
        "parameters": {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "要点赞的 QQ 号（必须是好友）"},
                "times": {"type": "integer", "description": "点赞次数，1~10，默认 1"},
            },
            "required": ["user_id"],
        },
        "level": "safe",
    },
    {
        "name": "qq_poke",
        "description": "戳一戳某人。群里戳就传 group_id；不传 group_id 则尝试私聊戳（好友）。",
        "parameters": {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "要戳的 QQ 号"},
                "group_id": {"type": "string", "description": "群号，不填则为私聊戳"},
            },
            "required": ["user_id"],
        },
        "level": "safe",
    },
    {
        "name": "qq_set_msg_emoji_like",
        "description": "给某条消息加/取消一个表情回应（如 👍）。需要 message_id 和 emoji_id（QQ 表情 id，如 1=👍 2=❤️ 等）。",
        "parameters": {
            "type": "object",
            "properties": {
                "message_id": {"type": "string", "description": "消息 ID"},
                "emoji_id": {"type": "string", "description": "QQ 表情 id，如 1=👍"},
                "set": {"type": "boolean", "description": "true=添加 false=取消，默认 true"},
            },
            "required": ["message_id", "emoji_id"],
        },
        "level": "safe",
    },
    # ========================================================= 群管理扩展
    {
        "name": "qq_set_group_name",
        "description": "修改群名称。需要管理员权限。",
        "parameters": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
                "group_name": {"type": "string", "description": "新的群名"},
            },
            "required": ["group_id", "group_name"],
        },
        "level": "admin",
    },
    {
        "name": "qq_set_group_admin",
        "description": "设置/取消某人的群管理员。需要群主权限。",
        "parameters": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
                "user_id": {"type": "string", "description": "目标 QQ 号"},
                "enable": {"type": "boolean", "description": "true=设为管理员 false=取消"},
            },
            "required": ["group_id", "user_id", "enable"],
        },
        "level": "admin",
    },
    {
        "name": "qq_set_group_special_title",
        "description": "给群成员设置专属头衔（类似「称号」）。需要管理员权限。",
        "parameters": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
                "user_id": {"type": "string", "description": "目标 QQ 号"},
                "special_title": {"type": "string", "description": "头衔内容，留空则清除"},
            },
            "required": ["group_id", "user_id"],
        },
        "level": "admin",
    },
    {
        "name": "qq_set_group_leave",
        "description": "让机器人退出某个群（解散不了的，只能退）。需要主人权限，慎用。",
        "parameters": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
            },
            "required": ["group_id"],
        },
        "level": "owner",
    },
    {
        "name": "qq_set_essence_msg",
        "description": "把一条消息设为群精华消息。需要管理员权限。",
        "parameters": {
            "type": "object",
            "properties": {
                "message_id": {"type": "string", "description": "消息 ID"},
            },
            "required": ["message_id"],
        },
        "level": "admin",
    },
    {
        "name": "qq_get_essence_msg_list",
        "description": "获取群的精华消息列表。",
        "parameters": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
            },
            "required": ["group_id"],
        },
        "level": "safe",
    },
    {
        "name": "qq_get_group_honor_info",
        "description": "获取群荣誉信息（龙王、活跃分子、魅力之星等）。type 可选：talkative(龙王)/performer(龙王历史)/legend(荣誉龙王)/active(活跃)/emotion(情绪)/show(群聊之火)。不填则取全部。",
        "parameters": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
                "type": {"type": "string", "description": "荣誉类型，不填取全部"},
            },
            "required": ["group_id"],
        },
        "level": "safe",
    },
    {
        "name": "qq_get_group_root_files",
        "description": "列出群文件根目录的文件/文件夹。",
        "parameters": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
            },
            "required": ["group_id"],
        },
        "level": "member",
    },
    {
        "name": "qq_upload_group_file",
        "description": "上传一个文件到群文件。file 为本地路径或公网 URL，name 为显示名。需要管理员权限。",
        "parameters": {
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "群号"},
                "file": {"type": "string", "description": "本地路径或公网 URL"},
                "name": {"type": "string", "description": "文件显示名"},
                "folder_id": {"type": "string", "description": "目标文件夹 id，留空为根目录"},
            },
            "required": ["group_id", "file", "name"],
        },
        "level": "admin",
    },
    # ====================================================== 好友/资料/文件
    {
        "name": "qq_delete_friend",
        "description": "删除一个好友。需要主人权限，慎用。",
        "parameters": {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "要删除的好友 QQ 号"},
            },
            "required": ["user_id"],
        },
        "level": "owner",
    },
    {
        "name": "qq_set_friend_remark",
        "description": "给好友设置备注名。",
        "parameters": {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "好友 QQ 号"},
                "remark": {"type": "string", "description": "备注名"},
            },
            "required": ["user_id", "remark"],
        },
        "level": "safe",
    },
    {
        "name": "qq_get_stranger_info",
        "description": "查看任意 QQ 号的基础资料（昵称、性别、年龄、签名等）。对方不必是好友。",
        "parameters": {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "要查询的 QQ 号"},
            },
            "required": ["user_id"],
        },
        "level": "safe",
    },
    {
        "name": "qq_set_qq_profile",
        "description": "修改机器人自己的 QQ 资料（昵称/个性签名/性别）。需要主人权限，参数都可空，只改传了的。",
        "parameters": {
            "type": "object",
            "properties": {
                "nickname": {"type": "string", "description": "新昵称"},
                "personal_note": {"type": "string", "description": "个性签名/简介"},
                "sex": {"type": "string", "description": "性别：male / female / unknown"},
            },
        },
        "level": "owner",
    },
    {
        "name": "qq_set_self_longnick",
        "description": "修改机器人自己的 QQ 签名（长昵称）。需要主人权限。",
        "parameters": {
            "type": "object",
            "properties": {
                "long_nick": {"type": "string", "description": "新的签名内容"},
            },
            "required": ["long_nick"],
        },
        "level": "owner",
    },
    {
        "name": "qq_mark_msg_as_read",
        "description": "把某条消息标记为已读。",
        "parameters": {
            "type": "object",
            "properties": {
                "message_id": {"type": "string", "description": "消息 ID"},
            },
            "required": ["message_id"],
        },
        "level": "safe",
    },
    {
        "name": "qq_ocr_image",
        "description": "识别一张图片里的文字（OCR）。image 为本地路径或公网 URL。",
        "parameters": {
            "type": "object",
            "properties": {
                "image": {"type": "string", "description": "本地路径或公网图片 URL"},
            },
            "required": ["image"],
        },
        "level": "safe",
    },
    {
        "name": "qq_upload_private_file",
        "description": "给某个好友/私聊发送一个文件。file 为本地路径或公网 URL，name 为显示名。",
        "parameters": {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "目标 QQ 号"},
                "file": {"type": "string", "description": "本地路径或公网 URL"},
                "name": {"type": "string", "description": "文件显示名"},
            },
            "required": ["user_id", "file", "name"],
        },
        "level": "safe",
    },
    # ====================================================== 好友/加群申请处理
    {
        "name": "qq_list_pending_requests",
        "description": "列出当前待处理的好友申请和加群/入群邀请（含 flag、申请人 QQ、留言）。",
        "parameters": {"type": "object", "properties": {}},
        "level": "safe",
    },
    {
        "name": "qq_handle_friend_request",
        "description": "处理一条好友申请：同意或拒绝。flag 来自 qq_list_pending_requests。需要主人权限。",
        "parameters": {
            "type": "object",
            "properties": {
                "flag": {"type": "string", "description": "申请标识（来自列表）"},
                "approve": {"type": "boolean", "description": "true=同意 false=拒绝"},
                "remark": {"type": "string", "description": "同意后的好友备注，可选"},
            },
            "required": ["flag", "approve"],
        },
        "level": "owner",
    },
    {
        "name": "qq_handle_group_request",
        "description": "处理一条加群申请或入群邀请：同意或拒绝。flag 来自 qq_list_pending_requests。需要主人权限。",
        "parameters": {
            "type": "object",
            "properties": {
                "flag": {"type": "string", "description": "申请标识（来自列表）"},
                "approve": {"type": "boolean", "description": "true=同意 false=拒绝"},
                "reason": {"type": "string", "description": "拒绝理由，可选"},
            },
            "required": ["flag", "approve"],
        },
        "level": "owner",
    },
]


# ====================================================================== 工具注册
class ToolRegistry:
    """工具注册表：定义 schema + 执行器。"""

    def __init__(self) -> None:
        self.specs: List[Dict[str, Any]] = []
        self.handlers: Dict[str, Callable] = {}
        self.levels: Dict[str, str] = {}

    def add(self, spec: Dict[str, Any], handler: Callable) -> None:
        self.specs.append(spec)
        self.handlers[spec["name"]] = handler
        self.levels[spec["name"]] = spec.get("level", "safe")

    def add_tools(self, specs: List[Dict[str, Any]], handler_factory: Callable) -> None:
        """批量添加同族工具，handler_factory(spec) 返回 async 执行器。"""
        for spec in specs:
            self.add(spec, handler_factory(spec))

    def openai_schema(self, names: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """转成 OpenAI tools 参数格式。"""
        out = []
        for s in self.specs:
            if names and s["name"] not in names:
                continue
            out.append({
                "type": "function",
                "function": {
                    "name": s["name"],
                    "description": s["description"],
                    "parameters": s.get("parameters", {"type": "object", "properties": {}}),
                },
            })
        return out

    def has(self, name: str) -> bool:
        return name in self.handlers

    def level(self, name: str) -> str:
        """工具权限等级: safe / admin / owner"""
        return self.levels.get(name, "safe")

    async def check_permission(self, name: str, ctx: Dict[str, Any]) -> tuple:
        """
        校验调用者是否有权使用该工具。
        返回 (allowed: bool, reason: str)

        规则（由低到高）：
          safe   —— 任何人都能用
          member —— 需要 member 及以上（由 PermissionManager 判定）
          admin  —— 需要 admin 及以上
          owner  —— 需要 owner

        如果 ctx 带了 perm（PermissionManager），就走统一的权限服务；
        否则退回旧的"主人直通 + QQ 群角色"逻辑（保持向后兼容）。
        """
        lvl = self.level(name)
        if lvl == "safe":
            return True, ""

        perm = ctx.get("perm")
        if perm is not None:
            user_level = ctx.get("user_level")
            if user_level is None:
                user_level = await perm.resolve(
                    str(ctx.get("owner", "") or ""),
                    str(ctx.get("group_id", "") or ""),
                    ctx.get("qq_platform"),
                )
                ctx["user_level"] = user_level
            if perm.can_use_tool(user_level, lvl):
                return True, ""
            need = perm.require_level(lvl)
            return False, (f"这个操作需要 {need} 及以上权限，"
                           f"你当前是 {user_level}")

        # ---- 旧逻辑（无 PermissionManager 时）----
        owner_id = str(ctx.get("owner_id", "") or "")
        user = str(ctx.get("owner", "") or "")

        if lvl == "owner":
            if owner_id and user == owner_id:
                return True, ""
            return False, "这个操作只有主人能用"

        # admin：主人直通；否则查 QQ 群角色
        if owner_id and user == owner_id:
            return True, ""
        qq = ctx.get("qq_platform")
        group_id = ctx.get("group_id")
        if not qq or not group_id:
            return False, "这个操作只能在群里由管理员执行"
        try:
            info = await qq.call_api("get_group_member_info", {
                "group_id": int(group_id),
                "user_id": int(user),
                "no_cache": True,
            })
        except Exception as e:
            return False, f"没法确认你的管理员身份（{e}）"
        role = (info or {}).get("role")
        if role in ("owner", "admin"):
            return True, ""
        return False, "这个操作需要群主或管理员权限"

    async def execute(self, name: str, args: Dict[str, Any], ctx: Dict[str, Any]) -> str:
        """执行工具，返回给模型的文本结果（出错也返回文本，让模型能自我修正）。"""
        handler = self.handlers.get(name)
        if not handler:
            return f"[工具错误] 不存在名为 {name} 的工具。可用工具：{', '.join(self.handlers)}"
        # 权限校验：管理类操作必须确认调用者是管理员
        allowed, reason = await self.check_permission(name, ctx)
        if not allowed:
            return f"[权限不足] {reason}，所以这个操作我没执行。"
        try:
            result = await handler(args, ctx)
            if isinstance(result, (dict, list)):
                return json.dumps(result, ensure_ascii=False, default=str)
            return str(result)
        except Exception as e:
            return f"[工具执行失败] {type(e).__name__}: {e}"


# ====================================================================== 工厂
def build_registry(config: dict, qq_platform=None, memory=None, logger=print,
                   vision_router=None) -> ToolRegistry:
    """根据配置装配工具注册表。"""
    reg = ToolRegistry()
    tools_cfg = (config or {}).get("tools", {}) or {}
    web_on = tools_cfg.get("web", True)
    qq_on = tools_cfg.get("qq", True)

    # ---------------- 联网 ----------------
    if web_on:
        search_limit = int(tools_cfg.get("search_result_limit", 5))
        fetch_chars = int(tools_cfg.get("fetch_max_chars", 4000))

        async def web_search(args, ctx):
            q = (args.get("query") or args.get("keyword") or "").strip()
            if not q:
                return "[搜索失败] 缺少 query 参数"
            logger(f"[tool] web_search: {q}")
            items = await asyncio.to_thread(_search_bing, q, search_limit)
            if not items:
                return f"[搜索] 「{q}」没有找到结果，可能是网络受限或关键词太冷门。"
            lines = [f"「{q}」的搜索结果（{len(items)} 条）："]
            for i, it in enumerate(items, 1):
                lines.append(f"{i}. {it['title']}\n   {it['url']}\n   {it['snippet'][:200]}")
            return "\n".join(lines)

        async def web_fetch(args, ctx):
            url = (args.get("url") or "").strip()
            if not url.startswith(("http://", "https://")):
                return "[抓取失败] url 必须以 http:// 或 https:// 开头"
            logger(f"[tool] web_fetch: {url}")
            data = await asyncio.to_thread(_fetch_page, url, fetch_chars)
            tip = "（内容较长，已截断）" if data["truncated"] else ""
            return (f"标题：{data['title']}\n来源：{url}\n\n"
                    f"正文{tip}：\n{data['content']}")

        reg.add({
            "name": "web.search",
            "description": "联网搜索。查新闻、查资料、查实时信息时必须先搜，不要凭记忆编造。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词，用中文自然语言描述"},
                },
                "required": ["query"],
            },
        }, web_search)

        reg.add({
            "name": "web.fetch",
            "description": "抓取指定网页的正文内容。搜索拿到链接后，用它读全文。",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "要抓取的网页 URL"},
                },
                "required": ["url"],
            },
        }, web_fetch)

    # ---------------- 看图（多模态） ----------------
    # 说明：正常情况下图片已经通过多模态直接喂给模型了，不需要再调工具。
    # 这个工具只在「模型本身看不到图但我们需要单独描述」的场景有意义，
    # 默认关闭，避免模型对着已经看过的图再调一次（浪费轮次）。
    if tools_cfg.get("vision_tool", False) and vision_router is not None:
        async def vision_look(args, ctx):
            """
            看一张图。ctx 里的 media 是当前消息带过来的图片/表情包
            （已下载到本地并转成 base64）。
            """
            media = ctx.get("media") or []
            if not media:
                return "[看图失败] 这条消息里没有图片，别瞎猜，直接问对方要图。"
            idx = int(args.get("index", 1)) - 1
            if idx < 0 or idx >= len(media):
                return f"[看图失败] 只有 {len(media)} 张图，请用 index 1~{len(media)}"
            m = media[idx]
            kind = m.get("kind_label", "图片")
            question = (args.get("question") or "描述一下这张图的内容").strip()
            try:
                from core.media import build_vision_content
                content = build_vision_content(question, [m], max_images=1)
                desc = await vision_router.chat_vision(content, temperature=0.3, max_tokens=400)
            except Exception as e:
                return f"[看图失败] {type(e).__name__}: {e}"
            return f"[{kind}] {desc}"

        reg.add({
            "name": "vision.look",
            "description": "看图片内容。可以描述图片、读图里的文字、识别表情包含义。",
            "parameters": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer", "description": "第几张图，从 1 开始，默认 1"},
                    "question": {"type": "string", "description": "想问什么，如「图里写了什么」"},
                },
            },
        }, vision_look)

    # ---------------- QQ 功能 ----------------
    if qq_on and qq_platform is not None:
        def make_qq_handler(spec):
            name = spec["name"]

            def _resolve_group(args, ctx):
                """
                解析要操作的群号。

                模型经常会**瞎编群号**（比如把 123456789 当真），
                或者干脆不传。两种情况都回退到「当前所在群的群号」——
                它问的是"这个群"，那答案就是这个群。
                """
                g = args.get("group_id")
                try:
                    gid = int(str(g).strip()) if g is not None and str(g).strip() else 0
                except (TypeError, ValueError):
                    gid = 0
                cur = ctx.get("group_id")
                try:
                    cur = int(str(cur).strip()) if cur else 0
                except (TypeError, ValueError):
                    cur = 0
                # 模型没给、给了 0、或者给的是个不存在的群 -> 用当前群
                if gid <= 0:
                    return cur, True
                if cur and gid != cur:
                    # 模型给的和当前群不一致：大概率是幻觉，用当前群
                    return cur, True
                return gid, False

            async def handler(args, ctx):
                g, _fell_back = _resolve_group(args, ctx)
                u = args.get("user_id")
                logger(f"[tool] {name}: {args}")
                if name == "qq_get_login_info":
                    return await qq_platform.call_api("get_login_info", {})
                if name == "qq_get_friend_list":
                    data = await qq_platform.call_api("get_friend_list", {})
                    lst = data or []
                    return f"好友列表（共{len(lst)}人）：" + "、".join(
                        f"{f.get('nickname')}({f.get('user_id')})" for f in lst[:60]
                    )
                if name == "qq_get_group_list":
                    data = await qq_platform.call_api("get_group_list", {})
                    return _fmt_group_list(data)
                if name == "qq_get_group_info":
                    data = await qq_platform.call_api("get_group_info", {"group_id": int(g)})
                    if not data:
                        return (f"没查到群 {g} 的信息。可能群号不对，"
                                f"或者你不是这个群的成员。")
                    return _fmt_group_info(data)
                if name == "qq_get_group_info_by_id":
                    data = await qq_platform.call_api("get_group_info", {"group_id": int(g)})
                    if not data:
                        return f"没查到群 {g} 的信息，群号可能不对。"
                    return _fmt_group_info(data)
                if name == "qq_get_group_member_info":
                    data = await qq_platform.call_api(
                        "get_group_member_info",
                        {"group_id": int(g), "user_id": int(u), "no_cache": True},
                    )
                    return _fmt_member_info(data, u)
                if name == "qq_get_group_member_list":
                    limit = int(args.get("limit", 50))
                    data = await qq_platform.call_api("get_group_member_list", {"group_id": int(g)})
                    lst = data or []
                    role_cn = {"owner": "群主", "admin": "管理员", "member": "成员"}
                    lines = [f"群 {g} 共 {len(lst)} 名成员"
                             + (f"（列出前 {min(limit, len(lst))} 名）" if len(lst) > limit else "：")]
                    for m in lst[:limit]:
                        lines.append(
                            f"- {m.get('card') or m.get('nickname')}({m.get('user_id')}) "
                            f"{role_cn.get(m.get('role'), m.get('role'))}"
                        )
                    return "\n".join(lines)
                if name == "qq_ban_member":
                    dur = int(args.get("duration", 600))
                    dur = max(0, min(dur, 2592000))
                    return await qq_platform.call_api("set_group_ban", {
                        "group_id": int(g), "user_id": int(u), "duration": dur,
                    }) or f"已{'禁言' if dur else '解除禁言'} {u}"
                if name == "qq_kick_member":
                    return await qq_platform.call_api("set_group_kick", {
                        "group_id": int(g), "user_id": int(u),
                        "reject_add_request": bool(args.get("reject_add_request", False)),
                    }) or f"已踢出 {u}"
                if name == "qq_set_group_card":
                    return await qq_platform.call_api("set_group_card", {
                        "group_id": int(g), "user_id": int(u), "card": str(args.get("card", "")),
                    }) or f"已把 {u} 的名片改成「{args.get('card')}」"
                if name == "qq_set_group_notice":
                    return await qq_platform.call_api("set_group_notice", {
                        "group_id": int(g), "notice": str(args.get("notice", "")),
                    }) or "群公告已发布"
                if name == "qq_delete_msg":
                    return await qq_platform.call_api("delete_msg", {
                        "message_id": int(args.get("message_id", 0)),
                    }) or "消息已撤回"
                if name == "qq_set_group_whole_ban":
                    return await qq_platform.call_api("set_group_whole_ban", {
                        "group_id": int(g), "enable": bool(args.get("enable", False)),
                    }) or ("已开启全员禁言" if args.get("enable") else "已解除全员禁言")
                if name == "qq_send_image":
                    # target 缺省 = 回当前会话
                    tgt = args.get("target") or ctx.get("target") or ""
                    if not tgt:
                        return "[发图失败] 不知道发给谁"
                    url = (args.get("url") or "").strip()
                    path = (args.get("path") or "").strip()
                    if path and os.path.exists(path):
                        # 本地文件：走 OneBot 的 file 字段
                        segment = f"[CQ:image,file={path}]"
                        payload = {"message": segment}
                        if tgt.startswith("group:"):
                            payload["group_id"] = int(tgt.split(":", 1)[1])
                        else:
                            payload["user_id"] = int(tgt.split(":", 1)[1])
                        await qq_platform.ws.send(json.dumps({
                            "action": "send_msg", "params": payload,
                            "echo": "echo-" + uuid4().hex[:8],
                        }))
                        return f"已发送本地图片 {os.path.basename(path)}"
                    if url:
                        segment = f"[CQ:image,file={url}]"
                        payload = {"message": segment}
                        if tgt.startswith("group:"):
                            payload["group_id"] = int(tgt.split(":", 1)[1])
                        else:
                            payload["user_id"] = int(tgt.split(":", 1)[1])
                        await qq_platform.ws.send(json.dumps({
                            "action": "send_msg", "params": payload,
                            "echo": "echo-" + uuid4().hex[:8],
                        }))
                        return f"已发送图片 {url}"
                    return "[发图失败] 需要提供 url 或 path"
                if name == "qq_send_group_msg":
                    gid = int(args.get("group_id"))
                    content = str(args.get("content", ""))
                    at_qq = args.get("at_qq")
                    await qq_platform.send_group_msg(gid, content, at_qq)
                    return f"已在群 {gid} 发言"
                if name == "qq_get_group_msg_history":
                    cnt = int(args.get("count", 20))
                    cnt = max(1, min(cnt, 100))
                    data = await qq_platform.call_api("get_group_msg_history", {
                        "group_id": int(g), "count": cnt, "message_seq": 0,
                    })
                    lst = data or []
                    msgs = lst.get("messages") if isinstance(lst, dict) else lst
                    msgs = msgs or []
                    lines = [f"群 {g} 最近 {len(msgs)} 条消息："]
                    for m in msgs[-cnt:]:
                        sender = (m.get("sender") or {})
                        who = sender.get("card") or sender.get("nickname") or sender.get("user_id")
                        content = m.get("message", "")
                        if isinstance(content, list):
                            content = "".join(
                                s.get("data", {}).get("text", "") for s in content
                                if s.get("type") == "text"
                            )
                        lines.append(f"- {who}: {content}")
                    return "\n".join(lines)

                # ---------------- 互动类 ----------------
                if name == "qq_send_like":
                    uid = int(args.get("user_id"))
                    times = int(args.get("times", 1))
                    times = max(1, min(times, 10))
                    return await qq_platform.call_api("send_like", {
                        "user_id": uid, "times": times,
                    }) or f"已给 {uid} 点了 {times} 个赞"
                if name == "qq_poke":
                    uid = int(args.get("user_id"))
                    gid = args.get("group_id")
                    if gid:
                        return await qq_platform.call_api("send_group_poke", {
                            "group_id": int(gid), "user_id": uid,
                        }) or f"已在群 {gid} 戳了 {uid}"
                    # 私聊戳（好友），best-effort
                    try:
                        return await qq_platform.call_api("friend_poke", {
                            "user_id": uid,
                        }) or f"已戳了 {uid}"
                    except Exception as e:
                        return f"[戳一戳失败] 私聊戳可能不被支持：{e}"
                if name == "qq_set_msg_emoji_like":
                    mid = int(args.get("message_id"))
                    emoji = str(args.get("emoji_id", "1"))
                    do_set = bool(args.get("set", True))
                    return await qq_platform.call_api("set_msg_emoji_like", {
                        "message_id": mid, "emoji_id": emoji, "set": do_set,
                    }) or ("已添加表情回应" if do_set else "已取消表情回应")

                # ---------------- 群管理扩展 ----------------
                if name == "qq_set_group_name":
                    return await qq_platform.call_api("set_group_name", {
                        "group_id": int(g), "group_name": str(args.get("group_name", "")),
                    }) or f"已把群名改为「{args.get('group_name')}」"
                if name == "qq_set_group_admin":
                    return await qq_platform.call_api("set_group_admin", {
                        "group_id": int(g), "user_id": int(u),
                        "enable": bool(args.get("enable", True)),
                    }) or f"已{'设为' if args.get('enable') else '取消'}管理员：{u}"
                if name == "qq_set_group_special_title":
                    return await qq_platform.call_api("set_group_special_title", {
                        "group_id": int(g), "user_id": int(u),
                        "special_title": str(args.get("special_title", "")),
                    }) or f"已为 {u} 设置头衔「{args.get('special_title')}」"
                if name == "qq_set_group_leave":
                    return await qq_platform.call_api("set_group_leave", {
                        "group_id": int(g), "is_dismiss": False,
                    }) or f"已退出群 {g}"
                if name == "qq_set_essence_msg":
                    return await qq_platform.call_api("set_essence_msg", {
                        "message_id": int(args.get("message_id", 0)),
                    }) or f"已将消息设为精华"
                if name == "qq_get_essence_msg_list":
                    data = await qq_platform.call_api("get_essence_msg_list", {
                        "group_id": int(g),
                    })
                    lst = data or []
                    if not lst:
                        return f"群 {g} 还没有精华消息。"
                    lines = [f"群 {g} 的精华消息（{len(lst)} 条）："]
                    for it in lst[:30]:
                        sender = (it.get("sender") or {}).get("nickname") or it.get("sender_id")
                        lines.append(f"- {sender}: {str(it.get('content', ''))[:60]}")
                    return "\n".join(lines)
                if name == "qq_get_group_honor_info":
                    htype = args.get("type") or ""
                    params = {"group_id": int(g)}
                    if htype:
                        params["type"] = htype
                    data = await qq_platform.call_api("get_group_honor_info", params)
                    return _fmt_honor(data) if data else f"没取到群 {g} 的荣誉信息。"
                if name == "qq_get_group_root_files":
                    data = await qq_platform.call_api("get_group_root_files", {
                        "group_id": int(g),
                    })
                    return _fmt_group_files(data)
                if name == "qq_upload_group_file":
                    return await qq_platform.call_api("upload_group_file", {
                        "group_id": int(g),
                        "file": str(args.get("file", "")),
                        "name": str(args.get("name", "file")),
                        "folder_id": str(args.get("folder_id", "") or ""),
                    }) or f"已上传文件「{args.get('name')}」到群 {g}"

                # ---------------- 好友/资料/文件 ----------------
                if name == "qq_delete_friend":
                    return await qq_platform.call_api("delete_friend", {
                        "friend_id": int(u), "user_id": int(u),
                    }) or f"已删除好友 {u}"
                if name == "qq_set_friend_remark":
                    return await qq_platform.call_api("set_friend_remark", {
                        "user_id": int(u), "remark": str(args.get("remark", "")),
                    }) or f"已把 {u} 的备注改为「{args.get('remark')}」"
                if name == "qq_get_stranger_info":
                    data = await qq_platform.call_api("get_stranger_info", {
                        "user_id": int(u), "no_cache": True,
                    })
                    return _fmt_stranger(data, u)
                if name == "qq_set_qq_profile":
                    params = {}
                    if args.get("nickname"):
                        params["nickname"] = str(args["nickname"])
                    if args.get("personal_note"):
                        params["personal_note"] = str(args["personal_note"])
                    if args.get("sex"):
                        params["sex"] = str(args["sex"])
                    if not params:
                        return "[修改资料失败] 至少要传一个字段"
                    return await qq_platform.call_api("set_qq_profile", params) or "已更新机器人资料"
                if name == "qq_set_self_longnick":
                    return await qq_platform.call_api("set_self_longnick", {
                        "longNick": str(args.get("long_nick", "")),
                    }) or f"已将签名改为「{args.get('long_nick')}」"
                if name == "qq_mark_msg_as_read":
                    return await qq_platform.call_api("mark_msg_as_read", {
                        "message_id": int(args.get("message_id", 0)),
                    }) or "已标记消息为已读"
                if name == "qq_ocr_image":
                    img = str(args.get("image", ""))
                    if not img:
                        return "[OCR 失败] 缺少 image 参数"
                    return await qq_platform.call_api("ocr_image", {"image": img}) or "OCR 无结果"
                if name == "qq_upload_private_file":
                    return await qq_platform.call_api("upload_private_file", {
                        "user_id": int(u),
                        "file": str(args.get("file", "")),
                        "name": str(args.get("name", "file")),
                    }) or f"已给 {u} 发送文件「{args.get('name')}」"

                # ---------------- 好友/加群申请处理 ----------------
                if name == "qq_list_pending_requests":
                    store = ctx.get("request_store")
                    if store is None:
                        return "[错误] 请求存储未初始化（requests 模块未启用）"
                    items = store.list()
                    if not items:
                        return "当前没有待处理的好友申请或加群/入群邀请。"
                    lines = ["待处理的申请："]
                    for it in items:
                        scope = f"群 {it.get('group_id')}" if it.get("group_id") else "私聊"
                        lines.append(
                            f"- [{it.get('request_type')}/{it.get('sub_type') or '-'}] "
                            f"flag={it['flag']} QQ={it.get('user_id')} ({scope}) "
                            f"留言：{it.get('comment', '')}"
                        )
                    return "\n".join(lines)
                if name == "qq_handle_friend_request":
                    store = ctx.get("request_store")
                    if store is None:
                        return "[错误] 请求存储未初始化"
                    flag = str(args.get("flag", ""))
                    approve = bool(args.get("approve"))
                    remark = str(args.get("remark", ""))
                    try:
                        await qq_platform.call_api("set_friend_add_request", {
                            "flag": flag, "approve": approve, "remark": remark,
                        })
                    except Exception as e:
                        return f"[处理好友申请失败] {e}"
                    if store:
                        store.remove(flag)
                    return f"已{'同意' if approve else '拒绝'}该好友申请（flag={flag}）"
                if name == "qq_handle_group_request":
                    store = ctx.get("request_store")
                    if store is None:
                        return "[错误] 请求存储未初始化"
                    flag = str(args.get("flag", ""))
                    approve = bool(args.get("approve"))
                    reason = str(args.get("reason", ""))
                    sub_type = "add"
                    if store:
                        info = store.get(flag)
                        if info and info.get("sub_type"):
                            sub_type = info["sub_type"]
                    try:
                        await qq_platform.call_api("set_group_add_request", {
                            "flag": flag, "sub_type": sub_type,
                            "approve": approve, "reason": reason,
                        })
                    except Exception as e:
                        return f"[处理加群申请失败] {e}"
                    if store:
                        store.remove(flag)
                    return f"已{'同意' if approve else '拒绝'}该加群/入群申请（flag={flag}）"

                return f"[未实现的工具] {name}"

            return handler

        reg.add_tools(QQ_TOOL_SPECS, make_qq_handler)

    # ---------------- 记忆 ----------------
    if memory is not None:
        async def do_remember(args, ctx):
            content = (args.get("content") or "").strip()
            if not content:
                return "[记忆失败] 内容为空"
            owner = ctx.get("owner") or "unknown"
            ok = memory.add_fact(owner, content, args.get("kind", "fact"), source="model")
            return f"[记忆] 已记下：{content}" if ok else f"[记忆] 这条已经记过了：{content}"

        async def do_recall(args, ctx):
            owner = ctx.get("owner") or "unknown"
            kw = (args.get("keyword") or "").strip()
            if kw:
                facts = memory.relevant_facts(owner, kw)
                facts = [f for f in facts if f.get("_score", 0) > 0.6]
            else:
                facts = memory.facts(owner)
            if not facts:
                return "[记忆] 没有找到相关记录"
            return "[记忆] 我记得这些：\n" + "\n".join(f"- {f['content']}" for f in facts)

        async def do_forget(args, ctx):
            owner = ctx.get("owner") or "unknown"
            kw = (args.get("keyword") or "").strip()
            if not kw:
                return "[记忆] 要忘掉什么？给个关键词"
            n = memory.forget(owner, kw)
            return f"[记忆] 忘掉了 {n} 条" if n else "[记忆] 没找到相关的"

        async def do_correct(args, ctx):
            owner = ctx.get("owner") or "unknown"
            old = (args.get("old") or "").strip()
            new = (args.get("content") or "").strip()
            if not old or not new:
                return "[记忆] 要给出旧关键词和新内容"
            hit = next((f for f in memory.facts(owner) if old in f["content"]), None)
            if not hit:
                return f"[记忆] 没找到含「{old}」的记录，可以直接记住新内容"
            memory.correct_fact(hit["id"], new)
            return f"[记忆] 已把「{hit['content']}」改成「{new}」"

        reg.add({
            "name": "memory.remember",
            "description": "把关于用户的长期信息存进记忆（姓名、偏好、约定、正在做的事）。重要且持久的信息才存。",
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "要记住的内容"},
                    "kind": {
                        "type": "string",
                        "enum": ["fact", "preference", "commitment", "event"],
                        "description": "类型",
                    },
                },
                "required": ["content"],
            },
        }, do_remember)

        reg.add({
            "name": "memory.recall",
            "description": "查询已记住的关于用户的信息。传关键词会按相关度挑，不给则返回最确定的几条。",
            "parameters": {
                "type": "object",
                "properties": {"keyword": {"type": "string", "description": "关键词"}},
            },
        }, do_recall)

        reg.add({
            "name": "memory.forget",
            "description": "用户要求忘掉某件事、或说你之前记错了时，删掉相关记忆。",
            "parameters": {
                "type": "object",
                "properties": {"keyword": {"type": "string", "description": "要忘掉的关键词"}},
                "required": ["keyword"],
            },
        }, do_forget)

        reg.add({
            "name": "memory.correct",
            "description": "用户纠正了之前记过的信息时，用这条把旧说法改成新说法（会保留修改记录）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "old": {"type": "string", "description": "旧内容的关键词"},
                    "content": {"type": "string", "description": "正确的新内容"},
                },
                "required": ["old", "content"],
            },
        }, do_correct)

    # ---------------- 生命周期（主人专属）----------------
    async def do_restart(args, ctx):
        """
        原地重启大肥鱼：用当前 Python 解释器重新执行入口脚本（main.py），
        进程镜像整体替换，不留孤儿进程，配置与记忆都不丢。

        先给当前会话回一句"重启中"，等消息发出去再 execv，
        否则 WebSocket 缓冲还没 flush 就被进程替换了。
        """
        import os
        import sys
        plat = ctx.get("qq_platform")
        target = ctx.get("target")
        if plat and target:
            try:
                await plat.send_message(target, "🔄 大肥鱼重启中…")
                await asyncio.sleep(1.2)  # 让消息真正发出去
            except Exception:
                pass
        sys.stdout.flush()
        sys.stderr.flush()
        # 原地替换：新进程继承当前工作目录与环境，config.yaml 相对路径照常解析
        os.execv(sys.executable, [sys.executable] + sys.argv)

    reg.add({
        "name": "bot.restart",
        "description": "重启大肥鱼自身（重新加载代码与配置，记忆不丢）。仅主人可调用，且只在主人明确要求时执行。",
        "parameters": {"type": "object", "properties": {}},
        "level": "owner",
    }, do_restart)

    return reg
