"""Too Good To Go config flow."""

import datetime
from functools import partial
import logging
from http import HTTPStatus
from typing import Any

import voluptuous as vol
from homeassistant.helpers import selector
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
)
from homeassistant.const import CONF_EMAIL, CONF_ACCESS_TOKEN
from homeassistant.core import callback

from tgtg import (
    AUTH_BY_EMAIL_ENDPOINT,
    AUTH_BY_REQUEST_PIN_ENDPOINT,
    TgtgAPIError,
    TgtgClient,
    TgtgLoginError,
    TgtgPollingError,
)

from .captcha import async_show_captcha, dismiss_captcha, get_captcha_url
from .const import (
    DOMAIN,
    CONF_COOKIE,
    CONF_REFRESH_TOKEN,
    CONF_ITEM_IDS,
    CONF_SCAN_INTERVAL,
    CONF_SALES_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SALES_SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

LOGIN_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): selector.TextSelector(
            selector.TextSelectorConfig(type=selector.TextSelectorType.EMAIL)
        )
    }
)

ITEM_IDS_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_ITEM_IDS): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=[],
                custom_value=True,
                multiple=True,
                mode=selector.SelectSelectorMode.DROPDOWN,
            )
        )
    }
)

PIN_SCHEMA = vol.Schema(
    {
        vol.Required("pin"): selector.TextSelector(
            selector.TextSelectorConfig(type=selector.TextSelectorType.TEXT)
        )
    }
)


def _http_status(error: BaseException) -> int | None:
    status = error.args[0] if error.args else None
    return status if isinstance(status, int) else None


def _login_error_key(error: BaseException | None) -> str:
    """Return the form error that explains a failed login."""
    if isinstance(error, TgtgPollingError):
        return "account_not_found"
    status = _http_status(error) if error else None
    if status == HTTPStatus.FORBIDDEN:
        return "captcha"
    if status == HTTPStatus.TOO_MANY_REQUESTS:
        return "rate_limited"
    return "unknown_login_error"


def _log_login_error(stage: str, error: BaseException) -> None:
    """Log a failed login without the response body, which can hold CAPTCHA URLs."""
    expected = isinstance(error, (TgtgAPIError, TgtgLoginError, TgtgPollingError))
    _LOGGER.warning(
        "TGTG %s failed: %s (HTTP status: %s)",
        stage,
        type(error).__name__,
        _http_status(error),
        exc_info=None if expected else error,
    )


