# SOS et securite

Le SOS est persiste par DiddiGo et journalise pour le support.

Canaux contractuels MVP :

- WhatsApp via Evolution API ;
- SMS ;
- logs et support interne : toujours traces ;
- e-mail : canal additionnel optionnel lorsque SMTP est configure.

Le connecteur SMS est implemente derriere le port `SmsProvider`. Configurer
`SMS_PROVIDER=senndo` ou `SMS_PROVIDER=yellika` avec les secrets et le sender
correspondants dans Portainer. Sans cette configuration, le canal SMS est
retourne comme `skipped` avec le motif `sms_provider_not_configured`.

L'implementation ne prouve pas a elle seule la livraison terrain : une recette
staging doit confirmer la reception WhatsApp et SMS par un vrai contact avant
de declarer le parcours SOS multicanal operationnel.

Chaque livraison retourne `sent`, `failed` ou `skipped` avec son motif. Un
canal non configure ne doit jamais etre presente comme livre.

## Réponse du SOS (ticket 481, décembre 2026)

`POST /v1/rides/{ride_id}/emergency` répond 200 dès que l'alerte est enregistrée, et indique :

- `support_notified` : `true` seulement si au moins un canal du support a envoyé l'alerte (`sent`).
  À `false`, l'application doit dire au passager que le support n'a pas pu être prévenu
  automatiquement (le SMS au contact d'urgence peut être parti quand même).
- un canal en échec a `reason: "delivery_failed"` : l'erreur du fournisseur (adresse interne, URL)
  reste dans les logs (`ride.emergency.notification.failed`), jamais dans la réponse.
- aucun canal du support n'a livré : log d'erreur `ride.emergency.support_unreachable`, à surveiller.

La même valeur se relit dans le détail de la course (`GET /v1/rides/{ride_id}`, objet `emergency`,
ticket 641) : `emergency.support_notified` vient du dernier SOS de la course, et vaut `false` si la
course n'a jamais eu de SOS. L'application n'a donc pas besoin de garder la réponse du `POST`.

Sur staging au 11/12/2026 : e-mail non configuré (`EMERGENCY_SMTP_HOST` vide), WhatsApp en erreur 500,
SMS du support en erreur 400 (numéro `EMERGENCY_SUPPORT_SMS` probablement mal formé). Seul le SMS au
contact d'urgence part. À régler avant des utilisateurs réels.

## Contact d'urgence (ticket 478)

`PUT /v1/me/emergency-contact` refuse un téléphone qui n'est pas au format international
(`+` puis 8 à 15 chiffres) : 422 `INVALID_PHONE_FORMAT`. Les espaces sont retirés.
