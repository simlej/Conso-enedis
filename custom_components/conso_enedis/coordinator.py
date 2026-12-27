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
    APPELS_MAX_PAR_JOUR,
    CONF_PLAGES_HC,
    CONF_PLAGES_HC_ETE,
    CONF_PRIX_HC,
    CONF_PRIX_HP,
    CONF_PRODUCTION,
    CONF_STATISTIQUES,
    DOMAIN,
    HEURE_PUBLICATION,
    JOURS_EN_MEMOIRE,
    JOURS_ENTRE_PMAX,
    JOURS_PAR_COURBE,
    RETARD_MAX_JOURS,
    STORAGE_CLE,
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
)
from .statistiques import async_derniere, async_mettre_a_jour, statistic_id, statistic_id_cout

_LOGGER = logging.getLogger(__name__)

type ConsoEnedisConfigEntry = ConfigEntry[ConsoEnedisCoordinator]


class ConsoEnedisCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Données d'un PRM.

    data = {
        "conso": {date: kWh}, "prod": {date: kWh},
        "pmax": {date: (kVA, datetime | None)},
        "courbes": {ressource: {date: [(début, Wh, minutes)]}},
        "hphc": {date: {"hp": kWh, "hc": kWh, "minutes": n}},  (calculé depuis la courbe)
        "lu_le": datetime,
    }
    """

    config_entry: ConsoEnedisConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConsoEnedisConfigEntry, client: ConsoApiClient) -> None:
        # Pas d'intervalle fixe : les relectures sont programmées à heures fixes (voir __init__.py)
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=None)
        self.client = client
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{STORAGE_CLE}.{entry.entry_id}")
        self._charge = False
        # Statistiques Énergie : dernier jour complet enregistré, par statistique
        # (False = conso, True = injection, "cout" = coût de la consommation)
        self._stats_jusqua: dict[bool | str, date | None] = {}
        # Jours anciens pour lesquels Enedis n'a aucune courbe : inutile de les redemander
        self._vides: dict[str, set[date]] = {}
        # Requêtes déjà faites aujourd'hui, et autorisation d'en faire pendant cette relecture
        self._appels: tuple[date, int] | None = None
        self._autorise = True
        # Jours déjà demandés pendant cette relecture (ressource, jour)
        self._demandes: set[tuple[str, date]] = set()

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
        brut = await self._store.async_load()
        if brut is None:
            # Installation : l'essai du jeton a déjà coûté une requête
            self._appels = (dt_util.now().date(), 1)
            brut = {}
        elif appels := brut.get("appels"):
            self._appels = (date.fromisoformat(appels[0]), int(appels[1]))

        def jours(d: dict[str, Any] | None) -> dict[date, Any]:
            return {date.fromisoformat(k): v for k, v in (d or {}).items()}

        def moment(texte: str | None) -> datetime | None:
            return datetime.fromisoformat(texte) if texte else None

        self._vides = {
            ressource: {date.fromisoformat(j) for j in liste}
            for ressource, liste in (brut.get("vides") or {}).items()
        }
        return {
            "conso": jours(brut.get("conso")),
            "prod": jours(brut.get("prod")),
            "pmax": {j: (v[0], moment(v[1])) for j, v in jours(brut.get("pmax")).items()},
            "courbes": {
                ressource: {
                    j: [(datetime.fromisoformat(debut), wh, minutes) for debut, wh, minutes in points]
                    for j, points in jours(par_jour).items()
                }
                for ressource, par_jour in (brut.get("courbes") or {}).items()
            },
            "hphc": {},
            "pmax_lu": date.fromisoformat(brut["pmax_lu"]) if brut.get("pmax_lu") else None,
            "lu_le": moment(brut.get("lu_le")),
        }

    async def _async_sauver(self, data: dict[str, Any]) -> None:
        def jours(d: dict[date, Any]) -> dict[str, Any]:
            return {k.isoformat(): v for k, v in d.items()}

        await self._store.async_save(
            {
                "conso": jours(data["conso"]),
                "prod": jours(data["prod"]),
                "pmax": jours({j: [v[0], v[1].isoformat() if v[1] else None] for j, v in data["pmax"].items()}),
                "courbes": {
                    ressource: jours(
                        {j: [[p[0].isoformat(), round(p[1], 3), p[2]] for p in points] for j, points in par_jour.items()}
                    )
                    for ressource, par_jour in data["courbes"].items()
                },
                "vides": {r: sorted(j.isoformat() for j in vides) for r, vides in self._vides.items()},
                "appels": [self._appels[0].isoformat(), self._appels[1]] if self._appels else None,
                "pmax_lu": data["pmax_lu"].isoformat() if data["pmax_lu"] else None,
                "lu_le": data["lu_le"].isoformat() if data["lu_le"] else None,
            }
        )

    # ---------- Requêtes : jamais plus de APPELS_MAX_PAR_JOUR, une à la fois ----------
    def _peut_appeler(self) -> bool:
        faits = self._appels[1] if self._appels and self._appels[0] == dt_util.now().date() else 0
        return self._autorise and faits < APPELS_MAX_PAR_JOUR

    async def _async_appel(self, ressource: str, debut: date, fin: date, **extra: str) -> dict[str, Any] | None:
        aujourdhui = dt_util.now().date()
        faits = self._appels[1] if self._appels and self._appels[0] == aujourdhui else 0
        self._appels = (aujourdhui, faits + 1)
        return await self.client.async_get(ressource, debut, fin, **extra)

    # ---------- Relecture ----------
    def _complet(self, data: dict[str, Any], hier: date) -> bool:
        """Vrai si on a déjà tout ce qu'Enedis peut donner jusqu'à hier."""
        if hier not in data["conso"] or (self.production and hier not in data["prod"]):
            return False
        return all((self._stats_jusqua.get(sens) or date.min) >= hier for sens in self._sens_stats())

    async def _async_update_data(self) -> dict[str, Any]:
        demarrage = not self._charge
        if demarrage:
            self._charge = True
            data = await self._async_charger()
        else:
            data = dict(self.data)

        maintenant = dt_util.now()
        aujourdhui = maintenant.date()
        hier = aujourdhui - timedelta(days=1)

        # Où en sont les statistiques Énergie (lu dans la base, sans appel à Enedis)
        for sens in self._sens_stats():
            if sens not in self._stats_jusqua:
                derniere, _somme = await async_derniere(self.hass, self._sid(sens))
                self._stats_jusqua[sens] = (
                    None if derniere is None
                    else derniere.date() if derniere.hour == 23 else derniere.date() - timedelta(days=1)
                )

        # Redémarrage ou options modifiées : si l'on a déjà lu aujourd'hui, ou s'il est trop tôt
        # pour les données d'hier, on se contente de ce qui est en mémoire
        self._demandes = set()
        lu_le = data["lu_le"]
        self._autorise = not (
            demarrage
            and lu_le
            and (dt_util.as_local(lu_le).date() == aujourdhui or maintenant.hour < HEURE_PUBLICATION)
        )

        if not (lu_le and self._complet(data, hier)):
            try:
                if self._autorise:
                    await self._async_lire(data, aujourdhui)
                    data["lu_le"] = maintenant
                await self._async_ecrire_statistiques(data, aujourdhui)
            except AuthError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except ApiError as err:
                # On garde les dernières valeurs connues (ou rien au premier démarrage) : la prochaine
                # relecture programmée réessaiera. Lever une erreur ici ferait réessayer Home Assistant
                # toutes les minutes environ, contre les règles de Conso API.
                _LOGGER.warning("Relecture Enedis impossible, valeurs précédentes conservées : %s", err)
            finally:
                await self._async_sauver(data)

        # Répartition HP / HC, recalculée depuis la courbe : changer les plages ne coûte aucune requête
        points = [p for jour in data["courbes"].get(COURBE_CONSO, {}).values() for p in jour]
        data["hphc"] = {
            jour: {k: round(v, 4) for k, v in valeurs.items()}
            for jour, valeurs in hp_hc_par_jour(points, self.plages_hc, self.plages_hc_ete).items()
        }
        return data

    async def _async_lire(self, data: dict[str, Any], aujourdhui: date) -> None:
        """Lit ce qui manque, le plus utile d'abord : en général une seule requête, la courbe."""
        debut_courbe = aujourdhui - timedelta(days=JOURS_PAR_COURBE)
        sens = [("conso", COURBE_CONSO, CONSO_QUOTIDIENNE)]
        if self.production:
            sens.append(("prod", COURBE_PROD, PROD_QUOTIDIENNE))
        else:
            data["prod"] = {}

        debut_annee = min(date(aujourdhui.year, 1, 1), premier_du_mois(aujourdhui, -1))
        for cle, ressource_courbe, ressource_jour in sens:
            connus = data[cle]
            # Premier passage, ou absence de plus d'une semaine : la courbe ne suffit pas
            trou = not connus or max(connus) < debut_courbe - timedelta(days=1)
            await self._async_courbe(data, ressource_courbe, debut_courbe, aujourdhui)
            par_jour = data["courbes"].get(ressource_courbe, {})
            for jour, points in par_jour.items():
                if jour not in connus and sum(p[2] for p in points) >= 23 * 60:
                    connus[jour] = sum(p[1] for p in points) / 1000
            # Sans collecte horaire, la courbe reste vide : il ne reste que le total du jour
            sans_courbe = not any(j >= debut_courbe for j in par_jour)
            hier = aujourdhui - timedelta(days=1)
            if (trou or (sans_courbe and hier not in connus)) and self._peut_appeler():
                connus.update(quotidien_kwh(await self._async_appel(ressource_jour, debut_annee, aujourdhui)))
            data[cle] = {j: v for j, v in connus.items() if j >= debut_annee}

        pmax_lu = data["pmax_lu"]
        if (pmax_lu is None or (aujourdhui - pmax_lu).days >= JOURS_ENTRE_PMAX) and self._peut_appeler():
            pmax = puissances_max(
                await self._async_appel(
                    PUISSANCE_MAX,
                    aujourdhui - timedelta(days=7),
                    aujourdhui,
                    mesuresPas="P1D",
                    grandeurPhysique="PMA",
                )
            )
            data["pmax_lu"] = aujourdhui
            limite = aujourdhui - timedelta(days=40)
            data["pmax"] = {**{j: v for j, v in data["pmax"].items() if j >= limite}, **pmax}

    async def _async_ecrire_statistiques(self, data: dict[str, Any], aujourdhui: date) -> None:
        for sens in self._sens_stats():
            ressource = COURBE_PROD if sens is True else COURBE_CONSO
            en_memoire = data["courbes"].get(ressource)
            jusqua = await async_mettre_a_jour(
                self.hass,
                self.client.prm,
                sens is True,
                aujourdhui,
                lambda d1, d2, r=ressource: self._async_courbe(data, r, d1, d2),
                min(en_memoire) if en_memoire else aujourdhui,
                TRANCHES_MAX,
                JOURS_PAR_COURBE,
                self.cout if sens == "cout" else None,
            )
            if jusqua is not None:
                self._stats_jusqua[sens] = jusqua

    async def _async_courbe(self, data: dict[str, Any], ressource: str, d1: date, d2: date) -> tuple[list, bool]:
        """(points de [d1 ; d2[, vrai si tout est connu), depuis la mémoire, sinon par une requête.

        Les points s'arrêtent avant le premier jour encore inconnu.
        """
        connus = data["courbes"].setdefault(ressource, {})
        vides = self._vides.setdefault(ressource, set())
        jours = [d1 + timedelta(days=n) for n in range((d2 - d1).days)]
        manquants = [
            j for j in jours if j not in connus and j not in vides and (ressource, j) not in self._demandes
        ]
        if manquants and self._peut_appeler():
            self._demandes.update((ressource, j) for j in manquants)
            reponse = courbe(await self._async_appel(ressource, manquants[0], manquants[-1] + timedelta(days=1)))
            recus: dict[date, list] = {}
            for point in reponse:
                recus.setdefault(point[0].date(), []).append(point)
            ancien = dt_util.now().date() - timedelta(days=RETARD_MAX_JOURS)
            for j in manquants:
                points = recus.get(j, [])
                # Un jour récent incomplet peut encore se compléter ; un jour ancien ne changera plus
                if points and (j < ancien or journee_complete({"minutes": sum(p[2] for p in points)})):
                    connus[j] = points
                elif j < ancien:
                    vides.add(j)
        resultat: list = []
        complet = True
        for j in jours:
            if j in connus:
                resultat.extend(connus[j])
            elif j not in vides:
                complet = False
                break
        limite = dt_util.now().date() - timedelta(days=JOURS_EN_MEMOIRE)
        for j in [j for j in connus if j < limite]:
            del connus[j]
        return resultat, complet
