"""Minimal Telegram Bot API client (stdlib only).

The token is part of every URL: never log a URL or an exception that may carry one."""
import json
import urllib.error
import urllib.request


class TelegramError(Exception):
    """transient: worth waiting and retrying (network, 5xx, 429 Too Many Requests).
    Anything else (a bad token, a malformed request) is a bug or a misconfiguration."""

    def __init__(self, message: str, transient: bool = False, retry_after: int | None = None):
        super().__init__(message)
        self.transient = transient
        self.retry_after = retry_after


class Telegram:
    def __init__(self, api_url: str, token: str, test_env: bool = False):
        # Test environment: https://api.telegram.org/bot<token>/test/<method>
        self._base = f"{api_url}/bot{token}" + ("/test" if test_env else "")

    def call(self, method: str, **params):
        timeout = params.get("timeout", 0) + 15
        req = urllib.request.Request(f"{self._base}/{method}", data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read())
        except urllib.error.HTTPError as e:  # Telegram explains errors in the body
            try:
                err = json.loads(e.read())
            except Exception:
                err = {}
            retry_after = (err.get("parameters") or {}).get("retry_after")
            if e.code == 409:  # another getUpdates (or a webhook) on the same bot
                raise TelegramError(f"{method}: HTTP 409: {err.get('description')}. Another instance is using this "
                                    f"bot token: dev and prod each need their own bot (TELEGRAM_BOT_TOKEN)") from None
            raise TelegramError(f"{method}: HTTP {e.code}: {err.get('description')}",
                                transient=e.code == 429 or e.code >= 500,
                                retry_after=retry_after if type(retry_after) is int else None) from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise TelegramError(f"{method}: {type(e).__name__}: {getattr(e, 'reason', e)}", transient=True) from None
        if not body.get("ok"):
            raise TelegramError(f"{method}: {body.get('description')}")
        return body["result"]

    def get_me(self) -> dict:
        return self.call("getMe")

    def get_updates(self, offset: int | None, timeout: int) -> list[dict]:
        params = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            params["offset"] = offset
        return self.call("getUpdates", **params)

    def send(self, chat_id: int, text: str, reply_markup: dict | None = None) -> dict:
        params = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
        if reply_markup:
            params["reply_markup"] = reply_markup
        return self.call("sendMessage", **params)

    def edit(self, chat_id: int, message_id: int, text: str) -> None:
        self.call("editMessageText", chat_id=chat_id, message_id=message_id, text=text, parse_mode="HTML")

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        self.call("answerCallbackQuery", callback_query_id=callback_id, text=text)
