# Évaluation 2026-12-09-2231 : data\synth-eval avec qwen2.5:7b

| Métrique | Valeur | Objectif |
|---|---|---|
| Documents | 40 | |
| Erreurs silencieuses | 0 | 0 |
| Rappel des anomalies plantées | 100% | ≥ 95 % |
| Exactitude des champs principaux | 94% | ≥ 90 % |
| Approuvées automatiquement | 19 | |
| Factures propres envoyées en révision | 27% | suivi |
| Échecs | 2 | |

## Exactitude par champ

| Champ | PDF | Scan | Total |
|---|---|---|---|
| invoice_number | 100% | 100% | 95% |
| invoice_date | 100% | 100% | 95% |
| vendor.name | 100% | 100% | 95% |
| currency | 100% | 100% | 95% |
| total | 100% | 94% | 92% |
| due_date | 100% | 100% | 95% |
| subtotal | 100% | 89% | 90% |
| tax_amount | 100% | 83% | 88% |
| vendor.vat_id | 100% | 94% | 92% |
| vendor.iban | 100% | 78% | 85% |
| purchase_order | 100% | 100% | 95% |
| customer.name | 100% | 100% | 95% |

## Anomalies plantées

| Anomalie | Signalées |
|---|---|
| ambiguous_date | 1/1 |
| due_before_issue | 2/2 |
| duplicate | 1/1 |
| invalid_iban | 1/1 |
| line_sum_mismatch | 2/2 |
| missing_invoice_number | 3/3 |
| total_mismatch | 2/2 |

## Raisons de révision des factures propres

- `low_ocr_confidence` : 6
- `invalid_iban` : 3
- `total_mismatch` : 2
- `tax_rate_mismatch` : 2
- `not_grounded` : 2
- `unparseable_amount` : 2
- `line_sum_mismatch` : 1
- `invalid_vat` : 1

## Temps par facture (s)

| Étape | Kind | Médiane | Max |
|---|---|---|---|
| extraction | pdf | 15.8 | 180.1 |
| extraction | scan | 16.5 | 180.2 |
| ocr | pdf | 0.0 | 0.0 |
| ocr | scan | 0.8 | 1.4 |

## Cas à regarder

- inv-0019.png (scan) : échec : extraction : Ollama injoignable sur http://localhost:11434 : timed out
- inv-0037.pdf (pdf) : échec : extraction : Ollama injoignable sur http://localhost:11434 : timed out

## Champs faux rattrapés par la révision

- inv-0001.png (scan) : subtotal, tax_amount
- inv-0005.png (scan) : vendor.iban
- inv-0016.png (scan) : tax_amount
- inv-0018.png (scan) : vendor.iban
- inv-0019.png (scan) : invoice_number, invoice_date, vendor.name, currency, total, due_date, subtotal, tax_amount, vendor.vat_id, vendor.iban, purchase_order, customer.name
- inv-0025.png (scan) : total, subtotal, tax_amount
- inv-0026.png (scan) : vendor.vat_id, vendor.iban
- inv-0036.png (scan) : vendor.iban
- inv-0037.pdf (pdf) : invoice_number, invoice_date, vendor.name, currency, total, due_date, subtotal, tax_amount, vendor.vat_id, vendor.iban, purchase_order, customer.name
