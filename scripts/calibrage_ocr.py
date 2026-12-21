"""Passe le vrai chargeur sur les scans d'un lot et garde chaque étape : la suite se rejoue sans OCR.

Usage : PYTHONPATH=src:. python calibrage_ocr.py <graine> <n> <sortie.json> [processus] [max]
"""

import json
import os
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

os.environ.setdefault("OMP_THREAD_LIMIT", "1")
sys.path.insert(0, str(Path.cwd()))

from invoice_ai.ocr import loader, reread  # noqa: E402
from scripts import lot_grille as lot  # noqa: E402


def flat(words: Any) -> list[list[Any]]:
    return [
        [w.text, round(w.confidence, 3), w.bbox.left, w.bbox.top, w.bbox.width, w.bbox.height, w.line]
        for w in words
    ]


def one(args: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    folder, truth = args
    steps: dict[str, list[Any]] = {"p3": [], "p11": [], "relu": [], "mots": []}
    merge, sheet = loader.merge, reread._rows

    def keep_merge(first: Any, second: Any) -> Any:
        steps["p3"].append(flat(first))
        steps["p11"].append(flat(second))
        return merge(first, second)

    def keep_rows(words: Any, count: int) -> list[str]:
        texts = sheet(words, count)
        steps["relu"].append(texts)
        return texts

    loader.merge, reread._rows = keep_merge, keep_rows
    start = time.perf_counter()
    try:
        document = loader.load_document(Path(folder) / truth["file"])
    finally:
        loader.merge, reread._rows = merge, sheet
    steps["mots"] = [flat(p.words) for p in document.pages]
    return {
        "truth": truth,
        "raw": lot.oracle_raw(truth).model_dump(),
        "sizes": [[p.width, p.height] for p in document.pages],
        "temps": round(time.perf_counter() - start, 2),
        "readings": steps,
    }


def main() -> int:
    seed, n, out = int(sys.argv[1]), int(sys.argv[2]), Path(sys.argv[3])
    workers = int(sys.argv[4]) if len(sys.argv) > 4 else 4
    most = int(sys.argv[5]) if len(sys.argv) > 5 else None
    with tempfile.TemporaryDirectory() as tmp:
        scans = [t for t in lot.write_lot(seed, n, Path(tmp)) if t["scan"]][:most]
        with ProcessPoolExecutor(workers) as pool:
            rows = list(pool.map(one, [(tmp, t) for t in scans]))
    out.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    print(f"graine {seed} : {len(rows)} scans, {sum(r['temps'] for r in rows) / len(rows):.1f} s par scan")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
