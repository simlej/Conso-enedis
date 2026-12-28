"""Résumé des derniers jours, prêt à afficher : service conso_enedis.lire_journees."""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from .api import COURBE_CONSO
from .donnees import en_heures_creuses, journee_complete, premier_du_mois

if TYPE_CHECKING:
    from .coordinator import ConsoEnedisCoordinator


def _euros(valeur: float | None) -> float | None:
    return None if valeur is None else round(valeur, 4)


def resume(coordinator: ConsoEnedisCoordinator, aujourdhui: date, nb_jours: int) -> dict[str, Any]:
    """Les « nb_jours » derniers jours jusqu'à hier, et le mois d'hier. Lu en mémoire, sans requête."""
    data, prix, couts = coordinator.data, coordinator.cout, coordinator.couts
    plages, plages_ete = coordinator.plages_hc, coordinator.plages_hc_ete
    courbes = data["courbes"].get(COURBE_CONSO, {})

    journees = []
    for n in range(nb_jours, 0, -1):
        jour = aujourdhui - timedelta(days=n)
        repartition = data["hphc"].get(jour, {})
        detail = journee_complete(repartition)
        hp, hc = (repartition["hp"], repartition["hc"]) if detail else (None, None)
        journees.append(
            {
                "date": jour.isoformat(),
                "kwh": data["conso"].get(jour),
                "hp": hp,
                "hc": hc,
                "cout": _euros(couts.get(jour)),
                "cout_hp": _euros(hp * prix[1]) if prix and detail else None,
                "cout_hc": _euros(hc * prix[2]) if prix and detail else None,
                # [minute de début, Wh, heure creuse]
                "courbe": [
                    [debut.hour * 60 + debut.minute, round(wh, 1), en_heures_creuses(debut, plages, plages_ete)]
                    for debut, wh, _minutes in courbes.get(jour, [])
                ],
            }
        )

    # Le mois d'hier : le 1er, on montre encore le mois qui vient de finir
    debut_mois = premier_du_mois(aujourdhui - timedelta(days=1))
    du_mois = {j: kwh for j, kwh in data["conso"].items() if debut_mois <= j < aujourdhui}
    connus = [j for j in du_mois if j in couts]
    kwh_connus = sum(du_mois[j] for j in connus)
    cout_mois = None
    if kwh_connus:
        # Jours sans détail heures pleines / creuses : comptés au prix moyen des autres
        manquants = sum(kwh for j, kwh in du_mois.items() if j not in couts)
        total = sum(couts[j] for j in connus)
        cout_mois = total + manquants * total / kwh_connus

    return {
        "journees": journees,
        "mois": {
            "debut": debut_mois.isoformat(),
            "kwh": round(sum(du_mois.values()), 3) if du_mois else None,
            "cout": _euros(cout_mois),
            "estime": len(connus) < len(du_mois),
        },
        "lu_le": data["lu_le"].isoformat() if data["lu_le"] else None,
    }
