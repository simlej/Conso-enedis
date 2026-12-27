"""Constantes de l'intégration Conso Enedis."""

from __future__ import annotations

DOMAIN = "conso_enedis"
MANUFACTURER = "Enedis"
MODEL = "Compteur Linky"

API_HOST = "https://conso.boris.sh"
USER_AGENT = "ha-conso-enedis/0.3.0 (+https://github.com/simlej/Conso-enedis)"

CONF_TOKEN = "token"
CONF_PRM = "prm"
CONF_PRODUCTION = "production"
CONF_PLAGES_HC = "plages_hc"
CONF_PLAGES_HC_ETE = "plages_hc_ete"
CONF_STATISTIQUES = "statistiques"
CONF_PRIX_HP = "prix_hp"
CONF_PRIX_HC = "prix_hc"

# Relectures (heure locale), selon les conseils de Conso API : une par jour entre 6 h et 10 h,
# à une heure peu précise, et un seul nouvel essai en début d'après-midi s'il manque des données.
# (heure, minute de début, durée en minutes) : l'instant exact est tiré au hasard dans la fenêtre.
FENETRES_RELECTURE = ((8, 30, 90), (13, 0, 120))
# Avant cette heure, les données de la veille ne sont en général pas encore publiées
HEURE_PUBLICATION = 8

# Enedis peut publier avec quelques jours de retard. Un jour vide plus ancien que cela
# (avant l'activation de la collecte horaire, panne…) ne se remplira plus.
RETARD_MAX_JOURS = 7

# Règle de Conso API : 1 requête par jour et par PRM, 2 à 3 au maximum, nouveaux essais compris.
# https://conso.boris.sh/blocage-ip — au-delà, l'adresse IP est bloquée.
APPELS_MAX_PAR_JOUR = 3

# Une courbe de charge se demande par tranches de 7 jours au maximum (limite Enedis).
JOURS_PAR_COURBE = 7
# Tranches écrites au plus par relecture dans les statistiques (la plupart viennent de la mémoire).
TRANCHES_MAX = 60
# La puissance maximale couvre 7 jours par requête : une fois par semaine suffit.
JOURS_ENTRE_PMAX = 7
# Courbes gardées en mémoire : le mois en cours et le précédent
JOURS_EN_MEMOIRE = 62

# Clé distincte de celle de la version d'origine, dont le format est différent
STORAGE_VERSION = 1
STORAGE_CLE = f"{DOMAIN}_v3"
