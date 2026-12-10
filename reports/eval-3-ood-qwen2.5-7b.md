# Évaluation 2026-12-10-1327 : data\ood avec qwen2.5:7b

| Métrique | Valeur | Objectif |
|---|---|---|
| Documents | 15 | |
| Erreurs silencieuses (champ principal ou IBAN) | 0 | 0 |
| Taux d'erreur parmi les approuvées, borne haute 95 % | 95% | |
| Rappel des anomalies plantées | — | ≥ 95 % |
| Exactitude des champs principaux | 96% | ≥ 90 % |
| Approuvées automatiquement | 1 | |
| Factures propres envoyées en révision | 93% | suivi |
| Échecs | 0 | |

## Exactitude par champ

| Champ | PDF | Scan | Total |
|---|---|---|---|
| invoice_number | 100% | 100% | 100% |
| invoice_date | 100% | 60% | 87% |
| vendor.name | 100% | 100% | 100% |
| currency | 100% | 100% | 100% |
| total | 100% | 80% | 93% |
| due_date | 100% | 100% | 100% |
| subtotal | 100% | 80% | 93% |
| tax_amount | 100% | 100% | 100% |
| vendor.vat_id | 90% | 60% | 80% |
| vendor.iban | 100% | 100% | 100% |
| purchase_order | 70% | 100% | 80% |
| customer.name | 100% | 100% | 100% |

## Anomalies plantées

| Anomalie | Signalées |
|---|---|

## Raisons de révision des factures propres

- `not_grounded` : 12
- `new_vendor_iban` : 8
- `invalid_vat` : 3
- `line_amount_mismatch` : 3
- `line_sum_mismatch` : 3
- `low_ocr_confidence` : 2
- `missing_field` : 1
- `tax_rate_mismatch` : 1
- `unparseable_date` : 1

## Temps par facture (s)

| Étape | Kind | Médiane | Max |
|---|---|---|---|
| extraction | pdf | 13.6 | 27.3 |
| extraction | scan | 12.7 | 13.1 |
| ocr | pdf | 0.0 | 0.1 |
| ocr | scan | 1.0 | 1.5 |

## Cas à regarder

- aucun

## Champs faux rattrapés par la révision

- inv-0002.png (scan) : invoice_date
- inv-0004.png (scan) : vendor.vat_id
- inv-0006.pdf (pdf) : purchase_order
- inv-0007.pdf (pdf) : vendor.vat_id
- inv-0010.png (scan) : invoice_date, total, subtotal, vendor.vat_id
- inv-0012.pdf (pdf) : purchase_order
- inv-0015.pdf (pdf) : purchase_order
