"""Coordinateur : relit les données Enedis quelques fois par jour et les garde en mémoire."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .api import (
    CONSO_QUOTIDIENNE,
    COURBE_CONSO,
    COURBE_PROD,
    PROD_QUOTIDIENNE,
    PUISSANCE_MAX,
    ApiError,
    AuthError,
    ConsoApiClient,
)
from .const import (
    CONF_PLAGES_HC,
    CONF_PLAGES_HC_ETE,
    CONF_PRIX_HC,
    CONF_PRIX_HP,
    CONF_PRODUCTION,
    CONF_STATISTIQUES,
    DOMAIN,
    HEURE_PUBLICATION,
    JOURS_PAR_COURBE,
    RETARD_MAX_JOURS,
    STORAGE_VERSION,
    TRANCHES_MAX,
)
from .donnees import (
    courbe,
    hp_hc_par_jour,
    journee_complete,
    parse_plages,
    premier_du_mois,
    puissances_max,
    quotidien_kwh,
    tranches,
)
from .statistiques import async_derniere, async_mettre_a_jour, statistic_id, statistic_id_cout

_LOGGER = logging.getLogger(__name__)

type ConsoEnedisConfigEntry = ConfigEntry[ConsoEnedisCoordinator]


class ConsoEnedisCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Données d'un PRM.

    data = {
        "conso": {date: kWh}, "prod": {date: kWh},
        "pmax": {date: (kVA, datetime | None)},
        "hphc": {date: {"hp": kWh, "hc": kWh, "minutes": n}},
        "lu_le": datetime,
    }
    """

    config_entry: ConsoEnedisConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConsoEnedisConfigEntry, client: ConsoApiClient) -> None:
        # Pas d'intervalle fixe : les relectures sont programmées à heures fixes (voir __init__.py)
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=None)
        self.client = client
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self._charge = False
        # Statistiques Énergie : dernier jour complet enregistré, par statistique
        # (False = conso, True = injection, "cout" = coût de la consommation)
        self._stats_jusqua: dict[bool | str, date | None] = {}
        # Courbes déjà lues pendant cette relecture : {ressource: {jour: [points]}}
        self._courbes: dict[str, dict[date, list]] = {}
        # Jours anciens pour lesquels Enedis n'a aucune courbe : inutile de les redemander
        self._vides: dict[str, set[date]] = {}

    # ---------- Options ----------
    @property
    def production(self) -> bool:
        return bool(self.config_entry.options.get(CONF_PRODUCTION, False))

    @property
    def statistiques(self) -> bool:
        return bool(self.config_entry.options.get(CONF_STATISTIQUES, False))

    def _sens_stats(self) -> list[bool | str]:
        if not self.statistiques:
            return []
        sens: list[bool | str] = [False, True] if self.production else [False]
        if self.cout:
            sens.append("cout")
        return sens

    @property
    def cout(self) -> tuple[list, float, float, list] | None:
        """(plages HC, prix HP, prix HC, plages HC d'été) si un prix est renseigné, sinon None (pas de coût)."""
        try:
            prix_hp = float(self.config_entry.options.get(CONF_PRIX_HP) or 0)
            prix_hc = float(self.config_entry.options.get(CONF_PRIX_HC) or 0)
        except (TypeError, ValueError):
            return None
        if prix_hp <= 0:
            return None
        # Sans plages ou sans prix HC : tout au prix HP (tarif base)
        return (self.plages_hc, prix_hp, prix_hc if prix_hc > 0 and self.plages_hc else prix_hp, self.plages_hc_ete)

    @property
    def couts(self) -> dict[date, float]:
        """{jour: €} au prix des options, abonnement non compris ; jours incomplets écartés."""
        if not self.data or not (cout := self.cout):
            return {}
        _plages, prix_hp, prix_hc, _ete = cout
        if not self.plages_hc:
            return {j: kwh * prix_hp for j, kwh in self.data["conso"].items()}
        return {
            j: v["hp"] * prix_hp + v["hc"] * prix_hc
            for j, v in self.data["hphc"].items()
            if journee_complete(v)
        }

    def _sid(self, sens: bool | str) -> str:
        return statistic_id_cout(self.client.prm) if sens == "cout" else statistic_id(self.client.prm, sens)

    @property
    def plages_hc(self) -> list:
        try:
            return parse_plages(self.config_entry.options.get(CONF_PLAGES_HC, ""))
        except ValueError:
            return []

    @property
    def plages_hc_ete(self) -> list:
        """Plages d'avril à octobre ; vide = les mêmes toute l'année."""
        try:
            return parse_plages(self.config_entry.options.get(CONF_PLAGES_HC_ETE, ""))
        except ValueError:
            return []

    # ---------- Mémoire sur disque (évite de tout redemander après un redémarrage) ----------
    async def _async_charger(self) -> dict[str, Any]:
        brut = await self._store.async_load() or {}

        def jours(d: dict[str, Any]) -> dict[date, Any]:
            return {date.fromisoformat(k): v for k, v in (d or {}).items()}

        pmax = {
            date.fromisoformat(k): (v[0], datetime.fromisoformat(v[1]) if v[1] else None)
            for k, v in (brut.get("pmax") or {}).items()
        }
        lu_le = brut.get("lu_le")
        self._vides = {
            ressource: {date.fromisoformat(j) for j in liste}
            for ressource, liste in (brut.get("vides") or {}).items()
        }
        return {
            "conso": jours(brut.get("conso")),
            "prod": jours(brut.get("prod")),
            "pmax": pmax,
            "hphc": jours(brut.get("hphc")),
            "plages": brut.get("plages", ""),
            "options": brut.get("options"),
            "lu_le": dt_util.parse_datetime(lu_le) if lu_le else None,
        }

    async def _async_sauver(self, data: dict[str, Any]) -> None:
        def jours(d: dict[date, Any]) -> dict[str, Any]:
            return {k.isoformat(): v for k, v in d.items()}

        await self._store.async_save(
            {
                "conso": jours(data["conso"]),
                "prod": jours(data["prod"]),
                "pmax": {
                    k.isoformat(): [v[0], v[1].isoformat() if v[1] else None] for k, v in data["pmax"].items()
                },
                "hphc": jours(data["hphc"]),
                "plages": data.get("plages", ""),
                "options": data.get("options"),
                "vides": {r: sorted(j.isoformat() for j in jours_vides) for r, jours_vides in self._vides.items()},
                "lu_le": data["lu_le"].isoformat() if data.get("lu_le") else None,
            }
        )

    # ---------- Relecture ----------
    def _complet(self, data: dict[str, Any], hier: date) -> bool:
        """Vrai si on a déjà tout ce qu'Enedis peut donner jusqu'à hier."""
        if hier not in data["conso"]:
            return False
        if self.production and hier not in data["prod"]:
            return False
        if self.plages_hc and not journee_complete(data["hphc"].get(hier, {})):
            return False
        return all((self._stats_jusqua.get(sens) or date.min) >= hier for sens in self._sens_stats())

    async def _async_update_data(self) -> dict[str, Any]:
        demarrage = not self._charge
        if demarrage:
            self._charge = True
            data = await self._async_charger()
        else:
            data = dict(self.data or {})

        maintenant = dt_util.now()
        aujourdhui = maintenant.date()
        hier = aujourdhui - timedelta(days=1)
        plages_txt = self.config_entry.options.get(CONF_PLAGES_HC, "")
        if ete_txt := self.config_entry.options.get(CONF_PLAGES_HC_ETE, ""):
            plages_txt = f"{plages_txt} | été {ete_txt}"

        # Plages HC modifiées : la répartition déjà calculée n'est plus bonne
        if data.get("plages", "") != plages_txt:
            data["hphc"] = {}
            data["plages"] = plages_txt

        # Où en sont les statistiques Énergie (lu dans la base, sans appel à Enedis)
        for sens in self._sens_stats():
            if sens not in self._stats_jusqua:
                derniere, _somme = await async_derniere(self.hass, self._sid(sens))
                self._stats_jusqua[sens] = (
                    None if derniere is None
                    else derniere.date() if derniere.hour == 23 else derniere.date() - timedelta(days=1)
                )

        # Déjà complet (redémarrage, ou relecture de l'après-midi) : aucun appel
        if data.get("lu_le") and self._complet(data, hier):
            return data

        # Redémarrage : si l'on a déjà lu aujourd'hui, ou s'il est trop tôt pour les données
        # d'hier, on attend la prochaine relecture programmée (sauf si les options ont changé)
        options = repr(sorted(self.config_entry.options.items()))
        if demarrage and data.get("lu_le") and data.get("options") == options:
            deja_lu = dt_util.as_local(data["lu_le"]).date() == aujourdhui
            if deja_lu or maintenant.hour < HEURE_PUBLICATION:
                return data
        data["options"] = options

        self._courbes = {}
        try:
            await self._async_lire(data, aujourdhui)
            for sens in self._sens_stats():
                jusqua = await async_mettre_a_jour(
                    self.hass,
                    self.client.prm,
                    sens is True,
                    aujourdhui,
                    lambda d1, d2, s=sens: self._async_courbe(COURBE_PROD if s is True else COURBE_CONSO, d1, d2),
                    TRANCHES_MAX,
                    JOURS_PAR_COURBE,
                    self.cout if sens == "cout" else None,
                )
                if jusqua is not None:
                    self._stats_jusqua[sens] = jusqua
        except AuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except ApiError as err:
            # On garde les dernières valeurs connues (ou rien au premier démarrage) : la prochaine
            # relecture programmée réessaiera. Lever une erreur ici ferait réessayer Home Assistant
            # toutes les minutes environ, contre les règles de Conso API.
            _LOGGER.warning("Relecture Enedis impossible, valeurs précédentes conservées : %s", err)
            return data

        data["lu_le"] = dt_util.now()
        await self._async_sauver(data)
        return data

    async def _async_lire(self, data: dict[str, Any], aujourdhui: date) -> None:
        # Quotidien : depuis le 1er janvier (ou le 1er du mois dernier s'il est avant)
        # Au second essai de la journée, on ne redemande pas ce qui est déjà arrivé
        hier = aujourdhui - timedelta(days=1)
        debut = min(date(aujourdhui.year, 1, 1), premier_du_mois(aujourdhui, -1))
        if hier not in data["conso"]:
            conso = quotidien_kwh(await self.client.async_get(CONSO_QUOTIDIENNE, debut, aujourdhui))
            data["conso"] = {**{j: v for j, v in data["conso"].items() if j >= debut}, **conso}

        if self.production:
            if hier not in data["prod"]:
                prod = quotidien_kwh(await self.client.async_get(PROD_QUOTIDIENNE, debut, aujourdhui))
                data["prod"] = {**{j: v for j, v in data["prod"].items() if j >= debut}, **prod}
        else:
            data["prod"] = {}

        # Puissance maximale : les 7 derniers jours suffisent
        if hier not in data["pmax"]:
            pmax = puissances_max(
                await self.client.async_get(
                    PUISSANCE_MAX,
                    aujourdhui - timedelta(days=7),
                    aujourdhui,
                    mesuresPas="P1D",
                    grandeurPhysique="PMA",
                )
            )
            limite = aujourdhui - timedelta(days=40)
            data["pmax"] = {**{j: v for j, v in data["pmax"].items() if j >= limite}, **pmax}

        # Heures pleines / creuses : courbe de charge du mois en cours et du mois dernier,
        # seulement pour les jours manquants ou incomplets. Un jour ancien resté vide ou incomplet
        # ne changera plus : on ne le redemande pas.
        plages = self.plages_hc
        if not plages:
            data["hphc"] = {}
            return
        debut_hphc = premier_du_mois(aujourdhui, -1)
        data["hphc"] = {j: v for j, v in data["hphc"].items() if j >= debut_hphc}
        ancien = aujourdhui - timedelta(days=RETARD_MAX_JOURS)
        vides = self._vides.get(COURBE_CONSO, set())
        a_lire = [
            jour
            for jour in (debut_hphc + timedelta(days=n) for n in range((aujourdhui - debut_hphc).days))
            if not journee_complete(data["hphc"].get(jour, {}))
            and jour not in vides
            and not (jour < ancien and jour in data["hphc"])
        ]
        # Les jours les plus récents d'abord (hier est le plus utile)
        for d1, d2 in sorted(tranches(a_lire, JOURS_PAR_COURBE), reverse=True)[:TRANCHES_MAX]:
            points = await self._async_courbe(COURBE_CONSO, d1, d2)
            for jour, valeurs in hp_hc_par_jour(points, plages, self.plages_hc_ete).items():
                if d1 <= jour < d2:
                    data["hphc"][jour] = {k: round(v, 4) for k, v in valeurs.items()}

    async def _async_courbe(self, ressource: str, d1: date, d2: date) -> list:
        """Courbe de charge de [d1 ; d2[, sans redemander les jours déjà lus pendant cette relecture."""
        cache = self._courbes.setdefault(ressource, {})
        jours = [d1 + timedelta(days=n) for n in range((d2 - d1).days)]
        vides = self._vides.setdefault(ressource, set())
        if not all(j in cache or j in vides for j in jours):
            for j in jours:
                cache[j] = []
            for point in courbe(await self.client.async_get(ressource, d1, d2)):
                cache.setdefault(point[0].date(), []).append(point)
            ancien = dt_util.now().date() - timedelta(days=RETARD_MAX_JOURS)
            vides.update(j for j in jours if j < ancien and not cache[j])
        return [p for j in jours for p in cache.get(j, [])]
