"""Garde-fous sur le dépôt lui-même."""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ALLOWED_CONTROL = {"\n", "\t"}


def is_invisible_control(ch: str) -> bool:
    code = ord(ch)
    return (code < 32 or 127 <= code < 160) and ch not in ALLOWED_CONTROL


def test_no_invisible_control_characters_in_code() -> None:
    """Un `\b` ou un `\x90` mal échappé dans un script de génération devient un caractère
    invisible (arrivé en J4 et J6) : une regex ou un octet de test change de sens sans erreur.
    Les fins de ligne Windows (`\r`) sont refusées aussi : le dépôt est en LF."""
    offenders = []
    for folder in ("src", "tests", "scripts"):
        for path in (ROOT / folder).rglob("*.py"):
            text = path.read_bytes().decode("utf-8")
            for number, line in enumerate(text.split("\n"), 1):
                if any(is_invisible_control(ch) for ch in line):
                    offenders.append(f"{path.relative_to(ROOT)}:{number}")
    assert offenders == []
