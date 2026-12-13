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

Language = Literal["fr", "en", "de", "es", "it", "nl"]
DocumentType = Literal["invoice", "credit_note", "prepayment", "prepayment_credit", "other"]
"""Facture, avoir (montants à déduire), facture d'acompte, avoir d'acompte, autre document
(pro forma, devis, bon de commande) qui n'est pas une facture."""
OperationCategory = Literal["goods", "services", "mixed"]
"""Catégorie de l'opération (mention de la réforme de la facturation électronique)."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RawParty(_Strict):
    name: str | None = Field(None, description="Company name as written")
    address: str | None = Field(None, description="Full address on one line")
    vat_id: str | None = Field(None, description="VAT number as written")
    iban: str | None = Field(None, description="IBAN as written")
    siren: str | None = Field(None, description="French SIREN (9 digits) as written")
    siret: str | None = Field(None, description="French SIRET (14 digits) as written")
    rcs: str | None = Field(
        None, description="Trade register mention, e.g. 'RCS Paris 404 833 048'"
    )


class RawVatLine(_Strict):
    base: str | None = Field(None, description="Taxable base for this VAT rate")
    rate: str | None = Field(None, description="VAT rate as written")
    amount: str | None = Field(None, description="VAT amount for this rate")


class RawLineItem(_Strict):
    description: str | None = None
    quantity: str | None = None
    unit_price: str | None = None
    discount: str | None = Field(None, description="Line discount as written (amount or %)")
    charge: str | None = Field(None, description="Line charge as written (eco-participation)")
    amount: str | None = None


class RawInvoice(_Strict):
    """Sortie brute du LLM : uniquement des chaînes recopiées du document.

    Les descriptions sont en anglais : elles sont envoyées au modèle avec le prompt.
    """

    language: Language | None = Field(None, description="Document language")
    document_type: str | None = Field(
        None, description="Document title as written: invoice, credit note (avoir), deposit"
    )
    invoice_number: str | None = None
    refers_to: str | None = Field(
        None,
        description="Number of the invoice a credit note, corrected invoice or final invoice "
        "refers to",
    )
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
    vat_breakdown: list[RawVatLine] = Field(
        default_factory=list, description="One entry per VAT rate (base, rate, amount)"
    )
    discount: str | None = Field(None, description="Global discount on the whole invoice")
    discount_reason: str | None = Field(None, description="Label of the global discount")
    charges: str | None = Field(None, description="Document-level charges (frais, port)")
    prepaid: str | None = Field(None, description="Deposits already paid (acomptes)")
    amount_due: str | None = Field(None, description="Net amount to pay (net à payer)")
    late_penalty: str | None = Field(None, description="Late payment penalty mention")
    early_payment_discount: str | None = Field(
        None, description="Early payment discount (escompte)"
    )
    recovery_fee: str | None = Field(
        None, description="Fixed recovery fee amount (indemnité forfaitaire, usually 40 €)"
    )
    delivery_address: str | None = Field(None, description="Delivery address if different")
    operation_category: str | None = Field(
        None, description="Category of operation: goods, services or both"
    )
    vat_on_debits: str | None = Field(
        None, description="Mention of the option to pay VAT on debits, as written"
    )
    disbursements: str | None = Field(
        None, description="Disbursements (débours) re-invoiced outside VAT, as written"
    )
    retention: str | None = Field(
        None, description="Retention / holdback (retenue de garantie) withheld, as written"
    )
    reverse_charge: str | None = Field(
        None, description="Reverse charge mention (autoliquidation, art. 283 CGI), as written"
    )


class Party(_Strict):
    name: str | None = None
    address: str | None = None
    vat_id: str | None = None
    iban: str | None = None
    siren: str | None = None
    siret: str | None = None
    rcs: str | None = None


class VatLine(_Strict):
    """Une ligne de la ventilation de TVA : base, taux et montant pour un taux."""

    base: Decimal | None = None
    rate: Decimal | None = None
    amount: Decimal | None = None


class LineItem(_Strict):
    description: str | None = None
    quantity: Decimal | None = None
    unit_price: Decimal | None = None
    discount: Decimal | None = None
    """Remise de la ligne, en montant : quantité × prix − remise + frais = montant."""
    charge: Decimal | None = None
    """Frais de la ligne (éco-participation, BG-28 en XML)."""
    amount: Decimal | None = None


class Invoice(_Strict):
    """Facture normalisée : types forts, montants en `Decimal`, devise en code ISO 4217."""

    language: Language | None = None
    document_type: DocumentType | None = None
    invoice_number: str | None = None
    refers_to: str | None = None
    """Facture d'origine d'un avoir ou d'une facture de solde (BT-25)."""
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
    vat_breakdown: list[VatLine] = Field(default_factory=list)
    discount: Decimal | None = None
    """Remise globale : somme des lignes − remise + frais = total HT."""
    discount_reason: str | None = None
    """Motif de la remise globale (BT-97) : « Acompte versé » n'est pas une remise."""
    charges: Decimal | None = None
    """Frais au niveau du document (port, emballage), hors lignes."""
    prepaid: Decimal | None = None
    """Acomptes déjà versés : TTC − acomptes = net à payer."""
    amount_due: Decimal | None = None
    late_penalty: str | None = None
    early_payment_discount: str | None = None
    recovery_fee: Decimal | None = None
    delivery_address: str | None = None
    operation_category: OperationCategory | None = None
    vat_on_debits: bool | None = None
    reverse_charge: bool | None = None
    """Autoliquidation : la TVA est due par l'acheteur, pas facturée par le vendeur."""
    disbursements: Decimal | None = None
    """Débours refacturés hors TVA : HT + TVA + débours = TTC."""
    retention: Decimal | None = None
    """Retenue de garantie (BTP) : retranchée du net à payer, toujours due au fournisseur."""

    @property
    def is_credit_note(self) -> bool:
        return self.document_type in ("credit_note", "prepayment_credit")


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
