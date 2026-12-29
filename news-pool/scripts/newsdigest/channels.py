"""推送渠道。只向固定的 HTTPS 端点提交，凭据和原始响应不离开本模块和 net。"""

from __future__ import annotations

import json
import os
from http import HTTPStatus
from typing import Any
from urllib.parse import quote, urlencode

from . import net
from .brief import Brief
from .errors import PushFailed, UsageError

# Server酱 Turbo 的 9 是微信服务号，显式指定，避免发往账号的其他默认通道。
SERVERCHAN_URL = "https://sctapi.ftqq.com/{}.send"
WECHAT_CHANNEL = "9"
BARK_URL = "https://api.day.app/push"


class DeliveryUnknown(PushFailed):
    """无法区分未发送和回执丢失，需保留占位文件，避免重复通知。"""


def _accepted(response: net.Response, channel: str) -> bool | None:
    """只有明确的拒绝才返回 False。无有效回执时，不能假设重试是安全的。"""
    if not HTTPStatus.OK <= response.status < HTTPStatus.MULTIPLE_CHOICES:
        return None
    try:
        doc = json.loads(response.body)
    except ValueError:
        return None
    if not isinstance(doc, dict) or type(doc.get("code")) is not int:
        return None
    if channel == "bark":
        return doc["code"] == HTTPStatus.OK
    data = doc.get("data")
    errno = data.get("errno", 0) if isinstance(data, dict) else 0
    return doc["code"] == 0 and type(errno) is int and errno == 0


def _key(cfg: dict[str, Any]) -> str:
    name = cfg[f"{cfg['channel']}_key_env"]
    return os.environ.get(name, "").strip()


def key_is_set(cfg: dict[str, Any]) -> bool:
    """只检查当前进程，供 status 和自动推送共用。"""
    return bool(_key(cfg))


def send(brief: Brief, settings: dict[str, Any]) -> None:
    cfg = settings["push"]
    channel = cfg["channel"]
    name = cfg[f"{channel}_key_env"]
    key = _key(cfg)
    if not key:
        raise UsageError(f"{channel}: set {name} in the environment running nd.py")
    if channel == "serverchan" and not key.startswith("SCT"):
        raise UsageError(f"set {name} to a ServerChan Turbo key starting with SCT")
    if channel == "bark" and (key.startswith("SCT") or "://" in key):
        raise UsageError(f"set {name} to the Bark device key only")
    # 不透传服务方的 message、异常或异常链，避免凭据进控制台或 nd-error.log。
    try:
        if channel == "serverchan":
            fields = {"title": brief.title, "desp": brief.body, "channel": WECHAT_CHANNEL}
            response = net.http_post(
                SERVERCHAN_URL.format(quote(key, safe="")),
                urlencode(fields).encode("ascii"),
                "application/x-www-form-urlencoded",
                settings["http"],
            )
        elif channel == "bark":
            payload = {"device_key": key, "title": brief.title, "body": brief.body}
            if brief.url:
                payload["url"] = brief.url
            response = net.http_post(
                BARK_URL,
                json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                "application/json",
                settings["http"],
            )
        else:
            raise ValueError("unknown channel")
        accepted = _accepted(response, channel)
    except Exception:
        accepted = None
    if accepted is None:
        raise DeliveryUnknown(f"{channel}: delivery unknown; check network and delivery history")
    if not accepted:
        raise PushFailed(f"{channel}: request rejected; check the key and quota")
