from invoice_ai.domain.models import RawInvoice, RawParty
from invoice_ai.domain.patterns import fill_missing_ids

FOOTER = "Total TTC 120,00 €\nN° TVA : FR76753645563 | IBAN : FR15 0961 7733 6717 1968 1950 112"


def test_missing_ids_are_taken_from_labelled_text() -> None:
    raw, issues = fill_missing_ids(RawInvoice(vendor=RawParty(name="X")), FOOTER)
    assert raw.vendor.iban == "FR1509617733671719681950112"
    assert raw.vendor.vat_id == "FR76753645563"
    assert {(i.code, i.field, i.severity) for i in issues} == {
        ("filled_from_text", "vendor.iban", "info"),
        ("filled_from_text", "vendor.vat_id", "info"),
    }


def test_extracted_ids_are_kept() -> None:
    raw = RawInvoice(vendor=RawParty(iban="DE89370400440532013000", vat_id="FR40303265045"))
    filled, issues = fill_missing_ids(raw, FOOTER)
    assert filled == raw and issues == []


def test_vat_rate_line_is_not_a_vat_number() -> None:
    raw, issues = fill_missing_ids(RawInvoice(), "VAT 20 % 1915.74 GBP\nTVA 5,5 % 115,75 €")
    assert raw.vendor.vat_id is None and issues == []


def test_english_footer() -> None:
    text = "VAT No: GB557616907 | IBAN: GB82DZUS38547862473314"
    raw, _ = fill_missing_ids(RawInvoice(), text)
    assert (raw.vendor.vat_id, raw.vendor.iban) == ("GB557616907", "GB82DZUS38547862473314")


def filled(text: str) -> RawParty:
    raw, _ = fill_missing_ids(RawInvoice(vendor=RawParty(name="Durand SAS")), text)
    return raw.vendor


def test_iban_stops_at_end_of_line() -> None:
    text = "IBAN : FR14 2004 1010 0505 0001 3M02 606\nBIC PSSTFRPPXXX\nTotal 180,00"
    assert filled(text).iban == "FR1420041010050500013M02606"


def test_iban_followed_by_bic_on_same_line() -> None:
    iban = filled("IBAN FR1420041010050500013M02606 BIC PSSTFRPP").iban
    assert iban == "FR1420041010050500013M02606"


def test_customer_vat_is_not_taken_for_the_vendor() -> None:
    text = "Client : Martin SA\nN° TVA client : FR83404833048\nMerci de votre confiance"
    assert filled(text).vat_id is None


def test_vendor_vat_after_customer_vat_is_found() -> None:
    text = "TVA client : FR83404833048\nDurand SAS - TVA intracom : FR40303265045"
    assert filled(text).vat_id == "FR40303265045"


def test_vat_label_does_not_swallow_next_line() -> None:
    assert filled("N° TVA :\nSIRET 123 456 789 00012").vat_id is None
