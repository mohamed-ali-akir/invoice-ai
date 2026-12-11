# Registre des traitements — invoice-ai

Modèle à compléter par le **responsable de traitement** (l'entreprise qui installe invoice-ai) et
à joindre à son registre (article 30 du RGPD). Le vendeur d'invoice-ai agit comme
**sous-traitant** lorsqu'il installe, met à jour ou dépanne l'outil : voir
`contrat-sous-traitance.md`.

## Fiche du traitement

| Rubrique | Contenu |
|---|---|
| Nom du traitement | Saisie et contrôle des factures fournisseurs |
| Responsable de traitement | *[raison sociale, adresse, SIREN]* |
| Contact / DPO | *[nom, courriel]* |
| Finalités | Lire les factures reçues, en extraire les données comptables, détecter les erreurs et les fraudes (changement d'IBAN, doublons), faire valider par une personne habilitée, exporter vers la comptabilité |
| Base légale | Obligation légale (tenue de la comptabilité, art. L123-12 et suivants du code de commerce) ; intérêt légitime (prévention de la fraude au paiement) |
| Personnes concernées | Contacts des fournisseurs (nom d'un entrepreneur individuel, adresse, courriel ou téléphone écrits sur la facture) ; salariés utilisateurs de l'outil (identifiant, actions) |
| Données traitées | Fichier de la facture ; texte lu par OCR ; champs extraits (fournisseur, n° de TVA, IBAN, montants, dates) ; corrections et approbations avec leur auteur ; comptes utilisateurs (identifiant, empreinte du mot de passe, rôle) |
| Données sensibles (art. 9) | Aucune attendue. Une facture qui en contiendrait (santé, par exemple) se supprime sur demande (`invoice-ai erase`) si elle n'a pas été exportée |
| Destinataires | Utilisateurs habilités de l'entreprise ; expert-comptable (fichier d'export FEC ou CSV) |
| Transferts hors UE | **Aucun** dans la configuration par défaut : l'OCR (Tesseract) et le modèle (Ollama) tournent sur le serveur de l'entreprise. L'option Mistral, si elle est activée, envoie le texte des factures à Mistral AI (France, UE) : elle doit alors figurer ici avec son contrat |
| Durées de conservation | Voir ci-dessous |
| Mesures de sécurité | Voir ci-dessous |

## Durées de conservation

Elles sont appliquées automatiquement par le service (une purge par jour) et à la demande
(`invoice-ai purge`).

| Données | Durée | Raison |
|---|---|---|
| Texte OCR, images des pages, sortie brute du modèle, position des mots, message d'erreur | 90 jours après l'approbation ou l'échec (`--work-retention-days`) | Utiles seulement à la révision |
| Fichier reçu et facture structurée (pièce comptable) | 10 ans à compter de la réception | Art. L123-22 du code de commerce |
| Journal d'audit chaîné, corrections et approbations | Durée de vie de la base | Preuve de qui a décidé quoi. La base refuse de les modifier ou de les supprimer (journal infalsifiable). **Limite connue** : une correction conserve l'ancienne et la nouvelle valeur du champ (par exemple un IBAN), même après l'effacement de la pièce |
| Journal applicatif (`invoice-ai.log`) | 5 fichiers de 5 Mo en rotation | Ne contient aucune valeur de facture ni réponse du modèle (test `tests/test_rgpd.py`) |
| Sauvegardes (`invoice-ai backup`) | Selon la politique de l'entreprise : *[à fixer, 30 jours conseillés]* | Une sauvegarde contient les données au jour de la copie ; une restauration suivie de `invoice-ai purge` réapplique les durées |

## Droits des personnes

- **Accès, rectification** : un approbateur retrouve la facture et corrige le champ ; la
  correction est journalisée.
- **Effacement** : `invoice-ai erase ID --motif "..." --par NOM` efface le fichier, les images et
  l'extraction, et libère l'empreinte du fichier. La suppression est refusée pour une facture déjà
  exportée en comptabilité (obligation légale de conservation) ; elle est alors effacée au terme
  des dix ans.
- **Opposition** : sans objet pour une obligation légale.

## Mesures de sécurité

- Accès par compte nominatif et rôle (lecture, révision, approbation), sessions révocables,
  limite de tentatives de connexion.
- Journal d'audit chaîné par SHA-256, vérifiable par `invoice-ai audit verify`.
- Quatre yeux sur tout signe de fraude (IBAN nouveau ou changé, texte caché, doublon).
- Traitement local : pas d'envoi à un tiers dans la configuration par défaut.
- Chiffrement du disque : voir `chiffrement-du-disque.md`. La base SQLite et les fichiers ne sont
  pas chiffrés par l'application elle-même.
- Secrets (clé de session, jeton de supervision, clés d'API) absents de la base, du journal et
  des sauvegardes (test `tests/test_secrets.py`).
