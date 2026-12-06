from __future__ import annotations

import ipaddress
import logging
import socket
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)


def validate_webhook_url(webhook_url: str) -> tuple[bool, str]:
    """Validate Webhook URL against SSRF (disallow localhost, private, link-local, metadata IPs)."""
    url = (webhook_url or "").strip()
    if not url:
        return True, ""
    try:
        parsed = urlparse(url)
    except Exception:
        return False, "Webhook URL 格式无效"
    if parsed.scheme not in ("http", "https"):
        return False, "Webhook URL 仅允许 http:// 或 https:// 协议"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "Webhook URL 缺少主机名"
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local") or host.endswith(".internal"):
        return False, "安全策略禁止将 Webhook 指向本机或内网域名"

    def _is_forbidden_ip(ip_str: str) -> bool:
        ip = ipaddress.ip_address(ip_str)
        return (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )

    # Direct IP literal check
    try:
        if _is_forbidden_ip(host):
            return False, f"安全策略禁止将 Webhook 指向内网或保留地址 ({host})"
        return True, ""
    except ValueError:
        pass

    # Best-effort DNS resolution check to catch DNS pointing to private/metadata IPs
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        for info in infos:
            ip_str = info[4][0]
            if _is_forbidden_ip(ip_str):
                return False, f"安全策略禁止将 Webhook 指向内网地址 ({host} -> {ip_str})"
    except OSError:
        # Allow if DNS temporarily unavailable during save; runtime send will still re-check
        pass
    return True, ""


class WebhookNotifier:
    """Async notification dispatcher supporting Generic Webhook, Telegram, Feishu, and DingTalk."""

    async def send(
        self,
        webhook_url: str,
        webhook_type: str,
        title: str,
        content: str,
        telegram_chat_id: str = "",
    ) -> tuple[bool, str]:
        url = (webhook_url or "").strip()
        if not url:
            return False, "未配置 Webhook URL"

        ok, reason = validate_webhook_url(url)
        if not ok:
            return False, reason

        wtype = (webhook_type or "GENERIC").upper()
        text = f"【Hype-Trade】{title}\n{content}"

        try:
            async with httpx.AsyncClient(timeout=6.0, follow_redirects=False) as client:
                if wtype == "TELEGRAM":
                    payload = {"chat_id": telegram_chat_id, "text": text}
                    resp = await client.post(url, json=payload)
                elif wtype == "FEISHU":
                    payload = {"msg_type": "text", "content": {"text": text}}
                    resp = await client.post(url, json=payload)
                elif wtype == "DINGTALK":
                    payload = {"msgtype": "text", "text": {"content": text}}
                    resp = await client.post(url, json=payload)
                else:
                    payload = {"title": title, "message": content, "text": text}
                    resp = await client.post(url, json=payload)

                if resp.status_code < 300:
                    return True, "通知发送成功"
                return False, f"HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as exc:
            logger.warning("Webhook notification failed: %s", exc)
            return False, str(exc)
