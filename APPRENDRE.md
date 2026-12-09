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
