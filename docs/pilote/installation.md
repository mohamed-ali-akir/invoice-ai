# Installer invoice-ai chez le client

Guide du vendeur pour une PME ou une ETI. Comptez une demi-journée, téléchargement du modèle
compris. Tout tourne sur la machine du client : aucune facture ne sort de son réseau.

## Avant le rendez-vous

- **Machine** : Linux ou Windows avec Docker Desktop (Docker Compose v2). Il faut 16 Go de
  mémoire, 30 Go de disque libre et 4 cœurs. Une carte NVIDIA n'est pas obligatoire, mais elle
  divise le temps par facture : environ 16 s avec GPU, plusieurs minutes sans.
- **Accès** : un compte administrateur de la machine pendant l'installation, puis aucun accès
  distant. Le port 8000 n'est publié que sur la machine elle-même (`127.0.0.1`). Pour donner
  l'accès au poste du comptable, passez par un proxy HTTPS du client, sans ouvrir le port.
- **Disque chiffré** : à vérifier avec le client. Voir `docs/rgpd/chiffrement-du-disque.md`.
- **Contrat** : le contrat de sous-traitance (`docs/rgpd/contrat-sous-traitance.md`) est signé et
  le registre des traitements (`docs/rgpd/registre-des-traitements.md`) est rempli.

## Installation

```bash
git clone https://github.com/mohamed-ali-akir/invoice-ai && cd invoice-ai
docker compose up -d
docker compose exec ollama ollama pull qwen2.5:7b       # environ 5 Go, une seule fois
docker compose exec app invoice-ai doctor --data /data  # tout doit être « ok »
```

Avec une carte NVIDIA, décommentez le bloc `deploy` de `compose.yaml` avant `up -d`. Le
NVIDIA Container Toolkit doit être installé.

## Comptes

Créez un compte par personne. Ne créez jamais de compte partagé : le contrôle à quatre yeux et
le journal d'audit reposent sur le nom.

```bash
docker compose exec app invoice-ai user add compta1 --role reviewer --data /data
docker compose exec app invoice-ai user add daf --role approver --data /data
```

Le mot de passe est demandé au clavier. Le client le tape lui-même : le vendeur ne le connaît
jamais.

## Vérifier avant de partir

1. `http://127.0.0.1:8000` affiche la page de connexion.
2. Déposez trois factures du client. Elles doivent passer en révision ou en approuvée en moins
   d'une minute chacune.
3. `docker compose exec app invoice-ai audit verify --data /data` répond que la chaîne est intacte.
4. Faites une première sauvegarde (`invoice-ai backup`, voir le README) et une restauration
   d'essai sur un autre dossier.
5. Avec le comptable, faites un export d'essai (`invoice-ai export fec --out ...`) et vérifiez
   que son logiciel l'importe. Notez les comptes à paramétrer (`--expense-account`,
   `--supplier-account`).

## En cas de problème

- `/health` répond 503 « modèle absent » : la commande `ollama pull` n'a pas été faite.
- Le service redémarre en boucle : lancez `docker compose logs app`. Le diagnostic au démarrage
  dit ce qui bloque (Tesseract, droits d'écriture, disque).
- Une facture reste « en échec » : elle se relance depuis la file de révision. Si l'échec se
  répète, gardez le fichier et notez le message pour le support.
