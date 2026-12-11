# KYC chauffeur et KYV vehicule

DiddiFiles stocke les pieces ; DiddiGo stocke les `file_id` et decide du
statut metier. Le frontend ne valide jamais un dossier.

Le chauffeur cree son profil, envoie ses documents, cree son vehicule puis
soumet KYC/KYV. Un admin DiddiGo approuve ou rejette. Un dossier rejete est
corrige puis soumis a nouveau.

## Statuts et decisions

Le statut operationnel du chauffeur et le statut de son dossier sont distincts.
Un rejet documentaire ne devient pas une suspension : `kyc.status` vaut
`pending_verification`, `approved` ou `rejected`.

Chaque piece decidee expose son statut, un code motif, une explication, la
correction attendue et la date de decision. Pour un rejet, le Backoffice doit
identifier au moins une piece et fournir `reason_code`, `reason` et
`expected_correction`. L'identite du reviewer reste dans l'audit interne.

`POST /v1/drivers/kyc/resubmit` remet uniquement les pieces personnelles
renvoyees en attente. `POST /v1/drivers/vehicles/{vehicle_id}/kyv/resubmit`
fait de meme pour les pieces du vehicule ; les autres decisions sont conservees.

Le statut KYV du vehicule est independant du KYC chauffeur :

- `pending_verification` : revue en cours ;
- `active` : KYV valide ;
- `rejected` : correction documentaire attendue ;
- `suspended` : blocage operationnel distinct.

La valeur `active`, et non `approved`, signifie qu'un vehicule est valide.
`PUT /v1/drivers/me/vehicle` peut corriger plaque, marque, modele, couleur ou
categorie sans modifier ce statut. Les documents passent exclusivement par la
route KYV de resoumission.

La regle d'age minimum de 21 ans est hors MVP et n'est pas appliquee.

Le `vehicle_id` utilise par `/drivers/vehicles/{vehicle_id}/kyv/resubmit` est
le champ `vehicle.id` retourne par `GET /v1/drivers/me`.

Les six vues obligatoires sont : avant, arriere, gauche, droite, interieur et
plaque. La matrice des purposes est dans `integrations/diddifiles.md`.

L'autorisation de transport (`transport_authorization`) est la **patente**, le permis
de transport du vehicule. C'est une piece **facultative**. Si elle est refusee,
son motif et la correction attendue restent visibles dans `document_reviews`,
mais elle ne retire pas a elle seule le statut `active` d'un vehicule dont les
pieces KYV obligatoires restent approuvees.
