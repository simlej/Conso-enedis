"""Tests avec Home Assistant : configuration, capteurs, relectures."""

from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.conso_enedis.api import AuthError, LimiteAtteinte
from custom_components.conso_enedis.const import (
    CONF_PLAGES_HC,
    CONF_PRM,
    CONF_PRODUCTION,
    CONF_TOKEN,
    DOMAIN,
)

from .test_api import jeton

PRM = "02332127285657"
TOKEN = jeton([PRM])
MAINTENANT = "2026-11-10 08:00:00+01:00"


def quotidien(debut: date, fin: date, wh) -> dict:
    pts, j = [], debut
    while j < fin:
        pts.append({"v": str(wh(j)), "d": j.isoformat()})
        j += timedelta(days=1)
    return {"grandeur": [{"points": pts}]}


class FauxEnedis:
    """Réponses simulées ; les données s'arrêtent à « dernier » (inclus)."""

    def __init__(self, dernier: date) -> None:
        self.dernier = dernier
        self.appels: list[tuple[str, date, date]] = []

    async def appel(self, ressource, debut, fin, **extra):
        self.appels.append((ressource, debut, fin))
        fin = min(fin, self.dernier + timedelta(days=1))
        if ressource == "consommation_quotidienne":
            return quotidien(debut, fin, lambda j: 10000)  # 10 kWh par jour
        if ressource == "production_quotidienne":
            return quotidien(debut, fin, lambda j: 2000)  # 2 kWh par jour
        if ressource == "puissance_conso_max_quotidienne":
            return {"grandeur": [{"points": [{"v": "5960", "d": f"{self.dernier.isoformat()} 19:42:11"}]}]}
        if ressource in ("courbe_de_charge_consommation", "courbe_de_charge_production"):
            pts, t = [], datetime.combine(debut, datetime.min.time())
            while t.date() < fin:
                t += timedelta(minutes=30)
                pts.append({"v": "1000", "d": t.strftime("%Y-%m-%d %H:%M:%S"), "p": "PT30M"})
            return {"pas": "PT30M", "grandeur": [{"points": pts}]}
        return None


def entree(options=None) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=PRM,
        title=f"Linky {PRM}",
        data={CONF_TOKEN: TOKEN, CONF_PRM: PRM},
        options=options or {CONF_PRODUCTION: True, CONF_PLAGES_HC: "22:00-06:00"},
    )


async def installer(hass, entry, faux):
    entry.add_to_hass(hass)
    with patch("custom_components.conso_enedis.api.ConsoApiClient.async_get", new_callable=AsyncMock, side_effect=faux.appel):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


async def relire(hass, freezer, faux, instant: str, dernier: date) -> list[str]:
    """Relecture à cet instant ; retourne les ressources demandées à la passerelle."""
    faux.dernier = dernier
    nb = len(faux.appels)
    freezer.move_to(instant)
    with patch("custom_components.conso_enedis.api.ConsoApiClient.async_get", new_callable=AsyncMock, side_effect=faux.appel):
        await hass.config_entries.async_entries(DOMAIN)[0].runtime_data.async_refresh()
        await hass.async_block_till_done()
    return [a[0] for a in faux.appels[nb:]]


def etat(hass, cle):
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{PRM}_{cle}")
    return hass.states.get(entity_id) if entity_id else None


@pytest.fixture
async def paris(hass: HomeAssistant, freezer: FrozenDateTimeFactory):
    await hass.config.async_set_time_zone("Europe/Paris")
    freezer.move_to(MAINTENANT)
    return freezer