class ConfigFlowHandler(ConfigFlow, domain=DOMAIN):
    """Represent a TGTG config flow."""

    VERSION = 1
    MINOR_VERSION = 0

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return TGTGOptionsFlow()

    def __init__(self) -> None:
        super().__init__()
        self._config: dict[str, Any] = {}
        self._login_task = None
        self._polling_id: str | None = None
        self._tgtg: TgtgClient | None = None
        self._login_error: Exception | None = None

    def _tgtg_post(self, endpoint: str, **kwargs):
        """Post to the TGTG API using the client's configured session."""
        if hasattr(self._tgtg, "_post"):
            return self._tgtg._post(self._tgtg._get_url(endpoint), **kwargs)
        return self._tgtg.session.post(
            self._tgtg._get_url(endpoint),
            headers=self._tgtg._headers,
            proxies=self._tgtg.proxies,
            timeout=self._tgtg.timeout,
            **kwargs,
        )

    def _tgtg_request_login(self) -> str | None:
        """Request login without using tgtg-python's interactive prompt."""
        if self._tgtg._already_logged:
            self._tgtg.login()
            return None

        response = self._tgtg_post(
            AUTH_BY_EMAIL_ENDPOINT,
            json={
                "device_type": self._tgtg.device_type,
                "email": self._tgtg.email,
            },
        )
        if response.status_code == HTTPStatus.OK:
            first_login_response = response.json()
            if first_login_response["state"] == "TERMS":
                raise TgtgPollingError(
                    f"This email {self._tgtg.email} is not linked to a tgtg account. "
                    "Please signup with this email first."
                )
            if first_login_response["state"] == "WAIT":
                return first_login_response["polling_id"]
            raise TgtgLoginError(response.status_code, response.content)
        if response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
            raise TgtgAPIError(
                response.status_code, "Too many requests. Try again later."
            )
        raise TgtgLoginError(response.status_code, response.content)

    def _tgtg_auth_by_request_pin(self, polling_id: str, pin: str) -> None:
        """Complete login using the PIN sent by TGTG."""
        response = self._tgtg_post(
            AUTH_BY_REQUEST_PIN_ENDPOINT,
            json={
                "device_type": self._tgtg.device_type,
                "email": self._tgtg.email,
                "request_pin": pin,
                "request_polling_id": polling_id,
            },
        )
        if response.status_code == HTTPStatus.OK:
            login_response = response.json()
            self._tgtg.access_token = login_response["access_token"]
            self._tgtg.refresh_token = login_response["refresh_token"]
            self._tgtg.last_time_token_refreshed = datetime.datetime.now()
            self._tgtg.cookie = response.headers.get("Set-Cookie")
            return
        if response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
            raise TgtgAPIError(
                response.status_code, "Too many requests. Try again later."
            )
        raise TgtgLoginError(response.status_code, response.content)

    async def _tgtg_login(self):
        """Handled in the background to check the login status."""
        self._polling_id = await self.hass.async_add_executor_job(
            self._tgtg_request_login
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        """Initial config flow step."""
        errors = {}
        if user_input is not None:
            await self.async_set_unique_id(user_input[CONF_EMAIL])
            self._abort_if_unique_id_configured()
            self._config = user_input
            self._tgtg = await self.hass.async_add_executor_job(
                partial(TgtgClient, email=user_input[CONF_EMAIL])
            )
            return await self.async_step_login()
        return self.async_show_form(
            step_id="user", data_schema=LOGIN_SCHEMA, errors=errors
        )

    async def async_step_login(self, user_input: dict[str, Any] | None = None):
        """User login step."""
        if self._login_task is None:
            ## Start login check sequence
            self._login_task = self.hass.async_create_background_task(
                self._tgtg_login(), f"Logging into account {self._config[CONF_EMAIL]}"
            )
        if self._login_task.done():
            if err := self._login_task.exception():
                self._login_error = err
                _log_login_error("login", err)
                return self.async_show_progress_done(next_step_id="failed")
            if self._polling_id is not None:
                return self.async_show_progress_done(next_step_id="pin")
            return self.async_show_progress_done(next_step_id="login_complete")
        return self.async_show_progress(
            step_id="login", progress_action="login", progress_task=self._login_task
        )

    async def async_step_pin(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect the login PIN sent by TGTG."""
        if user_input is not None:
            try:
                await self.hass.async_add_executor_job(
                    self._tgtg_auth_by_request_pin,
                    self._polling_id,
                    user_input["pin"],
                )
            except (TgtgAPIError, TgtgLoginError) as err:
                self._login_error = err
                _log_login_error("PIN verification", err)
                return await self.async_step_failed()
            else:
                return await self.async_step_login_complete()
        return self.async_show_form(step_id="pin", data_schema=PIN_SCHEMA, errors={})

    async def async_step_login_complete(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step after login has succeeded."""
        if self.context.get("source") in (SOURCE_REAUTH, SOURCE_RECONFIGURE):
            return await self.async_step_finished()
        return await self.async_step_item_ids()

    async def async_step_item_ids(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step to collect item ids."""
        errors = {}
        if user_input is not None:
            self._config[CONF_ITEM_IDS] = user_input.get(CONF_ITEM_IDS, [])
            return await self.async_step_finished()
        return self.async_show_form(
            step_id="item_ids", data_schema=ITEM_IDS_SCHEMA, errors=errors
        )

    async def async_step_finished(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step after login has succeeded."""
        self._config[CONF_ACCESS_TOKEN] = self._tgtg.access_token
        self._config[CONF_REFRESH_TOKEN] = self._tgtg.refresh_token
        self._config[CONF_COOKIE] = self._tgtg.cookie
        dismiss_captcha(self.hass, f"tgtg_captcha_{self.flow_id}")
        if self.context.get("source") in (SOURCE_REAUTH, SOURCE_RECONFIGURE):
            entry = (
                self._get_reauth_entry()
                if self.context["source"] == SOURCE_REAUTH
                else self._get_reconfigure_entry()
            )
            self._config["api_retry_after"] = 0
            dismiss_captcha(self.hass, f"tgtg_captcha_{entry.entry_id}")
            return self.async_update_reload_and_abort(entry, data_updates=self._config)
        return self.async_create_entry(
            title=self._config[CONF_EMAIL],
            data=self._config,
        )

    async def async_step_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step after login has failed — lets the user retry without restarting setup."""
        if user_input is not None:
            self._login_task = None
            self._polling_id = None
            self._login_error = None
            return await self.async_step_login()
        error = self._login_error or (
            self._login_task.exception() if self._login_task else None
        )
        captcha_url = get_captcha_url(error) if error else None
        if captcha_url:
            await async_show_captcha(
                self.hass, captcha_url, f"tgtg_captcha_{self.flow_id}"
            )
            # A separate step, so the text around the link can be translated.
            return self.async_show_form(
                step_id="failed_captcha",
                data_schema=vol.Schema({}),
                description_placeholders={"captcha_url": f"<{captcha_url}>"},
            )
        return self.async_show_form(
            step_id="failed",
            data_schema=vol.Schema({}),
            errors={"base": _login_error_key(error)},
        )

    async def async_step_failed_captcha(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Retry after a CAPTCHA."""
        return await self.async_step_failed(user_input)

    async def async_step_reauth(
        self, entry_data: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reauthentication."""
        self._config = dict(entry_data or self._get_reauth_entry().data)
        return await self.async_step_reauth_confirm()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Allow manually renewing the session from the integration menu."""
        self._config = dict(self._get_reconfigure_entry().data)
        return await self.async_step_reauth_confirm(user_input)

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            self._tgtg = await self.hass.async_add_executor_job(
                partial(TgtgClient, email=self._config[CONF_EMAIL])
            )
            return await self.async_step_login()
        return self.async_show_form(
            step_id="reauth_confirm", data_schema=vol.Schema({})
        )

    async def async_step_import(self, import_data: dict[str, Any]) -> ConfigFlowResult:
        """Import configuration from YAML."""
        _LOGGER.info("Importing TGTG configuration from YAML")

        # Email is required for import
        if CONF_EMAIL not in import_data or not import_data[CONF_EMAIL]:
            _LOGGER.error("Cannot import YAML config without email")
            return self.async_abort(reason="import_missing_email")

        # Check if already configured
        await self.async_set_unique_id(import_data[CONF_EMAIL])
        self._abort_if_unique_id_configured()

        # Create config entry with imported data
        # Token validation is skipped - if expired, reauth flow will handle it
        return self.async_create_entry(
            title=f"{import_data[CONF_EMAIL]} (imported)",
            data={
                CONF_EMAIL: import_data[CONF_EMAIL],
                CONF_ACCESS_TOKEN: import_data[CONF_ACCESS_TOKEN],
                CONF_REFRESH_TOKEN: import_data[CONF_REFRESH_TOKEN],
                CONF_COOKIE: import_data[CONF_COOKIE],
                CONF_ITEM_IDS: import_data.get(CONF_ITEM_IDS, []),
            },
        )


class TGTGOptionsFlow(OptionsFlowWithReload):
    """Configure polling intervals without renewing authentication."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(
                title="", data={**self.config_entry.options, **user_input}
            )
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SCAN_INTERVAL,
                        default=self.config_entry.options.get(
                            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
                        ),
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=1440)),
                    vol.Required(
                        CONF_SALES_SCAN_INTERVAL,
                        default=self.config_entry.options.get(
                            CONF_SALES_SCAN_INTERVAL, DEFAULT_SALES_SCAN_INTERVAL
                        ),
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=1440)),
                }
            ),
        )
