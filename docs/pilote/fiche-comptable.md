# invoice-ai : fiche du comptable

**Ce que fait l'outil.** Il lit les factures fournisseurs (PDF, scans, Factur-X, UBL, CII),
contrôle leurs calculs et leurs mentions, puis prépare les écritures d'achat. Tout reste sur la
machine du cabinet ou de l'entreprise.

**Ce qu'il ne fait pas.** Il ne paie rien et n'envoie rien. Il n'approuve pas seul une facture
douteuse.

## Les quatre états d'une facture

| État | Sens | Votre geste |
|---|---|---|
| Approuvée | Tous les contrôles passent | Rien, elle part à l'export |
| À réviser | Un contrôle a un doute : total, TVA, IBAN nouveau ou changé, doublon, acompte, mention absente | Ouvrir, corriger le champ surligné, puis approuver |
| En échec | Fichier illisible | Relancer, ou saisir à la main |
| Rejetée | Un approbateur l'a refusée, avec un motif | Rien : elle est verrouillée et ne part jamais à l'export |

Un IBAN nouveau ou changé n'est **jamais** approuvé seul. Confirmez-le par téléphone, au numéro
habituel du fournisseur, pas à celui de la facture.

Au-delà des seuils de montant réglés à l'installation (par exemple 5 000 € TTC), il faut deux approbateurs distincts, ou plus ; corriger le total à la baisse ne retire pas cette exigence. Rejeter une facture demande un motif, gardé au journal avec votre nom.

## Écritures produites

- Charge au 607000, TVA déductible par taux au 445660, dette au 401000 (tous paramétrables), avec un compte
  auxiliaire par fournisseur.
- Avoir : écriture en sens inverse. Acompte : au 409100, soldé par la facture de solde.
  Débours : passés à part, hors TVA.
- Écart d'arrondi de 0,02 € au plus : au 658 ou au 758.
- Export FEC (18 colonnes, article A47 A-1 du LPF) ou CSV à colonnes choisies. Une facture n'est
  exportée qu'une fois, sauf demande expresse (`--again`).

## À saisir à la main

L'outil écarte de l'export, avec un message, les cas suivants :

- autoliquidation ;
- facture en devise étrangère ;
- facture rectificative sans facture d'origine lue ;
- acompte écrit sur la page mais non lu.

## En cas de doute

Chaque correction est tracée : qui l'a faite, quand, quelle valeur avant et après. Le journal
d'audit se vérifie avec `invoice-ai audit verify`. Signalez tout écart au vendeur avec le numéro
de la facture.
