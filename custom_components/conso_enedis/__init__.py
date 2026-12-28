"""Intégration Conso Enedis : consommation et production Linky via Conso API."""

from __future__ import annotations

import random
from datetime import datetime

import voluptuous as vol
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .api import ConsoApiClient
from .const import CONF_PRM, CONF_TOKEN, DOMAIN, FENETRES_RELECTURE
from .coordinator import ConsoEnedisConfigEntry, ConsoEnedisCoordinator
from .journees import resume

PLATFORMS = [Platform.SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SERVICE_JOURNEES = "lire_journees"
SCHEMA_JOURNEES = vol.Schema({vol.Optional("jours", default=7): vol.All(vol.Coerce(int), vol.Range(min=1, max=31))})


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Service de lecture pour les tableaux de bord : ne fait aucune requête à Conso API."""

    async def _lire_journees(call: ServiceCall) -> ServiceResponse:
        entrees = hass.config_entries.async_loaded_entries(DOMAIN)
        if not entrees:
            raise ServiceValidationError("Conso Enedis n'est pas configuré")
        return resume(entrees[0].runtime_data, dt_util.now().date(), call.data["jours"])

    hass.services.async_register(
        DOMAIN, SERVICE_JOURNEES, _lire_journees, schema=SCHEMA_JOURNEES, supports_response=SupportsResponse.ONLY
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConsoEnedisConfigEntry) -> bool:
    """Initialise l'intégration à partir d'une entrée de configuration."""
    client = ConsoApiClient(async_get_clientsession(hass), entry.data[CONF_TOKEN], entry.data[CONF_PRM])
    coordinator = ConsoEnedisCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    # Un instant tiré au hasard dans chaque fenêtre, toujours le même pour cette installation,
    # pour ne pas que toutes interrogent la passerelle en même temps
    hasard = random.Random(entry.entry_id)

    async def _relire(_now: datetime) -> None:
        await coordinator.async_refresh()

    for heure, minute, duree in FENETRES_RELECTURE:
        instant = heure * 60 + minute + hasard.randrange(duree)
        entry.async_on_unload(
            async_track_time_change(
                hass, _relire, hour=instant // 60, minute=instant % 60, second=hasard.randrange(60)
            )
        )
    entry.async_on_unload(entry.add_update_listener(_async_options_modifiees))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_options_modifiees(hass: HomeAssistant, entry: ConsoEnedisConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConsoEnedisConfigEntry) -> bool:
    """Décharge l'entrée de configuration."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
