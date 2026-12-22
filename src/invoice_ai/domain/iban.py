"""IBAN de clé juste.

`stdnum` calcule la clé en changeant chaque lettre en nombre, y compris dans la clé elle-même : un
IBAN mal lu « FRG6 8471 … » (pour « FR66 8471 … ») y passe une fois sur 97. Une clé d'IBAN est
toujours faite de deux chiffres (ISO 13616) : c'est exigé ici, et tout le code passe par ici.
"""

from __future__ import annotations

from stdnum import iban as std_iban
from stdnum.exceptions import InvalidFormat, ValidationError


def check_iban(value: str) -> None:
    """Lève `ValidationError` si le pays, la forme ou la clé de `value` est faux."""
    key = std_iban.validate(value)[2:4]
    if not (key.isascii() and key.isdigit()):
        raise InvalidFormat()


def is_iban(value: str) -> bool:
    try:
        check_iban(value)
    except ValidationError:
        return False
    return True
