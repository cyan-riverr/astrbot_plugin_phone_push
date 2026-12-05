import asyncio
import json
import random
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Set

from astrbot.api import logger
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register
from astrbot.core.agent.message import TextPart


@register("astrbot_plugin_phone_push_lite", "cyan-riverr", "手机推送 Lite：给角色一部会响的手机，低频推送 + 朋友短信往来", "0.2.0")
class PhonePushLite(Star):
    # 这两条原来是配置页里的长文本框，删项后内置为兜底边界，避免推送失去约束
    TAG_PUSH = "手机通知栏·非对话内容"
    TAG_HIST = "手机通知历史·非对话内容"
    TAG_SMS = "手机短信·非对话内容"
    INJECT_FENCE = "————以下为系统附加，非对话内容————"
    USER_TAIL_HEADER_TPL = (
        "\n{fence}\n{u}这一轮说的话到上面为止。\n"
    )

    DEFAULT_RELATIONSHIP_BRIEF = (
        "推送可以让角色想到用户，想分享给用户；但不能替用户安排现实生活，"
        "不能强迫用户参与，不能把推送变成讨关注或情绪勒索。"
    )
    DEFAULT_WORLD_BACKGROUND = (
        "手机推送只能来自角色手机可收到的信息。不能突破角色与用户之间的物理边界，"
        "不能写成用户现实里发生的事。"
    )

    def __init__(self, context: Context, config: dict = None):
        super().__init__(context)
        self.cfg = config or {}
        self.target_user_ids = self._list_cfg("target_user_ids")
        self.inject_in_groups = bool(self.cfg.get("inject_in_groups", False))
        self.chance = float(self.cfg.get("chance", 0.12) or 0.12)
        self.min_interval_minutes = int(self.cfg.get("min_interval_minutes", 180) or 180)
        self.daily_cap = int(self.cfg.get("daily_cap", 3) or 3)
        self.max_inject_times_per_push = int(self.cfg.get("max_inject_times_per_push", 1) or 1)
        self.auto_inject_active_push = bool(self.cfg.get("auto_inject_active_push", True))
        # 注入落点：True=挂在用户这一轮消息后面（进对话历史，可回看）；False=只进 system_prompt
        # 提示词里怎么称呼对话的人，默认“她”，避免出现“用户”这种系统腔
        self.user_label = str(self.cfg.get("user_label", "她") or "她").strip()
        self.push_land_in_user_message = bool(self.cfg.get("push_land_in_user_message", True))
        self.push_persist_in_history = bool(self.cfg.get("push_persist_in_history", False))
        self.history_limit = int(self.cfg.get("history_limit", 20) or 20)
        self.history_context_limit = int(self.cfg.get("history_context_limit", 5) or 5)
        self.provider_id = str(self.cfg.get("provider_id", "") or "").strip()
        self.use_dashboard_persona = bool(self.cfg.get("use_dashboard_persona", True))
        self.persona_context_mode = str(self.cfg.get("persona_context_mode", "full") or "full").strip().lower()
        if self.persona_context_mode not in {"full", "summary", "off"}:
            self.persona_context_mode = "full"
        self.persona_id = str(self.cfg.get("persona_id", "") or "").strip()
        self.sms_persona_id = str(self.cfg.get("sms_persona_id", "") or "").strip()
        self._roll_task = None
        self.character_name = str(self.cfg.get("character_name", "我") or "我").strip()
        self.character_brief = str(self.cfg.get("character_brief", "") or "").strip()
        self.relationship_brief = str(
            self.cfg.get("relationship_brief") or self.DEFAULT_RELATIONSHIP_BRIEF
        ).strip()
        self.world_background = str(
            self.cfg.get("world_background") or self.DEFAULT_WORLD_BACKGROUND
        ).strip()
        self.npc_pool = str(self.cfg.get("npc_pool", "") or "").strip()
        self.interest_pool = str(self.cfg.get("interest_pool", "") or "").strip()
        self.push_style = str(self.cfg.get("push_style", "") or "").strip()
        self.forbidden_rules = str(self.cfg.get("forbidden_rules", "") or "").strip()
        self.custom_sources = self.cfg.get("custom_sources", []) or []
        # 短信联系人只来自仪表盘素材人格的“关键词池.NPC”白名单。
        self.npc_contacts = self._load_persona_npc_contacts()
        self.npc_groups = set()
        self._persona_raw = ""
        self._persona_open_clause = ""
        # 短信线程（最小可用）：friend_ping 可变成可回复会话
        self.sms_enabled = bool(self.cfg.get("sms_enabled", True))
        self.sms_inject_to_model = bool(self.cfg.get("sms_inject_to_model", False))
        self.sms_max_threads = int(self.cfg.get("sms_max_threads", 20) or 20)
        self.sms_max_messages = int(self.cfg.get("sms_max_messages", 30) or 30)
        self.sms_npc_reply_chance = float(self.cfg.get("sms_npc_reply_chance", 0.55) or 0.55)
        self.sms_max_rounds = int(self.cfg.get("sms_max_rounds", 4) or 4)
        # 独立 NPC 消息通道：不占通知栏名额，概率/冷却/日上限单独算
        self.npc_channel_enabled = bool(self.cfg.get("npc_channel_enabled", True))
        self.npc_chance = float(self.cfg.get("npc_chance", 0.2) if self.cfg.get("npc_chance") is not None else 0.2)
        _npc_gap = self.cfg.get("npc_min_interval_minutes")
        self.npc_min_interval_minutes = max(0, int(_npc_gap if _npc_gap is not None else 100))
        _cap_min = self.cfg.get("npc_daily_cap_min")
        self.npc_daily_cap_min = max(0, int(_cap_min if _cap_min is not None else 3))
        _cap_max = self.cfg.get("npc_daily_cap_max")
        self.npc_daily_cap_max = max(self.npc_daily_cap_min, int(_cap_max if _cap_max is not None else 5))
        self.npc_open_slot_enabled = bool(self.cfg.get("npc_open_slot_enabled", True))
        _open_w = self.cfg.get("npc_open_slot_weight")
        self.npc_open_slot_weight = max(0, min(20, int(_open_w if _open_w is not None else 2)))
        self._npc_task = None
        self.base_dir = Path(__file__).parent
        self.state_path = self.base_dir / "phone_push_state.json"
        self.state = self._load_state()
        # 白名单要在人格刷新之前就可用：已有短信线程和之前现场长出来的熟人都算合法联系人。
        # 否则插件刚加载完那段时间里，角色回的短信会被 _sms_append 静默丢掉，红点永远摘不掉。
        self._seed_npc_contacts_from_state()
        self.web_api_token = str(self.cfg.get("web_api_token", "") or "").strip()
        self._register_web_api()
        logger.info(f"[PhonePushLite] loaded chance={self.chance} daily_cap={self.daily_cap}")


    # ---------------- 只读 Web API：给外部前端渲染手机界面用 ----------------
    def _register_web_api(self):
        """注册只读接口。故意不提供写接口，前端改不了角色数据。"""
        try:
            self.context.register_web_api(
                "/phone_push_lite/state",
                self.web_api_state,
                ["GET"],
                "手机推送Lite：当前通知+短信会话（只读）",
            )
            self.context.register_web_api(
                "/phone_push_lite/threads",
                self.web_api_threads,
                ["GET"],
                "手机推送Lite：短信会话列表（只读）",
            )
        except Exception as e:
            logger.warning(f"[PhonePushLite] 注册 Web API 失败: {e}")

    def _web_api_authorized(self) -> bool:
        """未配置 token 时视为本机调试放行；配置了就必须匹配。"""
        if not self.web_api_token:
            return True
        got = ""
        try:
            from astrbot.api.web import request

            got = str(request.headers.get("X-PhonePush-Token") or "").strip()
            if not got:
                got = str(request.query.get("access_token") or "").strip()
        except Exception:
            got = ""
        return bool(got) and got == self.web_api_token

    def _web_api_deny(self):
        return {
            "status": "error",
            "message": "Token 无效或缺失，请在请求头带 X-PhonePush-Token",
            "data": {},
        }

    def _public_thread(self, th: dict) -> dict:
        """裁掉内部注入计数等字段，只给前端需要的部分。"""
        return {
            "contact": th.get("contact", ""),
            "status": th.get("status", "open"),
            "unread": int(th.get("unread", 0) or 0),
            "updated_at": th.get("updated_at", 0),
            "messages": [
                {
                    "role": m.get("role", ""),
                    "text": m.get("text", ""),
                    "at": m.get("at", 0),
                }
                for m in (th.get("messages") or [])
                if isinstance(m, dict)
            ],
        }

    async def web_api_state(self):
        if not self._web_api_authorized():
            return self._web_api_deny()
        threads = self.state.get("sms_threads") or {}
        if isinstance(threads, dict):
            threads = list(threads.values())
        threads = [self._public_thread(t) for t in threads if isinstance(t, dict)]
        threads.sort(key=lambda x: x.get("updated_at") or 0, reverse=True)
        active = self._active_push()
        return {
            "status": "ok",
            "message": "",
            "data": {
                "server_time": int(time.time() * 1000),
                "active_push": active or None,
                "unread_total": sum(t.get("unread", 0) for t in threads),
                "threads": threads,
                "history": [
                    (h.get("push") if isinstance(h, dict) else None)
                    for h in (self.state.get("history") or [])
                ][: max(1, self.history_limit)],
            },
        }

    async def web_api_threads(self):
        if not self._web_api_authorized():
            return self._web_api_deny()
        threads = self.state.get("sms_threads") or {}
        if isinstance(threads, dict):
            threads = list(threads.values())
        out = []
        for t in threads:
            if not isinstance(t, dict):
                continue
            msgs = t.get("messages") or []
            last = msgs[-1] if msgs else {}
            out.append(
                {
                    "contact": t.get("contact", ""),
                    "status": t.get("status", "open"),
                    "unread": int(t.get("unread", 0) or 0),
                    "updated_at": t.get("updated_at", 0),
                    "last_text": (last or {}).get("text", ""),
                    "last_role": (last or {}).get("role", ""),
                }
            )
        out.sort(key=lambda x: x.get("updated_at") or 0, reverse=True)
        return {"status": "ok", "message": "", "data": {"threads": out}}

    def _list_cfg(self, key: str):
        raw = self.cfg.get(key, [])
        if isinstance(raw, str):
            raw = [x.strip() for x in raw.replace("，", ",").split(",") if x.strip()]
        if not isinstance(raw, list):
            raw = []
        return {str(x).strip() for x in raw if str(x).strip()}

    def _load_persona_npc_contacts(self) -> set[str]:
        """联系人只能来自当前仪表盘人格，初始化时不读取任何备份素材。"""
        return set()

    def _seed_npc_contacts_from_state(self) -> None:
        """用已落盘的短信线程和 npc_invented 预热白名单。
        人格要到第一次 LLM 请求时才读，在那之前白名单是空的，
        导致这段时间里 [sms_reply] 写不进线程、未读红点摘不掉。"""
        try:
            for name in (self.state.get("npc_invented") or []):
                if isinstance(name, str) and name.strip():
                    self.npc_contacts.add(name.strip()[:24])
            threads = self.state.get("sms_threads")
            if isinstance(threads, dict):
                for key, th in threads.items():
                    contact = str((th or {}).get("contact") or key).strip()
                    if contact and contact not in self._sms_banned_contacts():
                        self.npc_contacts.add(contact[:24])
        except Exception as e:
            logger.debug(f"[PhonePushLite] seed npc contacts failed: {e}")

    def _extract_persona_npc_contacts(self, prompt: str) -> set[str]:
        """从当前人格的关键词池提取明确 NPC 名称，不把旧文件或代码名单混入。"""
        text = str(prompt or "")
        contacts = set()
        # 形式一：NPC: [张三, 李四]
        for match in re.finditer(r"NPC[^\[\n]{0,12}?[:：]\s*\[([^\]]+)\]", text, flags=re.I):
            contacts.update(
                x.strip().strip("'\"") for x in re.split(r"[,，、]", match.group(1)) if x.strip()
            )
        # 形式二：NPC：张三、李四
        for line in text.splitlines():
            stripped = line.strip().lstrip("-*# ")
            if not re.match(r"^NPC\b", stripped, flags=re.I):
                continue
            if "[" in stripped:
                continue
            parts = re.split(r"[:：]", stripped, maxsplit=1)
            if len(parts) != 2:
                continue
            contacts.update(
                x.strip().strip("'\"") for x in re.split(r"[,，、]", parts[1]) if x.strip()
            )
        # 形式三：散文体人格。「他的朋友们: |」段落下，每个条目行以人名开头，
        # 形如「张三（老张），花店老板，...」或「钓鱼的叔，凌晨四五点发消息...」
        yaml_fields = {
            "身份", "别名", "语气", "注意", "个性", "消息风格", "消息类型",
            "外貌标识", "关联人设", "来源", "通知方向", "通知示例方向", "标签",
        }
        lines = text.splitlines()
        in_friends = False
        base_indent = 0
        item_indent = -1
        for line in lines:
            stripped = line.strip()
            if re.match(r"^(他的朋友们|朋友与盟友|他的熟人)\s*[:：]", stripped):
                in_friends = True
                base_indent = len(line) - len(line.lstrip())
                item_indent = -1
                continue
            if not in_friends or not stripped:
                continue
            cur_indent = len(line) - len(line.lstrip())
            if cur_indent <= base_indent:
                in_friends = False
                continue
            # 只认该段落里最外层那一层缩进，更深的都是这个人的描述细节
            if item_indent < 0:
                item_indent = cur_indent
            if cur_indent != item_indent:
                continue
            head = re.split(r"[，,（(、：:]", stripped, maxsplit=1)[0].strip()
            head = head.lstrip("-*# ").strip()
            if not head or len(head) > 8 or head in yaml_fields:
                continue
            if re.search(r"[a-zA-Z0-9]", head):
                continue
            # 人名不会含这些成分，描述句才会
            if re.search(r"(还有|以及|其他|各种|等等|包括|发|说|问|会|是|有|像|比|经常|偶尔|不)", head):
                continue
            contacts.add(head)

        cleaned = set()
        for name in contacts:
            name = name.strip()[:24]
            if not name or name.lower() in {"npc", "无", "none"} or name == "名字":
                continue
            cleaned.add(name)
        # 别名和本名指同一个人时只保留本名，避免同一个人占两个坑
        for name in list(cleaned):
            alias_line = re.search(
                rf"^\s*{re.escape(name)}\s*[:：]\s*$", text, flags=re.M
            )
            if alias_line:
                continue
            for other in cleaned:
                if other == name:
                    continue
                block = self._persona_style_block(other, text)
                if block and re.search(rf"别名\s*[:：].*{re.escape(name)}", block):
                    cleaned.discard(name)
                    break
        return cleaned

    def _extract_persona_group_sources(self, prompt: str) -> set[str]:
        """提取素材人格里的群聊/社群消息源，例如「海钓群」「天文爱好者群」「小区业主群」。
        只认人格文本里出现的，不在代码里写死任何群名。"""
        text = str(prompt or "")
        groups = set()
        # 来源: [读书会, 摄影爱好者群, ...] 这类列表里凡是带“群/论坛/圈”的都算会话源
        for match in re.finditer(r"来源[^\[\n]{0,12}?[:：]\s*\[([^\]]+)\]", text):
            for x in re.split(r"[,，、]", match.group(1)):
                x = x.strip().strip("'\"")
                if x and re.search(r"(群|论坛)$", x):
                    groups.add(x[:24])
        # 散文体人格：「他加的群和关注的号: |」段落里用顿号列着群名
        lines = text.splitlines()
        in_groups = False
        base_indent = 0
        for line in lines:
            stripped = line.strip()
            if re.match(r"^(他加的群|加的群|群和关注的号)", stripped):
                in_groups = True
                base_indent = len(line) - len(line.lstrip())
                continue
            if not in_groups:
                continue
            if stripped and (len(line) - len(line.lstrip())) <= base_indent:
                in_groups = False
                continue
            for x in re.split(r"[，,、。：:；;（()）]", stripped):
                x = x.strip().strip('"').strip("\u201c").strip("\u201d")
                if x and 2 < len(x) <= 12 and re.search(r"(群|论坛)$", x):
                    groups.add(x[:24])
        return groups

    def _persona_style_block(self, name: str, prompt: str, max_chars: int = 900) -> str:
        """把人格里这个联系人/群自己的那段风格描述抠出来，喂给生成，别让模型自己编语气。"""
        text = str(prompt or "")
        if not name or not text:
            return ""
        lines = text.splitlines()
        # 找形如「    张三:」的定义行，取它到下一个同缩进定义行之间的内容
        start = -1
        indent = 0
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped in {f"{name}:", f"{name}："} or re.match(
                rf"^{re.escape(name)}\s*[:：]\s*$", stripped
            ):
                start = i
                indent = len(line) - len(line.lstrip())
                break
        if start < 0:
            # 散文体人格：某一行以「人名，」开头，取它到下一个空行或下一个条目为止
            for idx, line in enumerate(lines):
                stripped = line.strip()
                if not re.match(rf"^{re.escape(name)}\s*[，,（(]", stripped):
                    continue
                out = [stripped]
                for nxt in lines[idx + 1:]:
                    ns = nxt.strip()
                    if not ns:
                        break
                    head = re.split(r"[，,（(]", ns, maxsplit=1)[0]
                    if head != ns and len(head) <= 6 and not re.search(
                        r"(发|说|问|会|是|有|像|比|经常|偶尔|不|这些|还有|推荐)", head
                    ):
                        break
                    out.append(ns)
                return "\n".join(out)[:max_chars]
            # 群聊只在群名列表里出现，回退到取所在段落
            for idx, line in enumerate(lines):
                if name in line and ("来源" in line or "群" in line):
                    lo = max(0, idx - 6)
                    hi = min(len(lines), idx + 12)
                    return "\n".join(lines[lo:hi])[:max_chars]
            return ""
        out = [lines[start]]
        for line in lines[start + 1:]:
            if line.strip() and (len(line) - len(line.lstrip())) <= indent:
                break
            out.append(line)
        return "\n".join(out)[:max_chars]

    def _is_npc_contact(self, contact: str) -> bool:
        return bool(contact and contact.strip() in self.npc_contacts)

    def _sms_banned_contacts(self) -> set:
        # 未被当前人格列为 NPC 的线程一律不是短信联系人。
        return {"名字", ""}

    def _purge_banned_sms(self, state: dict | None = None) -> dict:
        st = state if isinstance(state, dict) else (self.state if isinstance(getattr(self, "state", None), dict) else {})
        th = st.get("sms_threads")
        allowed = self.npc_contacts
        banned = self._sms_banned_contacts()
        if isinstance(th, dict):
            for k in list(th.keys()):
                contact = str((th.get(k) or {}).get("contact") or k).strip()
                if contact in banned or (allowed and contact not in allowed):
                    del th[k]
            st["sms_threads"] = th
        pending = st.get("sms_inbox_pending")
        if isinstance(pending, list):
            st["sms_inbox_pending"] = [x for x in pending if self._is_npc_contact(str(x))]
        return st

    def _load_state(self):
        try:
            if self.state_path.exists():
                st = json.loads(self.state_path.read_text(encoding="utf-8"))
                return self._purge_banned_sms(st if isinstance(st, dict) else {})
        except Exception:
            pass
        return {"active_push": None, "stat": {}, "sms_threads": {}, "sms_inbox_pending": []}

    def _save_state(self):
        try:
            # 落盘前合并磁盘：磁盘没有、内存还在的垃圾短信线程不要写回去
            disk = {}
            try:
                if self.state_path.exists():
                    disk = json.loads(self.state_path.read_text(encoding="utf-8")) or {}
            except Exception:
                disk = {}
            mem_threads = self.state.get("sms_threads")
            disk_threads = disk.get("sms_threads")
            if isinstance(mem_threads, dict) and isinstance(disk_threads, dict):
                # 保留内存中新建的线程；同一线程以更新时间较新的版本为准。
                # 旧实现只保留双方共有的 key，导致所有新 NPC 短信在落盘时被静默删掉。
                keep = dict(disk_threads)
                for key, mth in mem_threads.items():
                    dth = keep.get(key)
                    if not isinstance(dth, dict) or int(mth.get("updated_at") or 0) >= int(dth.get("updated_at") or 0):
                        keep[key] = mth
                self.state["sms_threads"] = keep
            elif isinstance(disk_threads, dict) and not mem_threads:
                self.state["sms_threads"] = disk_threads
            self._purge_banned_sms(self.state)
            self.state_path.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:
            logger.debug(f"[PhonePushLite] save state failed: {e}")

    def _debug_mark(self, **kwargs):
        try:
            dbg = self.state.get("debug")
            if not isinstance(dbg, dict):
                dbg = {}
            dbg.update(kwargs)
            dbg["updated_at"] = self._now_ms()
            self.state["debug"] = dbg
            self._save_state()
        except Exception as e:
            logger.debug(f"[PhonePushLite] debug mark failed: {e}")

    def _now_ms(self):
        return int(time.time() * 1000)

    def _minutes_since(self, ms: int):
        if not ms:
            return 10**9
        return (self._now_ms() - int(ms)) / 60000

    def _is_group_event(self, event: AstrMessageEvent) -> bool:
        try:
            return not event.is_private_chat()
        except Exception:
            return "Group" in str(getattr(event, "unified_msg_origin", ""))

    def _is_target(self, event: AstrMessageEvent) -> bool:
        if not self.target_user_ids:
            return True
        sid = ""
        try:
            sid = str(event.get_sender_id())
        except Exception:
            pass
        return sid in self.target_user_ids or any(x in str(getattr(event, "unified_msg_origin", "")) for x in self.target_user_ids)

    def _is_command_like(self, event: AstrMessageEvent, text: str = "") -> bool:
        """只跳过真正的指令；普通中文句子不能因为 raw_message 里有残留而被误伤。"""
        stripped = str(text or "").strip()
        router_commands = {
            "全部放行", "放行全部", "全放行",
            "收回工具", "工具收回", "取消放行",
            "历史推送", "短信",
        }
        own_commands = {
            "phone_push_providers",
            "phone_push_set_provider",
            "phone_push_status",
            "phone_push_reset",
            "phone_push_roll",
            "phone_push_debug",
            "npc_roll",
            "npc_status",
            "sms_reply",
            "sms_npc",
        }
        if stripped:
            if stripped.startswith("/"):
                return True
            normalized = stripped.replace(chr(13), chr(10))
            msg_lines = [x.strip() for x in normalized.split(chr(10)) if x.strip()]
            # 只有整条消息全是这些中文指令，才当指令；包含在普通句子里不算。
            if msg_lines and all(line in router_commands for line in msg_lines):
                return True
            head = stripped.split(maxsplit=1)[0]
            if head in own_commands:
                return True
            return False

        # 正文为空时才用 raw_message 兜底判断 slash 指令。
        try:
            msg_obj = getattr(event, "message_obj", None)
            raw = getattr(msg_obj, "raw_message", None) if msg_obj is not None else None
            candidates = [getattr(event, "raw_message", None), raw]
            for item in candidates:
                if isinstance(item, dict):
                    item = item.get("raw_message") or item.get("message") or item.get("text") or ""
                if isinstance(item, list):
                    for seg in item:
                        if isinstance(seg, dict):
                            txt = (seg.get("data") or {}).get("text") or seg.get("text") or ""
                            if str(txt).strip().startswith("/"):
                                return True
                elif str(item or "").strip().startswith("/"):
                    return True
        except Exception:
            pass
        return False

    def _active_push(self):
        p = self.state.get("active_push")
        if not isinstance(p, dict):
            return None
        return p

    def _push_to_history(self, push: Dict[str, Any] | None, reason: str = "replaced"):
        """把旧通知放进本地历史。历史不注入模型，不占 token。"""
        if not isinstance(push, dict) or not push:
            return
        try:
            item = {
                "archived_at": self._now_ms(),
                "reason": reason,
                "push": push,
            }
            hist = self.state.get("history")
            if not isinstance(hist, list):
                hist = []
            hist.insert(0, item)
            self.state["history"] = hist[: max(1, self.history_limit)]
        except Exception as e:
            logger.debug(f"[PhonePushLite] push history failed: {e}")

    def _should_inject_push(self, push: Dict[str, Any]) -> bool:
        """检查注入次数是否已达上限。"""
        try:
            count = int(push.get("inject_count", 0) or 0)
            if count >= self.max_inject_times_per_push:
                return False
            return True
        except Exception:
            return True

    def _mark_push_delivered(self, push: Dict[str, Any]):
        """标记注入。达到次数上限后立刻归档腾位。"""
        try:
            push["last_injected_at"] = self._now_ms()
            push["inject_count"] = int(push.get("inject_count", 0) or 0) + 1
            count = push["inject_count"]
            if count >= self.max_inject_times_per_push:
                self._push_to_history(push, reason="consumed")
                self.state["active_push"] = None
                self._debug_mark(last_hook_action="injected_and_consumed", inject_count=count)
            else:
                self.state["active_push"] = push
                self._debug_mark(last_hook_action="injected_delivered_kept", inject_count=count)
            self._save_state()
        except Exception as e:
            logger.debug(f"[PhonePushLite] mark delivered failed: {e}")

    def _allowed_today(self):
        today = datetime.now().strftime("%Y-%m-%d")
        stat = self.state.get("stat") or {}
        if not isinstance(stat, dict) or stat.get("date") != today:
            stat = {"date": today, "count": 0, "last_at": 0}
            self.state["stat"] = stat
        if int(stat.get("count", 0) or 0) >= self.daily_cap:
            return False
        if stat.get("last_at") and self._minutes_since(int(stat.get("last_at") or 0)) < self.min_interval_minutes:
            return False
        return True

    def _mark_rolled(self):
        today = datetime.now().strftime("%Y-%m-%d")
        stat = self.state.get("stat") or {}
        if not isinstance(stat, dict) or stat.get("date") != today:
            stat = {"date": today, "count": 0, "last_at": 0}
        stat["date"] = today
        stat["count"] = int(stat.get("count", 0) or 0) + 1
        stat["last_at"] = self._now_ms()
        self.state["stat"] = stat


    # ==================== 独立 NPC 消息通道 ====================
    def _npc_stat(self) -> Dict[str, Any]:
        """每天独立统计：目标条数在 min~max 之间随机，避免条数固定。"""
        today = datetime.now().strftime("%Y-%m-%d")
        stat = self.state.get("npc_stat")
        if not isinstance(stat, dict) or stat.get("date") != today:
            stat = {
                "date": today,
                "count": 0,
                "last_at": 0,
                "target": random.randint(self.npc_daily_cap_min, self.npc_daily_cap_max),
                "recent_contacts": [],
            }
            self.state["npc_stat"] = stat
        if not isinstance(stat.get("recent_contacts"), list):
            stat["recent_contacts"] = []
        if not stat.get("target"):
            stat["target"] = random.randint(self.npc_daily_cap_min, self.npc_daily_cap_max)
        return stat

    def _npc_allowed_now(self) -> bool:
        if not (self.npc_channel_enabled and self.sms_enabled):
            return False
        stat = self._npc_stat()
        if int(stat.get("count", 0) or 0) >= int(stat.get("target") or 0):
            return False
        last_at = int(stat.get("last_at") or 0)
        if last_at and self._minutes_since(last_at) < self.npc_min_interval_minutes:
            return False
        return True

    def _mark_npc_sent(self, contact: str):
        stat = self._npc_stat()
        stat["count"] = int(stat.get("count", 0) or 0) + 1
        stat["last_at"] = self._now_ms()
        recent = [x for x in stat.get("recent_contacts") or [] if x != contact]
        recent.insert(0, contact)
        stat["recent_contacts"] = recent[:6]
        self.state["npc_stat"] = stat

    OPEN_SLOT = "__OPEN__"

    def _extract_persona_open_clause(self, prompt: str) -> str:
        """抠出人格里那段开放描述（例如「各行各业的朋友（通用底色）：」及其下属细则），
        用它来现场长出新熟人，而不是把朋友圈定死在白名单那几个。

        以前只返回命中的那一行，而这类块的标题行本身几乎没有信息量，
        于是造人只能靠代码里写死的职业清单。现在连同缩进的属性行一起带出来。"""
        lines = str(prompt or "").splitlines()
        for i, line in enumerate(lines):
            stripped = line.strip()
            if not re.search(
                r"(各行各业|各种职业|其他熟人|这些人也会|还有.{0,6}熟人)", stripped
            ):
                continue
            indent = len(line) - len(line.lstrip())
            out = [stripped]
            for nxt in lines[i + 1:]:
                if nxt.strip() and (len(nxt) - len(nxt.lstrip())) <= indent:
                    break
                if nxt.strip():
                    out.append(nxt.strip())
            return chr(10).join(out)[:1200]
        return ""

    def _npc_pick_contact(self) -> str:
        """候选只来自素材人格：NPC 白名单 + 群聊源 + 一个开放槽位。
        开放槽位代表人格里「还有各行各业的熟人」那句话，名字由生成时现场决定，
        代码里不写死任何人名。"""
        named = sorted(self.npc_contacts) + sorted(self.npc_groups)
        if not named:
            return ""
        stat = self._npc_stat()
        recent = set(str(x) for x in (stat.get("recent_contacts") or [])[:3])
        # 已有未读的线程不要重复轰炸
        busy = set()
        for name, th in self._sms_threads().items():
            if isinstance(th, dict) and int(th.get("unread") or 0) > 0:
                busy.add(str(name))
        pool = list(named)
        # 人格里留了开放口子、且配置页允许时才启用，权重可调
        if self._persona_open_clause and self.npc_open_slot_enabled and self.npc_open_slot_weight > 0:
            pool += [self.OPEN_SLOT] * self.npc_open_slot_weight
        fresh = [x for x in pool if x not in recent and x not in busy]
        if fresh:
            return random.choice(fresh)
        fresh = [x for x in pool if x not in busy]
        if fresh:
            return random.choice(fresh)
        return random.choice(pool)


    def _npc_recent_lines(self, contact: str, limit: int = 6) -> set:
        th = self._sms_get_thread(contact)
        out = set()
        if not isinstance(th, dict):
            return out
        msgs = th.get("messages") if isinstance(th.get("messages"), list) else []
        for m in msgs[-limit:]:
            if isinstance(m, dict) and m.get("role") == "npc":
                out.add(str(m.get("text") or ""))
        return out

    def _npc_global_recent_lines(self, limit: int = 12) -> list:
        """跨联系人取最近的 NPC 短信。只在单个人里去重时，
        每个新熟人都会各自撞上同一套「东西到货了顺路来拿」模板。"""
        rows = []
        for th in self._sms_threads().values():
            if not isinstance(th, dict):
                continue
            msgs = th.get("messages") if isinstance(th.get("messages"), list) else []
            for m in msgs:
                if isinstance(m, dict) and m.get("role") == "npc":
                    rows.append((int(m.get("at") or m.get("ts") or 0), str(m.get("text") or "")))
        rows.sort(key=lambda x: x[0], reverse=True)
        out = []
        for _, text in rows:
            if text and text not in out:
                out.append(text)
            if len(out) >= limit:
                break
        return out

    _SMS_SKELETONS = (
        ("吐槽某个人", r"客户|客人|顾客|那人|那位|有个人|奇葩|服了|无语"),
        ("东西到了或办好了", r"到货|到了|到店|办好|弄好|修好|做好|齐了"),
        ("约人做事", r"约|一起|要不要|来不来|过来|见面|喝一杯|吃个"),
        ("问对方意见", r"你觉得|你说|怎么选|哪个好|拿不定|纠结|请教"),
        ("报进度或成果", r"搞定|完了|收工|进度|忙完|做完|终于"),
        ("出了小状况", r"坏了|裂了|漏|卡住|出问题|翻车|失手|搞砸"),
        ("发现好东西想分享", r"发现|挖到|淘到|新出|好吃|不错|推荐"),
        ("通知一个变动", r"改到|推迟|提前|换成|不来了|取消|通知"),
        ("纯情绪一句", r"累|烦|困|气|得意|舒服|爽|唉"),
        ("天气或环境", r"雨|风|热|冷|潮|太阳|台风|降温"),
    )

    def _sms_used_skeletons(self, texts: list, limit: int = 12) -> str:
        """把历史短信压成骨架标签，不交出原文。

        原文会被小模型当范例模仿，只换人名和行业；骨架标签才是真正的禁区。
        """
        found: List[str] = []
        for text in list(texts)[:limit]:
            t = str(text or "")
            if not t:
                continue
            for label, pattern in self._SMS_SKELETONS:
                if label not in found and re.search(pattern, t):
                    found.append(label)
        if not found:
            return "无"
        return "、".join(found)


    NPC_INTENTS = [
        "你自己刚碰到一件事，觉得值得说一句，发出来不在乎对方回不回",
        "你手上正在干的活出了个小状况，随口说一句",
        "你刚看到或听到一件跟你那行有关的事，觉得有意思",
        "你今天干了件挺得意的事，想说一下",
        "你碰到一个让你无语的人或事，纯吐槽",
        "你忽然想起一件跟他有关的小事，顺嘴问一句",
        "你正在纠结一个你那行的问题，想听听他怎么看",
        "你搞砸了一件小事，自嘲一句",
        "你刚发现一个你觉得不错的东西（吃的/用的/看的），想分享",
        "你那边刚发生了一件小意外，随手说一句",
        "你在做一件事的过程中冒出一个跟他有关的念头",
        "你听说了一个跟你们都认识的地方或事有关的消息",
        "只发一句没头没尾的话，像想到什么就打了一句",
        "你正在做你擅长的事，随口说一句进度或感受",
        # 以下是通知类和邀约类：不求回应，说完这件事就完了
        "你那边有个跟他有关的变动要通知一声（时间改了、地方换了、东西没了、价钱变了），说完就完",
        "你约他一起做一件跟你们共同爱好有关的具体事，给出时间地点，他来不来随他",
        "你在你那行里挑东西挑得起劲，问他一句要不要，纯买卖往来的口气",
        "你刚干完一件累人的活，坐下来喘口气，随口说这一天怎么过的",
        "你在你那行的旺季或淡季里，抱怨或庆幸一句行情",
        "你被自己的家里人、员工、客人、邻居气到或逗到，说给他听",
        "你发一张图配一句话，话很短，图才是重点",
        "你今天在店里或活儿上撞见一个奇怪的客人，讲一句",
        "你身上有个跟你手艺有关的小骄傲想显摆，说得像不在意",
        "你在挑一个自己也拿不准的东西，问他一句你的看法",
    ]

    NPC_BAD_PATTERNS = [
        r"(到货|到店|办好|弄好|修好)了?[，,。]?\s*(不着急|不急)",
        r"(不着急|不急)[，,]?\s*(哪天|有空|下班|顺路)",
        r"顺路(过来|来)拿",
        r"(记得|别忘了|要)?(按时)?(吃饭|吃点东西|多喝水|早点睡|注意身体|别熬夜|休息一下)",
        r"(姐|妹|嫂|姨|婶|娘|女士|小姐|阿姨)(姐|子)?[：:，,\s]",
        r"(我是|我这个)?(女|妹)(的|子)\b",
        r"(哪天|啥时候|什么时候).{0,4}(过来|来一趟|来拿|来取)",
        r"等你.{0,4}(来|回来|过来|有空)",
        r"你(要不要|想不想|有没有空).{0,6}(过来取|过来拿|来拿)",
    ]

    def _npc_line_rejected(self, text: str, contact: str = "") -> str:
        """出厂质检：撞上模板句、装熟嘱咐、女性身份就打回重抽。"""
        s = str(text or "").strip()
        if not s:
            return "empty"
        for pat in self.NPC_BAD_PATTERNS:
            if re.search(pat, s):
                return pat
        # 网络用语/非主流：prompt 说了也会漏，这里再筛一遍
        if re.search(
            r"(邪乎|绝了|绝绝子|破防|笑死|栓Q|yyds|awsl|蚌埠住|裂开|"
            r"有点子|巨好|巨热|巨像|巨大|老铁|整活|润了|寄了|下饭|"
            r"细狗|尊嘟|真下头|拿捏|emo|xswl|nb|牛蛙|人麻了|我裂了)",
            s,
            flags=re.I,
        ):
            return "net_slang"
        # 省略号连成一片：整条最多留一次
        if len(re.findall(r"(\.{3,}|。{2,}|…+)", s)) > 1:
            return "too_many_ellipsis"
        # 节气名当口头禅
        if re.search(
            r"(大暑|小暑|立秋|处暑|白露|秋分|寒露|霜降|立冬|小雪|大雪|冬至|"
            r"小寒|大寒|立春|雨水|惊蛰|惊蛰|春分|清明|谷雨|立夏|小满|芒种|夏至)天?",
            s,
        ):
            return "solar_term"
        # 断在半句上：末尾没有收尾标点，且最后落在连接词/助词上
        if not re.search(r"[。！？…,，、.!?~)）\]】\"”]$", s) and re.search(
            r"(是不是再|还是|不过|然后|所以|因为|但是|而且|就是|那个|就|再|和|跟|的|了吗|要不)$",
            s,
        ):
            return "cut_off"
        return ""

    async def _npc_invent_contact(self) -> str:
        """开放槽位：按人格里那句「还有各行各业的熟人」现场长出一个新熟人。
        名字和职业都由生成时决定，代码不预设。已存在的熟人不重复造。"""
        provider_id = self._selected_provider_id()
        clause = self._persona_open_clause
        if not (provider_id and clause and self.npc_open_slot_enabled):
            return ""
        known = sorted(self.npc_contacts) + sorted(self.npc_groups)
        for name in self._sms_threads().keys():
            if str(name) not in known:
                known.append(str(name))
        try:
            resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                system_prompt=(
                    "给一个角色的手机通讯录补一个他生活里真实打过交道、但名单上还没记的人。\n"
                    "这个人是男性，成年人。\n"
                    "他从哪儿来，完全按素材里写的那些方向去长：素材说这些人是因为角色"
                    "自己的爱好和特长认识的，就顺着那些爱好去找人。\n"
                    "开店做买卖的、摆摊的、修东西的、一起玩同一件事的球友钓友酒友都算，"
                    "不要只往「给他提供服务的店家」这一类上挤。\n"
                    "显示名照真人存备注的习惯来，5个字以内：姓氏加职业（老周修车）、"
                    "店名加身份（面馆老板）、场合加名字（球场阿凯）、外号（钓鱼老三）都行。\n"
                    "只输出这一个名字本身，不要解释、不要标点、不要给多个候选。"
                ),
                prompt=(
                    f"角色：{self.character_name}\n"
                    f"素材里对这类朋友的描述：{clause}\n"
                    f"已经存在、不要重复的名字：{'、'.join(known[:40]) or '无'}\n\n"
                    "只输出一个新的显示名："
                ),
            )
            raw = (resp.completion_text or "").strip()
            raw = raw.splitlines()[0] if raw else ""
            raw = re.sub(r"^.{0,6}?[:\uff1a]", "", raw)  # 去掉「答案：」这类前缀
            raw = re.sub(
                r"[\s\"'\u2018\u2019\u201c\u201d\u300a\u300b\u3010\u3011"
                r"()\uff08\uff09\[\]:\uff1a,\u3002\uff0c.\u3001!\uff01?\uff1f~\-*#\d]",
                "",
                raw,
            )
            # 代码层硬拦：只靠 prompt 说"必须男性"挡不住，这里再筛一遍
            if raw and re.search(r"(姐|妹|姨|嫂|娘|女|妈|婶|婆|太太|小姐|女士|阿姐|美|花|婷|丽|媛|妞|嫣|妍)", raw):
                self._debug_mark(last_npc_invent_reject=f"female:{raw[:20]}")
                return ""
            if raw and len(raw) <= 6 and raw not in known:
                # 注册进本次运行的白名单，否则短信写入会被过滤掉
                self.npc_contacts.add(raw)
                invented = self.state.get("npc_invented")
                if not isinstance(invented, list):
                    invented = []
                if raw not in invented:
                    invented.append(raw)
                self.state["npc_invented"] = invented[-30:]
                return raw
            self._debug_mark(last_npc_invent_reject=raw[:40])
        except Exception as e:
            self._debug_mark(last_npc_invent_error=str(e)[:200])
        return ""

    async def _npc_generate_line(self, contact: str) -> str:
        provider_id = self._selected_provider_id()
        if not provider_id:
            # 没有可用模型就不发。空字符串会让上层跳过这一轮，
            # 好过发一句"在忙吗"这种谁都能说的壳子
            self._debug_mark(last_npc_skip="no_provider")
            return ""
        tctx = self._time_context()
        recent = self._npc_recent_lines(contact, 8)
        global_recent = self._npc_global_recent_lines(12)
        intent = random.choice(self.NPC_INTENTS)
        is_group = contact in self.npc_groups
        try:
            persona_prompt = await self._dashboard_persona_prompt(self.sms_persona_id)
            # 只把这个人/这个群自己的那段素材喂进去，让语气来自人格而不是模型自由发挥
            style = self._persona_style_block(contact, persona_prompt)
            # 人格prompt里找不到时，去 npc_pool 配置里找
            if not style and self.npc_pool:
                style = self._persona_style_block(contact, self.npc_pool)
            # 开放槽位现场造出来的人，白名单里当然没有他的细则。
            # 以前这里直接落到「按普通熟人处理」，于是这些人全说一个腔调、
            # 全在做买卖，通用底色那段设定等于白写。现在把它当成他们的共用人设。
            invented = not style and contact not in self.npc_groups
            if invented:
                open_clause = self._persona_open_clause
                if not open_clause and self.npc_pool:
                    open_clause = self._extract_persona_open_clause(self.npc_pool)
                if open_clause:
                    style = (
                        f"你叫「{contact}」，属于素材里说的这一类朋友，"
                        "你的行当和你怎么认识他，从你这个名字本身读出来，"
                        "然后照下面这段共同底色说话：\n" + open_clause
                    )
            if is_group:
                sys_prompt = (
                    "你是这个群里的某一个成员，此刻正在群里发一条消息。只输出这条消息本身。\n"
                    "格式：你的昵称 + 冒号 + 内容，例如「老陈：明天几点集合」。\n"
                    "写法：1-2句大白话，像真人在群里随口一说。\n"
                    "群消息通常是这几种：问一句具体的事、通知一个时间地点、发[图片]配一句、"
                    "接着别人的话吐槽一句、@全体成员说正事、或者单纯冒一句闲话。\n"
                    "群里说话的人是群成员之间在讲话，不一定针对收信人；"
                    "收信人只是这个群里的一员，他可以完全没被提到。\n"
                    "【禁】网络用语和非主流表达：绝了、邪乎、破防、笑死、yyds、"
                    "巨、蚌埠住了、awsl、颜文字、连串感叹号。省略号整条最多一次。\n"
                    "【天气】只在这条消息本来就是在聊天气时才提，其他情况不要带。"
                    "不要提节气名称。\n"
                    "【一条要完整】这句话必须说完整，不许断在半句上。\n"
                    "写成群成员自己的口气，不要旁白、不要引号、不要 markdown、不要替收信人说话。"
                )
            else:
                sys_prompt = (
                    "你是一个真实存在的人，有自己的生活、自己的事、自己的情绪。\n"
                    "你此刻要发一条短信。只输出短信原文。\n\n"
                    "【你是谁】按下面素材给的身份和说话方式来。\n"
                    "素材里写了你怎么说话就怎么说话，没写就按你这个身份的人正常说话。\n"
                    "受过高等教育的人说话完整、用词准确；做手艺的人说话简短实在；"
                    "小孩说话简单。谁都不说反差很大的怪话。\n"
                    "【你的行当会留在字里】你干的那一行有自己的东西名、行话、"
                    "价钱、季节、忙闲。这些东西会自然漏进你的话里，"
                    "不用刻意解释你是干什么的，说出来的事本身就带着你的行当。\n"
                    "【你怎么打字】每个人手指头习惯不一样：有人语音转文字所以一句到底没标点，"
                    "有人惜字如金两三个字就发，有人爱在句尾带个「哈」「啊」「嘛」，"
                    "有人打错字懒得改。挑一种符合你这个人的，然后一直是这一种。\n\n"
                    "【你为什么发这条消息】因为你自己这边有一件事，"
                    "这件事让你想说一句。你是在说你的事，不是在围着收信人转。\n"
                    "收信人是你认识的人，但你发这条消息的动机不是'给他发消息'，"
                    "而是'我有话想说，他正好是能说的人'。\n"
                    "他回不回都行。你不追，不等，不讨好。\n\n"
                    "【你自己的日子在流动】你有你的生意、你的活、你的季节、你的麻烦。\n"
                    "收信人只是你今天这件事里顺便被卷进来的那个人，不是这件事的主角。\n"
                    "你的事不需要因为他而发生，也不需要因为他而结束。\n\n"
                    "【分寸感】你们是朋友，有边界感。\n"
                    "你不会主动关心他的身体、饮食、作息、感情。\n"
                    "你不会说'不着急''有空来拿''顺路过来'这种服务式的话。\n"
                    "你不会催他、等他、给他留东西。偶尔约他做一件具体的事是正常的，但不该是你发消息的主要原因。\n"
                    "你发完这句话，你的生活继续，不需要他的回应来完成任何事。\n\n"
                    "【禁】网络用语：绝了、邪乎、破防、笑死、yyds、"
                    "巨、狠、整个人裂开、蚌埠住了、awsl、颜文字、连串感叹号。\n"
                    "【省略号】整条最多一次，只在真的话没说完时用。\n"
                    "【一条要完整】这句话必须说完整，不许断在半句上。\n"
                    "【天气】只在这条消息本来就是在聊天气时才提，不要提节气名称。\n\n"
                    "只写短信原文。不要旁白、引号、markdown，不要替收信人说话。"
                )
            prompt = (
                f"现在时间：{tctx.get('now_str') or datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
                f"时间片：{tctx.get('day_tag') or ''}·{tctx.get('slot') or ''}\n"
                f"{'群聊名称' if is_group else '你的身份'}：{contact}\n"
                f"收信人：{self.character_name}\n\n"
                f"【这个{'群' if is_group else '人'}在素材里的设定与消息风格｜必须照此说话】\n{style or '素材里没有细则，按普通熟人处理。'}\n\n"
                f"【收信人是个什么样的人｜只作素材，用来让你的话对得上他】\n{persona_prompt or '未读取到人格素材。'}\n\n"
                f"【关于收信人的补充，可留空】\n{self.character_brief or '无。'}\n\n"
                f"【你和他的关系边界，可留空】\n{self.relationship_brief or '普通熟人，不替他安排现实行动。'}\n\n"
                f"【世界观边界，可留空】\n{self.world_background or '只写手机短信能承载的日常。'}\n\n"
                "【你知道多少】你只知道日常来往里能知道的事：他的爱好、他养的猫、他家附近、"
                "你们一起做过的事、他找你办过的活。\n"
                "他的秘密身份、真实来历、工作机密你一概不知道，绝对不要提，也不要暗示你知道。\n"
                "上面素材里属于他私人内心、恋人关系、机密背景的部分，只用来判断'什么话对得上他'，"
                "不许写进短信里。\n\n"
                f"【这条短信的用意｜必须照这个来，不要写成别的】\n{intent}\n\n"
                f"【这个人自己最近已经说过的事由，本次禁用】\n{self._sms_used_skeletons(list(recent), 8)}\n\n"
                f"【最近别的熟人已经用过的事由，本次一并禁用】\n{self._sms_used_skeletons(global_recent, 12)}\n\n"
                "上面两栏是抽象事由标签，不是范例，没有原文给你参考。"
                "撞上标签的方向直接换掉，另找一件只有你这个身份才会碰到的事。\n\n"
                "【怎么写才像一个活着的人】\n"
                "1. 你手上正在干一件事，嘴里冒出一句话，顺手打出来了。"
                "第一个字就是那件事本身。\n"
                "2. 一条消息只说一件事，说完就停。不补客套，不加尾巴，"
                "不关心收信人吃没吃饭睡没睡觉。\n"
                "3. 说具体：具体的东西名、数字、地名、钟点、品牌、型号，"
                "越像随手打出来的越好。\n"
                "4. 你可以有情绪：嫌贵、得意、无语、犯懒，写出来。"
                "但情绪是你自己的，不是替收信人操心。\n"
                "5. 上面列的别人说过的话，是用来避开的参照："
                "换一件事、换一个开头、换一种语气。\n\n"
                f"【边界】\n{self.forbidden_rules or '禁止危机、暧昧第三者、强迫行动。'}\n\n"
                "请只输出这条消息的原文："
            )
            resp = await self.context.llm_generate(
                chat_provider_id=provider_id, prompt=prompt, system_prompt=sys_prompt
            )
            raw = (resp.completion_text or "").strip().strip('"').strip("'")
            raw = raw.splitlines()[0].strip() if raw else ""
            bad = self._npc_line_rejected(raw, contact) if raw else "empty"
            if raw and raw not in recent and not bad:
                return raw[:200]
            # 撞上模板句或越界就换个用意重抽一次，别直接落到兜底
            self._debug_mark(last_npc_gen_reject=raw[:120], last_npc_reject_reason=bad)
            retry_intent = random.choice([x for x in self.NPC_INTENTS if x != intent])
            resp2 = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt=(
                    prompt
                    + f"\n\n【再来一条】刚才那条「{raw[:60]}」太像模板了，重新写一条。"
                    + f"\n这次按这个用意来：{retry_intent}\n"
                    + "换一件完全不同的事，换一个开头的字，说得比刚才更具体。"
                ),
                system_prompt=sys_prompt,
            )
            raw2 = (resp2.completion_text or "").strip().strip('"').strip("'")
            raw2 = raw2.splitlines()[0].strip() if raw2 else ""
            if raw2 and raw2 not in recent and not self._npc_line_rejected(raw2, contact):
                return raw2[:200]
            self._debug_mark(last_npc_gen_reject2=raw2[:120])
        except Exception as e:
            self._debug_mark(last_npc_gen_error=str(e)[:300])
        # 两次都没生成出可用的话，这一轮就不发短信
        return ""


    async def _roll_npc_message(self, force: bool = False):
        """独立通道：直接写短信池，不碰 active_push，不进通知栏。"""
        if not (self.npc_channel_enabled and self.sms_enabled):
            return None
        if not force and not self._npc_allowed_now():
            self._debug_mark(last_npc_skip="not_allowed", npc_stat=self.state.get("npc_stat"))
            return None
        if not force and random.random() > self.npc_chance:
            self._debug_mark(last_npc_skip="chance_miss")
            return None
        # 联系人白名单必须来自素材人格，先强制刷新一次
        await self._dashboard_persona_prompt()
        contact = self._npc_pick_contact()
        if contact == self.OPEN_SLOT:
            contact = await self._npc_invent_contact()
        if not contact:
            self._debug_mark(last_npc_skip="no_contact_in_persona_whitelist")
            return None
        line = await self._npc_generate_line(contact)
        if not line:
            self._debug_mark(last_npc_skip="empty_line")
            return None
        th = self._sms_append(contact, "npc", line, meta={"tag": "npc_channel"})
        if not th:
            self._debug_mark(last_npc_skip="append_rejected", npc_contact=contact)
            return None
        pending = self.state.get("sms_inbox_pending")
        if not isinstance(pending, list):
            pending = []
        if contact not in pending:
            pending.append(contact)
        self.state["sms_inbox_pending"] = pending[-20:]
        if not force:
            self._mark_npc_sent(contact)
        self._save_state()
        self._debug_mark(last_npc_sent=f"{contact}:{line[:80]}", npc_stat=self.state.get("npc_stat"))
        return {"contact": contact, "text": line}

    def _maybe_start_npc_roll(self):
        """错位生成：当前轮不等小模型，后台准备下一条 NPC 消息。"""
        try:
            if not (self.npc_channel_enabled and self.sms_enabled):
                return
            if not self._npc_allowed_now():
                return
            if self._npc_task and not self._npc_task.done():
                return
            self._npc_task = asyncio.create_task(self._roll_npc_message())
        except Exception as e:
            logger.debug(f"[PhonePushLite] schedule npc roll failed: {e}")


    def _recent_pushes(self, limit: int = 6) -> list:
        items = []
        active = self.state.get("active_push")
        if isinstance(active, dict) and active:
            items.append(active)
        hist = self.state.get("history")
        if isinstance(hist, list):
            for it in hist:
                if isinstance(it, dict) and isinstance(it.get("push"), dict):
                    items.append(it.get("push"))
                if len(items) >= limit:
                    break
        return items[:limit]

    def _recent_push_summary(self, limit: int = 6) -> str:
        """兼容旧调用：现在只输出黑名单摘要，不再喂完整范文。"""
        return self._recent_blacklist_summary(limit)

    def _parse_npc_pool_names(self, raw: str) -> list:
        """npc_pool 是「人名：\
  属性: 值」的块结构，只有顶格且以冒号结尾的行才是人名。
        旧实现按逗号斜杠暴力切分，把「他会主动聊」里的兴趣短句也当人存了进去，
        于是短信箱里冒出了「随口分享碰到的小事」这种联系人。"""
        names = []
        for line in str(raw or "").splitlines():
            if not line or line[:1].isspace():   # 有缩进 => 属性行，不是人名
                continue
            s = line.strip()
            if not s or not s.endswith(("：", ":")):
                continue
            head = s.rstrip("：:").strip()
            # 括号里的补充说明不进联系人名，如「各行各业的朋友（通用底色）」
            head = re.split(r"[（(]", head, maxsplit=1)[0].strip()
            if not head or len(head) > 8:
                continue
            if re.search(r"[a-zA-Z0-9]", head):
                continue
            if head in {"NPC", "无", "none", "名字"}:
                continue
            # 通用底色是一类人的写法说明，不是某一个具体联系人
            if re.search(r"(朋友|熟人|同事|群|通用|各行各业)", head):
                continue
            if head not in names:
                names.append(head)
        return names

    def _tokenize_cfg(self, raw: str) -> list:
        if not raw:
            return []
        parts = re.split(r'[\n,，;；|/]+', str(raw))
        return [x.strip() for x in parts if x.strip()]

    _PUSH_TOPIC_LABELS = {
        "podcast_urban": "播客、都市怪谈",
        "spicy_food": "重辣食物、夜市猎奇",
        "diy_retro": "废旧改造、老式数码",
        "pet_device": "宠物、猫相关",
        "garden": "花园、植物、园艺",
        "health": "健康、运动、睡眠数据",
        "book": "书、阅读、出版",
        "books": "书店、图书馆、借阅",
        "astronomy": "天文、星空、观测",
        "game": "游戏、服务器、赛季",
        "shopping": "购物、折扣、补货",
        "delivery": "快递、物流、外卖",
        "video": "视频、直播、片源",
        "unclassified": "已经推过、但归不进上面任何一类的那种事",
    }

    # 高频物件/专属梗冷却表：小模型极易跨 App 反复套用这些抢眼设定，必须独立按物件冷却
    _PUSH_MOTIF_PATTERNS = (
        ("frog", "黄铜发条青蛙", r"青蛙|发条蛙|黄铜蛙"),
        ("wood_cat", "木雕小猫", r"木雕小猫|木雕猫|木雕小人"),
        ("carrot", "不高兴的胡萝卜", r"不高兴的胡萝卜|胡萝卜"),
        ("polisher", "抛光机", r"抛光机"),
        ("nixie_clock", "辉光管时钟", r"辉光管"),
        ("orrery", "黄铜星轨仪", r"星轨仪"),
        ("asteroid_naming", "小行星命名退回", r"小行星|天文委员会|命名站|提案.*退回"),
        ("plush_rabbit", "兔球球/多肉兔兔", r"兔球球|多肉兔兔|摘星兔"),
        ("star_baby", "星际小宝", r"星际小宝"),
        ("music_box", "八音盒精灵", r"八音盒"),
        ("buffet_ban", "自助餐黑名单", r"自助餐.*黑名单|黑名单.*自助餐"),
        ("smart_litter_weight", "猫砂舱称重乌龙", r"猫砂舱|智能舱.*称重|称重.*异常"),
    )

    # 通知栏里的“熟面孔”：每个 App 固定一种性格，看多了能认出来。
    # 每次抽几个最近没出现过的，让模型各写一条，再挑最好玩的那条。
    _APP_VOICES = [
        ("相册", "回忆、人物识别、照片整理", "多愁善感，爱给照片起煽情标题"),
        ("输入法", "月度用词报告、联想词、打字统计", "八卦，喜欢把你的输入习惯抖出来"),
        ("临空地图", "足迹、停留时长、路线评价邀请", "热情过头，什么地方都想让你打分"),
        ("天气", "天气预报、穿衣建议", "碎嘴，顺便评价你的作息"),
        ("运动健康", "步数、心率、睡眠、久坐提醒", "卖惨，你不动它就难过"),
        ("饱了么外卖", "红包、店铺上新、口味勋章", "撒娇勾引，总想让你再点一份"),
        ("临空优选", "订单、物流、周年庆抽奖、满减", "营销腔，亲来亲去"),
        ("临空速递", "快递各阶段状态、派送异常", "认真负责但总遇到怪事"),
        ("银行", "账单、积分、风控提醒", "干巴巴的系统腔，越干越好笑"),
        ("日历", "日程提醒、纪念日、节气", "老派，像管家"),
        ("屏幕使用时间", "周报、单个 App 时长", "冷静陈述数据，不加评价，但数据本身很离谱"),
        ("猫砂盆", "智能猫砂盆使用次数、体重识别", "干巴巴的系统腔，对七只猫和一个流浪体感到困惑"),
        ("智能门锁", "开门记录、陌生访客、低电量", "警惕，有点神经质"),
        ("电动牙刷", "刷牙时长、刷牙时间段", "严格的健康委员"),
        ("书屋", "阅读时长、书签、划线统计", "卖惨，书和书签会想你"),
        ("环珑电玩城", "抓娃娃周榜、代币、限制通知", "嘴贱，又怕你又想留住你"),
        ("游戏官方", "赛季、排位、维护补偿、战绩", "嘴贱，爱刺激你"),
        ("临空活动报名", "比赛报名、分组、赛前提醒、成绩、领奖", "热血主持人腔"),
        ("抽奖助手", "中奖通知、开奖、领奖、风控", "激动，但中的奖总是有点不对"),
        ("喵喵咖啡会员", "集章、生日券、新品", "软萌，爱用颜文字"),
        ("双宜便利店", "会员积分、临期折扣、新品", "熟客式唠叨"),
        ("钓鱼圈 App", "钓点热度、鱼情、排行榜", "钓友互相不服的语气"),
        ("音乐 App", "年度报告、单曲循环次数、每日推荐", "文艺，爱替你总结心情"),
        ("视频网站", "关注的 UP 主更新、观看记录、弹幕互动", "二次元热情"),
        ("小行星民间命名站", "命名投票、提案审核、排行", "认真又官腔，一直委婉拒绝你"),
        ("猎人协会办公系统", "报告催交、值班表、打卡、考勤", "官腔，礼貌地催"),
        ("花店会员", "植物养护提醒、新到花材", "温柔，有点爱操心植物"),
        ("二手交易网", "降价提醒、收藏夹、卖家已发货", "砍价人的精明语气"),
        ("系统更新", "存储空间、电量、系统更新、权限提醒", "干巴巴的系统腔"),
        ("社区物业", "公告、停水停电、业主活动报名", "居委会大妈式热心"),
    ]

    def _pick_apps(self, n: int = 5) -> list:
        recent_src = " ".join(str(p.get("source") or "") for p in self._recent_pushes(8) if isinstance(p, dict))
        fresh = [a for a in self._APP_VOICES if a[0] not in recent_src]
        pool = fresh if len(fresh) >= n else list(self._APP_VOICES)
        return random.sample(pool, min(n, len(pool)))

    def _pick_candidate(self, obj):
        """模型一次写几条候选，按它自己排的好玩程度依次检查，
        取第一条没被判废、也不跟最近重复的。全都重复时交回第一条合法的，让上层走重抽。"""
        if isinstance(obj, dict) and isinstance(obj.get("candidates"), list):
            cands = [c for c in obj["candidates"] if isinstance(c, dict)]
            try:
                best = int(obj.get("best", 0))
            except Exception:
                best = 0
            if 0 <= best < len(cands):
                cands = [cands[best]] + cands[:best] + cands[best + 1:]
        else:
            cands = [obj] if isinstance(obj, dict) else []
        first_ok = None
        for c in cands:
            c.setdefault("updated_at", self._now_ms())
            s = self._sanitize(c)
            if not s:
                continue
            if first_ok is None:
                first_ok = s
            if not self._is_too_similar_recent(s):
                return s
        return first_ok

    def _recent_blacklist_summary(self, limit: int = 10) -> str:
        """只给抽象方向标签，不给可以照着抄的推送原文。

        小模型看到十条格式统一的完整推送，会把它当成 few-shot 范例：
        结构照抄、来源类型照抄，只换掉具体名词。所以这里只交出
        已用过的主题和来源名，让它自己去找没被占用的生活领域。
        """
        recent = [
            p for p in self._recent_pushes(max(1, limit) + 4)
            if isinstance(p, dict) and not self._is_fallback_push(p)
        ][: max(1, limit)]
        if not recent:
            return "无"

        used_topics: List[str] = []
        used_sources: List[str] = []
        used_motifs: List[str] = []
        motif_labels = {k: label for k, label, _ in self._PUSH_MOTIF_PATTERNS}
        for p in recent:
            topic = self._push_topic_key(p) or "unclassified"
            if topic not in used_topics:
                used_topics.append(topic)
            src = str(p.get("source") or "").strip()
            if src and src not in used_sources:
                used_sources.append(src)
            for mk in self._push_motif_keys(p):
                if mk not in used_motifs:
                    used_motifs.append(mk)

        lines = ["以下方向最近已经推过，本次全部禁用（这不是范例，不要照着写）："]
        if used_topics:
            labels = [self._PUSH_TOPIC_LABELS.get(t, t) for t in used_topics]
            lines.append(f"已用主题：{'、'.join(labels)}")
        if used_motifs:
            mlabels = [motif_labels.get(m, m) for m in used_motifs]
            lines.append(f"已用物件/老梗（本次绝对禁止提及或换皮借用）：{'、'.join(mlabels)}")
        if used_sources:
            lines.append(f"已用来源名：{'、'.join(used_sources[:10])}")
        lines.append("必须从素材里找一个上面完全没出现过的生活领域，来源名、核心物件和笑点也都要是新的。")
        return "\n".join(lines)

    def _time_context(self) -> Dict[str, Any]:
        """只提供客观时间，不预设这个时段该生成什么。"""
        now = datetime.now()
        return {
            "now_str": now.strftime("%Y-%m-%d %H:%M"),
            "clock": now.strftime("%H:%M"),
            "weekday": now.weekday(),
            "is_weekend": now.weekday() >= 5,
            "day_tag": "周末" if now.weekday() >= 5 else "工作日",
        }

    def _sample_generation_constraints(self) -> Dict[str, Any]:
        """不再抽类型、来源、兴趣或角度，只传客观时间和最近真实内容。"""
        tctx = self._time_context()
        return {
            "day_tag": tctx.get("day_tag"),
            "clock": tctx.get("clock"),
            "now_str": tctx.get("now_str"),
        }

    # 兜底池已删除。历史里还留着旧罐头记录，它们不该继续参与查重，
    # 否则那批通用来源会把新推送的可选角度按住
    _FALLBACK_SOURCES = {
        "旧书店", "城市活动推送", "天气提醒", "物流通知", "常去的店",
        "积分商城", "兴趣社群", "社区公告", "设备提醒", "外送小程序",
        "影讯", "健康提醒", "夜间活动推送", "便利店", "明早提醒", "折扣提醒",
    }

    def _is_fallback_push(self, push: Dict[str, Any] | None) -> bool:
        """识别历史里的旧兜底记录，新推送不会再产生这种数据。"""
        if not isinstance(push, dict):
            return False
        if push.get("fallback"):
            return True
        src = str(push.get("source") or "").strip()
        base = src.rsplit("-", 1)[0] if "-" in src else src
        return src in self._FALLBACK_SOURCES or base in self._FALLBACK_SOURCES

    def _push_topic_key(self, push: Dict[str, Any] | None) -> str:
        """把常见的同题换皮收进一个冷却桶。

        标题、设备名和数字都很容易被模型改掉，不能只靠字面相等查重。
        这里故意只归纳最容易刷屏的宽主题；未知内容仍交给文本查重。
        """
        if not isinstance(push, dict):
            return ""
        raw = "".join(str(push.get(k) or "") for k in ("source", "title", "detail", "interest_tags"))
        buckets = (
            ("podcast_urban", r"播客|怪谈|都市传说|末班车|诡异|假人|底噪"),
            ("spicy_food", r"辣酱|变态辣|炒粉|夜市|地狱辣|喷火|烧胃"),
            ("diy_retro", r"收音机|焊锡|电容|旧家电|微波炉|老式|废弃物重组|改装"),
            ("pet_device", r"猫|宠物|喂食器|饮水机|猫砂|逗猫|冻干|猫草"),
            ("garden", r"花园|花圃|园艺|浇灌|土壤|湿度|植物|花枝|多肉"),
            ("health", r"心率|睡眠|运动健康|步数|体能|健康提醒"),
            # 书讯要先于 astronomy 判断，否则“天文图册/宇宙新书”永远被算成
            # 普通天文通知，书这一层的题材换皮完全看不见。
            ("book", r"书|图册|绘本|诗集|文集|小说|散文|传记|书评|出版|作者|阅读|求购帖"),
            ("astronomy", r"小天体|天文|巡天|望远镜|星空|近地点|流星"),
            ("game", r"游戏|赛季|服务器|排位|对战平台|停机维护"),
            ("shopping", r"降价|折扣|库存|补货|商城|便利店|上新|即将下架"),
            ("delivery", r"快递|物流|外卖|跑腿|订单已送达|骑士"),
            ("video", r"B站|视频|首播|直播|剧场版|预告"),
            ("books", r"书店|图书馆|旧书|新书|书名|小说|诗集|散文|漫画|画册|戏剧|手稿|借阅|读书会|出版社"),
        )
        for key, pattern in buckets:
            if re.search(pattern, raw, re.I):
                return key
        return ""

    def _book_subtopic_key(self, push: Dict[str, Any] | None) -> str:
        """识别书讯的题材/载体骨架，拦住只换书名的同类通知。"""
        if not isinstance(push, dict):
            return ""
        raw = "".join(str(push.get(k) or "") for k in ("source", "title", "detail", "interest_tags"))
        if not re.search(r"书|图册|绘本|诗集|文集|小说|散文|传记|书评|出版|作者|阅读|求购帖", raw, re.I):
            return ""
        groups = (
            ("rare_used", r"旧书|古书|绝版|二手|求购|旧书网|旧书店|库存书|孤本|品相|折痕"),
            ("science_space", r"天文|宇宙|星空|物理|量子|弦论|科学|科普|图鉴|勘探|地质"),
            ("fiction", r"小说|虚构|长篇|短篇|悬疑|推理|科幻|奇幻|历史小说"),
            ("poetry_essay", r"诗集|诗歌|散文|随笔|文集|书信集"),
            ("humanities", r"历史|哲学|社会学|人类学|语言学|艺术史|文化"),
            ("biography", r"传记|回忆录|自传|口述史|人物"),
            ("practical", r"手册|教程|工具书|指南|食谱|园艺|维修|摄影"),
            ("event_content", r"新书发布|作者活动|签售|讲座|书评|播客|访谈|读书会|展览"),
            ("digital_library", r"电子书|有声书|借阅|还书|图书馆|阅读器|章节更新"),
        )
        for key, pattern in groups:
            if re.search(pattern, raw, re.I):
                return key
        return "book_other"

    def _push_motif_keys(self, push: Dict[str, Any] | None) -> Set[str]:
        """提取推送里用到的高频具体物件/专属梗，用于跨 App 冷却去重。"""
        if not isinstance(push, dict):
            return set()
        raw = "".join(str(push.get(k) or "") for k in ("source", "title", "detail", "interest_tags"))
        hits: Set[str] = set()
        for key, _label, pattern in self._PUSH_MOTIF_PATTERNS:
            if re.search(pattern, raw, re.I):
                hits.add(key)
        return hits

    def _is_too_similar_recent(self, push: Dict[str, Any] | None) -> bool:
        """同时拦原文重复、来源连刷、高频主题换皮和具体物件/老梗连刷。"""
        if not isinstance(push, dict) or not push:
            return False
        recent = [
            p for p in self._recent_pushes(48)
            if isinstance(p, dict) and not self._is_fallback_push(p)
        ][:32]
        if not recent:
            return False
        src = str(push.get("source") or "").strip()
        title = str(push.get("title") or "").strip()
        detail = str(push.get("detail") or "").strip()
        normalized = re.sub(r"[\W_]+", "", f"{title}{detail}", flags=re.UNICODE)
        topic = self._push_topic_key(push)
        motifs = self._push_motif_keys(push)
        book_subtopic = self._book_subtopic_key(push)
        for idx, old in enumerate(recent):
            old_src = str(old.get("source") or "").strip()
            old_title = str(old.get("title") or "").strip()
            old_detail = str(old.get("detail") or "").strip()
            old_normalized = re.sub(r"[\W_]+", "", f"{old_title}{old_detail}", flags=re.UNICODE)
            # 同一信息源在最近 8 条内不再出现；换标题也算连刷。
            if idx < 8 and src and src == old_src:
                return True
            # 高频具体物件/老梗（青蛙、木雕小猫、胡萝卜、抛光机等）至少隔 12 条。
            if idx < 12 and motifs and (motifs & self._push_motif_keys(old)):
                return True
            # 猫设备、花园、健康、天文、书讯等高频宽主题至少隔 10 条。
            if idx < 10 and topic and topic == self._push_topic_key(old):
                return True
            # 书讯不只看书名：旧书/绝版、天文科普、小说、诗文、传记等
            # 同一子类型在最近 24 条内不可换书名重来。
            if idx < 24 and book_subtopic and book_subtopic == self._book_subtopic_key(old):
                return True
            if normalized and old_normalized and (normalized in old_normalized or old_normalized in normalized):
                return True
        return False

    # 熟人私信的信号：source 就是短信联系人/群名，或标题写成"XX 发来一条消息"，
    # 或正文直接以对角色的称呼开头。命中就交给短信通道，不进通知栏。
    _DM_TITLE_RE = re.compile(r"(发来|发了)一?条?(新)?(消息|短信|私信)|新消息|新短信")

    def _push_looks_like_dm(self, source: str, title: str, detail: str) -> bool:
        src = str(source or "").strip()
        if not src:
            return False
        known = set(self.npc_contacts) | set(self.npc_groups)
        for name in self._sms_threads().keys():
            known.add(str(name))
        # source 命中已知熟人/群，或熟人名是 source 的主干（"邱诺亚-花店"）
        for name in known:
            if not name:
                continue
            if src == name or src.startswith(name) or name in src:
                return True
        if self._DM_TITLE_RE.search(str(title or "")):
            return True
        # 正文以对角色的直接称呼开头，且 source 看起来像个人名而不是机构。
        # 这里必须先判断"像不像人名"：机构通知里出现"沈先生，您好"是很正常的，
        # 早先只靠机构关键词黑名单反查，"小天体委员会"这种名字一个词都不命中，
        # 于是合法的机构推送被当成熟人私信丢掉，通知栏只能退到兜底池。
        src_compact = re.sub(r"[\s·\-—_]+", "", src)
        looks_like_person = len(src_compact) <= 4 and not re.search(
            r"(网|店|铺|APP|app|会|协|速递|快递|集团|中心|社区|社|馆|所|局|队|平台|"
            r"小程序|超市|银行|医院|提醒|通知|委|站|台|园|厂|行|司|部|办|群|组|库|城|苑|盟)",
            src_compact,
        )
        if looks_like_person:
            body = str(detail or "").lstrip()
            call_re = re.compile(
                r"^(沈哥哥|沈哥|沈先生|沈星回|队长|星回|老沈)\s*[，,：:！!。~]?"
            )
            if call_re.match(body):
                return True
        return False

    def _sanitize(self, obj: Dict[str, Any]):
        if not isinstance(obj, dict):
            return None
        source = str(obj.get("source") or "手机").strip()[:24]
        title = str(obj.get("title") or "").strip()[:40]
        # 放宽 detail，避免全被压成同一短句通知腔
        detail = str(obj.get("detail") or obj.get("hook") or title).strip().strip("。")[:160]
        typ = str(obj.get("type") or "life").strip()[:24]
        raw = source + title + detail
        banned = ["暧昧", "告白", "陌生女生", "陌生男生", "必须", "立刻去", "强制"]
        if any(x in raw for x in banned):
            return None
        # friend_ping 已迁到独立 NPC 短信通道，通知栏不该再出现"某个熟人发来的私信"。
        # 光靠 prompt 拦不住：人格素材整段喂进去后，模型会直接拿熟人名当 source，
        # 于是同一个人既在通知栏说话又在短信里说话，两条通道就串了。
        # 熟人私信拦截已关闭：她觉得朋友消息出现在通知栏也挺有意思，不再判废。
        # 想恢复的话把下面三行取消注释即可。
        # if self._push_looks_like_dm(source, title, detail):
        #     self._debug_mark(last_push_reject_dm=f"{source}|{title[:20]}")
        #     return None
        # 时间软禁词：明显跨时段文案直接丢，让上层重抽/走 fallback
        try:
            for w in (self._time_context().get("soft_ban_words") or []):
                if w and w in raw:
                    return None
        except Exception:
            pass
        if not source or not detail:
            return None
        return {
            "type": typ,
            "source": source,
            "title": title,
            "detail": detail,
            "interest_tags": [str(x).strip()[:12] for x in (obj.get("interest_tags") or []) if str(x).strip()][:4],
            "urgency": str(obj.get("urgency") or "low")[:12],
            "boundary": "只是手机动静，不是任务；角色可以忽略、吐槽、收藏、晚点再说",
            "updated_at": int(obj.get("updated_at") or self._now_ms()),
        }

    async def _dashboard_persona_prompt(self, persona_id_override: str = "") -> str:
        """读取 AstrBot 仪表盘人格。full 适合 2w 左右人格 + Pro 错位注入；summary/off 用于极长设定或省 token。"""
        if not self.use_dashboard_persona or self.persona_context_mode == "off":
            return ""
        try:
            pm = getattr(self.context, "persona_manager", None)
            if not pm:
                return ""
            target_id = persona_id_override or self.persona_id
            if target_id:
                persona = pm.get_persona_v3_by_id(target_id)
                if not persona:
                    # 有些面板返回的是人格名而不是内部 id，兜底按 name/title 查一次。
                    try:
                        all_personas = pm.get_all_personas_v3()
                        if hasattr(all_personas, "values"):
                            iterable = all_personas.values()
                        else:
                            iterable = all_personas or []
                        for item in iterable:
                            if not isinstance(item, dict):
                                continue
                            if target_id in {str(item.get("name") or ""), str(item.get("title") or ""), str(item.get("id") or "")} :
                                persona = item
                                break
                    except Exception:
                        pass
            else:
                persona = await pm.get_default_persona_v3()
            if not persona:
                self._debug_mark(persona_found=False, persona_id=target_id)
                return ""
            self._debug_mark(persona_found=True, persona_id=target_id, persona_chars=len(str(persona.get("prompt", "") or "")))
            prompt = str(persona.get("prompt", "") or "").strip()
            # 每次从当前人格刷新白名单，避免初始化时的旧状态或备份素材泄漏进短信。
            self.npc_contacts = self._extract_persona_npc_contacts(prompt)
            # 人格里没写明确标记时，配置页的 npc_pool 作为联系人来源兜底
            for name in self._parse_npc_pool_names(self.npc_pool):
                self.npc_contacts.add(name)
            self.npc_groups = self._extract_persona_group_sources(prompt)
            self._persona_raw = prompt
            self._persona_open_clause = self._extract_persona_open_clause(prompt)
            # 仪表盘人格里没写这段时，配置页 npc_pool 里的通用底色顶上，
            # 否则开放槽位永远不启用，通讯录就锁死在白名单那三个人
            if not self._persona_open_clause and self.npc_pool:
                self._persona_open_clause = self._extract_persona_open_clause(self.npc_pool)
            # 之前现场长出来的熟人要留住，不然她回消息时对方会凭空消失
            for name in (self.state.get("npc_invented") or []):
                if isinstance(name, str) and name.strip():
                    self.npc_contacts.add(name.strip())
            self._purge_banned_sms()
            if self.persona_context_mode == "summary":
                # 不做模型摘要，避免额外花钱；只取开头一段作为低成本摘要模式。
                return prompt[:4000]
            return prompt
        except Exception as e:
            logger.debug(f"[PhonePushLite] read dashboard persona failed: {e}")
            return ""

    def _selected_provider_id(self) -> str:
        """填了 provider_id 就用它；留空则走本地模板，不偷用主模型。"""
        return self.provider_id.strip()

    def _provider_display_line(self, idx: int, provider) -> str:
        try:
            meta = provider.meta()
            pid = str(getattr(meta, "id", "") or "")
            name = str(getattr(meta, "name", "") or "")
            ptype = str(getattr(meta, "type", "") or "")
            info = str(getattr(meta, "info", "") or "")
        except Exception:
            cfg = getattr(provider, "provider_config", {}) or {}
            pid = str(cfg.get("id") or "")
            name = str(cfg.get("name") or cfg.get("provider") or "")
            ptype = str(cfg.get("type") or "")
            info = str(cfg.get("model") or cfg.get("api_base") or "")
        parts = [x for x in [name, ptype, info] if x]
        desc = " | ".join(parts) or "LLM Provider"
        return f"{idx}. {desc}\n   provider_id: {pid}"

    def _sample_random_persona_anchor(self, persona_prompt: str) -> str:
        """从素材文本中提取具体的细分生活切片/兴趣/群/APP/事件，随机抽样1-2条作为本次生成的强锚点。"""
        if not persona_prompt:
            return ""
        anchors = []
        current_section = ""
        lines = persona_prompt.splitlines()
        in_examples = False
        in_prohibitions = False
        
        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            if "示例通知:" in line:
                in_examples = True
                continue
            if "禁止内容:" in line:
                in_prohibitions = True
                continue
            if in_examples or in_prohibitions:
                if stripped.endswith(": |") and not line.startswith(" "):
                    in_examples = False
                    in_prohibitions = False
                else:
                    continue
                    
            if not line.startswith(" ") and stripped.endswith(": |"):
                current_section = stripped.split(":")[0].strip()
                continue
                
            if current_section in ["定位", "写法", "生成引导", "世界观", "素材展开原则", "可爱和好笑的方向"]:
                continue
                
            # 提取具体的列表项或细节描述
            if line.startswith("  - ") or line.startswith("    - "):
                clean = stripped.lstrip("- ").strip()
                if len(clean) >= 6:
                    anchors.append(f"【{current_section}】{clean}")
            elif line.startswith("  ") and len(stripped) >= 12 and not stripped.startswith("#"):
                anchors.append(f"【{current_section}】{stripped}")
                
        if not anchors:
            return ""
            
        # 避开最近已经出现在黑名单里的关键词和冷却中的高频物件
        blacklist = self._recent_blacklist_summary(12)
        recent_motifs: Set[str] = set()
        for rp in self._recent_pushes(12):
            if isinstance(rp, dict) and not self._is_fallback_push(rp):
                recent_motifs |= self._push_motif_keys(rp)
        filtered = []
        for a in anchors:
            if recent_motifs and any(
                k in recent_motifs and re.search(pat, a, re.I)
                for k, _lbl, pat in self._PUSH_MOTIF_PATTERNS
            ):
                continue
            key_words = [w for w in re.split(r'[，。、；：\s\(\)（）]+', a) if len(w) >= 3]
            if not any(w in blacklist for w in key_words):
                filtered.append(a)
                
        pool = filtered if filtered else anchors
        picked = random.sample(pool, min(2, len(pool)))
        return "\n".join(f"- {p}" for p in picked)

    async def _roll_push(self, force: bool = False):
        self._debug_mark(last_roll_start_at=self._now_ms(), provider_id=self.provider_id, chance=self.chance, force=force)
        active = self._active_push()
        if active and not force:
            return active
        if (not force) and (not self._allowed_today()):
            self._debug_mark(last_roll_skip="not_allowed_today", stat=self.state.get("stat"))
            return None
        if (not force) and random.random() > self.chance:
            self._debug_mark(last_roll_skip="chance_miss")
            return None
        push = None
        provider_id = self._selected_provider_id()
        if provider_id:
            try:
                constraints = self._sample_generation_constraints()
                self._debug_mark(last_constraints=str(constraints)[:500])
                sys_prompt = (
                    "你是手机推送生成器。只输出合法 JSON，不要 markdown。\n"
                    "\n"
                    "【推送是什么】\n"
                    "推送 = 角色手机屏幕上弹出的一条通知。它来自某个信息源（APP、店铺、社群、朋友消息），角色只是被动看到。\n"
                    "它不是角色本人在说话，不是角色发给任何人的消息，不是对话，不是必须执行的任务。\n"
                    "\n"
                    "【字段规则】\n"
                    "source = 信息源名称。friend_ping 时写具体人名；其他类型写 APP/店铺/社群名。\n"
                    "source 不能是角色本人名字。\n"
                    "title = 短标题，避免永远用“新消息”这种空标题，除非确实是聊天预览。\n"
                    "detail = 锁屏通知预览原文。\n"
                    "- friend_ping：写对方原话或[图片]/[语音]预览，像聊天列表那样。\n"
                    "- APP/店铺/系统：写通知原文，不要第三人称转述。\n"
                    "detail 禁止：第三人称叙述、对角色下行动指令、强迫立刻出门、暧昧陌生人、沉重危机、任务清单。\n"
                    "\n"
                    "【时间硬要求】\n"
                    "必须符合当前时间片。清晨别写夜市午夜，深夜别写早餐早高峰，午间别写通宵场。\n"
                    "工作日/周末气质可不同，但都保持低负担。\n"
                    "\n"
                    "【多样性硬要求】\n"
                    "类型、来源、兴趣点和角度都从素材与当前时间自然生长，不得套用固定候选清单。\n"
                    "不要默认落到火锅、便利店会员这类广告腔，尽量贴合角色自己的兴趣。\n"
                    "同样内容换皮不算新；句式也要换。\n"
                    "书相关内容必须给出具体书名，题材可横跨小说、漫画、工具书、民俗志、食谱、伪学术、恋爱教程和无法归类的怪书；书名允许一本正经地荒谬。不要只写旧书到货或普通书单。\n"
                    "可以是冷门、轻微无用的小事，但要有一点意思：好笑、可爱、让人想截图发给别人看。水表、物业、扣费、设备滤芯这类干巴巴的系统提醒少写。\n家里的猫（煤球、橘子、理理、花卷、花椒、百事、门口）、流浪体抛光机、精灵八音盒可以被卷进推送里，但要是一件奇怪的小事（被邻居拍到、被宠物店吐槽、在小区活动里出洋相），不要写喂食器、猫粮余量、滤芯寿命。\n"
                    "\n"
                    "【通知的写法】\n"
                    "就是锁屏上一条真的通知：source 是 App 名，detail 一到两句，读完就懂，不写成小故事。\n"
                    "每个 App 用指定的那种性格说话。好玩来自：App 一本正经地误会他的生活、数据精确得离谱、他运气好到不正常、语气本身好笑。\n"
                    "不用每条都离奇，有的只是语气有意思就够了。不要叫他来拿、来取、给你留着，通知不等他回。\n"
                    "活动、比赛、抽奖可以停在某个阶段（报名成功、分组公布、开奖、领奖），不必一次讲完。\n"
                    "\n"
                    "【一次写多条】\n"
                    "写 5 条彼此题材不同的候选通知，写完自己比较一下，best 填最想截图发给别人看的那条的序号（从0开始）。\n"
                    '输出 schema：{"candidates":[{"type":"app","source":"","title":"","detail":"","interest_tags":[""],"urgency":"low"}],"best":0}'
                )
                persona_prompt = await self._dashboard_persona_prompt(self.sms_persona_id)
                random_anchor = self._sample_random_persona_anchor(persona_prompt)
                anchor_instruction = f"【本次随机命中的素材事件/切入点（必须基于以下内容发散推导通知）】\n{random_anchor}\n\n" if random_anchor else ""
                self._debug_mark(last_apps=[])
                prompt = (
                    f"现在时间：{constraints.get('now_str') or datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
                    f"日期类型：{constraints.get('day_tag') or ''}（{constraints.get('clock') or datetime.now().strftime('%H:%M')}）\n"
                    f"角色名：{self.character_name}\n\n"
                    f"{anchor_instruction}"
                    f"【本条硬规则】\n"
                    f"- 通知来源（source）和内容完全从【AstrBot当前人格｜素材推送】与当前时间自由生长，不设固定 App 池子，怎么好玩怎么来\n"
                    f"- 通知里提到的人物、店铺、地点、宠物从【AstrBot当前人格｜素材推送】里取，禁止自创不在素材里的同事私信\n"
                    f"- 对照下方最近真实推送判断是否同题换皮，重复就另找素材里的新方向\n"
                    f"- 最近10条已出现的宽主题进入冷却；优先选黑名单中尚未出现的生活领域，不能只替换来源、商品、地点或数字\n"
                    f"- 书相关内容禁止默认回落到旧书店、绝版书、天文图册、宇宙科普；如果近期已经出现，必须换载体与题材\n"
                    f"- 书讯可来自新书出版、小说/诗歌/散文/人文/传记/实用读物、作者访谈、读书会、图书馆借阅、有声书或电子书更新等，但不要把这行当固定候选池，优先从人格素材自然生长\n\n"
                    f"【AstrBot当前人格｜只作素材，不决定句式】\n{persona_prompt or '未读取到仪表盘人格；请依靠下方补充设定与强制约束。'}\n\n"
                    f"【手机推送专用补充，可留空】\n{self.character_brief or '无。'}\n\n"
                    f"【关系/边界补充，可留空】\n{self.relationship_brief or '推送不能替用户安排现实行动。'}\n\n"
                    f"【世界观边界补充，可留空】\n{self.world_background or '推送只能来自角色手机可接触的信息源，不能突破物理边界。'}\n\n"
                    f"【额外NPC/信息源，可留空】\n{self.npc_pool or '无。'}\n\n"
                    f"【额外兴趣提示，可留空】\n{self.interest_pool or '无。'}\n\n"
                    f"【推送风格】\n{self.push_style or '短、轻、生活化，有一点可玩性；不是剧情大纲。'}\n\n"
                    f"【最近黑名单，不是范文】\n{self._recent_blacklist_summary(10)}\n\n"
                    "【重复控制】不要输出与黑名单同来源、同类型、同关键词堆叠的内容；不要复用“有空来不/半价到店/限定加赠”这类固定广告腔。\n\n"
                    f"【禁止事项】\n{self.forbidden_rules or '禁止危机绑架；禁止暧昧第三者；禁止强制行动；禁止小作文。'}\n\n"
                    "请严格按上面的素材和硬规则，给每个抽到的 App 各写一条通知："
                )
                resp = await self.context.llm_generate(chat_provider_id=provider_id, prompt=prompt, system_prompt=sys_prompt)
                raw = (resp.completion_text or "").strip()
                if raw.startswith("```"):
                    m = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", raw, re.I)
                    if m:
                        raw = m.group(1).strip()
                if not raw.startswith("{"):
                    raw = raw[raw.find("{"): raw.rfind("}") + 1]
                obj = json.loads(raw)
                obj["updated_at"] = self._now_ms()
                # 跳过的第一反应只留在 debug 里给人看，不进推送本体
                self._debug_mark(last_discarded=[str(x)[:60] for x in (obj.get("discarded") or [])][:3])
                push = self._pick_candidate(obj)
                # _sanitize 判死（写成熟人私信、撞时段软禁词、缺字段）时，
                # 以前直接落兜底池，一次重抽机会都不给。模型明明在正常工作，
                # 通知栏却全是罐头，多半就是从这个口子漏出去的
                reject_note = ""
                if not push:
                    reject_note = (
                        "上一条被判废：它用了不属于当前时段的说法、含有禁用词，或者字段不全。"
                        "朋友来消息时 type 写 friend_ping，source 写对方名字。"
                    )
                    self._debug_mark(last_provider_sanitize_reject=str(obj)[:300])
                if (not push) or self._is_too_similar_recent(push):
                    if push:
                        self._debug_mark(last_provider_too_similar=True, rejected_push=str(push)[:400])
                    try:
                        retry_prompt = (
                            prompt
                            + "\n\n【重抽约束】"
                            + (reject_note or "上一条太相似，已作废。")
                            + "\n换一个素材里提到过但这次没用到的方向。"
                            + "\n请完全换一条，不要沿用被拒内容。"
                        )
                        resp2 = await self.context.llm_generate(chat_provider_id=provider_id, prompt=retry_prompt, system_prompt=sys_prompt)
                        raw2 = (resp2.completion_text or "").strip()
                        if raw2.startswith("```"):
                            m2 = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", raw2, re.I)
                            if m2:
                                raw2 = m2.group(1).strip()
                        if not raw2.startswith("{"):
                            raw2 = raw2[raw2.find("{"): raw2.rfind("}") + 1]
                        obj2 = json.loads(raw2)
                        obj2["updated_at"] = self._now_ms()
                        push2 = self._pick_candidate(obj2)
                        if push2 and not self._is_too_similar_recent(push2):
                            push = push2
                            raw = raw2
                        elif push2:
                            # 相似就是相似，不能因“这是模型现写的”就放行。
                            # 旧逻辑会接受第二次换皮结果，正是同类通知反复出现的口子。
                            push = None
                            self._debug_mark(
                                last_provider_retry_similar=True,
                                rejected_similar_retry=str(push2)[:400],
                            )
                        else:
                            push = None
                            self._debug_mark(last_provider_retry_similar=True, rejected_push2=str(push2)[:400])
                    except Exception as e2:
                        push = None
                        self._debug_mark(last_provider_retry_error=str(e2)[:300])
                self._debug_mark(last_provider_ok=bool(push), last_provider_raw=raw[:500], last_constraints=str(constraints)[:500])
            except Exception as e:
                self._debug_mark(last_provider_error=str(e)[:500])
                logger.debug(f"[PhonePushLite] provider roll failed: {e}")
        if not push:
            # 兜底罐头池已删除。生成失败就当这一轮没有通知，
            # 宁可通知栏安静，也不要那十几条固定文案冒出来
            self._debug_mark(last_roll_result="no_push_no_fallback")
            return None
        if push:
            self._debug_mark(last_roll_result="push_ready", last_push_preview=str(push)[:500])
            self.state["active_push"] = push
            try:
                self._sms_from_friend_push(push)
            except Exception as e:
                logger.debug(f"[PhonePushLite] sms from push failed: {e}")
            if force:
                # 手动抽卡用于测试/覆盖，不占用自动推送的日上限和冷却。
                self.state["manual_roll_last_at"] = self._now_ms()
            else:
                self._mark_rolled()
            self._save_state()
        return push


    # ==================== 短信线程（最小可用） ====================

    def _sms_threads(self) -> Dict[str, Any]:
        th = self.state.get("sms_threads")
        if not isinstance(th, dict):
            th = {}
            self.state["sms_threads"] = th
        return th

    def _sms_contact_key(self, name: str) -> str:
        return str(name or "").strip()[:24]

    def _sms_get_thread(self, contact: str) -> Dict[str, Any] | None:
        key = self._sms_contact_key(contact)
        if not key:
            return None
        th = self._sms_threads().get(key)
        return th if isinstance(th, dict) else None

    def _sms_touch_thread(self, contact: str) -> Dict[str, Any]:
        key = self._sms_contact_key(contact)
        if key in self._sms_banned_contacts() or (
            key not in self.npc_contacts and not isinstance(self._sms_threads().get(key), dict)
        ):
            # 禁止重建非 NPC 或垃圾线程
            dummy = {
                "contact": key,
                "status": "closed",
                "unread": 0,
                "round": 0,
                "updated_at": self._now_ms(),
                "last_injected_at": 0,
                "inject_count": 0,
                "awaiting_npc": False,
                "messages": [],
            }
            return dummy
        threads = self._sms_threads()
        th = threads.get(key)
        if not isinstance(th, dict):
            th = {
                "contact": key,
                "status": "unread",  # unread / open / closed
                "unread": 0,
                "round": 0,
                "updated_at": self._now_ms(),
                "last_injected_at": 0,
                "inject_count": 0,
                "awaiting_npc": False,
                "messages": [],
            }
            threads[key] = th
        # 限制线程数量：按 updated_at 淘汰最旧
        if len(threads) > max(1, self.sms_max_threads):
            ordered = sorted(threads.items(), key=lambda kv: int((kv[1] or {}).get("updated_at") or 0))
            for old_k, _ in ordered[: max(0, len(threads) - self.sms_max_threads)]:
                if old_k != key:
                    threads.pop(old_k, None)
        return th

    def _sms_append(self, contact: str, role: str, text: str, meta: Dict[str, Any] | None = None) -> Dict[str, Any] | None:
        if not self.sms_enabled:
            return None
        key = self._sms_contact_key(contact)
        body = str(text or "").strip()
        if not key or not body:
            return None
        if key not in self.npc_contacts:
            # 已存在的线程本身就是合法联系人凭证。人格白名单是懒加载的，
            # 只有掷骰命中那一轮才会刷新，之前直接在这里 return None，
            # 角色回的短信就被静默丢掉、未读红点也摘不掉。
            if isinstance(self._sms_threads().get(key), dict):
                self.npc_contacts.add(key)
            else:
                self._debug_mark(last_sms_append_reject=f"{role}:{key}")
                return None
        th = self._sms_touch_thread(key)
        msg = {
            "role": role,  # npc / me
            "text": body[:300],
            "at": self._now_ms(),
        }
        if isinstance(meta, dict):
            msg["meta"] = {k: v for k, v in meta.items() if k in {"push_type", "from_push", "from_share", "tag"}}
        msgs = th.get("messages")
        if not isinstance(msgs, list):
            msgs = []
        msgs.append(msg)
        th["messages"] = msgs[-max(1, self.sms_max_messages):]
        th["updated_at"] = self._now_ms()
        if role == "npc":
            th["unread"] = int(th.get("unread") or 0) + 1
            th["status"] = "unread" if th.get("status") != "open" else "open"
            th["awaiting_npc"] = False
        elif role == "me":
            th["unread"] = 0
            th["status"] = "open"
            th["round"] = int(th.get("round") or 0) + 1
            # 未超轮次时，有概率等 NPC 再回
            if int(th.get("round") or 0) < max(1, self.sms_max_rounds) and random.random() < self.sms_npc_reply_chance:
                th["awaiting_npc"] = True
            else:
                th["awaiting_npc"] = False
                if int(th.get("round") or 0) >= max(1, self.sms_max_rounds):
                    th["status"] = "closed"
        self._sms_threads()[key] = th
        self._save_state()
        return th

    def _sms_from_friend_push(self, push: Dict[str, Any] | None) -> None:
        """friend_ping 推送落到短信线程。"""
        if not self.sms_enabled or not isinstance(push, dict):
            return
        if str(push.get("type") or "") != "friend_ping":
            return
        contact = self._sms_contact_key(push.get("source") or "")
        detail = str(push.get("detail") or push.get("title") or "").strip()
        if not contact or not detail or not self._is_npc_contact(contact):
            return
        th = self._sms_get_thread(contact)
        # 避免同一条 push 重复入账
        push_id = f"{push.get('updated_at')}:{detail[:40]}"
        if th and isinstance(th.get("messages"), list):
            for m in th["messages"][-5:]:
                if isinstance(m, dict) and (m.get("meta") or {}).get("from_push") == push_id:
                    return
        self._sms_append(contact, "npc", detail, meta={"from_push": push_id, "push_type": "friend_ping"})
        # 入收件箱待注入一次
        pending = self.state.get("sms_inbox_pending")
        if not isinstance(pending, list):
            pending = []
        if contact not in pending:
            pending.append(contact)
        self.state["sms_inbox_pending"] = pending[-20:]
        self._save_state()

    def _sms_mark_read(self, contact: str, close: bool = False) -> bool:
        th = self._sms_get_thread(contact)
        if not th:
            return False
        th["unread"] = 0
        th["status"] = "closed" if close else "open"
        th["awaiting_npc"] = False
        # 不动 updated_at：它代表"最后一条消息什么时候来的"，是列表排序依据。
        # 之前在这里刷成 now，导致只要读一下旧会话就被顶到列表最前面，
        # 新短信反而被挤到下面。已读时间单独记，不参与排序。
        th["read_at"] = self._now_ms()
        self._save_state()
        return True

    def _backfill_npc_sms(self) -> int:
        """把历史里生成过、但没落进短信池的 NPC 推送补齐。"""
        if not self.sms_enabled:
            return 0
        changed = 0
        for entry in (self.state.get("history") or []):
            push = entry.get("push") if isinstance(entry, dict) else None
            if isinstance(push, dict) and str(push.get("type") or "") == "friend_ping":
                before = len(self._sms_threads())
                self._sms_from_friend_push(push)
                changed += max(0, len(self._sms_threads()) - before)
        if changed:
            self._save_state()
        return changed

    def _fmt_sms_time(self, ms) -> str:
        try:
            ms = int(ms or 0)
            if ms <= 0:
                return ""
            if ms < 10_000_000_000:
                ms *= 1000
            lt = time.localtime(ms / 1000.0)
            now = time.localtime()
            hm = time.strftime("%H:%M", lt)
            if (lt.tm_year, lt.tm_yday) == (now.tm_year, now.tm_yday):
                return f"今天 {hm}"
            yday = time.localtime(time.time() - 86400)
            if (lt.tm_year, lt.tm_yday) == (yday.tm_year, yday.tm_yday):
                return f"昨天 {hm}"
            if lt.tm_year == now.tm_year:
                return time.strftime("%m-%d %H:%M", lt)
            return time.strftime("%Y-%m-%d %H:%M", lt)
        except Exception:
            return ""

    def _sms_brief_for_inject(self, limit: int = 3) -> str:
        if not self.sms_enabled:
            return ""
        self._purge_banned_sms(self.state)
        threads = self._sms_threads()
        if not threads:
            return ""
        banned = self._sms_banned_contacts()
        # 优先未读 / 待注入
        pending = self.state.get("sms_inbox_pending")
        if not isinstance(pending, list):
            pending = []
        pending = [x for x in pending if str(x) not in banned]
        def _handled(th: dict) -> bool:
            """已经处理过的会话不再注入：未读为 0，或最后一条是我发的。
            以前只看 pending 名单，回过信之后名单还没消费掉，
            于是又把回信之前的旧快照灌一遍，出现「未读1」和已回内容对不上。"""
            if not isinstance(th, dict):
                return True
            if str(th.get("status") or "") == "closed":
                return True
            if int(th.get("unread") or 0) <= 0:
                return True
            msgs = th.get("messages") if isinstance(th.get("messages"), list) else []
            last_npc_at = 0
            for m in reversed(msgs):
                if isinstance(m, dict) and m.get("role") in ("npc", "me"):
                    if m.get("role") == "me":
                        return True
                    last_npc_at = int(m.get("at") or 0)
                    break
            if not last_npc_at:
                return True
            # 真正的一次性：这条 npc 消息之后已经注入过一次，就不再注入。
            # 以前 pending 消费掉了，但 unread 还挂着，下面那段"补最近未读"
            # 每轮又把同一条捞回来，看着就像注入没停。
            if int(th.get("last_injected_at") or 0) >= last_npc_at:
                return True
            return False

        items = []
        stale = []
        for name in pending:
            if str(name) in banned:
                continue
            th = threads.get(name)
            if not isinstance(th, dict):
                stale.append(name)
                continue
            if _handled(th):
                stale.append(name)
                continue
            items.append((name, th))
        if stale:
            keep = [x for x in (self.state.get("sms_inbox_pending") or []) if x not in set(stale)]
            self.state["sms_inbox_pending"] = keep
            self._save_state()
            self._debug_mark(last_sms_pending_dropped=",".join(str(x) for x in stale)[:120])
        # 再补最近未读
        if len(items) < limit:
            rest = sorted(
                [
                    (k, v)
                    for k, v in threads.items()
                    if isinstance(v, dict)
                    and str(k) not in banned
                    and int(v.get("unread") or 0) > 0
                ],
                key=lambda kv: int(kv[1].get("updated_at") or 0),
                reverse=True,
            )
            for k, v in rest:
                if _handled(v):
                    continue
                if all(k != x[0] for x in items):
                    items.append((k, v))
                if len(items) >= limit:
                    break
        if not items:
            # 以前这里会注入“最近我回过谁”的短记忆。现在回短信的动作会以
            # SMS_RECEIPT 回执的形式留在对话历史里，我自己回头就能看见，
            # 不需要每轮再塞一遍。没有未读就什么都不注入。
            return ""

        lines = [
            f"\n[{self.TAG_SMS}]",
            "新短信，可回可不回。要处理就写标签：",
            "[sms_reply:名字]回信内容　｜　[sms_read:名字] 看过了不回　｜　[sms_close:名字] 这事聊完了，对方不用再来",
        ]
        touched = []
        for name, th in items[:limit]:
            msgs = th.get("messages") if isinstance(th.get("messages"), list) else []
            last_npc = ""
            last_npc_at = 0
            for m in reversed(msgs):
                if isinstance(m, dict) and m.get("role") == "npc":
                    last_npc = str(m.get("text") or "")
                    last_npc_at = int(m.get("at") or th.get("updated_at") or 0)
                    break
            when = self._fmt_sms_time(last_npc_at or th.get("updated_at") or 0)
            when_s = f"，{when}" if when else ""
            lines.append(f"- {name}{('（' + when.strip() + '）') if when else ''}：{last_npc[:120]}")
            # 上文只补我上次回过的那句，用来接话；不重复贴刚才那条新短信
            for m in reversed(msgs[:-1] if msgs else []):
                if isinstance(m, dict) and m.get("role") == "me":
                    lines.append(f"  · 我上次回：{str(m.get('text') or '')[:60]}")
                    break
            # 注入到模型这一刻就算我已经看见：前端红点立即清零，
            # 不要求我本轮一定回信；回不回是对话行为，不是阅读状态。
            th["inject_count"] = int(th.get("inject_count") or 0) + 1
            th["last_injected_at"] = self._now_ms()
            th["unread"] = 0
            if str(th.get("status") or "") != "closed":
                th["status"] = "open"
            th["read_at"] = self._now_ms()
            touched.append(name)
        # 消费 pending：注入过一次就移出，避免每轮狂灌
        if touched:
            pending2 = [x for x in pending if x not in set(touched)]
            self.state["sms_inbox_pending"] = pending2
            self._save_state()
        lines.append("")
        return "\n".join(lines)

    # ==================== 短信渲染（ins 私信风格） ====================
    SMS_UNREAD_MARK = "●"
    SMS_MAX_BLOCKS = 24

    def _sms_rel_time(self, ms: int) -> str:
        """ins 那种相对时间：刚刚 / 23分钟 / 3小时 / 2天。"""
        try:
            ms = int(ms or 0)
        except Exception:
            ms = 0
        if ms <= 0:
            return ""
        delta = max(0, self._now_ms() - ms) // 1000
        if delta < 60:
            return "刚刚"
        if delta < 3600:
            return f"{delta // 60}分钟"
        if delta < 86400:
            return f"{delta // 3600}小时"
        if delta < 86400 * 30:
            return f"{delta // 86400}天"
        return f"{delta // (86400 * 30)}个月"

    def _sms_list_blocks(self, limit: int = 12) -> list:
        """收件箱：一条会话一个块，逐块发送，不再挤成一整段。"""
        threads = self._sms_threads()
        if not threads:
            return ["📮 短信箱\n还没有人给我发消息"]
        rows = sorted(
            threads.items(),
            key=lambda kv: int((kv[1] or {}).get("updated_at") or 0),
            reverse=True,
        )
        unread_total = sum(int((v or {}).get("unread") or 0) for _, v in rows)
        head = "📮 短信箱"
        if unread_total:
            head += f"　{self.SMS_UNREAD_MARK} {unread_total} 条未读"
        blocks = [head]
        for name, th in rows[:limit]:
            if not isinstance(th, dict):
                continue
            msgs = th.get("messages") if isinstance(th.get("messages"), list) else []
            last = msgs[-1] if msgs else {}
            preview = str((last or {}).get("text") or "").replace("\n", " ")[:34]
            who = "我：" if (last or {}).get("role") == "me" else ""
            unread = int(th.get("unread") or 0)
            rel = self._sms_rel_time(th.get("updated_at"))
            mark = f"{self.SMS_UNREAD_MARK} " if unread else ""
            tail = rel or ""
            if int(th.get("round") or 0):
                tail = f"{tail}　·　{int(th.get('round'))}轮" if tail else f"{int(th.get('round'))}轮"
            if str(th.get("status") or "") == "closed":
                tail = f"{tail}　·　已结束" if tail else "已结束"
            lines = [f"{mark}{name}"]
            if preview:
                lines.append(f"　{who}{preview}")
            if tail:
                lines.append(f"　{tail}")
            blocks.append("\n".join(lines))
        blocks.append("点开某条：/短信 名字")
        return blocks

    def _sms_list_text(self, limit: int = 12) -> str:
        return "\n\n".join(self._sms_list_blocks(limit))

    def _sms_thread_blocks(self, contact: str) -> list:
        """会话详情：一条消息一个块，左右用前缀区分，像私信一样一条条来。"""
        th = self._sms_get_thread(contact)
        if not th:
            return [f"📮 找不到和「{contact}」的短信"]
        name = th.get("contact") or contact
        unread = int(th.get("unread") or 0)
        head = f"📮 {name}"
        if unread:
            head += f"　{self.SMS_UNREAD_MARK} {unread}"
        if str(th.get("status") or "") == "closed":
            head += "　·　已结束"
        blocks = [head]
        msgs = [m for m in (th.get("messages") or []) if isinstance(m, dict)]
        last_day = ""
        for m in msgs[-20:]:
            at = int(m.get("at") or 0)
            day = ""
            if at:
                dt = datetime.fromtimestamp(at / 1000)
                day = dt.strftime("%m月%d日")
                clock = dt.strftime("%H:%M")
            else:
                clock = "--:--"
            if day and day != last_day:
                blocks.append(f"— {day} —")
                last_day = day
            text = str(m.get("text") or "").strip()
            if m.get("role") == "me":
                blocks.append(f"　　　　我 · {clock}\n　　　　{text}")
            else:
                blocks.append(f"{name} · {clock}\n{text}")
        if len(blocks) == 1:
            blocks.append("这条还是空的")
        return blocks

    def _sms_thread_text(self, contact: str) -> str:
        return "\n\n".join(self._sms_thread_blocks(contact))[:3500]

    def _sms_extract_tags(self, text: str) -> list:
        s = str(text or "")
        found = []
        for m in re.finditer(r"\[sms_reply[:：]\s*([^\]]+?)\]\s*(.*)", s, flags=re.I):
            contact = m.group(1).strip()
            body = (m.group(2) or "").strip()
            # body 只取到下一标签或行尾段落
            body = re.split(r"\[sms_", body, maxsplit=1)[0].strip()
            if contact and body:
                found.append(("reply", contact, body))
        for m in re.finditer(r"\[sms_read[:：]\s*([^\]]+?)\]", s, flags=re.I):
            found.append(("read", m.group(1).strip(), ""))
        for m in re.finditer(r"\[sms_close[:：]\s*([^\]]+?)\]", s, flags=re.I):
            found.append(("close", m.group(1).strip(), ""))
        return found

    SMS_RECEIPT_OPEN = "⟦短信⟧"
    SMS_RECEIPT_CLOSE = "⟦/短信⟧"

    def _sms_receipt_block(self, tags: list) -> str:
        """把这一轮的短信动作写成回执。只给未来的我看，不给用户看。"""
        if not tags:
            return ""
        lines = []
        for kind, contact, body in tags:
            contact = str(contact or "").strip()
            if not contact:
                continue
            last_npc = ""
            th = self._sms_get_thread(contact)
            for m in reversed((th or {}).get("messages") or []):
                if isinstance(m, dict) and m.get("role") == "npc":
                    last_npc = str(m.get("text") or "")
                    break
            if last_npc:
                lines.append(f"[{contact}]：{last_npc[:60]}")
            if kind == "reply":
                lines.append(f"[我回]：{str(body or '')[:60]}")
            elif kind == "read":
                lines.append("[我]：已读，没回")
            elif kind == "close":
                lines.append("[我]：这条聊完了")
        if not lines:
            return ""
        return self.SMS_RECEIPT_OPEN + "\n" + "\n".join(lines) + "\n" + self.SMS_RECEIPT_CLOSE

    def _sms_strip_receipt(self, text: str) -> str:
        s = str(text or "")
        s = re.sub(
            re.escape(self.SMS_RECEIPT_OPEN) + r".*?" + re.escape(self.SMS_RECEIPT_CLOSE),
            "",
            s,
            flags=re.S,
        )
        # 收尾不全时兜底：从开标记吃到结尾
        s = re.sub(re.escape(self.SMS_RECEIPT_OPEN) + r".*", "", s, flags=re.S)
        return re.sub(r"\n{3,}", "\n\n", s).strip()

    def _sms_strip_tags(self, text: str) -> str:
        s = str(text or "")
        s = re.sub(r"\[sms_reply[:：]\s*[^\]]+\]\s*.*", "", s, flags=re.I)
        s = re.sub(r"\[sms_read[:：]\s*[^\]]+\]", "", s, flags=re.I)
        s = re.sub(r"\[sms_close[:：]\s*[^\]]+\]", "", s, flags=re.I)
        # 清理多余空行
        s = re.sub(r"\n{3,}", "\n\n", s).strip()
        return s

    async def _sms_generate_npc_reply(self, contact: str) -> str | None:
        th = self._sms_get_thread(contact)
        if not th:
            return None
        msgs = th.get("messages") if isinstance(th.get("messages"), list) else []
        history_lines = []
        for m in msgs[-6:]:
            if not isinstance(m, dict):
                continue
            who = contact if m.get("role") == "npc" else self.character_name
            history_lines.append(f"{who}: {m.get('text')}")
        history = "\n".join(history_lines) or "(空)"
        provider_id = self._selected_provider_id()
        # 回信也得是同一个人在说话。以前这里不喂素材，
        # 于是主动那条很有职业味，一回信就退回成谁都能说的通用腔。
        style = ""
        try:
            persona_prompt = await self._dashboard_persona_prompt(self.sms_persona_id)
            style = self._persona_style_block(contact, persona_prompt)
            if not style and self.npc_pool:
                style = self._persona_style_block(contact, self.npc_pool)
            if not style:
                open_clause = self._persona_open_clause or (
                    self._extract_persona_open_clause(self.npc_pool)
                    if self.npc_pool
                    else ""
                )
                if open_clause:
                    style = (
                        f"你叫「{contact}」，属于素材里说的这一类朋友，"
                        "行当从名字里读出来，照下面这段共同底色说话：\n" + open_clause
                    )
        except Exception as e:
            self._debug_mark(last_sms_style_error=str(e)[:200])
        sys_prompt = (
            "你在扮演角色手机里的联系人，只生成下一句短信原文。\n"
            "要求：像真人短讯，1-2句，口语，不要旁白，不要引号，不要markdown，不要替角色本人说话。\n"
            "你的行当和打字习惯要和你之前那几条一致，别换腔调。\n"
            "话题该结束就结束，一句「行，那就这样」也是合理的回复；"
            "不要为了把对话撑下去而硬找话说。\n"
            "不要强迫见面，不要暧昧越界，不要沉重危机，不要嘱咐他吃饭休息。"
        )
        prompt = (
            f"现在时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
            f"你的身份：{contact}\n"
            f"对方：{self.character_name}\n\n"
            f"【你是个什么人｜必须照此说话】\n{style or '素材里没有细则，按普通熟人处理。'}\n\n"
            f"最近短信：\n{history}\n\n"
            "请只输出你作为联系人要发的下一句短信："
        )
        if provider_id:
            try:
                resp = await self.context.llm_generate(chat_provider_id=provider_id, prompt=prompt, system_prompt=sys_prompt)
                raw = (resp.completion_text or "").strip().strip('"').strip("'")
                raw = raw.splitlines()[0].strip() if raw else ""
                # 回信过去不过质检，「记得吃饭」「不着急你有空来拿」这类
                # 在主动消息里被拦掉的句子，从回信这个口子照样能出去
                if raw and not self._npc_line_rejected(raw, contact):
                    return raw[:200]
                if raw:
                    self._debug_mark(last_sms_reply_reject=raw[:120])
            except Exception as e:
                self._debug_mark(last_sms_npc_error=str(e)[:300])
        # 模型没给出可用的一句就不回。宁可这轮空着，
        # 也不发「收到」「行，那先这样」这种谁都能说的壳子
        self._debug_mark(last_sms_reply_skip="no_usable_line")
        return ""

    async def _sms_process_pending_npc(self):
        if not self.sms_enabled:
            return
        threads = self._sms_threads()
        for name, th in list(threads.items()):
            if not isinstance(th, dict) or not th.get("awaiting_npc"):
                continue
            if th.get("status") == "closed":
                th["awaiting_npc"] = False
                continue
            # 简单节流：回完至少隔 20 秒
            last_at = 0
            msgs = th.get("messages") if isinstance(th.get("messages"), list) else []
            if msgs:
                last_at = int((msgs[-1] or {}).get("at") or 0)
            if last_at and self._minutes_since(last_at) < (20 / 60):
                continue
            reply = await self._sms_generate_npc_reply(name)
            if not reply:
                th["awaiting_npc"] = False
                continue
            self._sms_append(name, "npc", reply, meta={"tag": "npc_followup"})
            pending = self.state.get("sms_inbox_pending")
            if not isinstance(pending, list):
                pending = []
            if name not in pending:
                pending.append(name)
            self.state["sms_inbox_pending"] = pending[-20:]
            self._save_state()
            self._debug_mark(last_sms_npc_reply=f"{name}:{reply[:80]}")


    def _wants_history_context(self, text: str) -> bool:
        s = str(text or "")
        keys = ["历史推送", "之前的推送", "之前推送", "以前的推送", "刚才手机", "手机亮过", "亮了什么", "通知历史", "上一条推送", "上条推送", "前一条推送", "你还能看到之前"]
        return any(k in s for k in keys)

    def _brief_push_line(self, push: Dict[str, Any] | None) -> str:
        if not isinstance(push, dict) or not push:
            return ""
        src = str(push.get("source") or push.get("type") or "未知来源").strip()
        title = str(push.get("title") or "").strip()
        detail = str(push.get("detail") or "").strip()
        line = src
        if title:
            line += f"｜{title}"
        if detail:
            line += f"：{detail}"
        return line[:220]


    def _format_context(self, push: Dict[str, Any]):
        line = f"{push.get('source','手机')}：{push.get('detail') or push.get('title') or ''}"[:300]
        return (
            f"\n[{self.TAG_PUSH}]\n"
            f"我手机上新来的一条通知。觉得有意思就跟{self.user_label}讲讲，"
            "不感兴趣就放着。这段说明和标题不要出现在回复里。\n"
            f"通知内容：{line}\n"
        )

    def _maybe_start_background_roll(self):
        """错位注入：当前轮不等小模型。没有 ready 推送时，只在后台准备下一条。"""
        try:
            if self._active_push():
                return
            if not self._allowed_today():
                return
            if self._roll_task and not self._roll_task.done():
                return
            self._roll_task = asyncio.create_task(self._roll_push())
            logger.debug("[PhonePushLite] background roll scheduled")
        except Exception as e:
            logger.debug(f"[PhonePushLite] schedule background roll failed: {e}")

    def _land_context(self, req, user_text: str, block: str) -> str:
        """两条腿走：有用户消息就挂在这一轮 user 消息后面（进历史，后续几轮还能翻到）；
        没有用户消息（例如自唤醒/定时主动开口）就退回 system_prompt。"""
        landed = "system"
        if self.push_land_in_user_message and str(user_text or "").strip():
            try:
                part = TextPart(
                    text=self.USER_TAIL_HEADER_TPL.format(
                        u=self.user_label, fence=self.INJECT_FENCE
                    )
                    + block
                )
                if not self.push_persist_in_history:
                    part = part.mark_as_temp()
                req.extra_user_content_parts.append(part)
                landed = "user_tail"
            except Exception as e:
                logger.debug(f"[PhonePushLite] land in user message failed: {e}")
                landed = "system"
        if landed == "system":
            req.system_prompt = (req.system_prompt or "") + block
        return landed

    @filter.on_llm_request(priority=1800)
    async def inject_phone_push(self, event: AstrMessageEvent, req: ProviderRequest):
        """把手机推送/历史放进 system_prompt，不走会外显的 runtime_context/extra parts。"""
        try:
            self._debug_mark(last_hook_at=self._now_ms(), last_event_text=(event.message_str or "")[:120])
            if not self._is_target(event):
                self._debug_mark(last_hook_skip="not_target")
                return
            text = event.message_str or ""
            # 群聊只关闭普通手机推送，短信桥接仍需在群聊事件中运行
            group_push_blocked = self._is_group_event(event) and not self.inject_in_groups
            if self._is_command_like(event, text):
                self._debug_mark(last_hook_skip="command_like")
                return
            # auto_inject_active_push=false 时：不注入通知栏推送，但短信/NPC 续聊仍可跑
            allow_push_inject = bool(self.auto_inject_active_push and not group_push_blocked)
            existing = "\n".join([text, req.prompt or "", req.system_prompt or ""])
            if self.TAG_PUSH in existing or self.TAG_HIST in existing or self.TAG_SMS in existing:
                self._debug_mark(last_hook_skip="existing_context")
                return

            ctx_parts = []
            pending_history = bool(self.state.get("pending_history_inject"))
            if pending_history and allow_push_inject:
                ctx_parts.append(self._format_history_context())
                self.state["pending_history_inject"] = False

            # 只同步前端短信池，默认不把短信递给模型，也不自动替 NPC 续聊
            self._backfill_npc_sms()
            # 独立 NPC 通道：与通知栏推送互不影响，群聊/关闭注入时同样运行
            self._maybe_start_npc_roll()
            if self.sms_inject_to_model:
                try:
                    await self._sms_process_pending_npc()
                    sms_ctx = self._sms_brief_for_inject(3)
                    if sms_ctx and self.TAG_SMS not in existing:
                        ctx_parts.append(sms_ctx)
                except Exception as e:
                    logger.debug(f"[PhonePushLite] sms inject failed: {e}")

            push = self._active_push()
            injected_push = False
            if allow_push_inject:
                if push and self._should_inject_push(push):
                    ctx_parts.append(self._format_context(push))
                    self._mark_push_delivered(push)
                    injected_push = True
                elif push and not self._should_inject_push(push):
                    self._push_to_history(push, reason="consumed_stale")
                    self.state["active_push"] = None
                    self._save_state()
                    self._maybe_start_background_roll()
                elif not push:
                    self._maybe_start_background_roll()
            else:
                if not push:
                    self._maybe_start_background_roll()
                self._debug_mark(last_hook_action="auto_inject_disabled_sms_only")

            if ctx_parts:
                block = "\n".join(ctx_parts)
                landed = self._land_context(req, text, block)
                self._save_state()
                self._debug_mark(last_hook_action=f"injected_{landed}", pending_history=pending_history, active_push=injected_push, allow_push_inject=allow_push_inject)
            else:
                self._debug_mark(last_hook_action="nothing_to_inject", pending_history=pending_history, active_push=False, allow_push_inject=allow_push_inject)
        except Exception as e:
            logger.warning(f"[PhonePushLite] inject failed: {e}")


    @filter.on_llm_response(priority=20)
    async def capture_sms_tags(self, event: AstrMessageEvent, response):
        """捕获主人格短信标签，写入线程；尽量从可见文本剥离。"""
        try:
            if not self.sms_enabled:
                return
            if not self._is_target(event):
                return
            text = ""
            try:
                text = getattr(response, "completion_text", None) or ""
            except Exception:
                text = ""
            if not text:
                # fallback result chain
                try:
                    result = event.get_result()
                    if result and getattr(result, "chain", None):
                        chunks = []
                        for comp in result.chain:
                            if hasattr(comp, "text"):
                                chunks.append(str(comp.text))
                        text = "\n".join(chunks)
                except Exception:
                    text = ""
            tags = self._sms_extract_tags(text)
            if not tags:
                return
            for kind, contact, body in tags:
                if kind == "reply":
                    self._sms_append(contact, "me", body, meta={"tag": "sms_reply"})
                    self._debug_mark(last_sms_me_reply=f"{contact}:{body[:80]}")
                elif kind == "read":
                    self._sms_mark_read(contact, close=False)
                    self._debug_mark(last_sms_read=contact)
                elif kind == "close":
                    self._sms_mark_read(contact, close=True)
                    self._debug_mark(last_sms_close=contact)
            # 标签不进历史，但动作要留痕：换成一段回执，
            # 它会随 assistant 消息一起存进对话历史，下一轮我自己看得见，
            # 于是不必再靠"最近我回过谁"重复注入。用户侧在 decorating 阶段剥掉。
            cleaned = self._sms_strip_tags(text)
            receipt = self._sms_receipt_block(tags)
            if receipt:
                cleaned = (cleaned + "\n\n" + receipt).strip()
            try:
                if hasattr(response, "completion_text"):
                    response.completion_text = cleaned
            except Exception:
                pass
            event.set_extra("phone_push_sms_cleaned", cleaned)
        except Exception as e:
            logger.debug(f"[PhonePushLite] capture sms tags failed: {e}")

    def _scrub_inject_leak(self, text: str) -> str:
        """兜底：万一把注入块的围栏/标题/说明原样吐出来，发送前抹掉。"""
        t = str(text or "")
        if not t:
            return t
        marks = [self.INJECT_FENCE, self.TAG_PUSH, self.TAG_HIST, self.TAG_SMS]
        if not any(m and m in t for m in marks):
            return t
        keep = []
        for ln in t.split("\n"):
            probe = ln.strip()
            if not probe:
                keep.append(ln)
                continue
            if self.INJECT_FENCE and self.INJECT_FENCE in probe:
                continue
            if any(tag and f"[{tag}]" in probe for tag in (self.TAG_PUSH, self.TAG_HIST, self.TAG_SMS)):
                continue
            if probe.startswith("通知内容：") or probe.startswith("手机动静："):
                continue
            if "这段说明和标题不要出现在回复里" in probe:
                continue
            if probe.endswith("这一轮说的话到上面为止。"):
                continue
            keep.append(ln)
        out = "\n".join(keep)
        while "\n\n\n" in out:
            out = out.replace("\n\n\n", "\n\n")
        return out.strip()

    @filter.on_decorating_result(priority=24)
    async def scrub_inject_leak_visible(self, event: AstrMessageEvent):
        """注入块围栏/标题若泄漏进可见消息，发送前剥掉。"""
        try:
            result = event.get_result()
            if not result or not getattr(result, "chain", None):
                return
            for comp in result.chain:
                if not hasattr(comp, "text"):
                    continue
                raw = str(comp.text or "")
                new_t = self._scrub_inject_leak(raw)
                if new_t != raw:
                    comp.text = new_t
            for stash_key in ("_active_func_original_text", "_recall_full_text"):
                try:
                    stashed = event.get_extra(stash_key)
                except Exception:
                    stashed = None
                if not stashed:
                    continue
                new_s = self._scrub_inject_leak(str(stashed))
                if new_s != str(stashed):
                    try:
                        event.set_extra(stash_key, new_s)
                    except Exception:
                        pass
        except Exception as e:
            logger.debug(f"[PhonePushLite] scrub inject leak failed: {e}")

    @filter.on_decorating_result(priority=25)
    async def strip_sms_tags_visible(self, event: AstrMessageEvent):
        """确保用户侧消息不出现短信控制标签。"""
        try:
            if not self.sms_enabled:
                return
            result = event.get_result()
            if not result or not getattr(result, "chain", None):
                return
            cleaned = event.get_extra("phone_push_sms_cleaned")
            changed = False
            for comp in result.chain:
                if not hasattr(comp, "text"):
                    continue
                raw = str(comp.text or "")
                if "[sms_" not in raw.lower() and self.SMS_RECEIPT_OPEN not in raw:
                    continue
                new_t = cleaned if cleaned is not None else self._sms_strip_tags(raw)
                new_t = self._sms_strip_receipt(new_t)
                if new_t != raw:
                    comp.text = new_t
                    changed = True
            # active_function 的 reply/poke/recall 接管发送时不走上面清理过的
            # result.chain，而是用它在 on_llm_response 阶段暗存的原始文本。
            # 那份里既有 [sms_*] 标签也有 ⟦短信⟧ 回执，不同步剥掉就会原样发给用户。
            for stash_key in ("_active_func_original_text", "_recall_full_text"):
                try:
                    stashed = event.get_extra(stash_key)
                except Exception:
                    stashed = None
                if not stashed:
                    continue
                s = str(stashed)
                if "[sms_" not in s.lower() and self.SMS_RECEIPT_OPEN not in s:
                    continue
                new_s = self._sms_strip_receipt(self._sms_strip_tags(s))
                if new_s != s:
                    try:
                        event.set_extra(stash_key, new_s.strip())
                        changed = True
                    except Exception:
                        pass

            if changed:
                self._debug_mark(last_sms_strip=True)
        except Exception as e:
            logger.debug(f"[PhonePushLite] strip sms tags failed: {e}")

    @filter.command("phone_push_providers")
    async def phone_push_providers(self, event: AstrMessageEvent):
        """列出可选 LLM provider，只展示，不自动选择，避免误用昂贵主模型。"""
        try:
            providers = list(self.context.get_all_providers())
        except Exception as e:
            yield event.plain_result(f"读取 provider 列表失败：{e}")
            return
        if not providers:
            yield event.plain_result("没有扫到可用 LLM provider。当前插件仍可用本地模板池，不会花 API 费用。")
            return
        lines = [
            "可选 LLM provider：",
            "",
        ]
        for i, p in enumerate(providers, 1):
            lines.append(self._provider_display_line(i, p))
        lines.extend([
            "",
            "使用方式：",
            "1. 复制想用的 provider_id",
            "2. 粘贴到插件配置的 provider_id 里，保存重载",
            "",
            "provider_id 留空则只走本地模板池，不会调用 API。",
            "如果启用错位注入 + 低频生成，可以选择 Gemini Pro；它会在后台慢慢生成，不挡当前回复，但仍会产生 API 成本。",
        ])
        yield event.plain_result("\n".join(lines)[:3500])

    @filter.command("phone_push_set_provider")
    async def phone_push_set_provider(self, event: AstrMessageEvent, provider_id: str = ""):
        """运行时临时指定 provider；重载后以配置文件为准。"""
        provider_id = str(provider_id or "").strip()
        if not provider_id:
            self.provider_id = ""
            yield event.plain_result("已清空 provider_id：只用本地模板池，不调用 API。")
            return
        try:
            provider = self.context.get_provider_by_id(provider_id)
        except Exception:
            provider = None
        if not provider:
            yield event.plain_result("没找到这个 provider_id。先用 /phone_push_providers 看列表。")
            return
        self.provider_id = provider_id
        yield event.plain_result(f"已临时设置 provider_id={provider_id}。重载后请以配置文件为准。")

    @filter.command("phone_push_roll")
    async def phone_push_roll(self, event: AstrMessageEvent):
        """立刻生成一条推送并显示，用于测试配置。"""
        # 手动抽下一张：旧通知进历史，新通知覆盖。
        self._push_to_history(self.state.get("active_push"), reason="manual_roll_replaced")
        self.state["active_push"] = None
        push = await self._roll_push(force=True)
        if not push:
            yield event.plain_result("没有生成推送。调试信息：\n" + json.dumps(self.state.get("debug", {}), ensure_ascii=False, indent=2)[:1800])
            return
        yield event.plain_result("生成了一条手机推送：\n" + json.dumps(push, ensure_ascii=False, indent=2)[:1800])

    @filter.command("phone_push_debug")
    async def phone_push_debug(self, event: AstrMessageEvent):
        yield event.plain_result(json.dumps(self.state.get("debug", {}), ensure_ascii=False, indent=2)[:1800])

    @filter.command("npc_roll")
    async def npc_roll_cmd(self, event: AstrMessageEvent):
        """立刻生成一条NPC主动消息，只写短信池，不占通知栏名额。"""
        msg = await self._roll_npc_message(force=True)
        if not msg:
            yield event.plain_result(
                "没有生成 NPC 消息。调试信息："+"\n"
                + json.dumps(self.state.get("debug", {}), ensure_ascii=False, indent=2)[:1600]
            )
            return
        yield event.plain_result(
            f"{msg['contact']}：{msg['text']}\n\n" + self._sms_thread_text(msg["contact"])[:1400]
        )

    @filter.command("npc_status")
    async def npc_status_cmd(self, event: AstrMessageEvent):
        stat = self._npc_stat()
        lines = [
            f"通道：{'开' if self.npc_channel_enabled and self.sms_enabled else '关'}",
            f"概率：{self.npc_chance}",
            f"最小间隔：{self.npc_min_interval_minutes} 分钟",
            f"今日 {stat.get('count', 0)}/{stat.get('target')} 条（区间 {self.npc_daily_cap_min}-{self.npc_daily_cap_max}）",
            f"最近点名：{'、'.join(stat.get('recent_contacts') or []) or '无'}",
            f"联系人白名单：{'、'.join(sorted(self.npc_contacts)) or '（人格未读取到，会在下一轮刷新）'}",
            f"生成模型：{self._selected_provider_id() or '未启用API，使用本地模板'}",
        ]
        yield event.plain_result("\n".join(lines))


    def _history_lines_for_user(self, limit: int = 10) -> str:
        hist = self.state.get("history")
        if not isinstance(hist, list) or not hist:
            return "还没有历史推送。"
        lines = []
        for i, item in enumerate(hist[: min(limit, self.history_limit)], 1):
            push = item.get("push") if isinstance(item, dict) else {}
            src = push.get("source") or push.get("type") or "未知来源"
            title = push.get("title") or ""
            detail = push.get("detail") or ""
            reason = item.get("reason") or "archived" if isinstance(item, dict) else "archived"
            title_part = f" {title}" if title else ""
            lines.append(f"{i}. [{reason}] {src}{title_part}：{detail}"[:260])
        return "历史推送：\n" + "\n".join(lines)

    def _format_history_context(self) -> str:
        hist = self.state.get("history")
        lines = [f"\n[{self.TAG_HIST}]", "我手机通知历史里的旧条目，不是任务，只在自然相关时提一句。"]
        active = self._active_push()
        if active:
            lines.append("当前通知：" + self._brief_push_line(active))
        if isinstance(hist, list) and hist:
            lines.append("最近历史通知：")
            for i, item in enumerate(hist[: max(1, self.history_context_limit)], 1):
                push = item.get("push") if isinstance(item, dict) else None
                line = self._brief_push_line(push)
                if line:
                    lines.append(f"{i}. {line}")
        else:
            lines.append("最近历史通知：无")
        return "\n".join(lines) + "\n"

    @filter.command("历史推送")
    async def phone_push_history_cn(self, event: AstrMessageEvent):
        self.state["pending_history_inject"] = True
        self._save_state()
        yield event.plain_result(self._history_lines_for_user() + "\n\n已放到下一轮给我看。")


    @filter.command("短信")
    async def sms_cmd_cn(self, event: AstrMessageEvent, contact: str = ""):
        contact = str(contact or "").strip()
        blocks = self._sms_list_blocks() if not contact else self._sms_thread_blocks(contact)
        # 一块一条消息发出去，读起来像私信而不是一堵墙
        for b in blocks[: self.SMS_MAX_BLOCKS]:
            if str(b or "").strip():
                yield event.plain_result(str(b))

    @filter.command("sms_reply")
    async def sms_reply_cmd(self, event: AstrMessageEvent, contact: str = "", text: str = ""):
        """调试：手动以角色身份回一条短信。"""
        contact = str(contact or "").strip()
        text = str(text or "").strip()
        if not contact or not text:
            yield event.plain_result("用法：/sms_reply 名字 内容")
            return
        self._sms_append(contact, "me", text, meta={"tag": "manual"})
        yield event.plain_result(f"已记录回复 {contact}：{text[:80]}\n\n" + self._sms_thread_text(contact))

    @filter.command("sms_npc")
    async def sms_npc_cmd(self, event: AstrMessageEvent, contact: str = ""):
        """调试：让指定联系人再回一条。"""
        contact = str(contact or "").strip()
        if not contact:
            yield event.plain_result("用法：/sms_npc 名字")
            return
        th = self._sms_get_thread(contact)
        if not th:
            yield event.plain_result("没有这个线程")
            return
        th["awaiting_npc"] = True
        self._save_state()
        await self._sms_process_pending_npc()
        yield event.plain_result(self._sms_thread_text(contact))

    @filter.command("phone_push_status")
    async def phone_push_status(self, event: AstrMessageEvent):
        yield event.plain_result(json.dumps(self.state, ensure_ascii=False, indent=2)[:1800])

    @filter.command("phone_push_reset")
    async def phone_push_reset(self, event: AstrMessageEvent):
        self.state["active_push"] = None
        self._save_state()
        yield event.plain_result("手机推送 Lite 已清空当前推送")
