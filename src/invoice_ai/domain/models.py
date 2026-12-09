"""Schémas de facture.

Deux niveaux, volontairement séparés :
- `RawInvoice` : ce que le LLM renvoie, des chaînes **recopiées telles qu'écrites** sur le document
  (`"03/04/2026"`, `"1 234,56 €"`). C'est le schéma JSON imposé au modèle.
- `Invoice` : la facture normalisée (`date`, `Decimal`, codes ISO), produite par du code déterministe
  (`invoice_ai.domain.normalize`), jamais par le LLM.

Tous les champs sont optionnels : un champ manquant n'est pas une exception, c'est un problème
(`Issue`) signalé par les règles de validation.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Language = Literal["fr", "en"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RawParty(_Strict):
    name: str | None = Field(None, description="Company name as written")
    address: str | None = Field(None, description="Full address on one line")
    vat_id: str | None = Field(None, description="VAT number as written")
    iban: str | None = Field(None, description="IBAN as written")


class RawLineItem(_Strict):
    description: str | None = None
    quantity: str | None = None
    unit_price: str | None = None
    amount: str | None = None


class RawInvoice(_Strict):
    """Sortie brute du LLM : uniquement des chaînes recopiées du document.

    Les descriptions sont en anglais : elles sont envoyées au modèle avec le prompt.
    """

    language: Language | None = Field(None, description="Document language")
    invoice_number: str | None = None
    invoice_date: str | None = Field(None, description="Issue date, copied as written")
    due_date: str | None = Field(None, description="Due date, copied as written")
    currency: str | None = Field(None, description="Currency symbol or code as written")
    vendor: RawParty = Field(default_factory=RawParty, description="Seller issuing the invoice")
    customer: RawParty = Field(default_factory=RawParty, description="Buyer being billed")
    subtotal: str | None = Field(None, description="Amount before tax (subtotal)")
    tax_rate: str | None = Field(None, description="Tax rate as written")
    tax_amount: str | None = Field(None, description="Tax amount as written")
    total: str | None = Field(None, description="Total to pay, tax included, as written")
    purchase_order: str | None = Field(None, description="Purchase order number")
    line_items: list[RawLineItem] = Field(default_factory=list)


class Party(_Strict):
    name: str | None = None
    address: str | None = None
    vat_id: str | None = None
    iban: str | None = None


class LineItem(_Strict):
    description: str | None = None
    quantity: Decimal | None = None
    unit_price: Decimal | None = None
    amount: Decimal | None = None


class Invoice(_Strict):
    """Facture normalisée : types forts, montants en `Decimal`, devise en code ISO 4217."""

    language: Language | None = None
    invoice_number: str | None = None
    invoice_date: date | None = None
    due_date: date | None = None
    currency: str | None = None
    vendor: Party = Field(default_factory=Party)
    customer: Party = Field(default_factory=Party)
    subtotal: Decimal | None = None
    tax_rate: Decimal | None = None
    tax_amount: Decimal | None = None
    total: Decimal | None = None
    purchase_order: str | None = None
    line_items: list[LineItem] = Field(default_factory=list)


Severity = Literal["error", "warning", "info"]
"""`error` : donnée fausse ou manquante. `warning` : donnée incertaine. `info` : simple remarque.
Les deux premiers empêchent l'approbation automatique."""


class Issue(_Strict):
    code: str
    field: str | None
    """Chemin du champ concerné (`total`, `vendor.vat_id`, `line_items.2.amount`), ou None."""
    severity: Severity
    message: str


Status = Literal["approved", "needs_review", "failed"]

CORE_FIELDS = ("invoice_number", "invoice_date", "vendor.name", "currency", "total")
"""Champs principaux : une erreur silencieuse sur l'un d'eux est le pire défaut possible."""
