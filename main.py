"""群管禁言：群主 / 管理员专属的禁言与解禁。

指令：
    禁言@某人             默认时长（default_mute_minutes）
    禁言@某人10           10 分钟（参数里第一个数字即分钟）
    解禁@某人
    解禁全部              解除本群所有成员级禁言

所有操作走 QQ 官方接口 /v2/groups/{group_openid}/restrict_chat_setting，
机器人自身必须是群管理员。
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import At, Plain
from astrbot.api.star import Context, Star

PLUGIN_NAME = "group_mute"
PLATFORM_NAME = "qq_official"

# 禁言接口：GET 查禁言名单，POST 增删禁言
RESTRICT_PATH = "/v2/groups/{group_openid}/restrict_chat_setting"
# 单次最多 10~20 人，取保守值
BATCH_SIZE = 10
# 解禁全部单次最多处理的人数，避免长时间占用
UNMUTE_LIMIT = 200
# 批量之间的间隔，接口限频 60 QPM
BATCH_INTERVAL = 1.0
# 官方上限 30 天
MAX_MUTE_MINUTES = 30 * 24 * 60

ADMIN_ROLES = {"admin", "owner"}

# WebUI「插件行为」里显示的指令名（regex 过滤器本身只认正则，这里另外标注）
LABELS = {
    "mute_handler": "禁言 @成员 [时长]",
    "unmute_handler": "解禁 @成员",
    "unmute_all_handler": "解禁全部",
}

# ---------------------------------------------------------------- 正则
# 官方机器人的 @ 是内联标签（<qqbot-at-user .../> 或 <@!openid>），
# 允许指令前带若干标签，也允许带 / 前缀。
_CMD_PREFIX = r"^\s*(?:<[^>]{1,120}>\s*)*/?\s*"
RE_MUTE = _CMD_PREFIX + r"禁言"
RE_UNMUTE_ALL = _CMD_PREFIX + r"解禁全部\s*$"
# 排除「解禁全部」，让它只走上面那条批量指令
RE_UNMUTE = _CMD_PREFIX + r"解禁(?!全部)"

# 消息正文里残留的 @ 内联形式
RE_TAG_AT = re.compile(r'<qqbot-at-user\s+id="([^"]+)"\s*/?>')
RE_TAG_CQ = re.compile(r"<@!?([A-Za-z0-9_\-]{6,})>")

# 时长：参数里第一个连续数字就是分钟，后面的内容一律不管
RE_MINUTES = re.compile(r"\d+")

# 接口错误码
API_ERRORS = {
    40062003: "机器人不是群管理员",
    40061001: "参数无效",
    11253: "接口无权限",
}


# ---------------------------------------------------------------- 工具
def _payload_of(raw: Any) -> dict:
    """取事件原始 payload。"""
    if isinstance(raw, dict):
        return raw
    data = getattr(raw, "raw_data", None)
    return data if isinstance(data, dict) else {}


def _clean(value: Any) -> str:
    return str(value or "").strip().lower()


def _err_code(exc: BaseException) -> int | None:
    text = str(exc)
    match = re.search(r'"code"\s*:\s*(\d+)', text) or re.search(
        r"错误代码[:：]\s*(\d+)", text
    )
    return int(match.group(1)) if match else None


class GroupMutePlugin(Star):
    """群主与管理员专用的禁言 / 解禁。"""

    def __init__(self, context: Context, config: Any = None):
        super().__init__(context)
        self.config = config if config is not None else {}
        self._relabel()

    def _relabel(self) -> None:
        """把插件的指令在 WebUI 里显示成可读文案，而不是裸正则。

        RegexFilter 只有 regex / regex_str 两个属性，其中 regex_str 仅用于展示，
        匹配走的是编译好的 regex，所以改它不影响行为。
        """
        try:
            from astrbot.core.star.filter.regex import RegexFilter
            from astrbot.core.star.star_handler import star_handlers_registry
        except ImportError:
            return
        try:
            handlers = list(star_handlers_registry)
        except TypeError:
            return
        for handler in handlers:
            if getattr(handler, "handler_module_path", "") != __name__:
                continue
            label = LABELS.get(getattr(handler, "handler_name", ""))
            if not label:
                continue
            for item in getattr(handler, "event_filters", []):
                if isinstance(item, RegexFilter):
                    item.regex_str = label

    # ------------------------------------------------------------ 配置
    def _cfg_int(self, key: str, default: int) -> int:
        try:
            return int(self.config.get(key, default))
        except (TypeError, ValueError):
            return default

    def _cfg_bool(self, key: str, default: bool) -> bool:
        value = self.config.get(key, default)
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in {"1", "true", "yes", "on"}

    # ------------------------------------------------------------ 消息解析
    @staticmethod
    def _chain(event: AstrMessageEvent) -> list:
        try:
            return list(event.message_obj.message or [])
        except (AttributeError, TypeError):
            return []

    def _parse_targets(
        self, event: AstrMessageEvent
    ) -> tuple[list[tuple[str, str]], str]:
        """返回 (被 @ 的人 [(id, 昵称)], 清掉 @ 标记后的正文)。"""
        self_id = str(getattr(event, "get_self_id", lambda: "")() or "")
        targets: list[tuple[str, str]] = []
        seen: set[str] = set()
        texts: list[str] = []

        def add(uid: str, name: str = "") -> None:
            uid = str(uid or "").strip()
            if not uid or uid == "all" or uid == self_id or uid in seen:
                return
            seen.add(uid)
            targets.append((uid, name))

        for comp in self._chain(event):
            if isinstance(comp, At):
                add(
                    str(getattr(comp, "qq", "") or ""),
                    str(getattr(comp, "name", "") or ""),
                )
            elif isinstance(comp, Plain):
                texts.append(str(getattr(comp, "text", "") or ""))

        text = "".join(texts)
        for pattern in (RE_TAG_AT, RE_TAG_CQ):
            for match in pattern.finditer(text):
                add(match.group(1))
            text = pattern.sub(" ", text)
        return targets, text

    @staticmethod
    def _resolve_openid(event: AstrMessageEvent, uid: str) -> str:
        """At 段给的是 mentions[].id，禁言接口要 member_openid。"""
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        for mention in getattr(raw, "mentions", None) or []:
            if str(getattr(mention, "id", "")) != uid:
                continue
            member_openid = str(getattr(mention, "member_openid", "") or "")
            if member_openid:
                return member_openid
        return uid

    def _parse_minutes(self, text: str) -> int:
        """参数里第一个数字就是分钟，没有就用配置的默认值。"""
        match = RE_MINUTES.search(text)
        default = self._cfg_int("default_mute_minutes", 10)
        minutes = int(match.group()) if match else default
        return max(1, min(MAX_MUTE_MINUTES, minutes))

    # ------------------------------------------------------------ 身份
    def _sender_role(self, event: AstrMessageEvent) -> str:
        """取发送者的群内角色：member/admin/owner，拿不到返回空。"""
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        payload = _payload_of(raw)
        author = payload.get("author")
        if not isinstance(author, dict):
            author = {}

        role = _clean(author.get("member_role"))
        if role:
            return role

        role = _clean(getattr(getattr(raw, "author", None), "member_role", ""))
        if role:
            return role

        roles = getattr(getattr(raw, "member", None), "roles", None) or []
        ids = {str(item) for item in roles}
        if "4" in ids:
            return "owner"
        if "2" in ids:
            return "admin"
        return ""

    def _mention_roles(self, event: AstrMessageEvent) -> dict[str, str]:
        """@ 目标各自的群内角色（mentions 里可能带 member_role）。"""
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        payload = _payload_of(raw)
        result: dict[str, str] = {}
        for item in payload.get("mentions") or []:
            if not isinstance(item, dict):
                continue
            uid = str(item.get("member_openid") or item.get("id") or "")
            role = _clean(item.get("member_role"))
            if uid and role:
                result[uid] = role
        return result

    def _check_admin(self, event: AstrMessageEvent) -> tuple[bool, str]:
        """校验发送者身份，返回 (是否放行, 拒绝时的提示)。"""
        role = self._sender_role(event)
        if role in ADMIN_ROLES:
            return True, ""
        if not role:
            logger.warning(
                f"[{PLUGIN_NAME}] 未能识别发送者身份，事件里没有 member_role"
            )
            return False, "没识别到你的群身份（事件缺少 member_role）"
        if self._cfg_bool("deny_hint", False):
            return False, "仅群主和管理员可用"
        return False, ""

    # ------------------------------------------------------------ 官方接口
    @staticmethod
    def _bot(event: AstrMessageEvent) -> Any:
        bot = getattr(event, "bot", None)
        if bot is not None:
            return bot
        platform = getattr(event, "platform", None)
        return getattr(platform, "client", None)

    async def _call(
        self,
        event: AstrMessageEvent,
        method: str,
        *,
        body: dict | None = None,
        path_params: dict | None = None,
    ) -> Any:
        http = getattr(getattr(self._bot(event), "api", None), "_http", None)
        if http is None:
            raise RuntimeError(
                "未获取到 QQ 官方 API 客户端，请确认使用的是 qq_official 适配器"
            )
        try:
            from botpy.http import Route
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("缺少 qq-botpy 依赖") from exc
        route = Route(method, RESTRICT_PATH, **(path_params or {}))
        if body is None:
            return await http.request(route)
        return await http.request(route, json=body)

    async def _set_mute(
        self, event: AstrMessageEvent, group_id: str, member_openid: str, minutes: int
    ) -> None:
        expire = datetime.now().astimezone() + timedelta(minutes=minutes)
        body = {
            "members": [
                {
                    "op": "add",
                    "member_openid": member_openid,
                    "mute_expire_at": expire.isoformat(timespec="seconds"),
                }
            ]
        }
        await self._call(
            event, "POST", body=body, path_params={"group_openid": group_id}
        )

    async def _unmute(
        self, event: AstrMessageEvent, group_id: str, member_openid: str
    ) -> None:
        body = {
            "members": [
                {
                    "op": "del",
                    "member_openid": member_openid,
                    "mute_expire_at": "",
                }
            ]
        }
        await self._call(
            event, "POST", body=body, path_params={"group_openid": group_id}
        )

    async def _unmute_all(
        self, event: AstrMessageEvent, group_id: str
    ) -> tuple[int, int]:
        """拉取禁言名单并逐个解除，返回 (成功人数, 名单总人数)。"""
        data = await self._call(event, "GET", path_params={"group_openid": group_id})
        members = data.get("members") if isinstance(data, dict) else None
        ids = [
            str(item.get("member_openid"))
            for item in (members or [])
            if isinstance(item, dict) and item.get("member_openid")
        ]
        total = len(ids)
        if not ids:
            return 0, 0
        ids = ids[:UNMUTE_LIMIT]
        done = 0
        for index in range(0, len(ids), BATCH_SIZE):
            chunk = ids[index : index + BATCH_SIZE]
            body = {
                "members": [
                    {"op": "del", "member_openid": uid, "mute_expire_at": ""}
                    for uid in chunk
                ]
            }
            try:
                await self._call(
                    event, "POST", body=body, path_params={"group_openid": group_id}
                )
                done += len(chunk)
            except Exception as exc:  # noqa: BLE001 - 单批失败不该中断整体
                logger.warning(f"[{PLUGIN_NAME}] 解禁批次失败：{exc}")
            if index + BATCH_SIZE < len(ids):
                await asyncio.sleep(BATCH_INTERVAL)
        return done, total

    # ------------------------------------------------------------ 公共
    @staticmethod
    def _group_id(event: AstrMessageEvent) -> str:
        gid = str(getattr(event.message_obj, "group_id", "") or "")
        if gid:
            return gid
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        return str(getattr(raw, "group_openid", "") or "")

    @staticmethod
    def _on_official(event: AstrMessageEvent) -> bool:
        try:
            name = event.get_platform_name()
        except (AttributeError, TypeError):
            return False
        return name == PLATFORM_NAME

    @staticmethod
    def _error_text(exc: BaseException) -> str:
        code = _err_code(exc)
        if code is None:
            return "操作失败"
        return API_ERRORS.get(code, f"操作失败（{code}）")

    # ------------------------------------------------------------ 指令
    @filter.regex(RE_UNMUTE_ALL, desc="解禁全部")
    async def unmute_all_handler(self, event: AstrMessageEvent):
        """解除本群所有成员级禁言。"""
        ok, hint = self._check_admin(event)
        event.stop_event()
        if not ok:
            if hint:
                yield event.plain_result(hint)
            return
        if not self._on_official(event):
            return
        group_id = self._group_id(event)
        if not group_id:
            yield event.plain_result("没找到群号")
            return
        try:
            count, total = await self._unmute_all(event, group_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[{PLUGIN_NAME}] 解禁全部失败：{exc}")
            yield event.plain_result(self._error_text(exc))
            return
        if total == 0:
            yield event.plain_result("当前没有被禁言的人")
        elif total > UNMUTE_LIMIT:
            yield event.plain_result(
                f"已解除 {count} 人（共 {total} 人，单次上限 {UNMUTE_LIMIT}）"
            )
        else:
            yield event.plain_result(f"已解除 {count} 人的禁言")

    @filter.regex(RE_MUTE, desc="禁言 @成员 [时长]")
    async def mute_handler(self, event: AstrMessageEvent):
        """禁言指定的群成员。"""
        ok, hint = self._check_admin(event)
        event.stop_event()
        if not ok:
            if hint:
                yield event.plain_result(hint)
            return
        if not self._on_official(event):
            return
        group_id = self._group_id(event)
        targets, text = self._parse_targets(event)
        if not targets:
            yield event.plain_result("请 @ 要禁言的人")
            return
        if len(targets) > 1:
            yield event.plain_result("一次只能禁言一个人")
            return

        target = self._resolve_openid(event, targets[0][0])
        role = self._mention_roles(event).get(target, "")
        if role in ADMIN_ROLES:
            yield event.plain_result("不能禁言管理员")
            return

        minutes = self._parse_minutes(text)
        try:
            await self._set_mute(event, group_id, target, minutes)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[{PLUGIN_NAME}] 禁言失败：{exc}")
            yield event.plain_result(self._error_text(exc))
            return
        yield event.plain_result(f"已禁言 {minutes} 分钟")

    @filter.regex(RE_UNMUTE, desc="解禁 @成员")
    async def unmute_handler(self, event: AstrMessageEvent):
        """解除指定群成员的禁言。"""
        ok, hint = self._check_admin(event)
        event.stop_event()
        if not ok:
            if hint:
                yield event.plain_result(hint)
            return
        if not self._on_official(event):
            return
        group_id = self._group_id(event)
        targets, _ = self._parse_targets(event)
        if not targets:
            yield event.plain_result("请 @ 要解禁的人")
            return
        if len(targets) > 1:
            yield event.plain_result("一次只能解禁一个人")
            return
        target = self._resolve_openid(event, targets[0][0])
        try:
            await self._unmute(event, group_id, target)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[{PLUGIN_NAME}] 解禁失败：{exc}")
            yield event.plain_result(self._error_text(exc))
            return
        yield event.plain_result("已解禁")