async def test_capteurs(hass, paris):
    faux = FauxEnedis(date(2026, 11, 9))
    entry = entree()
    await installer(hass, entry, faux)
    assert entry.state is ConfigEntryState.LOADED

    assert etat(hass, "consommation_jour").state == "10.0"
    assert etat(hass, "consommation_jour").attributes["date"] == "2026-11-09"
    assert float(etat(hass, "consommation_mois").state) == 90.0  # 9 jours
    assert float(etat(hass, "consommation_mois_dernier").state) == 310.0  # octobre
    assert float(etat(hass, "consommation_annee").state) == pytest.approx(3130.0)  # 313 jours
    # 1000 W en continu : 24 kWh par jour, 8 en HC (22h-6h), 16 en HP
    assert float(etat(hass, "heures_creuses_jour").state) == pytest.approx(8.0)
    assert float(etat(hass, "heures_pleines_jour").state) == pytest.approx(16.0)
    assert float(etat(hass, "heures_creuses_mois").state) == pytest.approx(56.0)  # 7 jours de courbe

    # Le reste arrive les jours suivants, à 3 requêtes par jour au plus
    assert await relire(hass, paris, faux, "2026-11-11 09:00:00+01:00", date(2026, 11, 10)) == [
        "courbe_de_charge_consommation", "courbe_de_charge_production", "production_quotidienne"
    ]
    assert float(etat(hass, "injection_mois").state) == 20.0
    assert float(etat(hass, "injection_annee").state) == pytest.approx(628.0)
    # Le total du jour est déduit de la courbe : 1000 W pendant 24 h
    assert float(etat(hass, "consommation_jour").state) == pytest.approx(24.0)
    assert await relire(hass, paris, faux, "2026-11-12 09:00:00+01:00", date(2026, 11, 11)) == [
        "courbe_de_charge_consommation", "courbe_de_charge_production", "puissance_conso_max_quotidienne"
    ]
    assert etat(hass, "puissance_max_jour").attributes["heure"] == "19:42"


async def test_sans_production_ni_hc(hass, paris):
    faux = FauxEnedis(date(2026, 11, 9))
    await installer(hass, entree({CONF_PRODUCTION: False, CONF_PLAGES_HC: ""}), faux)
    assert etat(hass, "injection_jour") is None
    assert etat(hass, "heures_creuses_jour") is None
    ressources = {a[0] for a in faux.appels}
    assert ressources == {"consommation_quotidienne", "courbe_de_charge_consommation"}


async def test_pas_de_nouvel_appel_quand_tout_est_la(hass, paris):
    faux = FauxEnedis(date(2026, 11, 9))
    await installer(hass, entree({CONF_PRODUCTION: False, CONF_PLAGES_HC: "22:00-06:00"}), faux)
    nb = len(faux.appels)
    assert nb == 2  # avec l'essai du jeton, 3 requêtes le premier jour

    with patch("custom_components.conso_enedis.api.ConsoApiClient.async_get", new_callable=AsyncMock, side_effect=faux.appel):
        paris.move_to("2026-11-10 10:30:00+01:00")
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert len(faux.appels) == nb


async def test_donnees_en_retard_puis_relecture(hass, paris):
    faux = FauxEnedis(date(2026, 11, 9))
    await installer(hass, entree({CONF_PRODUCTION: False, CONF_PLAGES_HC: ""}), faux)
    # Le 11 au matin, Enedis n'a pas encore publié le 10
    matin = await relire(hass, paris, faux, "2026-11-11 09:00:00+01:00", date(2026, 11, 9))
    assert matin.count("courbe_de_charge_consommation") == 1
    assert etat(hass, "consommation_jour").attributes["date"] == "2026-11-09"

    faux.dernier = date(2026, 11, 10)
    with patch("custom_components.conso_enedis.api.ConsoApiClient.async_get", new_callable=AsyncMock, side_effect=faux.appel):
        paris.move_to("2026-11-11 15:00:00+01:00")
        for minute in range(121):
            async_fire_time_changed(hass, dt_util.parse_datetime("2026-11-11 13:00:00+01:00") + timedelta(minutes=minute))
            await hass.async_block_till_done()
    assert etat(hass, "consommation_jour").attributes["date"] == "2026-11-10"


async def test_redemarrage_sans_appel(hass, paris, hass_storage):
    faux = FauxEnedis(date(2026, 11, 9))
    entry = entree()
    await installer(hass, entry, faux)
    assert await hass.config_entries.async_unload(entry.entry_id)
    nb = len(faux.appels)
    with patch("custom_components.conso_enedis.api.ConsoApiClient.async_get", new_callable=AsyncMock, side_effect=faux.appel):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert len(faux.appels) == nb
    assert float(etat(hass, "consommation_mois").state) == 90.0


async def test_limite_garde_les_valeurs(hass, paris):
    faux = FauxEnedis(date(2026, 11, 8))
    await installer(hass, entree({CONF_PRODUCTION: False, CONF_PLAGES_HC: ""}), faux)
    with patch(
        "custom_components.conso_enedis.api.ConsoApiClient.async_get", side_effect=LimiteAtteinte("trop")
    ):
        paris.move_to("2026-11-11 09:00:00+01:00")
        coordinator = hass.config_entries.async_entries(DOMAIN)[0].runtime_data
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert etat(hass, "consommation_jour").state == "10.0"


