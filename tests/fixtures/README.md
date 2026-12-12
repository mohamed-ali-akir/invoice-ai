# Fichiers de test tiers

Fichiers d'exemple **officiels et publics**, copiés à l'octet près (`.gitattributes` : `-text`),
utilisés par `tests/test_einvoice_officiels.py`. Aucune donnée réelle : ce sont des factures fictives
publiées par les auteurs des normes.

| Fichier | Source | Commit source | Licence |
|---|---|---|---|
| `officiels/CII_example3.xml` | Exemples de la norme EN 16931 (CEN/TC 434), dépôt [ConnectingEurope/eInvoicing-EN16931](https://github.com/ConnectingEurope/eInvoicing-EN16931), `cii/examples/CII_example3.xml` | `b17b2695e5e3e021945c38658326b78a76f80f84` | EUPL 1.2 (Union européenne) |
| `officiels/ubl-tc434-example3.xml` | Même dépôt, `ubl/examples/ubl-tc434-example3.xml` | `b17b2695e5e3e021945c38658326b78a76f80f84` | EUPL 1.2 (Union européenne) |
| `officiels/Facture_FR_BASICWL.pdf` | Exemples Factur-X de la FNFE-MPE, repris dans le corpus [ZUGFeRD/corpus](https://github.com/ZUGFeRD/corpus), `ZUGFeRDv2/correct/FNFE-factur-x-examples/Facture_FR_BASICWL.pdf` | `02d4b5684738cb2d9faac2cec6599dc0e86c16d5` | Apache 2.0 (licence du corpus) ; exemple publié par la FNFE-MPE |

Empreintes SHA-256 (vérifiées par le test) :

```
5c2e9de624dc72fcc7249cb82924fd443aa140b04b30da2a8549775d39caa377  officiels/CII_example3.xml
535c56d810c19776f18083df792e4ebad0c93a71dec38c62b6812de07a4ec5ed  officiels/ubl-tc434-example3.xml
2e783dddb6bb77166d65057138826b6cbe96178afe11ee33e6d60c9679809b6e  officiels/Facture_FR_BASICWL.pdf
```

Ces fichiers restent sous leur licence d'origine (le reste du dépôt est sous MIT). Téléchargés le
12/12/2026 avec l'accord de l'utilisateur.
