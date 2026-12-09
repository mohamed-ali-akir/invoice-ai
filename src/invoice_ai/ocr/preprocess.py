"""Prétraitement d'image avant Tesseract : fonctions pures sur tableaux numpy (uint8, niveaux de gris).

Convention d'angle : celle de PIL et d'OpenCV, en degrés, positif = sens antihoraire à l'écran.
`estimate_skew` renvoie l'angle dont le contenu est tourné ; `rotate(image, -angle)` le redresse.

Choix mesurés avec `scripts/measure_ocr.py --compare` sur 75 scans synthétiques (seeds 7 et 21),
champs retrouvés sur 245 (numéro, total, n° TVA, IBAN) :
- rien : 234 ; redressement : 240 ; redressement + débruitage NL-means : 243 (gardés) ;
- agrandissement à 300 DPI : 240 avec redressement, sans gain et plus lent (retiré) ;
- filtre médian 3×3 : perd des IBAN (retiré) ;
- binarisation Otsu ou adaptative : perd des totaux et des IBAN, l'adaptative fait chuter la
  confiance moyenne de 0,92 à 0,74 (retirées : Tesseract binarise mieux lui-même sur du gris).
"""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np
import numpy.typing as npt
from PIL import Image

Gray = npt.NDArray[np.uint8]


@dataclass(frozen=True)
class PreprocessOptions:
    deskew: bool = True
    denoise: bool = True


def to_gray(image: Image.Image) -> Gray:
    return np.asarray(image.convert("L"), dtype=np.uint8)


def rotate(image: Gray, angle: float) -> Gray:
    """Tourne autour du centre, taille conservée, bords remplis en blanc."""
    height, width = image.shape
    matrix = cv2.getRotationMatrix2D((width / 2, height / 2), angle, 1.0)
    rotated = cv2.warpAffine(
        image,
        matrix,
        (width, height),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=255,
    )
    return np.asarray(rotated, dtype=np.uint8)


def _profile_score(ink: Gray, angle: float) -> float:
    height, width = ink.shape
    matrix = cv2.getRotationMatrix2D((width / 2, height / 2), angle, 1.0)
    rotated = cv2.warpAffine(ink, matrix, (width, height), flags=cv2.INTER_NEAREST, borderValue=0)
    rows = rotated.sum(axis=1, dtype=np.float64)
    return float(np.sum(np.diff(rows) ** 2))


def estimate_skew(image: Gray, max_angle: float = 5.0) -> float:
    """Angle du texte par profil de projection : les lignes redressées donnent des pics nets.

    Recherche grossière (pas de 0,5°) puis fine (0,05°) sur une image réduite à ~1000 px de large.
    """
    height, width = image.shape
    scale = min(1.0, 1000 / width)
    size = (round(width * scale), round(height * scale))
    small = cv2.resize(image, size, interpolation=cv2.INTER_AREA) if scale < 1.0 else image
    _, binary = cv2.threshold(small, 0, 1, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    ink: Gray = np.asarray(binary, dtype=np.uint8)

    def best(candidates: npt.NDArray[np.float64]) -> float:
        scores = [_profile_score(ink, -float(c)) for c in candidates]
        return float(candidates[int(np.argmax(scores))])

    coarse = best(np.arange(-max_angle, max_angle + 1e-9, 0.5))
    return best(np.arange(coarse - 0.5, coarse + 0.5 + 1e-9, 0.05))


def deskew(image: Gray, max_angle: float = 5.0) -> tuple[Gray, float]:
    """Image redressée et angle corrigé (0 si l'écart est sous 0,1°)."""
    angle = estimate_skew(image, max_angle)
    if abs(angle) < 0.1:
        return image, 0.0
    return rotate(image, -angle), angle


def denoise(image: Gray) -> Gray:
    """Débruitage par moyennes non locales : efface le grain sans empâter les traits."""
    cleaned = cv2.fastNlMeansDenoising(image, None, h=15)
    return np.asarray(cleaned, dtype=np.uint8)


@dataclass(frozen=True)
class Prepared:
    """`display` : image redressée (repère des boîtes, pour l'affichage) ;
    `ocr` : même géométrie, débruitée, envoyée à Tesseract."""

    display: Gray
    ocr: Gray
    skew: float


def prepare(image: Image.Image, options: PreprocessOptions) -> Prepared:
    gray = to_gray(image)
    skew = 0.0
    if options.deskew:
        gray, skew = deskew(gray)
    work = denoise(gray) if options.denoise else gray
    return Prepared(display=gray, ocr=work, skew=skew)
