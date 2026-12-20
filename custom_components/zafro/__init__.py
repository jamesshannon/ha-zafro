"""The Zafro integration."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util.ssl import get_default_context
from pyzafro import ZafroAuthError, ZafroBrokerRefusedError, ZafroClient, ZafroError

from .const import CONNECT_TIMEOUT, DOMAIN
from .coordinator import ZafroCoordinator
from .discovery import ZafroDiscovery

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import DeviceEntry

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.SWITCH,
]


@dataclass
class ZafroRuntimeData:
    """Everything the platforms need, hung off the config entry."""

    client: ZafroClient
    coordinators: dict[str, ZafroCoordinator]
    #: One per platform, registered during its setup and called by discovery when a
    #: device shows up later. Each decides for itself which of its entities, if any,
    #: the new device's capabilities justify.
    new_device_callbacks: list[Callable[[list[ZafroCoordinator]], None]] = field(
        default_factory=list
    )


type ZafroConfigEntry = ConfigEntry[ZafroRuntimeData]


async def async_setup_entry(hass: HomeAssistant, entry: ZafroConfigEntry) -> bool:
    """Set up Zafro from a config entry."""
    # Logged so a reload is legible in a log filtered to this integration. Without it
    # the only trace is the account being authenticated again, which is easy to read
    # as a reconnect when it is really a teardown and a fresh start.
    _LOGGER.debug("Setting up entry %s", entry.entry_id)
    client = ZafroClient(
        async_get_clientsession(hass),
        entry.data[CONF_EMAIL],
        entry.data[CONF_PASSWORD],
        # No client id: the broker accepts only the phone app's, which the library
        # derives. Entries made before 1.5.0 still carry a "client_id" key; it is
        # unused, and the broker would refuse it.
        # Home Assistant builds this once at startup, off the loop. Without it the
        # library reads the system trust store when the socket opens, which blocks.
        tls_context=get_default_context(),
    )

    try:
        await client.async_authenticate()
        devices = await client.async_get_devices()
    except ZafroAuthError as err:
        raise ConfigEntryAuthFailed(err) from err
    except ZafroError as err:
        raise ConfigEntryNotReady(err) from err

    # The listener owns the socket and its own reconnect loop; it runs until the entry
    # is unloaded. Started before the first refresh because that refresh is itself an
    # MQTT round trip.
    entry.async_create_background_task(
        hass, _async_listen(hass, entry, client), f"{entry.entry_id} zafro listener"
    )
    try:
        await client.async_wait_connected(CONNECT_TIMEOUT)
    except ZafroAuthError as err:
        # The listener logs in again for the broker credentials, so a password
        # changed between the two calls above and now surfaces here.
        raise ConfigEntryAuthFailed(err) from err
    except ZafroError as err:
        raise ConfigEntryNotReady(err) from err

    coordinators = {
        device.sn: ZafroCoordinator(hass, entry, device) for device in devices
    }
    for coordinator in coordinators.values():
        await coordinator.async_config_entry_first_refresh()

    entry.async_on_unload(client.close)
    entry.runtime_data = ZafroRuntimeData(client=client, coordinators=coordinators)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # After the platforms, so their callbacks are registered before a scan can fire.
    ZafroDiscovery(hass, entry).async_start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ZafroConfigEntry) -> bool:
    """Unload a config entry. The background listener is cancelled by Home Assistant."""
    _LOGGER.debug("Unloading entry %s", entry.entry_id)
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        for coordinator in entry.runtime_data.coordinators.values():
            await coordinator.async_shutdown()
    return unloaded


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ZafroConfigEntry, device: DeviceEntry
) -> bool:
    """Allow deleting a device by hand, but only one this entry has let go.

    Discovery removes devices on its own once an absence has lasted. This covers the
    case it cannot reach: a device already gone from the account when Home Assistant
    was last running, or one whose removal the user does not want to wait out. A device
    still being enumerated is refused, because the next scan would add it straight back.
    """
    return not any(
        identifier[1] in entry.runtime_data.coordinators
        for identifier in device.identifiers
        if identifier[0] == DOMAIN
    )


async def _async_listen(
    hass: HomeAssistant, entry: ZafroConfigEntry, client: ZafroClient
) -> None:
    """Run the transport, turning a credential failure into a reauth prompt.

    The library retries transport errors itself and lets only two escape: bad
    credentials, and a broker refusal no retry can change. The weekly token expiry is
    refreshed internally and never reaches here.

    A refusal while running reloads the entry, so setup's own retry schedule takes
    over and the error shows on the integration card. During setup the same error
    reaches async_setup_entry through async_wait_connected, which reports it.
    """
    try:
        await client.listen()
    except ZafroAuthError as err:
        _LOGGER.warning("Zafro credentials were rejected: %s", err)
        entry.async_start_reauth(hass)
    except ZafroBrokerRefusedError as err:
        if entry.state is not ConfigEntryState.LOADED:
            return
        _LOGGER.warning("%s; reloading to retry", err)
        hass.config_entries.async_schedule_reload(entry.entry_id)
