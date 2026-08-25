"""AsusRouter update module."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
from typing import Any

from asusrouter.connection_config import ARConnectionConfigKey
from asusrouter.modules.system import AsusSystem
from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)

from .const import (
    ASUSROUTER,
    CONF_DEFAULT_MERLIN_FIRMWARE,
    CONF_DEFAULT_MERLIN_INSTALL,
    CONF_MERLIN_FIRMWARE,
    CONF_MERLIN_INSTALL,
    COORDINATOR,
    DOMAIN,
    FIRMWARE,
    ICON_UPDATE,
    STATIC_UPDATES,
)
from .dataclass import ARUpdateDescription
from .entity import ARBinaryEntity, async_setup_ar_entry
from .helpers import to_unique_id
from .modules import merlin
from .router import ARDevice

_LOGGER = logging.getLogger(__name__)

MERLIN_SCAN_INTERVAL = timedelta(hours=6)
# How long the router needs to write the image and come back.
MERLIN_INSTALL_WAIT = 240


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up AsusRouter updates."""

    updates = STATIC_UPDATES.copy()

    await async_setup_ar_entry(
        hass, config_entry, async_add_entities, updates, ARUpdate
    )

    await _async_setup_merlin(hass, config_entry, async_add_entities)


def _installed_firmware(
    firmware_data: dict[str, Any] | None,
) -> str | None:
    """Read the version the router reports it is running."""

    if not firmware_data:
        return None
    coordinator = firmware_data.get(COORDINATOR)
    data = getattr(coordinator, "data", None) or {}
    current = data.get("current")
    return str(current) if current else None


