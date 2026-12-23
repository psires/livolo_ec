"""UI configuration, credential repair and bounded network management."""

import re

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, OptionsFlow
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers import device_registry as dr, selector

from ._client import (
    AuthenticationError,
    Client,
    CommandFailed,
    IncompatibleError,
    LivoloError,
    network_id,
    normalize_url,
)
from .const import CONF_ALLOW_SIMULATED, CONF_DEVELOPMENT, CONF_TOKEN, CONF_URL, DOMAIN
from .firmware_presentation import guidance, job_summary, public_code
from .bootstrap_flow import BootstrapFlowMixin


def connection_schema(defaults):
    """Build the endpoint form without echoing stored credentials.

    @param defaults Existing non-secret connection settings.
    @return Schema for a connection or credential-repair step.
    """
    return vol.Schema(
        {
            vol.Required(
                CONF_URL, default=defaults.get(CONF_URL, "http://localhost:8090")
            ): str,
            vol.Required(CONF_TOKEN): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
            vol.Optional(
                CONF_ALLOW_SIMULATED, default=defaults.get(CONF_ALLOW_SIMULATED, False)
            ): bool,
        }
    )


class LivoloConfigFlow(BootstrapFlowMixin, ConfigFlow, domain=DOMAIN):
    """Connect to an existing daemon; never open or flash serial during discovery."""

    VERSION = 1

    def __init__(self):
        """Initialize optional discovered connection hints."""
        self._defaults = {}

    async def _connection(self, step, user_input):
        """Validate a live API endpoint and prevent accidental network replacement.

        @param step Flow step for the form.
        @param user_input Submitted settings, or None to display a form.
        @return Config flow result.
        """
        errors = {}
        if user_input is not None:
            try:
                data = dict(user_input)
                data[CONF_URL] = normalize_url(data[CONF_URL])
                setup_radio = data.pop("setup_radio", False)
                if step == "user" and setup_radio:
                    self._bootstrap_settings = data
                    return await self.async_step_radio_setup()
                client = Client(
                    async_get_clientsession(self.hass), data[CONF_URL], data[CONF_TOKEN]
                )
                info = await client.info()
                envelope = await client.snapshot()
                identity = network_id(info)
                if identity != network_id(envelope["data"]):
                    raise IncompatibleError("Network changed during validation")
                if (
                    info.get("simulated") or envelope["data"].get("simulated")
                ) and not data.get(CONF_ALLOW_SIMULATED):
                    errors["base"] = "simulation_disabled"
                else:
                    await self.async_set_unique_id(identity)
                    if step in ("reconfigure", "reauth_confirm"):
                        entry = (
                            self._get_reconfigure_entry()
                            if step == "reconfigure"
                            else self._get_reauth_entry()
                        )
                        if entry.unique_id != identity:
                            return self.async_abort(reason="wrong_network")
                        return self.async_update_reload_and_abort(entry, data=data)
                    self._abort_if_unique_id_configured()
                    return self.async_create_entry(
                        title=f"Livolo EC {info['gateway']}", data=data
                    )
            except AuthenticationError:
                errors["base"] = "invalid_auth"
            except IncompatibleError:
                errors["base"] = "incompatible"
            except LivoloError:
                errors["base"] = "cannot_connect"
            except ValueError:
                errors["base"] = "invalid_url"
        return self.async_show_form(
            step_id=step,
            data_schema=(
                connection_schema(self._defaults).extend(
                    {vol.Optional("setup_radio", default=False): bool}
                )
                if step == "user"
                else connection_schema(self._defaults)
            ),
            errors=errors,
        )

    async def async_step_user(self, user_input=None):
        """Configure the authenticated daemon manually.

        @param user_input Submitted connection settings.
        """
        return await self._connection("user", user_input)

    async def async_step_hassio(self, discovery_info):
        """Offer a discovered app endpoint while still requiring user credentials.

        @param discovery_info Supervisor service information.
        """
        config = discovery_info.config
        self._defaults = {CONF_URL: config.get("url", "http://localhost:8090")}
        return await self.async_step_user()

    async def async_step_reconfigure(self, user_input=None):
        """Change the endpoint or credential without changing network identity.

        @param user_input Replacement connection settings.
        """
        self._defaults = self._get_reconfigure_entry().data
        return await self._connection("reconfigure", user_input)

    async def async_step_reauth(self, entry_data):
        """Start credential repair for an existing entry.

        @param entry_data Previous entry settings.
        """
        self._defaults = entry_data
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        """Validate replacement credentials against the original network.

        @param user_input Replacement connection settings.
        """
        return await self._connection("reauth_confirm", user_input)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Expose targeted commissioning actions through HA's Configure dialog.

        @param config_entry Entry whose daemon should receive the operations.
        """
        return LivoloOptionsFlow()


class LivoloOptionsFlow(BootstrapFlowMixin, OptionsFlow):
    """Use the daemon's device registry and bounded pairing windows."""

    def __init__(self):
        """Keep the reviewed discovery only for this commissioning flow."""
        self._review = None

    def _client(self):
        """Use the configured daemon without owning an HTTP session."""
        coordinator = getattr(self.config_entry, "runtime_data", None)
        transport = getattr(coordinator, "transport", None)
        if coordinator is not None and (
            transport is None or not transport.session.closed
        ):
            return coordinator.client
        data = self.config_entry.data
        return Client(
            async_get_clientsession(self.hass), data[CONF_URL], data[CONF_TOKEN]
        )

    async def _discoveries(self):
        """Fetch current unregistered candidates, including unsupported observations.

        @return Candidate mapping and current radio readiness.
        """
        data = (await self._client().snapshot())["data"]
        if network_id(data) != self.config_entry.unique_id:
            raise IncompatibleError("The daemon network changed")
        registered = {device["id"] for device in data["devices"]}
        candidates = {
            item["device"]: item
            for item in data.get("discoveries", [])
            if isinstance(item, dict)
            and isinstance(item.get("device"), str)
            and re.fullmatch(r"[0-9a-f]{8}", item["device"])
            and not item.get("configured")
            and item["device"] not in registered
        }
        return candidates, data["ready"]

    @staticmethod
    def _detected_profile(candidate):
        """Accept only a complete server-classified profile, never infer output count.

        @param candidate Current discovery record, or an empty mapping.
        @return Valid detected profile or None for unavailable evidence.
        """
        profile = candidate.get("profile")
        if (
            isinstance(profile, dict)
            and profile.get("status") == "detected"
            and type(profile.get("outputs")) is int
            and profile["outputs"] in (1, 2)
            and isinstance(profile.get("suffix"), str)
            and re.fullmatch(r"[0-9a-f]{4}", profile["suffix"])
            and isinstance(profile.get("token"), str)
            and profile["token"]
        ):
            return profile
        return None

    async def async_step_init(self, user_input=None):
        """Show management actions without changing user names or areas.

        @param user_input Unused menu input.
        """
        actions = [
            "pair_new",
            "refresh",
            "forget",
            "firmware_preflight",
            "radio_setup",
            "settings",
        ]
        coordinator = getattr(self.config_entry, "runtime_data", None)
        if coordinator and coordinator.commissioning.re_pair_supported:
            actions.insert(1, "re_pair")
        if coordinator and (
            coordinator.commissioning.summary or coordinator.commissioning.pending
        ):
            actions.insert(1, "pairing_status")
        if self._development_enabled():
            actions.append("development")
        return self.async_show_menu(step_id="init", menu_options=actions)

    def _development_enabled(self):
        """Read the current per-hub option, including changes from another open flow."""
        return self.config_entry.options.get(CONF_DEVELOPMENT) is True

    def _development_guard(self, *, outcome=None):
        """End a disabled manual flow without hiding an already submitted command's result.

        @param outcome Known status or unknown after an already submitted command.
        """
        if self._development_enabled():
            return None
        self._review = None
        return self.async_abort(
            reason=(
                "development_disabled_after_command"
                if outcome is not None
                else "development_disabled"
            ),
            description_placeholders=(
                {"outcome": outcome} if outcome is not None else None
            ),
        )

    async def async_step_settings(self, user_input=None):
        """Persist Development without replacing unrelated, possibly concurrent options.

        @param user_input Explicit Development preference, or None to show settings.
        """
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data={
                    **self.config_entry.options,
                    CONF_DEVELOPMENT: user_input[CONF_DEVELOPMENT],
                },
            )
        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_DEVELOPMENT, default=self._development_enabled()
                    ): bool
                }
            ),
        )

    async def async_step_development(self, user_input=None):
        """Group manual commissioning paths behind the explicit per-hub setting.

        @param user_input Unused menu input.
        """
        if blocked := self._development_guard():
            return blocked
        return self.async_show_menu(
            step_id="development", menu_options=["add", "discover", "pair"]
        )

    async def async_step_pair_new(self, user_input=None):
        """Start one bounded session or attach to the existing active session.

        @param user_input Explicit submission to start; None only displays instructions.
        """
        errors = {}
        detail = ""
        coordinator = getattr(self.config_entry, "runtime_data", None)
        manager = coordinator.commissioning if coordinator else None
        if not manager:
            errors["base"] = "cannot_connect"
        elif not manager.supported:
            errors["base"] = "commissioning_unsupported"
        elif manager.active or manager.pending:
            return await self.async_step_pairing_status()
        elif user_input is not None:
            try:
                await manager.act()
                return await self.async_step_pairing_status()
            except HomeAssistantError as error:
                errors["base"] = "commissioning_failed"
                detail = str(error)
        return self.async_show_form(
            step_id="pair_new",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders={"detail": detail},
        )

    async def async_step_re_pair(self, user_input=None):
        """Select a registered device and explicitly start one re-pair session.

        @param user_input Selected device ID, or None to display the selector.
        """
        coordinator = getattr(self.config_entry, "runtime_data", None)
        manager = coordinator.commissioning if coordinator else None
        errors = {}
        detail = ""
        devices = coordinator.data.get("devices", []) if coordinator else []
        choices = [
            selector.SelectOptionDict(
                value=device["id"],
                label=f"{device.get('name') or 'Livolo'} ({device['id']})",
            )
            for device in devices
            if isinstance(device.get("id"), str)
            and re.fullmatch(r"[0-9a-f]{8}", device["id"])
        ]
        if not manager:
            errors["base"] = "cannot_connect"
        elif not manager.re_pair_supported:
            errors["base"] = "re_pair_unsupported"
        elif manager.active or manager.pending:
            return await self.async_step_pairing_status()
        elif user_input is not None:
            try:
                device = user_input.get("device")
                if not isinstance(device, str) or not any(
                    option["value"] == device for option in choices
                ):
                    raise HomeAssistantError("Select a registered device.")
                await manager.act(re_pair_device=device)
                return await self.async_step_pairing_status()
            except HomeAssistantError as error:
                errors["base"] = "commissioning_failed"
                detail = str(error)
        return self.async_show_form(
            step_id="re_pair",
            data_schema=vol.Schema(
                {
                    vol.Required("device"): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=choices, mode=selector.SelectSelectorMode.DROPDOWN
                        )
                    )
                }
            ),
            errors=errors,
            description_placeholders={"detail": detail},
        )

    async def async_step_pairing_status(self, user_input=None):
        """Display the same session as the gateway controls, with explicit cancellation.

        @param user_input Refresh, close a terminal report, or explicitly stop the session.
        """
        coordinator = getattr(self.config_entry, "runtime_data", None)
        if not coordinator:
            return await self.async_step_pair_new()
        manager = coordinator.commissioning
        errors = {}
        try:
            await manager.refresh()
            if user_input is not None:
                if user_input.get("stop"):
                    if manager.can_cancel:
                        await manager.act(cancel=True)
                elif not manager.active and not manager.pending:
                    return self.async_create_entry(
                        title="", data=dict(self.config_entry.options)
                    )
        except (LivoloError, HomeAssistantError):
            errors["base"] = "commissioning_failed"
        details = manager.attributes
        observations = (
            "; ".join(
                f"{item['device']}: {item['explanation']}"
                for item in details.get("observations", [])
            )
            or "No pairing announcements recorded."
        )
        return self.async_show_form(
            step_id="pairing_status",
            data_schema=vol.Schema(
                {vol.Optional("stop", default=False): bool}
                if manager.active or manager.pending
                else {}
            ),
            errors=errors,
            description_placeholders={
                "status": manager.status,
                "explanation": details["explanation"],
                "session": details.get("unresolved_request_id")
                or details.get("session_id")
                or "None",
                "remaining": str(details.get("seconds_remaining", 0)),
                "device": details.get("device")
                or details.get("re_pair_device")
                or "Not detected",
                "outputs": str(details.get("outputs") or "Not detected"),
                "registered": (
                    "Existing device retained"
                    if details.get("re_pair_device")
                    else "Yes" if details.get("registered") else "No"
                ),
                "reason": details.get("reason")
                or (
                    "Still in progress; no session error reported."
                    if manager.active
                    else "No session error reported."
                ),
                "observations": observations,
            },
        )

    async def async_step_firmware_preflight(self, user_input=None):
        """Display advisory firmware checks without starting maintenance or a job.

        @param user_input Optional refresh request; otherwise submit closes the report.
        """
        if user_input is not None and not user_input.get("refresh"):
            return self.async_create_entry(
                title="", data=dict(self.config_entry.options)
            )
        errors = {}
        placeholders = {
            key: "Unknown"
            for key in (
                "board",
                "installed",
                "target",
                "compatible",
                "executable",
                "reason",
                "checks",
            )
        }
        placeholders.update(
            last_installed="Not reported",
            job="Firmware status could not be read. No installation was requested.",
            guidance="Refresh after checking the daemon connection. This screen does not install firmware.",
            gateway_link="Open the Livolo EC gateway device to inspect its firmware update control.",
        )
        gateway = dr.async_get(self.hass).async_get_device(
            identifiers={(DOMAIN, self.config_entry.unique_id)}
        )
        if gateway and self.config_entry.entry_id in gateway.config_entries:
            placeholders["gateway_link"] = (
                f"[Open the gateway device](/config/devices/device/{gateway.id}) "
                "for the standard firmware update control and live Radio firmware status."
            )
        try:
            client = self._client()
            data = (await client.snapshot())["data"]
            if network_id(data) != self.config_entry.unique_id:
                raise IncompatibleError("The daemon network changed")
            firmware = data.get("firmware_update")
            placeholders["job"] = job_summary(firmware)
            if isinstance(firmware, dict):
                placeholders["last_installed"] = public_code(
                    firmware.get("installed_version")
                )
            if (
                not isinstance(firmware, dict)
                or firmware.get("preflight_supported") is not True
            ):
                errors["base"] = "preflight_unsupported"
                placeholders["guidance"] = (
                    "Update the Livolo daemon to enable compatibility checks. "
                    "Existing switch control remains available."
                )
            else:
                report = await client.firmware_preflight()
                placeholders.update(
                    {
                        "board": report["board"] or "Unknown",
                        "installed": report["installed_version"] or "Unknown",
                        "target": report["target_version"] or "None available",
                        "compatible": (
                            "Unknown"
                            if report["compatible"] is None
                            else "Yes" if report["compatible"] else "No"
                        ),
                        "executable": "Yes" if report["executable"] else "No",
                        "reason": (report["blocked_reason"] or "none").replace(
                            "_", " "
                        ),
                        "checks": "\n".join(
                            f"- {item['id'].replace('_', ' ')}: {item['status']} ({item['code'].replace('_', ' ')})"
                            for item in report["checks"]
                        ),
                        "guidance": guidance(report["blocked_reason"], firmware),
                    }
                )
        except AuthenticationError:
            errors["base"] = "invalid_auth"
        except IncompatibleError:
            errors["base"] = "incompatible"
        except LivoloError:
            errors["base"] = "cannot_connect"
        return self.async_show_form(
            step_id="firmware_preflight",
            data_schema=vol.Schema({vol.Optional("refresh", default=False): bool}),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_discover(self, user_input=None):
        """Refresh observed candidates or review one explicitly selected switch.

        @param user_input Optional candidate selection or manual setup request.
        """
        if blocked := self._development_guard():
            return blocked
        self._review = None
        if user_input and user_input.get("manual"):
            return await self.async_step_add()
        errors = {}
        candidates = {}
        try:
            candidates, ready = await self._discoveries()
            if user_input and user_input.get("device"):
                device = user_input["device"]
                profile = self._detected_profile(candidates.get(device, {}))
                if ready and profile:
                    self._review = dict(device=device, **profile)
                    return await self.async_step_detected()
                errors["base"] = "detection_unavailable"
            elif not ready:
                errors["base"] = "radio_not_ready"
        except AuthenticationError:
            errors["base"] = "invalid_auth"
        except IncompatibleError:
            errors["base"] = "incompatible"
        except LivoloError:
            errors["base"] = "cannot_connect"
        return self._discovery_form(candidates, errors)

    def _discovery_form(self, candidates, errors):
        """Offer selection, an explicit refresh, and a manual compatibility fallback.

        @param candidates Unregistered observations from a fresh API snapshot.
        @param errors Form-level failures to display.
        """
        if blocked := self._development_guard():
            return blocked
        fields = {}
        if candidates:
            options = []
            for device, candidate in sorted(candidates.items()):
                profile = self._detected_profile(candidate)
                if profile:
                    label = f"{device} — {profile['outputs']} output(s), experimental"
                else:
                    status = (candidate.get("profile") or {}).get("status")
                    label = f"{device} — " + {
                        "stale": "expired evidence",
                        "ambiguous": "conflicting evidence",
                    }.get(status, "unknown profile; manual setup available")
                options.append({"value": device, "label": label})
            fields[vol.Optional("device")] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=options,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )
        fields[vol.Optional("manual", default=False)] = bool
        return self.async_show_form(
            step_id="discover",
            data_schema=vol.Schema(fields),
            errors=errors,
            description_placeholders={"count": str(len(candidates))},
        )

    async def async_step_detected(self, user_input=None):
        """Register exactly the profile reviewed by the user, subject to revalidation.

        @param user_input Chosen name or request to return to discovery.
        """
        if blocked := self._development_guard():
            return blocked
        if not self._review or (user_input and user_input.get("rescan")):
            return await self.async_step_discover()
        review = self._review
        errors = {}
        submitted = False
        if user_input is not None:
            try:
                candidates, ready = await self._discoveries()
                current = self._detected_profile(candidates.get(review["device"], {}))
                if (
                    not ready
                    or not current
                    or any(
                        current[key] != review[key]
                        for key in ("token", "outputs", "suffix")
                    )
                ):
                    self._review = None
                    return self._discovery_form(
                        candidates, {"base": "detection_changed"}
                    )
                # Another options flow may disable Development during the lookup.
                if blocked := self._development_guard():
                    return blocked
                submitted = True
                await self._client().command(
                    "add",
                    {
                        "device": review["device"],
                        "name": user_input["name"],
                        "auto_detect": True,
                        "profile_token": review["token"],
                    },
                )
                return self.async_create_entry(
                    title="", data=dict(self.config_entry.options)
                )
            except CommandFailed as error:
                # A fresh selection is required after rejection or uncertain completion.
                self._review = None
                if blocked := self._development_guard(
                    outcome=str(error.result.get("status", "unknown"))
                ):
                    return blocked
                return self._discovery_form({}, {"base": "detection_failed"})
            except AuthenticationError:
                errors["base"] = "invalid_auth"
            except IncompatibleError:
                errors["base"] = "incompatible"
            except LivoloError:
                errors["base"] = "cannot_connect"
        if blocked := self._development_guard(outcome="unknown" if submitted else None):
            return blocked
        return self.async_show_form(
            step_id="detected",
            data_schema=vol.Schema(
                {
                    vol.Required("name", default=f"Livolo {review['device']}"): vol.All(
                        str, vol.Length(min=1, max=100)
                    ),
                    vol.Optional("rescan", default=False): bool,
                }
            ),
            errors=errors,
            description_placeholders={
                "device": review["device"],
                "outputs": str(review["outputs"]),
                "suffix": review["suffix"],
            },
        )

    async def _action(self, step, action, schema, user_input):
        """Execute one deliberate registry or radio operation.

        @param step Visible form step.
        @param action Native service action.
        @param schema Validated form fields.
        @param user_input User-submitted service arguments.
        """
        if step in ("add", "pair") and (blocked := self._development_guard()):
            return blocked
        errors = {}
        if user_input is not None:
            client = self._client()
            payload = dict(user_input)
            if step == "forget":
                if not payload.pop("confirm", False):
                    errors["base"] = "confirm_required"
                else:
                    errors = {}
            if not errors:
                try:
                    if step in ("add", "pair") and (
                        blocked := self._development_guard()
                    ):
                        return blocked
                    await client.command(action, payload)
                    return self.async_create_entry(
                        title="", data=dict(self.config_entry.options)
                    )
                except CommandFailed as error:
                    if step in ("add", "pair") and (
                        blocked := self._development_guard(
                            outcome=str(error.result.get("status", "unknown"))
                        )
                    ):
                        return blocked
                    errors["base"] = "command_failed"
                    return self.async_show_form(
                        step_id=step,
                        data_schema=schema,
                        errors=errors,
                        description_placeholders={
                            "outcome": str(error.result.get("status", "unknown"))
                        },
                    )
                except LivoloError:
                    if step in ("add", "pair") and (
                        blocked := self._development_guard(outcome="unknown")
                    ):
                        return blocked
                    errors["base"] = "cannot_connect"
        if step in ("add", "pair") and (blocked := self._development_guard()):
            return blocked
        return self.async_show_form(
            step_id=step,
            data_schema=schema,
            errors=errors,
            description_placeholders={"outcome": ""},
        )

    async def async_step_add(self, user_input=None):
        """Register a verified explicit switch profile before opening pairing.

        @param user_input Wire identity and configured profile.
        """
        return await self._action(
            "add",
            "add",
            vol.Schema(
                {
                    vol.Required("device"): str,
                    vol.Required("name"): str,
                    vol.Required("outputs", default=2): vol.In([1, 2]),
                    vol.Required("suffix", default="0002"): str,
                }
            ),
            user_input,
        )

    async def async_step_pair(self, user_input=None):
        """Open or close a targeted pairing window, never automatic admission.

        @param user_input Registered device and bounded duration.
        """
        return await self._action(
            "pair",
            "pair",
            vol.Schema(
                {
                    vol.Required("device"): str,
                    vol.Required("seconds", default=120): vol.All(
                        vol.Coerce(int), vol.Range(min=0, max=300)
                    ),
                }
            ),
            user_input,
        )

    async def async_step_refresh(self, user_input=None):
        """Request one bounded read-only state transaction.

        @param user_input Registered device identity.
        """
        return await self._action(
            "refresh", "refresh", vol.Schema({vol.Required("device"): str}), user_input
        )

    async def async_step_forget(self, user_input=None):
        """Forget the host record after explicit confirmation, without factory reset.

        @param user_input Device identity and explicit confirmation.
        """
        return await self._action(
            "forget",
            "remove",
            vol.Schema(
                {
                    vol.Required("device"): str,
                    vol.Required("confirm", default=False): bool,
                }
            ),
            user_input,
        )
