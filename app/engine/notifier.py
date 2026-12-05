from __future__ import annotations

import logging
import httpx

logger = logging.getLogger(__name__)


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

        wtype = (webhook_type or "GENERIC").upper()
        text = f"【Hype-Trade】{title}\n{content}"

        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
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