async def _async_setup_merlin(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Asuswrt-Merlin update entity, if this router wants one."""

    router: ARDevice = hass.data[DOMAIN][config_entry.entry_id][ASUSROUTER]
    firmware_data = router.sensor_coordinator.get(FIRMWARE)

    mode = config_entry.options.get(
        CONF_MERLIN_FIRMWARE, CONF_DEFAULT_MERLIN_FIRMWARE
    )
    detected = merlin.running_merlin(
        router.bridge.identity, _installed_firmware(firmware_data)
    )
    if not merlin.wanted(mode, detected):
        _LOGGER.debug(
            "No Merlin firmware entity for %s: mode=%s, running Merlin=%s",
            router.mac,
            merlin.normalise_mode(mode),
            detected,
        )
        return

    if firmware_data is None:
        _LOGGER.warning(
            "Merlin firmware entity needs the firmware sensors; none for %s",
            router.mac,
        )
        return

    session = async_get_clientsession(hass)
    model = router.bridge.model

    async def _async_update() -> dict[str, Any]:
        try:
            release = await merlin.async_fetch_release(session, model)
        except Exception as ex:  # noqa: BLE001
            raise UpdateFailed(
                f"Cannot read the Asuswrt-Merlin feed: {ex}"
            ) from ex
        data = merlin.describe(release)
        data["release"] = release
        return data

    coordinator: DataUpdateCoordinator = DataUpdateCoordinator(
        hass,
        _LOGGER,
        name=f"{DOMAIN} merlin firmware {router.mac}",
        update_method=_async_update,
        update_interval=MERLIN_SCAN_INTERVAL,
    )
    await coordinator.async_config_entry_first_refresh()

    allow_install = config_entry.options.get(
        CONF_MERLIN_INSTALL, CONF_DEFAULT_MERLIN_INSTALL
    )
    async_add_entities(
        [
            ARMerlinUpdate(
                coordinator,
                firmware_data[COORDINATOR],
                router,
                allow_install=allow_install,
                running_merlin=detected,
            )
        ]
    )


class ARUpdate(ARBinaryEntity, UpdateEntity):
    """AsusRouter update."""

    def __init__(
        self,
        coordinator: DataUpdateCoordinator,
        router: ARDevice,
        description: ARUpdateDescription,
    ) -> None:
        """Initialize AsusRouter update."""

        super().__init__(coordinator, router, description)
        self.entity_description: ARUpdateDescription = description

        self._attr_installed_version = self.extra_state_attributes.get(
            "current"
        )
        self._attr_latest_version = self.extra_state_attributes.get("latest")
        self._attr_release_summary = self.extra_state_attributes.get(
            "release_note"
        )
        self._attr_in_progress = False

        self._attr_supported_features = (
            UpdateEntityFeature.RELEASE_NOTES
            | UpdateEntityFeature.INSTALL
            | UpdateEntityFeature.PROGRESS
        )

    def release_notes(self) -> str | None:
        """Return the release notes."""

        return self.extra_state_attributes.get("release_note")

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Install the update."""
        try:
            _LOGGER.debug(
                "Trying to install Firmware update. "
                "This might take several minutes."
            )
            result = await self.api.async_set_state(
                state=AsusSystem.FIRMWARE_UPGRADE,
            )
            if not result:
                _LOGGER.debug(
                    "Something went wrong while trying to install the update."
                )
            else:
                self._attr_in_progress = True
                await asyncio.sleep(120)
                self._attr_in_progress = False

        except Exception as ex:  # noqa: BLE001
            _LOGGER.error(
                "An exception occurred while trying to install the update: %s",
                ex,
            )


class ARMerlinUpdate(CoordinatorEntity, UpdateEntity):
    """Asuswrt-Merlin firmware, read from Merlin's own feed.

    Shows the newest Merlin release for this router's model whatever firmware
    the router runs, so a stock router sees Merlin as an alternative and a
    Merlin router sees its real update. Installing downloads the verified image
    and uploads it the way the web UI's "Upload" button does — the only install
    path Merlin has.
    """

    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_icon = ICON_UPDATE
    _attr_title = "Asuswrt-Merlin"
    _attr_has_entity_name = False

    def __init__(
        self,
        coordinator: DataUpdateCoordinator,
        firmware_coordinator: DataUpdateCoordinator,
        router: ARDevice,
        allow_install: bool = False,
        running_merlin: bool | None = None,
    ) -> None:
        """Initialize."""

        super().__init__(coordinator)
        self.router = router
        self.api = router.bridge.api
        self._firmware_coordinator = firmware_coordinator
        self._allow_install = allow_install
        self._running_merlin = running_merlin

        self._attr_name = f"{router._conf_name} Asuswrt-Merlin firmware"  # noqa: SLF001
        self._attr_unique_id = to_unique_id(f"{router.mac}_merlin_firmware")
        self._attr_device_info = router.device_info
        self._attr_release_url = merlin.MERLIN_RELEASE_URL
        self._attr_in_progress = False

        features = UpdateEntityFeature.RELEASE_NOTES
        if allow_install:
            features |= (
                UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS
            )
        self._attr_supported_features = features

    async def async_added_to_hass(self) -> None:
        """Also follow the router's own firmware coordinator."""

        await super().async_added_to_hass()
        self.async_on_remove(
            self._firmware_coordinator.async_add_listener(
                self.async_write_ha_state
            )
        )

    @property
    def _release(self) -> merlin.MerlinRelease | None:
        data = self.coordinator.data or {}
        return data.get("release")

    @property
    def installed_version(self) -> str | None:
        """Running firmware, in Merlin's notation when it parses."""

        data = self._firmware_coordinator.data or {}
        current = data.get("current")
        parsed = merlin.parse_version(current)
        return str(parsed) if parsed else current

    @property
    def latest_version(self) -> str | None:
        """Newest Merlin release for this model."""

        release = self._release
        return str(release.version) if release else None

    @property
    def release_summary(self) -> str | None:
        """First line of the release note."""

        release = self._release
        if release and release.release_note:
            return release.release_note.splitlines()[0][:255]
        return None

    def release_notes(self) -> str | None:
        """Return the release notes."""

        release = self._release
        return release.release_note if release else None

    def version_is_newer(
        self, latest_version: str, installed_version: str
    ) -> bool:
        """Compare as Merlin versions, whatever spelling each side uses."""

        latest = merlin.parse_version(latest_version)
        installed = merlin.parse_version(installed_version)
        if latest is None or installed is None:
            return latest_version != installed_version
        return latest.tuple > installed.tuple

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Feed details."""

        data = dict(self.coordinator.data or {})
        data.pop("release", None)
        data["install_allowed"] = self._allow_install
        data["running_merlin"] = self._running_merlin
        return data

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Download the Merlin image, verify it, upload it to the router."""

        if not self._allow_install:
            _LOGGER.warning(
                "Installing Merlin firmware is disabled in the options"
            )
            return
        release = self._release
        if release is None:
            _LOGGER.warning("No Merlin release known for %s", self.router.mac)
            return

        session = async_get_clientsession(self.hass)
        self._attr_in_progress = True
        self._attr_update_percentage = None
        self.async_write_ha_state()
        try:
            image = await merlin.async_download_image(session, release)
            # The library keeps the authenticated session state private;
            # the upload needs its cookie and web panel URL.
            connection = self.api._connection  # noqa: SLF001
            if connection is None or not connection.connected:
                await self.api.async_connect()
                connection = self.api._connection  # noqa: SLF001
            accepted = await merlin.async_upload_image(
                session,
                connection.webpanel,
                connection._header,  # noqa: SLF001
                image,
                verify_ssl=connection.config.get(
                    ARConnectionConfigKey.VERIFY_SSL
                ),
            )
            if not accepted:
                _LOGGER.error(
                    "Router %s did not accept the Merlin image %s",
                    self.router.mac,
                    image.filename,
                )
                return
            _LOGGER.info(
                "Merlin %s uploaded to %s; writing, then reboot",
                release.version,
                self.router.mac,
            )
            await asyncio.sleep(MERLIN_INSTALL_WAIT)
            await self._firmware_coordinator.async_request_refresh()
        except Exception as ex:  # noqa: BLE001
            _LOGGER.error(
                "Installing Merlin firmware on %s failed: %s",
                self.router.mac,
                ex,
            )
        finally:
            self._attr_in_progress = False
            self.async_write_ha_state()