async def test_jeton_refuse_lance_la_reauth(hass, paris):
    entry = entree()
    entry.add_to_hass(hass)
    with patch("custom_components.conso_enedis.api.ConsoApiClient.async_get", side_effect=AuthError("non")):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == SOURCE_REAUTH for f in flows)


# ---------- Configuration par l'interface ----------
async def test_ajout_un_compteur(hass, paris):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.FORM
    with patch("custom_components.conso_enedis.api.ConsoApiClient.async_get", return_value=None), patch(
        "custom_components.conso_enedis.async_setup_entry", return_value=True
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_TOKEN: TOKEN})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_TOKEN: TOKEN, CONF_PRM: PRM}
    assert result["result"].unique_id == PRM


async def test_jeton_illisible_ou_refuse(hass, paris):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_TOKEN: "pas un jeton"})
    assert result["errors"] == {"base": "invalid_token"}
    with patch("custom_components.conso_enedis.api.ConsoApiClient.async_get", side_effect=AuthError("non")):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_TOKEN: TOKEN})
    assert result["errors"] == {"base": "invalid_auth"}


async def test_plusieurs_compteurs(hass, paris):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TOKEN: jeton([PRM, "11111111111111"])}
    )
    assert result["step_id"] == "prm"
    with patch("custom_components.conso_enedis.api.ConsoApiClient.async_get", return_value=None), patch(
        "custom_components.conso_enedis.async_setup_entry", return_value=True
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_PRM: "11111111111111"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_PRM] == "11111111111111"


async def test_options(hass, paris):
    faux = FauxEnedis(date(2026, 11, 9))
    entry = entree({CONF_PRODUCTION: False, CONF_PLAGES_HC: ""})
    await installer(hass, entry, faux)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_PRODUCTION: True, CONF_PLAGES_HC: "22h-6h"}
    )
    assert result["errors"] == {CONF_PLAGES_HC: "invalid_plages"}
    with patch("custom_components.conso_enedis.api.ConsoApiClient.async_get", new_callable=AsyncMock, side_effect=faux.appel):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_PRODUCTION: True, CONF_PLAGES_HC: "22:00-06:00"}
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Répartition recalculée depuis la mémoire, sans nouvelle requête ; l'injection viendra demain
    assert float(etat(hass, "heures_creuses_jour").state) == pytest.approx(8.0)
    assert len(faux.appels) == 2
    await relire(hass, paris, faux, "2026-11-11 09:00:00+01:00", date(2026, 11, 10))
    assert etat(hass, "injection_jour").state == "2.0"


async def test_couts(hass, paris):
    options = {CONF_PRODUCTION: False, CONF_PLAGES_HC: "22:00-06:00", "prix_hp": 0.2, "prix_hc": 0.1}
    await installer(hass, entree(options), FauxEnedis(date(2026, 11, 9)))
    # 16 kWh en HP et 8 kWh en HC par jour ; 7 jours de courbe
    assert float(etat(hass, "cout_jour").state) == pytest.approx(4.0)
    assert etat(hass, "cout_jour").attributes["unit_of_measurement"] == "EUR"
    assert float(etat(hass, "cout_mois").state) == pytest.approx(28.0)


async def test_couts_tarif_base_ou_sans_prix(hass, paris):
    options = {CONF_PRODUCTION: False, CONF_PLAGES_HC: "", "prix_hp": 0.2}
    await installer(hass, entree(options), FauxEnedis(date(2026, 11, 9)))
    assert float(etat(hass, "cout_jour").state) == pytest.approx(2.0)  # 10 kWh


async def test_pas_de_capteur_de_cout_sans_prix(hass, paris):
    await installer(hass, entree(), FauxEnedis(date(2026, 11, 9)))
    assert etat(hass, "cout_jour") is None


