# invoice-ai

Traitement de factures pour une équipe comptable qui en reçoit des centaines par jour : OCR des
scans, extraction des champs par un LLM local, validation par des règles métier, et révision
humaine des seuls cas douteux.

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
  de TVA et de l'IBAN, dates plausibles, devise, doublons fournisseur + numéro.
- **Vérifie que chaque valeur figure vraiment sur le document** : une valeur que le LLM aurait
  inventée, ou prise à côté de la mauvaise étiquette, fait baisser la confiance du champ.
- **Approuve seul les factures sûres et envoie les autres en révision** avec la raison. La page de
  révision montre le document, surligne les champs signalés et garde l'historique des corrections.
- **Se mesure** : un banc d'évaluation sur des factures synthétiques à vérité connue compte les
  erreurs silencieuses, le rappel des anomalies et l'exactitude par champ.

## Résultats

Banc du 9 décembre 2026 sur 40 factures synthétiques, dont 19 scans dégradés (flou, rotation,
compression) et 12 avec une anomalie plantée. Rapport complet :
[reports/eval-2-qwen2.5-7b.md](reports/eval-2-qwen2.5-7b.md).

| Métrique | Résultat | Objectif |
|---|---|---|
| Erreurs silencieuses (approuvée alors que fausse) | 0 | 0 |
| Anomalies plantées envoyées en révision | 12 / 12 (100 %) | ≥ 95 % |
| Exactitude des champs principaux | 94 % | ≥ 90 % |
| Factures propres envoyées en révision | 27 % | suivi |
| Extraction, temps médian (RTX 3070) | 16 s | |

Les 2 échecs du banc sont des délais Ollama dépassés pendant qu'un autre processus occupait le
GPU ; retraitées seules, les deux factures sont approuvées et justes. Un échec n'est jamais
silencieux : le document passe en `failed` et reste visible.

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

## Démarrer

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
.venv/Scripts/invoice-ai synth --n 20 --out data/synth
.venv/Scripts/invoice-ai process data/synth/inv-0001.pdf --json
.venv/Scripts/invoice-ai serve --port 8000          # http://localhost:8000
```

Sur la page d'accueil, déposez des PDF ou des images : ils sont traités en arrière-plan et
apparaissent dans « À revoir » ou « Approuvées ». L'API JSON est décrite sur `/docs`.

Refaire le banc d'évaluation :

```bash
.venv/Scripts/invoice-ai synth --n 40 --out data/synth-eval --seed 2026 --scan-ratio 0.45 --anomaly-ratio 0.3 --ref-date 2026-12-09
.venv/Scripts/invoice-ai eval data/synth-eval --out reports/eval-local.md
```

Variables utiles : `INVOICE_AI_MODEL` (modèle Ollama), `INVOICE_AI_OLLAMA_URL`
(par défaut `http://localhost:11434`).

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
- Tout tourne en local : aucune facture n'est envoyée à un service externe.
- Dépôt de fichiers contrôlé : extension, premiers octets cohérents avec l'extension, 25 Mo au plus.
- Approuver une facture malgré une erreur exige une raison, gardée dans l'historique.
- Deux exemplaires de la même facture ne peuvent pas être approuvés tous les deux, même traités en
  parallèle (contrôle refait dans une transaction `BEGIN IMMEDIATE`).

## Limites connues

- Pas d'authentification : l'interface est faite pour un réseau interne. Le nom du réviseur est
  déclaratif.
- Évalué sur des factures synthétiques seulement ; des factures réelles plus variées (tableaux
  complexes, écriture manuscrite) feraient baisser l'exactitude.
- L'IBAN des scans est le champ le plus fragile (78 %) : la clé de contrôle l'envoie en révision
  quand il est mal lu.
- Un « $ » seul est lu comme USD : une facture canadienne sans « CA$ » ni « CAD » serait mal
  classée.
- Un document à la fois par travailleur ; le débit dépend du GPU (environ 16 s par facture ici).

## Licence

[MIT](LICENSE)
