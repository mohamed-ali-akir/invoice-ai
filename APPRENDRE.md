# Apprendre avec invoice-ai

Une section par jalon : les choix techniques importants, un exercice à coder toi-même (avec le
test qui le valide), et des questions d'entretien.

---

## J1 — Socle, outillage, factures synthétiques

### Choix techniques

1. **Des factures synthétiques avec vérité terrain plutôt que de vraies factures.**
   Pour mesurer un système d'extraction, il faut savoir ce qu'il *aurait dû* extraire. Le
   générateur (`src/invoice_ai/synth/`) écrit, pour chaque document, un `.truth.json` avec les
   valeurs imprimées et les anomalies plantées (total faux, TVA invalide, date ambiguë…).
   Écarté : annoter à la main des factures réelles (lent, données personnelles, impossible à
   publier sur un dépôt public). Limite à connaître : un jeu synthétique est plus « propre » que
   la réalité ; un vrai projet complète avec un petit jeu réel annoté.
2. **Simuler un scan au lieu de scanner.** `synth/degrade.py` rastérise le PDF puis applique
   rotation, baisse de contraste, bruit gaussien, flou et compression JPEG, avec une `severity`
   de 0 à 1. On obtient des scans de difficulté contrôlée, et on peut mesurer la précision de
   l'OCR selon la sévérité.
3. **Frontières d'architecture vérifiées par un outil, pas par une consigne.** `import-linter`
   (dans `pyproject.toml`) refuse qu'un module du domaine importe `httpx`, `cv2` ou `sqlite3`, et
   que le code de production importe le générateur. Écarté : une phrase dans un README, que
   personne (ni humain ni agent) ne vérifie.

### Exercice

Ajoute une anomalie `negative_quantity` au générateur : une ligne avec une quantité négative
(le montant de la ligne reste `quantité × prix`, donc négatif lui aussi), dans `plant()` de
`src/invoice_ai/synth/model.py`, et ajoute-la à `ANOMALIES`.

Test qui la valide (à ajouter dans `tests/test_synth.py`) :

```python
def test_negative_quantity_is_planted(tmp_path: Path) -> None:
    import random
    from invoice_ai.synth.model import build_invoice, make_vendor_pool

    rng = random.Random(1)
    inv = build_invoice(1, rng, make_vendor_pool(rng), [], REF, ["negative_quantity"])
    assert inv.anomalies == ["negative_quantity"]
    assert any(line.quantity < 0 for line in inv.lines)
```

### Questions d'entretien

- Comment évaluer un système d'extraction de documents si tu n'as pas de données annotées ?
  Quelles sont les limites d'un jeu de données synthétique ?
- Pourquoi garder l'argent en `Decimal` plutôt qu'en `float` ? Donne un exemple où `float` donne
  un total faux.

---

## J2 — Domaine : schéma, normalisation, règles, décision

### Choix techniques

1. **Deux schémas : `RawInvoice` (chaînes recopiées) et `Invoice` (types forts).**
   Le LLM ne convertit rien : il recopie `"03/04/2026"` et `"1 234,56 €"`. La conversion est faite
   par `domain/normalize.py`, du code déterministe et testé. Raison : un modèle de 7 milliards de
   paramètres se trompe souvent sur une conversion (virgule décimale, ordre jour/mois) **sans le
   dire**. Le code, lui, sait reconnaître une ambiguïté et la signaler. Écarté : demander
   directement au LLM un `date` ISO et un nombre (plus simple, mais erreurs silencieuses).
