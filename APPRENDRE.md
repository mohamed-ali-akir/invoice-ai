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
