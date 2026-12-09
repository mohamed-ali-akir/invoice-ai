#!/usr/bin/env bash
# Stop hook : empêche de finir un tour tant que la vérification échoue (seulement s'il y a des changements).
# Si le tour a déjà été relancé par ce hook (stop_hook_active), on laisse finir pour éviter une boucle
# sans fin, mais l'échec reste affiché.
cd "$(dirname "$0")/../.." || exit 0
payload="$(cat)"
if git rev-parse --git-dir >/dev/null 2>&1 && [ -z "$(git status --porcelain)" ]; then
  exit 0
fi
out="$(.venv/Scripts/python scripts/check.py 2>&1)"
if [ $? -ne 0 ]; then
  echo "$out" | tail -60 >&2
  case "$payload" in
    *'"stop_hook_active":true'*|*'"stop_hook_active": true'*) exit 0 ;;
  esac
  exit 2
fi
exit 0
