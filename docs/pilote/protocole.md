# Protocole du pilote : deux semaines chez un client

**But.** Mesurer sur de vraies factures ce que le banc synthétique ne peut pas prouver, puis
décider de la suite (vente, correctifs, arrêt).

## Préparation (semaine 0)

1. Installer selon `installation.md`. Signer le contrat de sous-traitance.
2. **Lot de référence (T2).** Le client choisit 200 à 500 factures reçues l'an passé, de tous ses
   fournisseurs, en gardant la proportion de scans. Elles sont caviardées sur sa machine avec la
   commande suivante, une option `--masquer` par nom ou adresse à cacher :

   ```bash
   invoice-ai anonymise factures/*.pdf --out lot-anonyme \
     --masquer "Nom du client" --masquer "Adresse du client"
   ```

   Les fichiers sortent numérotés (`lot-001.pdf`…) ; la table `lot-anonyme-correspondance.csv`
   (origine → lot) reste chez le client. Relisez chaque PDF produit : un nom de personne sans
   civilité, et non donné en `--masquer`, reste visible. Seul le dossier `lot-anonyme` sort de chez le client.
3. **Annotation.** Pour chaque facture du lot, le comptable note les valeurs justes : n°, dates,
   fournisseur, HT, TVA par taux, TTC, acompte, net à payer, IBAN masqué ou non. Ces valeurs
   forment la vérité terrain.

## Pilote (semaines 1 et 2)

Le comptable traite les factures du jour avec l'outil, en parallèle de sa méthode habituelle.
Il ne change rien à ses paiements.

## Indicateurs

Ils sont relevés chaque vendredi, puis en fin de pilote.

| Indicateur | Mesure | Seuil pour continuer |
|---|---|---|
| Temps par facture | Chronomètre, sur 20 factures avec et 20 sans l'outil | Au moins 40 % de moins |
| Erreurs silencieuses | Factures **approuvées** dont un montant, l'IBAN ou le fournisseur diffère de l'annotation | **0**, avec la borne haute à 95 % sur le lot |
| Taux de révision | Factures à réviser / factures traitées | 30 % au plus |
| Export accepté par le cabinet | Fichier FEC ou CSV importé sans retouche par le logiciel du cabinet | Oui, sur deux exports hebdomadaires |
| Faux signaux | Factures envoyées en révision sans défaut réel (motif noté par le comptable) | Relevés un par un, chaque motif devient un test |

## Fin de pilote

- Un rapport d'une page : les cinq indicateurs, les cas en échec et les motifs de révision les
  plus fréquents.
- Une seule erreur silencieuse sur l'IBAN ou un montant suffit à arrêter la vente tant qu'elle
  n'est pas corrigée et figée par un test.
- Le lot caviardé et son annotation entrent dans le jeu d'évaluation caché (`invoice-ai eval`). Ils
  ne servent jamais à régler les règles.
