"""Send Telegram messages over plain HTTP. Used by the cron scripts, which run without bot.py."""
import time

import httpx

import config
from parsing import split_message

# Seconds to wait before each retry (about two and a half minutes in total).
_RETRY_DELAYS = (5, 15, 45, 90)


class SendError(RuntimeError):
    """Sending failed. The message never contains the bot token."""


def _post(payload: dict, *, retry: bool) -> None:
    # The URL contains the bot token and httpx puts the URL in its error texts,
    # so no httpx exception may leave this function.
    url = f"https://api.telegram.org/bot{config.TELEGRAM_TOKEN}/sendMessage"
    delays = list(_RETRY_DELAYS) if retry else []
    while True:
        wait = 0
        try:
            resp = httpx.post(url, json=payload, timeout=15)
        except httpx.HTTPError as exc:
            error = f"Telegram unreachable: {type(exc).__name__}"
        else:
            if resp.is_success:
                return
            try:
                body = resp.json()
            except ValueError:
                body = {}
            error = f"Telegram returned {resp.status_code}: {body.get('description', 'no details')}"
            if resp.status_code == 429:
                wait = int(body.get("parameters", {}).get("retry_after", 0))
            elif resp.status_code < 500:
                raise SendError(error)  # our request is wrong; retrying won't help
        if not delays:
            raise SendError(error)
        time.sleep(max(delays.pop(0), wait))


def send(text: str, reply_markup: dict | None = None, *, retry: bool = True) -> None:
    """Send text to the configured chat, split if too long; markup goes on the last chunk."""
    chunks = split_message(text)
    for i, chunk in enumerate(chunks):
        payload: dict = {"chat_id": config.TELEGRAM_CHAT_ID, "text": chunk}
        if reply_markup is not None and i == len(chunks) - 1:
            payload["reply_markup"] = reply_markup
        _post(payload, retry=retry)
