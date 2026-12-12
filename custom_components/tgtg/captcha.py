"""CAPTCHA links returned by the Too Good To Go API."""

import json
from urllib.parse import urlsplit

from homeassistant.components import persistent_notification
from homeassistant.helpers.translation import async_get_translations

from .const import DOMAIN


def get_captcha_url(error) -> str | None:
    if len(error.args) < 2 or error.args[0] != 403:
        return None
    try:
        payload = json.loads(error.args[1])
        url = payload.get("url") if isinstance(payload, dict) else None
        if not isinstance(url, str) or any(
            character.isspace()
            or ord(character) < 32
            or ord(character) == 127
            or character in '<>"'
            for character in url
        ):
            return None
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if (
            parsed.scheme != "https"
            or not (
                host == "captcha-delivery.com" or host.endswith(".captcha-delivery.com")
            )
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
        ):
            return None
        return url
    except (ValueError, TypeError):
        return None


async def async_show_captcha(hass, url: str, notification_id: str) -> None:
    """Show the CAPTCHA link in a notification, in the server's language."""
    translations = await async_get_translations(
        hass, hass.config.language, "exceptions", {DOMAIN}
    )

    def text(key: str) -> str:
        return translations[f"component.{DOMAIN}.exceptions.{key}.message"]

    persistent_notification.async_create(
        hass,
        text("captcha_notification").replace("{captcha_url}", f"<{url}>"),
        title=text("captcha_notification_title"),
        notification_id=notification_id,
    )


def dismiss_captcha(hass, notification_id: str) -> None:
    persistent_notification.async_dismiss(hass, notification_id)
