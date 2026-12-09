# Évaluation 2026-12-09-2200 : data\synth-eval avec qwen2.5:7b

| Métrique | Valeur | Objectif |
|---|---|---|
| Documents | 40 | |
| Erreurs silencieuses | 1 | 0 |
| Rappel des anomalies plantées | 92% | ≥ 95 % |
| Exactitude des champs principaux | 100% | ≥ 90 % |
| Approuvées automatiquement | 18 | |
| Factures propres envoyées en révision | 39% | suivi |
| Échecs | 0 | |

## Exactitude par champ

| Champ | PDF | Scan | Total |
|---|---|---|---|
| invoice_number | 100% | 95% | 98% |
| invoice_date | 100% | 100% | 100% |
| vendor.name | 100% | 100% | 100% |
| currency | 100% | 100% | 100% |
| total | 100% | 100% | 100% |
| due_date | 100% | 100% | 100% |
| subtotal | 95% | 84% | 90% |
| tax_amount | 100% | 84% | 92% |
| vendor.vat_id | 76% | 89% | 82% |
| vendor.iban | 48% | 63% | 55% |
| purchase_order | 100% | 100% | 100% |
| customer.name | 100% | 95% | 98% |

## Anomalies plantées

| Anomalie | Signalées |
|---|---|
| ambiguous_date | 1/1 |
| due_before_issue | 2/2 |
| duplicate | 1/1 |
| invalid_iban | 0/1 |
| line_sum_mismatch | 2/2 |
| missing_invoice_number | 3/3 |
| total_mismatch | 2/2 |

## Raisons de révision des factures propres

- `not_grounded` : 5
- `total_mismatch` : 4
- `low_ocr_confidence` : 4
- `tax_rate_mismatch` : 2
- `unparseable_amount` : 2
- `invalid_iban` : 1
- `invalid_vat` : 1
- `line_sum_mismatch` : 1

## Temps par facture (s)

| Étape | Kind | Médiane | Max |
|---|---|---|---|
| extraction | pdf | 6.5 | 16.9 |
| extraction | scan | 10.8 | 14.9 |
| ocr | pdf | 0.0 | 0.0 |
| ocr | scan | 0.8 | 1.4 |

## Cas à regarder

- inv-0015.pdf (pdf) : ERREUR SILENCIEUSE : vendor.vat_id, vendor.iban

## Champs faux rattrapés par la révision

- inv-0001.png (scan) : subtotal, tax_amount
- inv-0002.pdf (pdf) : vendor.vat_id, vendor.iban
- inv-0003.pdf (pdf) : vendor.vat_id, vendor.iban
- inv-0004.png (scan) : invoice_number, vendor.iban
- inv-0007.pdf (pdf) : vendor.iban
- inv-0008.pdf (pdf) : vendor.vat_id, vendor.iban
- inv-0009.pdf (pdf) : vendor.vat_id, vendor.iban
- inv-0013.pdf (pdf) : vendor.iban
- inv-0016.png (scan) : tax_amount, vendor.iban
- inv-0018.png (scan) : vendor.iban
- inv-0019.png (scan) : vendor.vat_id
- inv-0020.png (scan) : vendor.iban
- inv-0025.png (scan) : subtotal, tax_amount
- inv-0026.png (scan) : vendor.vat_id, vendor.iban, customer.name
- inv-0027.pdf (pdf) : vendor.iban
- inv-0032.pdf (pdf) : vendor.iban
- inv-0033.pdf (pdf) : subtotal, vendor.iban
- inv-0034.png (scan) : vendor.iban
- inv-0035.pdf (pdf) : vendor.iban
- inv-0036.png (scan) : vendor.iban
- inv-0040.png (scan) : subtotal
