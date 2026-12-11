# Chiffrement du disque

invoice-ai **ne chiffre pas** lui-même sa base SQLite ni les factures reçues : un vol du disque ou
d'une sauvegarde donnerait accès aux IBAN, aux montants et aux noms des fournisseurs. Le
chiffrement est donc à faire au niveau du disque du serveur et des sauvegardes. C'est une
condition d'installation : le registre des traitements (`registre-des-traitements.md`) la cite
parmi les mesures de sécurité.

## Ce qu'il faut chiffrer

- le dossier de données (`--data`, par défaut `data/app`) : base `invoice-ai.sqlite3`, dossier
  `files/` (factures et images des pages), journal `invoice-ai.log` ;
- le dossier des sauvegardes (`invoice-ai backup --out ...`) ;
- le volume Docker qui porte ces dossiers, le cas échéant.

## Comment

| Système | Outil | Remarque |
|---|---|---|
| Windows Server / Windows 10-11 Pro | BitLocker (`manage-bde -on D: -RecoveryPassword`) | Garder la clé de récupération hors du serveur |
| Linux | LUKS (`cryptsetup luksFormat`) sur la partition des données | À prévoir à l'installation du serveur |
| Sauvegardes hors site | Chiffrement de l'outil de sauvegarde (restic, Borg, Veeam…) | La clé ne doit pas être stockée avec les sauvegardes |

## Vérifier

- Windows : `manage-bde -status` indique « Entièrement chiffré » pour le volume des données.
- Linux : `lsblk -f` montre `crypto_LUKS` sous la partition des données.

À vérifier à l'installation et à chaque changement de serveur ; noter la date de la vérification
dans le registre.
