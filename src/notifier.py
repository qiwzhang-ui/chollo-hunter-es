import html
import os
import httpx


def send_telegram_card(
    title: str,
    body_lines: list[str],
    button_url: str | None = None,
    button_text: str = "直达抢购 / 查看详情",
) -> bool:
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat_id:
        print("[Telegram] 未配置 TOKEN/CHAT_ID，仅在控制台输出。")
        print(f"--- {title} ---\n" + "\n".join(body_lines))
        return False

    escaped_title = html.escape(title)
    text = f"<b>{escaped_title}</b>\n\n" + "\n".join(body_lines)
    payload: dict = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    if button_url:
        payload["reply_markup"] = {
            "inline_keyboard": [[{"text": button_text, "url": button_url}]]
        }

    try:
        with httpx.Client(timeout=15) as client:
            r = client.post(f"https://api.telegram.org/bot{token}/sendMessage", json=payload)
            r.raise_for_status()
            return True
    except Exception as exc:
        print(f"[Telegram] 发送失败: {exc}")
        return False
