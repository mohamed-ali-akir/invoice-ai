# Évaluation 2026-12-10-1347 : data\heldout avec qwen2.5:7b

| Métrique | Valeur | Objectif |
|---|---|---|
| Documents | 60 | |
| Erreurs silencieuses (champ principal ou IBAN) | 1 | 0 |
| Taux d'erreur parmi les approuvées, borne haute 95 % | 18% | |
| Rappel des anomalies plantées | 94% | ≥ 95 % |
| Exactitude des champs principaux | 94% | ≥ 90 % |
| Approuvées automatiquement | 24 | |
| Factures propres envoyées en révision | 41% | suivi |
| Échecs | 2 | |

## Exactitude par champ

| Champ | PDF | Scan | Total |
|---|---|---|---|
| invoice_number | 94% | 83% | 90% |
| invoice_date | 94% | 96% | 95% |
| vendor.name | 94% | 100% | 97% |
| currency | 94% | 100% | 97% |
| total | 94% | 92% | 93% |
| due_date | 94% | 100% | 97% |
| subtotal | 94% | 75% | 87% |
| tax_amount | 94% | 79% | 88% |
| vendor.vat_id | 94% | 92% | 93% |
| vendor.iban | 94% | 83% | 90% |
| purchase_order | 94% | 100% | 97% |
| customer.name | 89% | 92% | 90% |

## Anomalies plantées

| Anomalie | Signalées |
|---|---|
| ambiguous_date | 1/1 |
| due_before_issue | 2/2 |
| duplicate | 2/2 |
| invalid_iban | 2/2 |
| invalid_vat | 2/3 |
| line_sum_mismatch | 2/2 |
| missing_invoice_number | 3/3 |
| total_mismatch | 3/3 |

## Raisons de révision des factures propres

- `not_grounded` : 7
- `low_ocr_confidence` : 7
- `new_vendor_iban` : 6
- `line_amount_mismatch` : 6
- `line_sum_mismatch` : 3
- `total_mismatch` : 2
- `invalid_vat` : 2
- `tax_rate_mismatch` : 1
- `missing_field` : 1

## Temps par facture (s)

| Étape | Kind | Médiane | Max |
|---|---|---|---|
| extraction | pdf | 13.1 | 180.1 |
| extraction | scan | 11.6 | 123.2 |
| ocr | pdf | 0.0 | 0.0 |
| ocr | scan | 0.6 | 1.3 |

## Cas à regarder

- inv-0050.png (scan) : ERREUR SILENCIEUSE : invoice_number
- inv-0055.pdf (pdf) : échec : extraction : Ollama injoignable sur http://localhost:11434 : timed out
- inv-0056.pdf (pdf) : échec : extraction : Ollama injoignable sur http://localhost:11434 : timed out

## Champs faux rattrapés par la révision

- inv-0002.png (scan) : subtotal, tax_amount, vendor.iban
- inv-0005.png (scan) : subtotal
- inv-0006.png (scan) : vendor.vat_id
- inv-0010.pdf (pdf) : customer.name
- inv-0014.png (scan) : vendor.iban
- inv-0015.png (scan) : invoice_number, subtotal, tax_amount
- inv-0018.png (scan) : vendor.vat_id, vendor.iban
- inv-0019.png (scan) : total, subtotal
- inv-0024.png (scan) : tax_amount
- inv-0025.png (scan) : invoice_number
- inv-0026.png (scan) : subtotal
- inv-0032.png (scan) : total, subtotal, tax_amount
- inv-0033.png (scan) : invoice_date, vendor.iban
- inv-0041.png (scan) : customer.name
- inv-0043.png (scan) : customer.name
- inv-0049.png (scan) : invoice_number
- inv-0051.pdf (pdf) : customer.name
- inv-0055.pdf (pdf) : invoice_number, invoice_date, vendor.name, currency, total, due_date, subtotal, tax_amount, vendor.vat_id, vendor.iban, purchase_order, customer.name
- inv-0056.pdf (pdf) : invoice_number, invoice_date, vendor.name, currency, total, due_date, subtotal, tax_amount, vendor.vat_id, vendor.iban, purchase_order, customer.name
- inv-0059.png (scan) : tax_amount
