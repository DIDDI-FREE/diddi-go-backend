# État du MVP DiddiGo — 12 décembre 2026

Ce document dit ce qui est prêt pour le parcours principal (« happy path »), ce qui manque, et ce qui
reste à vérifier avant des utilisateurs réels. Il distingue ce qui est **vérifié sur staging** de ce qui
est seulement **codé**.

## Verdict

Le **backend DiddiGo couvre le parcours principal**. Le MVP n'est pas encore bouclé : il manque
**l'appel entre chauffeur et passager** (DiddiComms), la **configuration des alertes SOS**, deux
**adaptations des applications**, et une **vérification de la configuration de production**.

## Parcours principal, vérifié sur staging

Séries de tests du 11 et du 12 décembre 2026 (`tests/artifacts/*-20261212.log`, `tests/tests-app/run-2026-12-11-happy/`).

| Étape | État | Preuve |
|---|---|---|
| Devis, commande, offre au chauffeur, acceptation | OK | parcours de test du 11 et du 12/12 |
| Arrivée, code de départ, course, fin | OK | idem |
| Escale, changement de destination, péage | OK | `go_ride_changes_full` (12/12) ; règles de la destination (`retest-524`, 17 OK) |
| Arrêt anticipé (distance réellement parcourue) | OK | tickets 454 et 455 vérifiés |
| Notation | OK | `go_happy_path_comms` (12/12, 34 OK) |
| Paiement en espèces et commission | OK | ticket 470 vérifié ; rattrapage des anciennes courses fait le 11/12 |
| Paiement Mobile Money réussi (bac à sable PawaPay) | OK | `go_online_pay_479_retest` R1 (12/12) |
| Paiement Mobile Money échoué, puis espèces | OK | R2 (12/12). Le seul « échec » du script est un faux échec : il compte les commissions de toutes les courses récentes du chauffeur, pas de la seule course testée. |
| Double encaissement interdit | OK | ticket 479 vérifié (409) |
| Annulation | OK côté backend ; push à l'autre partie à retester (ticket 538) |
| SOS | La réponse dit la vérité (`support_notified`) ; **le support n'est pas prévenu sur staging** (configuration) |

## Ce qui manque pour boucler le MVP

| Point | Qui | Ticket |
|---|---|---|
| **Appeler le chauffeur ou le passager.** Le numéro doit venir de DiddiFreeID via DiddiComms. Aujourd'hui, 46 passagers sur 135 ont un faux numéro dans DiddiGo. | DiddiComms (et DiddiFreeID pour une route de lecture du téléphone) | 555, puis 556 pour DiddiGo |
| **Alertes SOS au support** : e-mail non configuré, SMS du support en erreur 400, WhatsApp en erreur 500. | configuration (humain) | 481 (le code est fait) |
| **Offres après reconnexion** : l'app chauffeur doit appeler `GET /v1/drivers/me/offers`. | diddifree-frontend | 543 |
| **Push d'annulation** à traiter dans les apps. | diddifree-frontend | 536 |
| **Retour de paiement** par `return_target` : à retester après la correction de DiddiPay. | tests | 546 (pour 403) |

## Pas bloquant pour le MVP

- **Surge de trafic** : les devis fonctionnent sans. Aujourd'hui il est coupé par le **quota Google**
  épuisé côté DiddiMap, et le **jeton de service** de DiddiGo pour le trafic est refusé par DiddiMap
  (à remplacer avant le mode strict). Tickets 387, 408 et 497 (DiddiMap).
- **Frais de retrait gérés par DiddiPay** : code prêt, interrupteur éteint (ticket 426).
- **Dette passager** : désactivée par choix.

## À vérifier avant la production

Rien de ceci n'a été vérifié pour la production, seulement pour staging :

1. Les variables de la stack de production (DiddiPay, DiddiFreeID, DiddiMap, SMS, e-mail, FCM).
2. Les destinations de retour de paiement de DiddiPay pour le client de production.
3. Les clients de service DiddiFreeID de production et leurs droits (DiddiPay, DiddiMap, DiddiAdmin, DiddiComms).
4. Le rattrapage des commissions : lancer d'abord la simulation (`python -m app_base.tools.backfill_missing_cash_commissions`).
5. Un passage complet du parcours sur la production, avec de vrais téléphones (push, SMS, appel).

## Qualité

Suite de tests : 1137 réussis au 11/12 ; un test instable connu
(`tests/test_surge_admin_393.py::test_get_lists_the_rules_with_the_value_that_applies`) échoue dans les
suites complètes et passe seul.
