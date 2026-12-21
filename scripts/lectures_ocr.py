"""Lit chaque scan du lot de plusieurs façons et garde tous les mots : la suite se rejoue sans OCR.

Usage : PYTHONPATH=src:. python lectures_ocr.py <graine> <n> <i>/<k> <sortie.json> [processus]
Lectures : p3 (actuelle), p4, p6, p11 (autres segmentations de la même image), brut (sans
débruitage), montage (mots douteux de p3 agrandis, un par ligne, une seule passe).
"""

import json
import os
import re
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

os.environ.setdefault("OMP_THREAD_LIMIT", "1")
sys.path.insert(0, str(Path.cwd()))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from invoice_ai.domain.document import OcrWord  # noqa: E402
from invoice_ai.ocr import loader, tesseract  # noqa: E402
from invoice_ai.ocr.preprocess import PreprocessOptions  # noqa: E402
from scripts import lot_grille as lot  # noqa: E402

DOUBT = 0.85
ROW, PAD = 64, 24


def read(image: Any, config: str) -> tuple[OcrWord, ...]:
    before = tesseract.TESSERACT_CONFIG
    tesseract.TESSERACT_CONFIG = config
    try:
        return tesseract.words_from_data(tesseract.run_tesseract(image))
    except Exception as error:  # un délai dépassé est un résultat de mesure
        print("échec", config, error, file=sys.stderr)
        return ()
    finally:
        tesseract.TESSERACT_CONFIG = before


def montage(image: Any, words: tuple[OcrWord, ...]) -> list[Any]:
    """Mots douteux qui portent un chiffre, recadrés, mis à la même hauteur, un par ligne."""
    doubtful = [
        i for i, w in enumerate(words) if w.confidence < DOUBT and re.search(r"\d", w.text)
    ]
    if not doubtful:
        return []
    crops = []
    for i in doubtful:
        box = words[i].bbox
        margin = max(3, box.height // 3)
        crop = image[
            max(0, box.top - margin) : box.top + box.height + margin,
            max(0, box.left - margin) : box.left + box.width + margin,
        ]
        width = max(1, round(crop.shape[1] * ROW / crop.shape[0]))
        crops.append(cv2.resize(crop, (width, ROW), interpolation=cv2.INTER_CUBIC))
    sheet = np.full(
        (PAD + (ROW + PAD) * len(crops), max(c.shape[1] for c in crops) + 2 * PAD), 255, np.uint8
    )
    for k, crop in enumerate(crops):
        top = PAD + k * (ROW + PAD)
        sheet[top : top + ROW, PAD : PAD + crop.shape[1]] = crop
    seen = read(sheet, "--oem 1 --psm 6")
    found: list[Any] = []
    for k, i in enumerate(doubtful):
        top = PAD + k * (ROW + PAD)
        inside = [w for w in seen if top - PAD / 2 <= w.bbox.top + w.bbox.height / 2 < top + ROW + PAD / 2]
        inside.sort(key=lambda w: w.bbox.left)
        found.append(
            [i, " ".join(w.text for w in inside), min((w.confidence for w in inside), default=0.0)]
        )
    return found


def flat(words: tuple[OcrWord, ...]) -> list[list[Any]]:
    return [
        [w.text, round(w.confidence, 3), w.bbox.left, w.bbox.top, w.bbox.width, w.bbox.height, w.line]
        for w in words
    ]


def one(args: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    folder, truth = args
    images: list[Any] = []
    original = loader.run_tesseract

    def keep(image: Any, settings: Any = None) -> Any:
        images.append(image)
        return original(image, settings)

    path = Path(folder) / truth["file"]
    times: dict[str, float] = {}

    def timed(name: str, action: Any) -> Any:
        start = time.perf_counter()
        try:
            return action()
        finally:
            times[name] = round(times.get(name, 0.0) + time.perf_counter() - start, 2)

    loader.run_tesseract = keep  # type: ignore[assignment]
    try:
        document = timed("p3", lambda: loader.load_document(path))
        prepared = list(images)
        raw = timed(
            "brut", lambda: loader.load_document(path, options=PreprocessOptions(denoise=False))
        )
    finally:
        loader.run_tesseract = original
    readings: dict[str, list[Any]] = {
        "p3": [flat(p.words) for p in document.pages],
        "brut": [flat(p.words) for p in raw.pages],
    }
    for name in ("p4", "p6", "p11"):
        config = f"--oem 1 --psm {name[1:]}"
        readings[name] = timed(name, lambda c=config: [flat(read(im, c)) for im in prepared])
    readings["montage"] = timed(
        "montage",
        lambda: [montage(im, p.words) for im, p in zip(prepared, document.pages, strict=True)],
    )
    return {
        "truth": truth,
        "raw": lot.oracle_raw(truth).model_dump(),
        "sizes": [[p.width, p.height] for p in document.pages],
        "kind": document.kind,
        "times": times,
        "readings": readings,
    }


def main() -> int:
    seed, n, out = int(sys.argv[1]), int(sys.argv[2]), Path(sys.argv[4])
    index, slices = (int(x) for x in sys.argv[3].split("/"))
    workers = int(sys.argv[5]) if len(sys.argv) > 5 else 4
    with tempfile.TemporaryDirectory() as tmp:
        scans = [t for t in lot.write_lot(seed, n, Path(tmp)) if t["scan"]]
        mine = [(tmp, t) for k, t in enumerate(scans) if k % slices == index - 1]
        with ProcessPoolExecutor(workers) as pool:
            rows = list(pool.map(one, mine))
    out.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    total: dict[str, float] = {}
    for r in rows:
        for k, v in r["times"].items():
            total[k] = total.get(k, 0.0) + v
    print(f"graine {seed} tranche {index}/{slices} : {len(rows)} scans ;", {
        k: round(v / len(rows), 1) for k, v in total.items()
    })
    return 0


if __name__ == "__main__":
    sys.exit(main())