async def test_une_requete_un_jour_normal(hass, paris):
    options = {CONF_PRODUCTION: False, CONF_PLAGES_HC: "22:00-06:00", "statistiques": True, "prix_hp": 0.2, "prix_hc": 0.1}
    faux = FauxEnedis(date(2026, 11, 9))
    await installer(hass, entree(options), faux)
    # Le lendemain, la puissance maximale (une fois par semaine) s'ajoute à la courbe
    assert await relire(hass, paris, faux, "2026-11-11 09:00:00+01:00", date(2026, 11, 10)) == [
        "courbe_de_charge_consommation", "puissance_conso_max_quotidienne"
    ]
    assert float(etat(hass, "puissance_max_jour").state) == pytest.approx(5.96)
    assert etat(hass, "puissance_max_jour").attributes["unit_of_measurement"] == "kVA"
    assert etat(hass, "puissance_max_jour").attributes["heure"] == "19:42"
    for jour in range(12, 18):
        appels = await relire(hass, paris, faux, f"2026-11-{jour} 09:00:00+01:00", date(2026, 11, jour - 1))
        assert appels == ["courbe_de_charge_consommation"]
        assert await relire(hass, paris, faux, f"2026-11-{jour} 14:00:00+01:00", date(2026, 11, jour - 1)) == []


async def test_jamais_plus_de_trois_requetes_par_jour(hass, paris):
    # Rien n'est publié, tout est activé, et on insiste : le plafond tient, essai du jeton compris
    options = {CONF_PRODUCTION: True, CONF_PLAGES_HC: "22:00-06:00", "statistiques": True, "prix_hp": 0.2}
    faux = FauxEnedis(date(2025, 1, 1))
    entry = entree(options)
    await installer(hass, entry, faux)
    for _ in range(5):
        await relire(hass, paris, faux, "2026-11-10 14:00:00+01:00", date(2025, 1, 1))
    assert len(faux.appels) == 2
    faux.appels.clear()
    for _ in range(5):
        await relire(hass, paris, faux, "2026-11-11 09:00:00+01:00", date(2025, 1, 1))
    assert len(faux.appels) == 3


async def test_plafond_tenu_apres_des_redemarrages_en_erreur(hass, paris, hass_storage):
    entry = entree({CONF_PRODUCTION: False, CONF_PLAGES_HC: ""})
    entry.add_to_hass(hass)
    with patch(
        "custom_components.conso_enedis.api.ConsoApiClient.async_get", side_effect=LimiteAtteinte("trop")
    ) as appel:
        assert await hass.config_entries.async_setup(entry.entry_id)
        for _ in range(6):
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
    assert appel.call_count == 2


async def test_redemarrage_le_meme_jour_sans_donnees_d_hier(hass, paris, hass_storage):
    faux = FauxEnedis(date(2026, 11, 8))  # hier n'est pas publié
    entry = entree()
    await installer(hass, entry, faux)
    assert await hass.config_entries.async_unload(entry.entry_id)
    nb = len(faux.appels)
    with patch("custom_components.conso_enedis.api.ConsoApiClient.async_get", new_callable=AsyncMock, side_effect=faux.appel):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert len(faux.appels) == nb


async def test_service_journees(hass, paris):
    options = {CONF_PRODUCTION: False, CONF_PLAGES_HC: "22:00-06:00", "prix_hp": 0.2, "prix_hc": 0.1}
    faux = FauxEnedis(date(2026, 11, 9))
    await installer(hass, entree(options), faux)
    nb = len(faux.appels)
    r = await hass.services.async_call(DOMAIN, "lire_journees", {}, blocking=True, return_response=True)
    assert len(faux.appels) == nb  # aucune requête
    assert [j["date"] for j in r["journees"]] == [f"2026-11-0{n}" for n in range(3, 10)]
    hier = r["journees"][-1]
    assert (hier["hp"], hier["hc"]) == pytest.approx((16.0, 8.0))
    assert (hier["cout"], hier["cout_hp"], hier["cout_hc"]) == pytest.approx((4.0, 3.2, 0.8))
    assert len(hier["courbe"]) == 48
    assert hier["courbe"][0] == [0, 500.0, True]
    assert hier["courbe"][12] == [360, 500.0, False]
    # 9 jours à 10 kWh, dont 7 au coût connu (4 €) : les 2 autres au même prix moyen
    assert r["mois"] == {"debut": "2026-11-01", "kwh": 90.0, "cout": pytest.approx(36.0), "estime": True}


async def test_service_journees_sans_prix_ni_courbe(hass, paris):
    await installer(hass, entree({CONF_PRODUCTION: False, CONF_PLAGES_HC: ""}), FauxEnedis(date(2025, 1, 1)))
    r = await hass.services.async_call(DOMAIN, "lire_journees", {"jours": 2}, blocking=True, return_response=True)
    assert [j["cout"] for j in r["journees"]] == [None, None]
    assert r["journees"][-1]["courbe"] == []
    assert r["mois"]["cout"] is None
