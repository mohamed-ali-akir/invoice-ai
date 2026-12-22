# invoice-ai

Prototype de traitement de factures fournisseurs : OCR des scans, extraction des champs par un
LLM local, validation par des règles métier, et révision humaine des cas douteux.

> **Pas prêt pour la production.** L'audit de commercialisation ([AUDIT.md](AUDIT.md)) liste les
> failles corrigées, les limites ouvertes et ce qu'il faut faire avant une première vente.

[![check](https://github.com/mohamed-ali-akir/invoice-ai/actions/workflows/check.yml/badge.svg)](https://github.com/mohamed-ali-akir/invoice-ai/actions/workflows/check.yml)
[![Licence MIT](https://img.shields.io/badge/licence-MIT-blue.svg)](LICENSE)

![Page de révision : le scan avec les mots lus encadrés, les champs extraits et leur confiance](docs/revision-detail.jpg)

## Ce que ça fait

- **Lit les PDF et les scans.** Un PDF numérique passe par sa couche texte ; un scan est redressé,
  débruité puis lu par Tesseract, mot par mot, avec une confiance et une position pour chaque mot.
- **Extrait une facture structurée** (numéro, dates, fournisseur, client, TVA, IBAN, montants,
  lignes) avec `qwen2.5:7b` en local via Ollama. La sortie est contrainte par un schéma JSON puis
  validée par Pydantic.
- **Valide avec des règles métier** : HT + TVA = TTC, somme des lignes, taux de TVA, clé du numéro
  de TVA et de l'IBAN, dates plausibles, devise, doublons (même numéro, ou même total à date
  proche), IBAN nouveau ou différent de ceux des factures déjà approuvées de ce fournisseur, IBAN
  déjà payé à un autre fournisseur ou à deux caractères près du sien (`tests/test_antifraude_c4.py`).
  Connexion limitée par compte et par adresse IP, alerte journalisée au-delà de 50 échecs en 15 min.
- **Vérifie que les champs clés figurent sur le document** (numéro, dates, fournisseur, TVA, IBAN,
  montants, bon de commande) : une valeur que le LLM aurait inventée, ou prise à côté de la
  mauvaise étiquette, n'est pas « ancrée » et part en révision. Le client, les lignes, le taux et
  la devise ne sont pas ancrés.
- **Écarte le texte invisible des PDF** (blanc sur blanc, hors page, microscopique) et signale la
  facture : c'est une technique de fraude à l'IBAN. Un IBAN ou un n° de TVA intracommunautaire,
  avec ou sans étiquette, lu dans la couche texte est aussi relu sur l'image de la page : s'il n'y
  figure pas, à deux confusions d'OCR près (0/O, 1/I, 5/S…), la facture est signalée ; un chiffre
  changé suffit (testé, `tests/test_sondes_juge.py`). Si l'image porte un autre identifiant de clé
  juste à 1 ou 2 caractères près, même confondables, c'est signalé aussi : une faute de lecture
  casse la clé (testé, `tests/test_antifraude_c4.py`). Limites : un SIREN ou SIRET nu n'est pas
  relu ; un n° sans étiquette d'un pays à clé faible (DE, BG, CZ, DK…) est relu s'il est collé
  au code pays avec la longueur du pays (« DE811128135 »), sinon seulement s'il est groupé comme un
  n° de TVA ou si sa ligne, ou celle du dessus, porte « TVA », « VAT », « USt »… Coût mesuré
  (banc `tests/test_banc_tva_nue_c4.py`, 2 000 lignes banales sur une page qui porte un total de
  TVA) : 0 % des lignes espacées relues, 1,7 % des références collées au code pays relues ;
  si Tesseract lit mal l'IBAN dessiné (clé fausse), un IBAN de la couche texte à deux confusions
  près passe encore.
- **Approuve seule une facture qui passe toutes les règles et dont les champs clés sont ancrés**,
  et envoie les autres en révision avec la raison. La page de révision montre le document,
  surligne les champs signalés et garde l'historique des corrections.
- **Se mesure** : un banc d'évaluation sur des factures synthétiques à vérité connue compte les
  erreurs silencieuses, le rappel des anomalies et l'exactitude par champ.

## Résultats

Mesures du 10 décembre 2026, faites une seule fois, sans réglage ensuite :

| Lot | Erreurs silencieuses | Rappel des anomalies | Exactitude des champs | Propres en révision |
|---|---|---|---|---|
| 60 factures tenues à l'écart (autre graine) ([eval-4](reports/eval-4-heldout-qwen2.5-7b.md)) | **1** sur 24 approuvées (≤ 18 % à 95 %) | 94 % | 94 % | 41 % |
| 15 factures à gabarits inconnus ([eval-3](reports/eval-3-ood-qwen2.5-7b.md)) | 0 sur 1 approuvée | — | 96 % | 93 % |

L'erreur silencieuse est un numéro de facture mal lu sur un scan. Sur une mise en page jamais vue,
l'outil reste prudent : presque tout part en révision. Détail et lecture : [AUDIT.md](AUDIT.md).

Banc d'origine, du 9 décembre 2026 sur 40 factures synthétiques, dont 19 scans dégradés (flou, rotation,
compression) et 12 avec une anomalie plantée. Rapport complet :
[reports/eval-2-qwen2.5-7b.md](reports/eval-2-qwen2.5-7b.md).

| Métrique | Résultat | Objectif |
|---|---|---|
| Erreurs silencieuses (approuvée alors que fausse) | 0 sur 19 approuvées : vrai taux ≤ 14,6 % (borne haute à 95 %) | 0 |
| Anomalies plantées envoyées en révision | 12 / 12 : vrai rappel ≥ 78 % (borne basse à 95 %) | ≥ 95 % |
| Exactitude des champs principaux | 94 % | ≥ 90 % |
| Factures propres envoyées en révision | 27 % | suivi |
| Extraction, temps médian (RTX 3070) | 16 s | |

À lire avec prudence : ces chiffres datent d'avant l'audit (mémoire des IBAN, rappel exigeant le
bon motif) et n'ont pas été remesurés ; avec la mémoire des IBAN, la première facture de chaque
fournisseur part désormais en révision. Ils viennent de 40 factures synthétiques à 3 gabarits, et
le banc a servi à régler le système (eval-1 puis eval-2 sur le même lot). Les anomalies plantées
correspondent aux règles écrites pour les trouver. Les 2 échecs sont des délais Ollama dépassés
pendant qu'un autre processus occupait le GPU ; depuis, une panne passagère remet le document en
file. Un échec n'est jamais silencieux : le document passe en `failed` et reste visible.

Une facture signalée, corrigée puis approuvée : la correction et chaque étape restent dans
l'historique.

![Correction d'une échéance et historique de la facture](docs/revision-correction.jpg)

## Stack

| Couche | Outil |
|---|---|
| Langage | Python 3.12 |
| OCR | Tesseract 5.4 (`pytesseract`), OpenCV pour le prétraitement, pypdfium2 pour les PDF |
| Extraction | Ollama, `qwen2.5:7b`, sortie contrainte par schéma JSON |
| Validation | Pydantic 2, python-stdnum (TVA, IBAN), rapidfuzz (ancrage des noms) |
| Stockage et file | SQLite (mode WAL) |
| API et pages | FastAPI, Jinja2 |
| Qualité | pytest, mypy strict, ruff, import-linter, GitHub Actions |

## Installation chez le client (Docker)

```bash
docker compose up -d                                   # application + Ollama, volumes persistants
docker compose exec ollama ollama pull qwen2.5:7b      # une fois : le modèle (environ 5 Go)
docker compose exec app invoice-ai user add alice --role approver --data /data   # premier compte
```

L'interface répond sur `http://127.0.0.1:8000` (port publié sur la machine seulement).
L'application tourne sans privilèges (utilisateur `invoice`, uid 10001), redémarre seule
(`restart: unless-stopped`) et garde la base et les fichiers dans le volume `invoice-data`.
Au démarrage, elle vérifie Tesseract, ses langues, les droits d'écriture et le disque :
un point bloquant arrête le service avec un message clair (`invoice-ai doctor` pour le revoir).
Sans modèle, elle démarre en mode dégradé : `/health` répond 503 avec
« modèle absent : ollama pull qwen2.5:7b ». Preuve : jobs `image` et `compose` de la CI.

Option Mistral (désactivée par défaut) : `INVOICE_AI_EXTRACTOR=mistral` et `INVOICE_AI_MISTRAL_API_KEY` dans l'environnement du service (aucun fichier `.env` n'est lu ; `INVOICE_AI_MISTRAL_MODEL` facultatif). Les factures sortent alors du réseau du client : leur texte est envoyé à Mistral AI, ce que disent un bandeau sur chaque page, le journal et `invoice-ai doctor`.

## Démarrer (développement)

Prérequis : Python 3.12, [Tesseract](https://github.com/tesseract-ocr/tesseract) et
[Ollama](https://ollama.com).

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"      # sous Linux : .venv/bin/python
.venv/Scripts/python scripts/setup_tessdata.py        # modèles eng + fra dans .tessdata/
ollama pull qwen2.5:7b
```

Générer des factures de test, les traiter en ligne de commande, puis ouvrir l'interface :

```bash
.venv/Scripts/invoice-ai synth --n 20 --out data/synth    # --french : avoirs, acomptes, soldes, plusieurs taux, mentions légales
.venv/Scripts/invoice-ai process data/synth/inv-0001.pdf --json
.venv/Scripts/invoice-ai user add alice --role approver --data data/app   # mot de passe demandé
.venv/Scripts/invoice-ai serve --port 8000          # http://localhost:8000
# une seule instance par dossier de données (verrou invoice-ai.lock) : une seconde refuse de démarrer.
# Deux personnes qui révisent la même facture : la seconde reçoit 409 et doit la recharger.
```

Connectez-vous, puis déposez des PDF ou des images : ils sont traités en arrière-plan et
apparaissent dans « À revoir » ou « Approuvées ». Un compte `reviewer` corrige, seul un compte
`approver` approuve. Au-delà de `--auto-approve-max` (10 000 par défaut), une facture n'est
jamais approuvée sans humain, y compris par les travailleurs du serveur (testé) ;
`--approval-levels 5000:2,20000:3` exige deux, puis trois approbateurs distincts au-delà de ces totaux TTC. Pour servir sur l'intranet : `--host 0.0.0.0 --allowed-host factures.intranet`,
derrière un proxy HTTPS avec `--secure-cookies`.

Comptes, sauvegarde et supervision :

```bash
.venv/Scripts/invoice-ai user list --data data/app
.venv/Scripts/invoice-ai user disable bob --data data/app      # ses sessions tombent aussitôt
.venv/Scripts/invoice-ai user passwd alice --data data/app
.venv/Scripts/invoice-ai backup --data data/app --out sauvegardes/2026-12-10
.venv/Scripts/invoice-ai restore --from sauvegardes/2026-12-10/invoice-ai-AAAAMMJJ-HHMMSS --data data/app  # service arrêté ; --replace met la base présente de côté
.venv/Scripts/invoice-ai purge --data data/app            # RGPD : aussi fait chaque jour par serve (--work-retention-days 90)
.venv/Scripts/invoice-ai erase 12 --motif "envoyé par erreur" --par alice --data data/app  # refusé si exportée
.venv/Scripts/invoice-ai audit verify --data data/app          # journal chaîné : 0 si intègre, 1 si altéré
.venv/Scripts/invoice-ai doctor --data data/app                # Tesseract, modèles OCR, Ollama, modèle, droits, disque, horloge ; 1 si un point bloque
.venv/Scripts/invoice-ai export fec --out exports/fec-2026-12.txt --data data/app    # FEC des factures approuvées, jamais deux fois sans --again
curl http://localhost:8000/health                              # 200, ou 503 si base ou modèle indisponible ; réponse gardée 5 s
curl -H "Authorization: Bearer $INVOICE_AI_METRICS_TOKEN" http://localhost:8000/metrics  # Prometheus ; 403 si le serveur a démarré sans INVOICE_AI_METRICS_TOKEN
# INVOICE_AI_ALERT_WEBHOOK=https://... au démarrage de serve : alerte JSON (file > 50, modèle indisponible) une fois par incident, puis « retabli »
```

La sauvegarde copie la base et les fichiers, pas la clé de session (`data/app/session.key`) :
après restauration, une nouvelle clé est créée et chacun se reconnecte. Le schéma de la base est
versionné ; une mise à jour migre la base au démarrage.

Refaire le banc d'évaluation :

```bash
.venv/Scripts/invoice-ai synth --n 40 --out data/synth-eval --seed 2026 --scan-ratio 0.45 --anomaly-ratio 0.3 --ref-date 2026-12-09
.venv/Scripts/invoice-ai eval data/synth-eval --out reports/eval-local.md
```

Variables utiles : `INVOICE_AI_MODEL` (modèle Ollama), `INVOICE_AI_OLLAMA_URL`
(par défaut `http://localhost:11434` ; un serveur distant doit être en `https`, sinon le service refuse de démarrer).

## Dépendances

`requirements.lock` fixe chaque dépendance avec ses empreintes ; la CI le passe à `pip-audit --strict`.
Après un changement de `pyproject.toml` : `python -m piptools compile --generate-hashes --strip-extras --no-emit-index-url -o requirements.lock pyproject.toml`
(un test échoue tant que le verrou n'est pas régénéré). Les actions GitHub sont épinglées par empreinte de commit.

## Tests

```bash
.venv/Scripts/python scripts/check.py               # lint, format, types, frontières, tests
.venv/Scripts/python -m pytest -m llm               # test avec le vrai modèle (Ollama lancé)
```

`check.py` tourne sans Ollama : les tests utilisent un extracteur « oracle » qui lit la vérité
terrain. Ils couvrent la normalisation (montants et dates ambigus), chaque règle, l'ancrage, les
factures falsifiées (champs inversés, devise changée), la file SQLite sous concurrence, l'API et
le parcours de révision. La même commande tourne dans GitHub Actions sur Ubuntu.

## Architecture

```
dépôt (API / page) ─► file SQLite ─► travailleur
                                      │
          OCR (texte PDF ou Tesseract) ─► LLM (valeurs telles qu'écrites)
                                      │
          normalisation ─► règles ─► ancrage dans le texte OCR ─► décision
                                      │
                    approuvée  ou  à revoir ─► page de révision ─► correction revalidée
```

- Le LLM recopie les valeurs telles qu'écrites (`"03/04/2026"`, `"1 234,56 €"`). La conversion en
  date et en montant est faite par du code testé, qui signale l'ambiguïté au lieu de deviner.
- La confiance d'un champ ne vient pas du LLM : elle mesure si la valeur figure sur le document et
  avec quelle confiance l'OCR l'a lue.
- `invoice_ai.domain` ne fait aucune entrée-sortie. import-linter vérifie les couches
  (`api` → `worker` → `pipeline` → `ocr` / `extraction` / `storage` → `domain`).

Choix détaillés et alternatives écartées : [SPEC.md](SPEC.md) (décisions) et
[APPRENDRE.md](APPRENDRE.md) (notes d'apprentissage par étape).

## Sécurité et données

- Uniquement des factures synthétiques (Faker) : aucune donnée réelle dans le dépôt.
- Tout tourne en local par défaut : aucune facture n'est envoyée à un service externe, tant que
  `INVOICE_AI_OLLAMA_URL` pointe vers la machine elle-même.
- Comptes avec mot de passe (scrypt), session signée, requêtes d'une autre origine refusées,
  en-tête Host filtré, 5 échecs de connexion bloquent le compte 15 minutes. Une facture approuvée
  est verrouillée.
- **Double approbation** dès qu'un signe de fraude apparaît (IBAN nouveau ou changé, texte caché,
  couche texte qui contredit l'image, doublon, identité du fournisseur corrigée à la main) : deux
  personnes distinctes, dont une qui n'a pas corrigé l'identité. Toute correction efface les
  approbations déjà données.
- Le texte du document est donné au modèle entre balises, comme une donnée ; un document trop long
  pour le modèle est refusé au lieu d'être tronqué.
- Dépôt de fichiers contrôlé : extension, premiers octets cohérents avec l'extension, 25 Mo au plus,
  50 pages, taille de page et nombre de pixels bornés, délai maximal pour Tesseract.
- Approuver une facture malgré une erreur exige une raison, gardée dans l'historique.
- Deux exemplaires portant le même numéro ne sont jamais approuvés automatiquement tous les deux,
  même traités en parallèle (contrôle refait dans une transaction `BEGIN IMMEDIATE`). Un
  approbateur peut passer outre en donnant une raison.

## Affirmations et preuves

Chaque sujet, ce que le logiciel fait ou ne fait pas, et comment c'est prouvé : un **test**
automatique (lancé par `scripts/check.py` et la CI), une mesure sur des **factures synthétiques**,
ou sur des factures **réelles** (aucune à ce jour).

| Sujet | Affirmation | Preuve |
|---|---|---|
| Factur-X | Un PDF Factur-X (XML CII joint, profils MINIMUM à EXTENDED), un fichier CII ou UBL seul sont lus dans leur XML, sans OCR ni LLM, après contrôle du schéma XSD ; les mêmes règles s'appliquent (IBAN, doublons, quatre yeux). Un IBAN, un n° de TVA ou un total du XML absent du texte visible du PDF donne une erreur et une révision. XML refusé : DOCTYPE ou ENTITY (entité externe, « billion laughs »), plus de 2 Mo, autre encodage que UTF-8. Un avoir (types 381, 262, 502) passe en révision, comme une facture rectificative (384, 471 à 473) sans facture d'origine ; un type inconnu est signalé. | tests `tests/test_einvoice.py` (factures du générateur `tests/einvoice_samples.py`), `tests/test_readme_claims.py::test_factur_x_xml_is_accepted_at_upload_and_read_without_llm`, et trois exemples officiels (FNFE-MPE et CEN) dans `tests/fixtures/officiels/` |
| Modèle français | Ventilation de la TVA par taux, contrôlée taux par taux ; type de document lu au titre ou au code XML (facture, avoir, acompte, avoir d'acompte ; pro forma, devis, bons de commande et de livraison, relevés de factures et relances envoyés en révision et jamais comptabilisés) ; facture rectificative, ou solde qui déduit l'acompte en ligne négative avant TVA, envoyés en révision ; lignes écrites en TTC, frais de port ou remise appliqués après le sous-total HT, et ticket sans « Total HT » recoupé sur son tableau de TVA, acceptés ; acompte déduit à la fois en ligne et dans les totaux, ou comme remise de pied (motif « Acompte », BT-97), ou lu sans net à payer, envoyé en révision ; débours compris ou non dans le Total HT, avoir imprimé en négatif compris ; facture rectificative, acompte déduit ou TVA écrits sur la page mais non lus par le modèle : en révision ; avoir rattaché à sa facture d'origine ; acompte déduit, retenue de garantie et net à payer recoupés ; débours hors TVA ; remise et frais globaux ou par ligne (montant ou pourcentage) ; SIREN et SIRET contrôlés par leur clé ; mentions légales (RCS, escompte, pénalités, indemnité forfaitaire de 40 €) et de la réforme (SIREN du client, adresse de livraison, catégorie d'opération, TVA sur les débits) signalées si absentes ; autoliquidation et achat intracommunautaire envoyés en révision ; TVA d'un autre pays signalée et passée en charge, pas en TVA déductible ; facture déjà payée (carte, prélèvement) laissée au 401 ; type lu par le modèle recoupé avec le titre en haut de page ; mentions légales des notes Factur-X (PMD, PMT, AAB, ABL) lues ; chaque montant de pied (HT, TVA, TTC, acompte, net à payer, débours, retenue) lu par OCR doit figurer sur le document, les lignes étant recoupées par leur somme. | tests `tests/test_modele_francais.py`, `tests/test_relecture_a2.py`, `tests/test_relecture_a2_3.py`, `tests/test_relecture_a2_4.py`, `tests/test_relecture_a2_5.py`, `tests/test_relecture_a2_6.py`, `tests/test_relecture_a2_7.py`, `tests/test_relecture_a2_8.py`, `tests/test_relecture_a2_9.py`, `tests/test_relecture_a2_10.py`, `tests/test_relecture_a2_11.py`, `tests/test_relecture_a2_12.py`, `tests/test_relecture_a2_13.py`, `tests/test_relecture_a2_14.py`, `tests/test_relecture_a2_15.py`, `tests/test_relecture_a2_16.py`, `tests/test_relecture_a2_17.py`, `tests/test_relecture_a2_18.py`, `tests/test_relecture_a2_19.py`, `tests/test_relecture_a2_20.py`, `tests/test_relecture_a2_21.py`, `tests/test_relecture_a2_22.py`, `tests/test_relecture_a2_23.py`, `tests/test_relecture_a2_24.py`, banc des mentions ordinaires qui doivent rester muettes `tests/test_banc_clauses_ordinaires.py` |
| OCR | Un PDF numérique est lu par sa couche texte, un scan par Tesseract, mot par mot avec position et confiance ; un autre format est refusé. | test `tests/test_ocr.py` (`test_text_layer_is_read_from_the_pdf`, `test_scan_is_read_by_ocr`, `test_unsupported_format_is_rejected`) |
| Extraction | Le LLM répond dans un schéma JSON imposé, validé par Pydantic ; un document trop long pour la fenêtre du modèle est refusé, pas tronqué. | test `tests/test_extraction.py` ; exactitude mesurée sur factures synthétiques (Résultats) |
| Règles | HT + TVA = TTC, somme des lignes, clés du n° de TVA et de l'IBAN, dates, doublons ; une valeur absente du document (non ancrée) part en révision. | test `tests/test_rules.py`, `tests/test_grounding.py`, `tests/test_pipeline.py` |
| Fraude | Texte caché écarté et signalé ; IBAN nouveau ou changé, ou relu différent sur l'image, signalé ; double approbation sur tout signe de fraude. | test `tests/test_ocr_security.py`, `tests/test_approval.py`, `tests/test_sondes_juge.py` |
| Révision | Le réviseur corrige l'en-tête, le client (nom, n° de TVA, SIREN) et chaque ligne existante (désignation, quantité, prix unitaire, montant) ; les règles sont rejouées sur la facture corrigée (une ligne faussée fait apparaître l'écart de somme, une ligne remise juste le fait disparaître) ; un document en échec se relance d'un bouton (remis en file, tentatives remises à zéro, refusé sinon) ; listes paginées (50 par page, 200 au plus), recherche par fournisseur ou n° de facture, horodatages affichés à l'heure de Paris. On ne peut ni ajouter ni supprimer une ligne. | test `tests/test_revision_a6.py` |
| Export | `invoice-ai export fec` (18 colonnes de l'article A47 A-1 du LPF, dates AAAAMMJJ, virgule décimale, barre verticale ou tabulation) et `invoice-ai export csv --columns ...` : factures approuvées seulement, une seule fois par format sauf `--again` (un export CSV ne retire pas les factures du FEC, ni ne prend de numéro d'écriture : la numérotation du FEC reste continue) ; écriture d'achat équilibrée (charge, TVA déductible par taux, 401), sens inverse pour un avoir ; acompte au 409100, soldé par la facture de solde ou l'avoir d'acompte ; débours passés à part ; écart d'arrondi ≤ 0,02 € en 658/758 ; le CSV porte le type, la facture d'origine, l'acompte, la retenue, le net à payer et les débours, et ses HT, TVA et TTC sont ceux de l'écriture (TTC = dette fournisseur, débours compris ; TVA étrangère comprise dans le HT) ; euros seulement ; l'autoliquidation est refusée (à saisir à la main), comme une facture approuvée malgré un signal que le réviseur ne peut pas corriger (type, acompte, autoliquidation, facture d'origine : acompte déduit avant TVA, acompte non lu, facture d'acompte ou de solde probable, type du titre différent, autoliquidation probable ou écrite non lue, rectificative sans facture d'origine, avoir déduit lu comme acompte) ; une facture d'acompte n'a ni HT ni TVA dans le CSV (écriture 409 contre 401). | test `tests/test_export.py` (dont un contrôle débit = crédit sur 300 factures générées et un contrôle du format ligne par ligne) |
| Circuit de validation | Un approbateur rejette une facture avec un motif obligatoire, journalisé : elle est verrouillée et ne s'exporte jamais ; seuils TTC à plusieurs approbateurs distincts (`serve --approval-levels 5000:2,20000:3`), acquis même si le total est corrigé à la baisse ; table des fournisseurs identifiés par SIREN ou n° de TVA, importée en CSV (`nom;siren;tva;iban`, tout ou rien, clés contrôlées) : ses IBAN deviennent connus pour les factures reçues après l'import seulement, l'import est journalisé avec son auteur ; entreprise destinataire réglée par `invoice-ai company set` ou `INVOICE_AI_COMPANY_SIREN`, `_VAT`, `_NAME` : facture adressée à une autre entreprise, ou émise par l'entreprise elle-même, en révision ; bons de commande importés en CSV (`numero;montant_ttc`) : n° trouvé même dans une référence plus longue, s'il y est délimité (« PO BC-002 » oui, « BC-0025 » non) ; un montant à un seul séparateur suivi de trois chiffres (« 1.200 ») est refusé comme ambigu ; n° inconnu, ou TTC (en valeur absolue, pour un avoir) au-dessus de la commande de plus de 1 %, en révision ; TTC en dessous : simple information `po_partial` (facture partielle ; les factures partielles ne sont pas cumulées) ; un IBAN importé n'est reconnu que si le nom de la facture a exactement les mêmes mots significatifs que le fournisseur importé (« Martin Informatique » n'est pas « Martin ») ; sans SIREN du client, son nom se compare mot à mot, avec tolérance, sans accents, formes juridiques, « Ets » ni « et » ou « & ». | test `tests/test_validation_a5.py` (HTTP et CLI) |
| Mistral en option | Extraction par Ollama local par défaut ; Mistral seulement si `INVOICE_AI_EXTRACTOR=mistral` et une clé sont dans l'environnement : même port, même schéma, même `RawInvoice` validée, mêmes erreurs de délai, de quota (429, `Retry-After`) et de panne, retentées par la file. Les factures sortent alors chez Mistral : bandeau sur chaque page, journal, `invoice-ai doctor` (qui explique une clé manquante). La clé n'apparaît ni au journal, ni dans les erreurs, ni dans `/health`, `/metrics` ou la base. Jamais testé contre la vraie API. | test `tests/test_mistral_b1.py` (faux client Mistral, aucun réseau) |
| Kit pilote | Guide d'installation du vendeur, fiche du comptable et protocole de pilote de deux semaines (temps par facture, erreurs silencieuses, taux de révision, export accepté) dans `docs/pilote/` ; `invoice-ai anonymise` caviarde de vraies factures (IBAN, BIC, SIREN et SIRET à clé juste, n° de TVA, courriel, téléphone, nom après civilité, termes donnés par `--masquer`) et rend un PDF d'images sans couche texte ; montants, dates et n° de facture restent lisibles. | test `tests/test_anonymisation.py` |
| Fournisseurs étrangers | Factures en allemand, espagnol, italien et néerlandais : dates numériques jour/mois et en toutes lettres (« 4. März 2026 », « 4 de marzo de 2026 », « 1° dicembre 2026 », « 4 maart 2026 »), montants à virgule décimale et point de milliers ; une date dont jour et mois peuvent s'échanger, sans langue qui tranche, est signalée « ambiguous_date », jamais devinée en silence. | test `tests/test_langues_etrangeres.py` |
| Réception | Dépôt manuel (formulaire et API), dossier surveillé (`INVOICE_AI_WATCH_DIR`, fichier pris quand sa taille ne bouge plus, puis rangé dans `traités/` ou `refusés/`) et boîte IMAP (`INVOICE_AI_IMAP_*`), désactivés par défaut. IMAP en TLS seulement (IMAPS ou STARTTLS exigé), certificat et nom d'hôte vérifiés, boîte ouverte en lecture seule. Pièces PDF, images et XML (Factur-X, UBL, CII), contenu vérifié, 25 Mo au plus ; autres types ignorés, noms nettoyés. Un même contenu ne fait qu'un document, par courriel comme par le dossier ; un courriel n'est relevé qu'une fois (dernier UID gardé en base). Courriel sans pièce valide : ignoré, journalisé par son UID seulement. Le mot de passe IMAP n'est ni en base, ni au journal, ni dans les erreurs, `/health` ou `/metrics`. Une panne de la boîte est retentée sans arrêter le service. Jamais testé contre un vrai serveur de messagerie. | test `tests/test_reception_a4.py` (faux serveur IMAP local en TLS, `tests/imap_fake.py` ; dossier temporaire), inventaire des routes `tests/test_routes.py` |
| Sécurité | Toute route exige une session, sauf `/login` et `/health` ; `/metrics` exige un jeton ; écritures d'une autre origine refusées ; journal d'audit chaîné vérifiable par `invoice-ai audit verify`. | test `tests/test_routes.py`, `tests/test_api.py`, `tests/test_audit_log.py` |
| Données personnelles | Texte OCR, images et sortie du modèle purgés 90 jours après approbation ; pièce comptable effacée après 10 ans ; suppression sur demande (`invoice-ai erase`), refusée pour une facture exportée ; aucune valeur de facture ni réponse du modèle dans le journal ; `/health` et `/metrics` sans donnée de facture ; registre, clauses de sous-traitance et chiffrement du disque dans `docs/rgpd/`. | test `tests/test_sondes_juge.py::test_s4_llm_validation_error_does_not_log_invoice_values`, `tests/test_routes.py::test_metrics_need_the_configured_bearer_token`, `tests/test_rgpd.py` |
| Mesures | Erreurs silencieuses, rappel des anomalies et exactitude par champ mesurés une fois, sans réglage ensuite ; aucune mesure sur factures réelles. | factures synthétiques : `reports/eval-4-heldout-qwen2.5-7b.md`, `reports/eval-3-ood-qwen2.5-7b.md` |

## Limites connues

- Liste complète et feuille de route : [AUDIT.md](AUDIT.md). En bref : Factur-X, CII et UBL vérifiés sur les seuls fichiers du
  générateur du dépôt et sur trois exemples officiels, pas de paquet d'installation ; la TVA d'une
  facture d'acompte est déduite à la facture de solde, pas à l'acompte ; l'autoliquidation n'est
  pas comptabilisée automatiquement ; un XML qui porte une devise de TVA (BT-6) et un second total
  de TVA (BT-111) est refusé (« montant illisible »), pas lu.
- Évalué sur des factures synthétiques seulement ; des factures réelles plus variées (tableaux
  complexes, écriture manuscrite) feraient baisser l'exactitude.
- L'IBAN des scans est le champ le plus fragile (78 %) : la clé de contrôle l'envoie en révision
  quand il est mal lu.
- Un « $ » seul est lu comme USD : une facture canadienne sans « CA$ » ni « CAD » serait mal
  classée.
- Un document à la fois par travailleur ; le débit dépend du GPU (environ 16 s par facture ici).

## Licence

[MIT](LICENSE)
