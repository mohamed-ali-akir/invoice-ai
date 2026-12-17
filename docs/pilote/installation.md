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

## Réception automatique (facultatif)

Désactivée par défaut. Elle se règle par des variables d'environnement du service `app`
(bloc `environment:` de `compose.yaml`) ; aucun fichier `.env` n'est lu. Redémarrez le service
après un changement (`docker compose up -d`).

Dossier surveillé (dossier du scanner ou partage réseau, monté dans le conteneur) :

```yaml
    volumes:
      - invoice-data:/data
      - /srv/scanner/factures:/depot        # dossier du client
    environment:
      INVOICE_AI_WATCH_DIR: /depot
```

Un fichier est pris quand sa taille n'a pas bougé entre deux passages, puis rangé dans
`/depot/traités/` ou `/depot/refusés/` (type non accepté, contenu qui ne correspond pas à
l'extension, plus de 25 Mo). Les fichiers `.part`, `.tmp`, `~$…` sont laissés en place.

Boîte IMAP (une adresse dédiée aux factures, par exemple `factures@client.fr`) :

```yaml
    environment:
      INVOICE_AI_IMAP_HOST: imap.client.fr
      INVOICE_AI_IMAP_USER: factures@client.fr
      INVOICE_AI_IMAP_PASSWORD: ${INVOICE_AI_IMAP_PASSWORD}   # tapé par le client, jamais écrit ici
      # INVOICE_AI_IMAP_SECURITY: tls        # tls (IMAPS, port 993, défaut) ou starttls (port 143)
      # INVOICE_AI_IMAP_PORT: "993"
      # INVOICE_AI_IMAP_FOLDER: INBOX
      # INVOICE_AI_IMAP_CA_FILE: /data/ca-interne.pem   # serveur à certificat interne
      # INVOICE_AI_RECEPTION_INTERVAL: "60"            # secondes entre deux relèves
```

- TLS obligatoire : toute autre valeur de `INVOICE_AI_IMAP_SECURITY` fait refuser le démarrage.
  Le certificat et le nom d'hôte du serveur sont vérifiés.
- La boîte est lue sans être modifiée (aucun courriel marqué lu, déplacé ni supprimé). Le
  dernier courriel relevé est noté en base : un courriel n'est lu qu'une fois.
- Pièces acceptées : PDF, PNG, JPEG, TIFF, BMP, XML (Factur-X, UBL, CII). Un courriel sans pièce
  valide est ignoré ; le journal ne garde que son numéro (UID), ni sujet, ni expéditeur.
- Le même fichier reçu deux fois (courriel, dossier, dépôt) ne fait qu'un document.
- Mot de passe : ni en base, ni au journal. Utilisez un mot de passe d'application si le
  fournisseur de messagerie en propose. Un mot de passe refusé apparaît au journal comme
  « identifiants IMAP refusés par le serveur », retenté avec un délai croissant (15 min au plus).
- Les comptes Microsoft 365 et Gmail qui exigent OAuth2 ne sont pas pris en charge.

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
