# invoice-ai

Plan et jalons : SPEC.md. Reprise : « reprends SPEC.md au jalon Jn ».

## Commandes (Git Bash, depuis la racine)
- Installer : `python -m venv .venv && .venv/Scripts/python -m pip install -e ".[dev]" && .venv/Scripts/python scripts/setup_tessdata.py`
- Vérifier (obligatoire avant commit, imposé par le Stop hook) : `.venv/Scripts/python scripts/check.py`
- Tests LLM (Ollama lancé, `qwen2.5:7b` tiré) : `.venv/Scripts/python -m pytest -m llm`
- Factures de test : `.venv/Scripts/invoice-ai synth --n 20 --out data/synth`
- Dans un worktree : pas de `.venv` local, utiliser le python du dépôt principal avec le même `scripts/check.py`
  (il met `src/` du worktree en tête de `PYTHONPATH`).

## Conventions
- Argent : `decimal.Decimal`, jamais `float`. Dates : `datetime.date`.
- Le LLM recopie les valeurs telles qu'écrites ; la normalisation (dates, montants) est faite par
  `invoice_ai.domain`, testée, et signale l'ambiguïté au lieu de deviner.
- Frontières vérifiées par import-linter (pyproject.toml) : `domain` n'importe aucune E/S ;
  le code de production n'importe jamais `invoice_ai.synth`.
- Tests sans Ollama dans `check.py` : utiliser l'extracteur factice ; les tests qui appellent Ollama
  portent `@pytest.mark.llm`.
- Données : uniquement des factures synthétiques (`data/` est ignoré par git). Dépôt public.

## Pièges
- Windows : forcer `PYTHONIOENCODING=utf-8` pour les sorties accentuées.
- Tesseract : binaire `C:/Program Files/Tesseract-OCR/tesseract.exe`, modèles dans `.tessdata/`.