2. **Une erreur de validation est une donnée, pas une exception.** Chaque règle renvoie une liste
   d'`Issue` (code, champ, gravité, message). On peut tout afficher au réviseur d'un coup, compter
   les problèmes par code, et mesurer les règles. Écarté : `raise ValidationError` à la première
   erreur (on perd les suivantes, et une facture invalide n'est pas un bug du programme).
3. **Trois gravités, une politique prudente.** `error` (faux ou manquant), `warning` (incertain),
   `info` (remarque). Les deux premières envoient en révision. Le coût d'une révision inutile est
   de quelques secondes d'un humain ; le coût d'une facture fausse payée est bien plus grand.
4. **Sommes de contrôle avec `python-stdnum`.** Le n° de TVA FR a une clé (`(12 + 3 × (SIREN mod 97))
   mod 97`), l'IBAN un modulo 97 sur l'IBAN réarrangé. Une erreur d'OCR sur un chiffre casse la clé :
   c'est un détecteur d'erreurs de lecture gratuit.

### Exercice

Ajoute une règle `iban_country_matches_vat` dans `src/invoice_ai/domain/rules.py` : si le n° de TVA
et l'IBAN du fournisseur sont présents et que leurs deux premières lettres (pays) diffèrent,
lever un `warning` de code `country_mismatch` sur `vendor.iban`. Ajoute-la à `RULES`.

```python
def test_country_mismatch_is_a_warning() -> None:
    inv = good_invoice(vendor=Party(name="X", vat_id="FR40303265045",
                                    iban="DE89370400440532013000"))
    issues = validate(inv, CTX)
    assert ("country_mismatch", "vendor.iban") in codes(issues)
    assert validate(good_invoice(), CTX) == []
```

(à mettre dans `tests/test_rules.py`)

### Questions d'entretien

- Pourquoi ne pas faire confiance au LLM pour convertir une date ou un montant ? Donne un exemple
  d'entrée où la conversion est ambiguë et explique comment ton système la traite.
- Ton système approuve automatiquement certaines factures. Quelle métrique surveilles-tu pour être
  sûr qu'il n'approuve pas de factures fausses, et comment la mesures-tu sans données réelles ?

---

## J3 — OCR : PDF, prétraitement, Tesseract avec confiance par mot

### Choix techniques

1. **Lire la couche texte d'un PDF numérique au lieu de faire de l'OCR.** Un PDF produit par un
   logiciel contient déjà le texte et la position de chaque caractère (`ocr/pdf.py`, pypdfium2).
   C'est exact, instantané, et la confiance vaut 1. On ne passe par Tesseract que pour les scans
   (`has_text_layer` regarde s'il y a au moins quelques caractères dans la page).
2. **`image_to_data` plutôt que `image_to_string`.** On obtient chaque mot avec sa boîte et sa
   confiance (0 à 100, ramenée à 0..1). La confiance sert à décider si un humain doit regarder, les
   boîtes à surligner le champ sur l'image. Une règle de lint (`banned-api` dans pyproject.toml)
   interdit `image_to_string`.
3. **Mesurer chaque étape de prétraitement au lieu d'empiler les recettes.** Mesuré sur 75 scans
   (245 champs à retrouver) : sans rien 234 ; redressement 240 ; redressement + débruitage 243
   (retenu) ; binarisation Otsu ou adaptative : **pire** (perte de totaux et d'IBAN, confiance qui
   chute). La binarisation, conseillée partout, abîme ici les caractères fins d'un scan bruité :
   Tesseract 4+ (LSTM) binarise déjà lui-même.
4. **Corriger une confusion OCR connue, et seulement elle.** Tesseract lisait « O » au lieu de « 0 »
   après une lettre (`FACO3475`, `FRO6…`) : 6 numéros sur 14 seulement retrouvés. `fix_o_zero`
   remplace « O » par « 0 » entre une majuscule ou un chiffre et un chiffre. Limite assumée : un
   vrai « O » suivi d'un chiffre serait changé ; les sommes de contrôle (TVA, IBAN) en aval et
   l'ancrage exact servent de garde-fou.

### Exercice

Écris `estimate_dpi(image_width_px: int, page_width_mm: float = 210) -> int` dans
`src/invoice_ai/ocr/preprocess.py` (A4 = 210 mm de large, 1 pouce = 25,4 mm), puis utilise-la pour
avertir quand un scan est sous 150 DPI (Tesseract lit mal en dessous).

```python
def test_estimate_dpi() -> None:
    from invoice_ai.ocr.preprocess import estimate_dpi
    assert estimate_dpi(2480) == 300
    assert estimate_dpi(1240) == 150
```

### Questions d'entretien

- Quelles étapes de prétraitement appliques-tu à un scan avant l'OCR, et comment sais-tu si une
  étape aide vraiment ?
- Pourquoi un PDF peut-il ne pas avoir besoin d'OCR, et comment le détectes-tu ?

---

## J4 — Extraction structurée par LLM, ancrage et confiance

### Choix techniques

1. **Sortie contrainte par grammaire (`format` = schéma JSON dans Ollama).** Le modèle ne peut
   produire qu'un JSON conforme : bonnes clés, bons types. C'est plus fort qu'un prompt « réponds
   en JSON ». **Piège mesuré dans ce projet** : sans `required` dans le schéma, la grammaire autorise
   le modèle à *omettre* une clé, et qwen2.5:7b omettait le numéro et la date sur 3 factures sur 3.
   En rendant toutes les clés obligatoires mais nullables (`ollama_schema()`), on est passé à 4 sur 4
   exactes. Deuxième piège : Ollama impose le schéma sans le montrer au modèle ; on le joint donc au
   prompt pour qu'il voie les descriptions des champs.
2. **Valider quand même avec Pydantic, et relancer avec l'erreur.** La grammaire garantit la forme,
   pas tout (un JSON coupé par la limite de tokens, une valeur hors énumération). `LlmExtractor`
   renvoie l'erreur de validation au modèle et redemande, au plus 2 fois. Écarté : réessayer à
   l'aveugle (même cause, même effet).
3. **La confiance ne vient pas du LLM.** Lui demander « ta confiance de 0 à 1 » donne des nombres
   mal calibrés. On mesure plutôt : la valeur figure-t-elle *exactement* dans le texte OCR
   (`domain/grounding.py`), et avec quelle confiance l'OCR a-t-il lu ces mots ? Confiance d'un champ
   = ancrage × confiance OCR, ramenée à 0 si une règle le met en erreur. Les tests ont montré qu'un
   ancrage flou laissait passer `FAC-00043` pour `FAC-00042` : identifiants et montants exigent
   désormais une correspondance exacte, seuls les noms tolèrent une petite différence.

### Exercice

Ajoute au prompt (`SYSTEM_PROMPT` dans `src/invoice_ai/extraction/extractor.py`) un exemple
complet (« few-shot ») : un court texte de facture et le JSON attendu. Puis mesure avec
`invoice-ai eval` si l'exactitude des champs principaux change. Test à ajouter dans
`tests/test_extraction.py` :

```python
def test_prompt_contains_one_worked_example() -> None:
    from invoice_ai.extraction.extractor import SYSTEM_PROMPT
    assert "Example" in SYSTEM_PROMPT
    start = SYSTEM_PROMPT.index("{")
    example = json.loads(SYSTEM_PROMPT[start : SYSTEM_PROMPT.rindex("}") + 1])
    RawInvoice.model_validate(example)
```

### Questions d'entretien

- Quelle différence entre demander du JSON dans le prompt, le « JSON mode » et une sortie
  contrainte par schéma ? Qu'est-ce que chacune garantit, et ne garantit pas ?
- Comment détectes-tu qu'un LLM a inventé une valeur (hallucination) dans une tâche d'extraction ?

## J5 — Pipeline, stockage, file de traitement, banc d'évaluation

### Choix techniques

1. **La file de traitement est une table SQLite.** Un document a un `status` (`queued`,
   `processing`, `needs_review`, `approved`, `failed`). Un travailleur réclame le plus ancien
   document en une seule requête `UPDATE … WHERE id = (SELECT …) RETURNING *` : deux travailleurs ne
   peuvent pas prendre le même. Écarté : Redis + Celery, un service de plus pour quelques centaines
   de factures par jour. Un document resté `processing` après un arrêt brutal repart en file au
   démarrage, sauf s'il a déjà épuisé ses 3 tentatives (il est probablement la cause de l'arrêt).
2. **Le contrôle des doublons est refait au moment d'écrire, dans une transaction
   `BEGIN IMMEDIATE`.** Le contrôle fait pendant le traitement ne suffit pas : deux travailleurs qui
   traitent en même temps deux copies de la même facture la voient chacun « inédite » et
   l'approuveraient deux fois (double paiement). `BEGIN IMMEDIATE` prend le verrou d'écriture
   avant de relire : le second voit le premier et passe en révision.
3. **Le banc d'évaluation mesure d'abord les erreurs silencieuses.** Une facture approuvée
   automatiquement avec un champ principal faux ou une anomalie non vue est le seul échec qui coûte
   de l'argent ; une révision de trop ne coûte qu'une minute. Le rapport donne aussi le rappel des
   anomalies, l'exactitude par champ et le taux de révision des factures propres. Un document en
   échec compte tous ses champs comme faux : sinon un modèle qui échoue souvent paraîtrait meilleur.

### Exercice

Ajoute à `Report.summary()` (`src/invoice_ai/evaluation.py`) le temps médian d'extraction par
type de document (`pdf`, `scan`), lu dans `Case.timings["extract"]`, et affiche-le dans
`markdown()`. Test à ajouter dans `tests/test_evaluation.py` :

```python
def test_median_extraction_time_per_kind(tmp_path: Path) -> None:
    generate(4, tmp_path, seed=9, scan_ratio=0.0, anomaly_ratio=0.0, ref_date=REF)
    summary = evaluate(tmp_path, loader=text_layer, extractor=OracleExtractor()).summary()
    assert set(summary["median_extract_seconds"]) == {"pdf"}
    assert summary["median_extract_seconds"]["pdf"] >= 0
```

### Questions d'entretien

- Deux travailleurs traitent en parallèle deux exemplaires de la même facture. Comment
  garantis-tu qu'un seul est approuvé ? Pourquoi un contrôle avant traitement ne suffit-il pas ?
- Quelle métrique optimises-tu en priorité pour un système qui approuve des factures à payer, et
  quel compromis acceptes-tu en échange ?

## J6 — API, travailleur en arrière-plan, page de révision humaine

### Choix techniques

1. **La correction humaine est revalidée.** Après correction, les règles sont rejouées sur la
   facture corrigée : les problèmes affichés et la confiance par champ sont recalculés (un champ
   corrigé vaut 1, un champ encore en erreur vaut 0). Approuver alors qu'une erreur subsiste est
   possible, mais exige une raison, gardée au journal (`approved_with_override`). Écarté : laisser
   tout approuver sans contrôle (une faute de frappe du réviseur passerait en paiement).
2. **Le dépôt de fichiers vérifie le contenu, pas seulement l'extension.** Les premiers octets
   doivent être ceux d'un PDF, PNG, JPEG ou TIFF, et la taille est plafonnée à 25 Mo, lue par
   morceaux pour ne jamais charger un fichier énorme en mémoire.
3. **Le travailleur ne meurt pas.** Toute erreur pendant le traitement ou l'enregistrement marque
   le document `failed` avec le message, et le travailleur passe au suivant. Sans cela, un seul PDF
   corrompu arrêterait toute la file sans bruit.

### Exercice

Ajoute un bouton « Rejeter » sur la page de détail (statut `rejected`, raison obligatoire), pour
une facture qui n'aurait jamais dû arriver (spam, devis). Test à ajouter dans `tests/test_api.py` :

```python
def test_reject_needs_a_reason(
    app_parts: tuple[TestClient, Worker], invoice: tuple[SynthInvoice, Path]
) -> None:
    client, worker = app_parts
    doc_id = processed(client, worker, invoice[1])
    url = f"/api/documents/{doc_id}/reject"
    assert client.post(url, json={"reviewer": "bob", "reason": ""}).status_code == 422
    assert client.post(url, json={"reviewer": "bob", "reason": "devis"}).json()["status"] == "rejected"
```

### Questions d'entretien

- Comment conçois-tu l'interface de révision pour qu'un humain traite une facture signalée en
  moins d'une minute ? Que lui montres-tu, et dans quel ordre ?
- Pourquoi enregistrer chaque correction champ par champ ? Que peux-tu en faire ensuite ?

## J7 — Vitrine : README, CI, dépôt public

### Choix techniques

1. **La CI lance exactement la commande locale** (`python scripts/check.py`) sur Ubuntu avec le
   Tesseract du système. Une seule définition de « vert », donc pas d'écart entre le poste et la CI.
   Les tests n'appellent pas Ollama (extracteur oracle) : la CI reste rapide et sans GPU.
2. **Le README n'affirme que ce qui a été mesuré** : les chiffres viennent du rapport du banc, la
   commande de génération du banc a été rejouée et donne des vérités identiques.

### Exercice

Ajoute à la CI un job qui génère 4 factures (`invoice-ai synth --n 4 --scan-ratio 0`) puis lance
`invoice-ai validate` sur le dossier et échoue si une facture propre est signalée. Le test est
le job lui-même : il doit être vert sur `main`.

### Questions d'entretien

- Comment testes-tu en CI un système qui dépend d'un LLM local que la CI ne peut pas faire tourner ?
- Qu'as-tu vérifié avant de rendre ce dépôt public ?

## Phase 3 — Correctifs après le brainstorm (comptes, double approbation, robustesse)

### Choix techniques

1. **Migrations par `PRAGMA user_version`**, appliquées une par une sous `BEGIN IMMEDIATE` sur une
   connexion en mode autocommit. `executescript` aurait validé à mi-chemin : deux processus qui
   démarrent ensemble auraient pu appliquer deux fois la même migration. Écarté : Alembic, trop
   lourd pour une base SQLite embarquée sans ORM.
2. **Double approbation décidée dans la transaction** qui écrit le statut. Les approbations sont
   lues sous verrou d'écriture, et toute correction les efface : on ne peut pas approuver, changer
   l'IBAN, puis laisser l'autre approuver une valeur qu'il n'a pas vue. Écarté : un contrôle dans
   la route HTTP, que deux requêtes simultanées contournaient.
3. **Révocation par numéro de version de session** stocké avec le compte et signé dans le cookie.
   Changer le mot de passe, le rôle, désactiver ou se déconnecter incrémente le numéro : tous les
   jetons existants tombent sans table de sessions. Écarté : une liste noire de jetons.

### Exercice

Ajoute une commande `invoice-ai user sessions-end NOM` qui appelle `Store.end_sessions`. Le test
(dans `tests/test_cli.py`) se connecte avec le client de test, lance la commande, puis vérifie que
`GET /api/documents` renvoie 401 avec le même cookie.

### Questions d'entretien

- Pourquoi une approbation donnée avant une correction doit-elle être effacée ?
- Comment révoques-tu une session signée sans stocker les sessions côté serveur ?
