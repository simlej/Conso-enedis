# Conso Enedis

> Fork de [frederic76430/Conso-enedis](https://github.com/frederic76430/Conso-enedis) (licence MIT). En plus :
> heures creuses d'été et d'hiver, capteurs de coût du jour et du mois, et un import qui ne reste plus
> bloqué quand les premières semaines sont vides.

Intégration Home Assistant qui lit les données de votre compteur **Linky** chez Enedis
(consommation, injection, puissance maximale, heures pleines / creuses) et les expose
en **capteurs**.

Elle passe par la passerelle [Conso API](https://conso.boris.sh), qui relaie l'API
Enedis « Mesure synchrone v2 » (Data Connect) : Enedis ne donne pas d'accès direct
aux particuliers. C'est la même passerelle que l'add-on
[ha-linky](https://github.com/bokub/ha-linky), et le même jeton.

> Les données Enedis arrivent **le lendemain** (J-1), parfois avec un ou deux jours
> de retard. Pour du temps réel, il faut lire le compteur en local (module TIC / ZLinky).

## Installation

1. HACS → ⋮ → **Dépôts personnalisés** → `https://github.com/simlej/Conso-enedis`, type **Intégration**.
2. Installez **Conso Enedis**, puis redémarrez Home Assistant.
3. Paramètres → Appareils et services → **Ajouter une intégration** → *Conso Enedis*.
4. Collez votre jeton Conso API (obtenu sur [conso.boris.sh](https://conso.boris.sh) après avoir donné votre accord sur votre espace client Enedis).

## Options

- **J'injecte sur le réseau** : ajoute les capteurs d'injection (panneaux solaires).
- **Plages d'heures creuses** : par exemple `22:00-06:00` ou `01:30-07:30; 12:30-14:30`.
  La courbe de charge par demi-heure est alors répartie entre heures pleines et heures creuses.
- **Plages d'heures creuses d'été** : à remplir seulement si les horaires changent du 1er avril au 31 octobre.
- **Statistiques du tableau Énergie** : écrit, heure par heure, les statistiques
  `linky:<PRM>` (consommation) et `linky_prod:<PRM>` (injection), en Wh, **avec les mêmes
  identifiants qu'ha-linky**. L'import reprend exactement là où s'arrête la dernière
  statistique enregistrée : le tableau Énergie et les cartes qui lisent ces statistiques
  continuent sans rien changer. Au premier import sans historique, 7 jours sont récupérés.

## Capteurs

| Capteur | Contenu |
|---|---|
| Consommation jour | dernier jour publié par Enedis (attribut `date`) |
| Consommation mois / mois dernier / année | sommes des jours publiés |
| Injection jour / mois / mois dernier / année | si l'option est activée |
| Heures pleines / creuses jour et mois | si des plages sont renseignées |
| Coût jour / mois | en €, si un prix est renseigné, abonnement non compris ; au prix actuel des options |
| Puissance max jour | en kVA, attribut `heure` |
| Dernière lecture | date de la dernière relecture réussie |

## Service pour un tableau de bord

`conso_enedis.lire_journees` retourne les derniers jours (kWh, heures pleines et creuses, coût, courbe par
demi-heure) et le mois d'hier. Il lit la mémoire et ne fait aucune requête à Conso API. Si le détail manque pour
une partie du mois, son coût est estimé au prix moyen des autres jours (`estime: true`).

## Remplacer ha-linky

1. Cochez **Statistiques du tableau Énergie** dans les options.
2. Vérifiez le lendemain que le tableau Énergie a bien la journée de la veille.
3. Arrêtez puis désinstallez l'add-on ha-linky.

## Coût dans le tableau Énergie

Home Assistant ne permet pas de mettre un prix fixe ou une entité de prix sur une
statistique externe comme `linky:<PRM>` : seules « Ne pas suivre les coûts » et « Utiliser
une entité de suivi des coûts totaux » sont proposées. L'intégration écrit donc elle-même
cette statistique de coût, comme ha-linky :

1. Dans les options, cochez **Statistiques du tableau Énergie** et renseignez le **prix du kWh
   heures pleines** (ou base) et, si vous avez des heures creuses, le **prix heures creuses**.
2. Le lendemain, dans **Paramètres → Tableaux de bord → Énergie**, modifiez la consommation
   réseau `linky:<PRM>`, choisissez **Utiliser une entité de suivi des coûts totaux** et
   sélectionnez **Linky coût <PRM>** (`linky:<PRM>_cost`).

Chaque demi-heure de la courbe de charge est comptée au prix HP ou HC selon les plages
d'heures creuses. Si ha-linky écrivait déjà `linky:<PRM>_cost`, la suite reprend là où il
s'est arrêté ; sinon les jours en mémoire sont calculés. Un changement de prix ne vaut que
pour les heures écrites ensuite (l'historique garde l'ancien prix, ce qui est voulu).
Le prix ne comprend pas l'abonnement.

Tant que les deux tournent, ils ne se gênent pas : ha-linky ne relit Enedis que si ses
statistiques ont plus de 2 jours de retard, ce qui n'arrive plus.

## Appels à la passerelle

Conso API demande [une requête par jour et par compteur, 2 à 3 au maximum](https://conso.boris.sh/blocage-ip),
sous peine de blocage de l'adresse IP. L'intégration s'y tient, avec un plafond de **3 requêtes par jour**
qu'elle ne dépasse jamais, même après des redémarrages :

- **1 requête un jour normal**, entre 8 h 30 et 10 h, à un instant tiré au hasard : la courbe de charge,
  dont tout le reste est déduit (total du jour, heures pleines et creuses, coût) ;
- 1 de plus une fois par semaine, pour la puissance maximale ;
- 1 nouvel essai entre 13 h et 15 h si les données d'hier manquent, puis on attend le lendemain.

L'historique ne remonte donc qu'à 7 jours pour la courbe et le tableau Énergie, et au 1er janvier pour
les totaux. Avec l'injection, il faut 2 requêtes par jour, et deux jours pour tout récupérer au départ.

Si l'adresse IP est partagée entre plusieurs clients (CGNAT, fréquent en 4G et avec Starlink), un blocage
peut venir de quelqu'un d'autre.

## Licence

MIT
