# invoice-ai

## Objectif

Traiter automatiquement les factures d'une entreprise qui en reçoit des centaines par jour :
lire le document (PDF numérique ou scan), extraire les champs importants dans une structure typée,
valider le résultat par des règles déterministes, et envoyer en révision humaine tout ce qui est
douteux ou incertain. Le reste est approuvé sans intervention.

Le projet sert aussi à apprendre trois sujets : l'OCR de scans, la sortie structurée d'un LLM,
la validation de données. Il sert de vitrine (dépôt GitHub public).

## Utilisateurs et cas d'usage

- **Service comptable** : dépose des factures (une ou par lot), récupère les données validées.
- **Réviseur humain** : ouvre la file « à revoir », voit pourquoi chaque facture est signalée
  (champ, règle, confiance), corrige les champs et approuve.
- **Développeur** : lance un banc d'évaluation sur des factures synthétiques à vérité connue.

## Périmètre

Inclus :
- Entrées : PDF numérique (couche texte), PDF scanné, images (PNG, JPG, TIFF).
- Langues : français et anglais. Devises courantes (EUR, USD, GBP, CHF…).
- Champs : numéro, date, échéance, fournisseur (nom, adresse, n° TVA, IBAN), client (nom, adresse),
  devise, sous-total HT, TVA (taux et montant), total TTC, lignes (désignation, quantité, prix
  unitaire, montant), bon de commande.
- Validation : champs obligatoires, formats, sommes de contrôle (TVA intracom, IBAN), cohérence
  arithmétique, dates, doublons, ancrage dans le texte OCR, confiance OCR.
- Décision par facture : `approved` / `needs_review` (avec raisons) / `failed`.
- API HTTP, file de traitement, page web de révision, CLI de traitement par lot, banc d'évaluation.

Exclu : authentification multi-utilisateur, export vers un ERP, écriture manuscrite,
déploiement en production, données réelles de clients (seulement des factures synthétiques).

## Contraintes techniques

- Windows 11, Python 3.12, venv local `.venv`.
- OCR : Tesseract 5.4 (installé par winget), données `eng` + `fra` dans `.tessdata/`.
- LLM : local via Ollama (`qwen2.5:7b` par défaut), sortie JSON contrainte par schéma.
  Pas de clé API cloud. GPU RTX 3070 8 Go.
- Stockage : SQLite. Web : FastAPI + Jinja2, sans framework front.

## Définition de « terminé »

1. `python scripts/check.py` renvoie 0 (lint, format, types, frontières, tests).
2. Banc d'évaluation `invoice-ai eval` sur au moins 40 factures synthétiques (moitié scans dégradés,
   un quart avec anomalies plantées) :
   - **erreurs silencieuses = 0** : aucune facture `approved` avec un champ principal faux
     (numéro, date, fournisseur, devise, total) ;
   - rappel des anomalies plantées ≥ 95 % (signalées en `needs_review`) ;
   - exactitude des champs principaux ≥ 90 % sur l'ensemble ;
   - taux de révision affiché (pas d'objectif dur, mais suivi).
3. Parcours web réel : déposer un scan, le voir traité, ouvrir la facture signalée, voir les champs
   en cause, corriger, approuver ; le statut passe à `approved` et la correction est gardée.
   Preuve : capture du navigateur.
4. Dépôt GitHub public avec README vitrine et CI verte.

## Jalons

### J1 — Socle, outillage et générateur de factures synthétiques
- [x] Livrable : structure `src/invoice_ai`, frontières par import-linter, `scripts/check.py`,
  hooks Claude (Stop, formatter), permissions, agent relecteur, CLAUDE.md, générateur de factures
  synthétiques (PDF + scans dégradés + anomalies plantées + vérité terrain JSON).
- Critères : `check.py` renvoie 0 ; casser un test fait échouer le Stop hook (code 2) ;
  `invoice-ai synth --n 6 --out data/synth-demo` produit 6 factures et leur vérité.
- Commande : `.venv/Scripts/python scripts/check.py`
- Preuve produit réel : sortie de la commande `synth` + capture d'un scan généré.
- Dépend de : —
- Effort : medium

### J2 — Domaine : schéma, normalisation, règles, décision
- [x] Livrable : modèles Pydantic (`Invoice`, `Party`, `LineItem`), normalisation des dates et
  montants FR/EN (grammaire stricte : tout texte qui n'est pas un montant est une erreur), moteur de
  règles (`Issue` avec champ, gravité, code, message), décision `approved`/`needs_review`.
  La confiance par champ dépend de l'OCR : elle est livrée en J4 (ancrage).
- Critères : chaque règle a un test positif et négatif ; date numérique ambiguë (`03/04/2026`) sur un
  document anglais → signalée, même avec une devise (un fournisseur britannique peut facturer en USD) ;
  sur un document français, JJ/MM sans ambiguïté ; `1 234,56` et `1,234.56` → `1234.56` ; TVA FR et IBAN à clé fausse → erreur.
- Commande : `check.py`
- Preuve produit réel : `invoice-ai validate <truth.json>` sur une facture saine et une piégée.
- Dépend de : J1 — Parallélisable avec : J3
- Effort : high (schéma de données)

### J3 — OCR : PDF, prétraitement, Tesseract avec confiance par mot
- [x] Livrable : `ocr.load_document` (PDF numérique → couche texte, confiance 1 ; PDF scanné ou
  image → rastérisation, niveaux de gris, redressement, débruitage, binarisation, Tesseract
  `image_to_data`), sortie `OcrDocument` (texte, mots, confiance, boîtes, page).
- Critères : sur les scans synthétiques, le numéro et le total de la vérité apparaissent dans le
  texte OCR ≥ 90 % des cas ; redressement corrige ±3° ; test sur PDF numérique sans Tesseract.
- Commande : `check.py`
- Preuve produit réel : `invoice-ai ocr <scan.png>` affiche le texte et la confiance moyenne.
- Dépend de : J1 — Parallélisable avec : J2
- Effort : medium

### J4 — Extraction structurée par LLM, ancrage et confiance
- [x] Livrable : schéma brut d'extraction (valeurs telles qu'écrites), client Ollama avec
  `format` = schéma JSON, prompt, validation Pydantic avec une relance qui renvoie l'erreur au
  modèle, ancrage de chaque valeur dans le texte OCR (flou), confiance par champ = f(ancrage,
  confiance OCR, règles).
- Critères : extracteur factice pour les tests (pas d'Ollama dans `check.py`) ; test marqué `llm`
  qui passe avec Ollama ; une valeur inventée (absente du texte) → confiance basse → révision.
- Commande : `check.py` + `pytest -m llm`
- Preuve produit réel : `invoice-ai process <scan.png>` affiche le JSON, les problèmes et la décision.
- Dépend de : J2, J3
- Effort : high (interface LLM, schéma)

### J5 — Pipeline, stockage, traitement par lot, banc d'évaluation
- [x] Livrable : pipeline de bout en bout, SQLite (documents, extractions, problèmes, corrections),
  détection de doublons, `invoice-ai process <dossier>` en lot, `invoice-ai eval` (exactitude par
  champ, erreurs silencieuses, rappel des anomalies, taux de révision, temps par facture).
- Critères : critère 2 de « terminé » atteint ; rapport écrit dans `reports/eval-*.md`.
- Commande : `check.py` + `invoice-ai eval data/synth-eval`
- Preuve produit réel : rapport d'évaluation.
- Dépend de : J4
- Effort : medium

### J6 — API, file de traitement et page de révision humaine
- [x] Livrable : FastAPI (dépôt, liste, détail, correction, approbation), travailleur en arrière-plan
  qui vide la file SQLite, pages web (tableau de bord, file « à revoir », détail avec image, champs
  signalés surlignés, formulaire de correction).
- Critères : tests API via `TestClient` ; une facture déposée passe `queued` → `needs_review` →
  `approved` après correction ; la correction est historisée.
- Commande : `check.py`
- Preuve produit réel : capture du parcours dans le navigateur.
- Dépend de : J5
- Effort : medium

### J7 — Vitrine : README, CI, dépôt public
- [x] Livrable : README (problème, architecture, résultats du banc, captures, lancement), workflow
  GitHub Actions (check sur Ubuntu avec Tesseract), dépôt public `invoice-ai`.
- Critères : CI verte sur `main` ; aucune donnée personnelle ni secret dans l'historique.
- Preuve : lien du dépôt et du run CI vert.
- Dépend de : J6
- Effort : medium

## Décisions prises (et pourquoi)

- **Le LLM recopie, le code normalise.** Le schéma d'extraction demande les valeurs telles
  qu'écrites (`"03/04/2026"`, `"1 234,56 €"`) ; la conversion en `date`/`Decimal` est faite par du
  code testé. Un 7B se trompe souvent sur les conversions ; une règle déterministe non, et elle peut
  signaler l'ambiguïté (JJ/MM ou MM/JJ) au lieu de deviner.
- **Pas de confiance « auto-déclarée » par le LLM.** Elle est mal calibrée. La confiance vient de
  signaux mesurables : la valeur est-elle présente dans le texte OCR, avec quelle confiance OCR, et
  passe-t-elle les règles.
- **PDF numérique → couche texte, pas d'OCR.** Plus rapide et exact ; l'OCR ne sert qu'aux scans.
- **qwen2.5:7b par défaut**, configurable (`INVOICE_AI_MODEL`). Le banc d'évaluation tranche.
- **Factures synthétiques uniquement** : vérité terrain connue, aucune donnée personnelle dans un
  dépôt public.
- **File de traitement dans SQLite** (colonne `status`) plutôt que Redis/Celery : survit à un
  redémarrage, zéro service en plus, suffisant pour des centaines de factures par jour.
- **Vérification : `scripts/check.py`** (pas de `make` sous Windows).

- **Le schéma JSON envoyé au LLM rend toutes les clés obligatoires (mais nullables).** Mesuré :
  sans `required`, qwen2.5:7b omettait le numéro et la date sur 3 factures sur 3 ; avec, 4 sur 4
  exactes. Le schéma est aussi joint au prompt, car Ollama l'impose sans le montrer au modèle.
- **Symbole « $ » seul → USD avec une simple remarque (`info`), « ¥ » seul → révision.** Le dollar
  seul désigne l'USD dans la grande majorité des factures en anglais ; le signaler bloquerait toutes
  les factures américaines. Limite connue : une facture canadienne écrite « $ » sans « CA$ » ni
  « CAD » serait lue en USD. Les symboles composés (CA$, A$, HK$…) sont reconnus.
- **Un total que rien ne recoupe (ni HT, ni lignes complètes) part en révision** (`total_unverified`).
- **N° de TVA d'un pays sans contrôle de clé connu (US…) : remarque, pas erreur.**

- **Banc d'évaluation (reports/eval-2-qwen2.5-7b.md, 40 factures, 45 % de scans) : 0 erreur
  silencieuse, rappel des anomalies 100 %, exactitude des champs principaux 94 %, 27 % des
  factures propres en révision.** Les 2 échecs sont des délais Ollama dépassés (180 s) pendant
  qu'un autre processus occupait le GPU ; retraitées seules, les deux sont approuvées et justes.
  Un échec n'est jamais silencieux : le document passe `failed` et reste visible.
- **IBAN et TVA sans étiquette : repli par expression régulière** (`domain/patterns.py`) quand le
  LLM les manque, signalé par une remarque `filled_from_text`. L'IBAN des scans reste le champ le
  plus faible (78 %), toujours rattrapé par la révision (clé de contrôle).
- **Après une correction humaine, seules les règles sont rejouées** (`RULE_CODES`) ; les signaux
  de lecture (ancrage, OCR, étiquettes) restent sur les champs non modifiés. Approuver malgré une
  erreur exige une raison, journalisée.
- **Dépôt : contenu vérifié par les premiers octets selon l'extension, 25 Mo au plus.**

- **Un fichier en échec redéposé repart en file** (tentatives remises à zéro, événement
  `requeued`). Trouvé pendant la preuve finale : avant, la déduplication par empreinte renvoyait
  l'ancienne ligne en échec et rien ne permettait de réessayer.

## Preuves de « terminé » (9 décembre 2026)

1. `scripts/check.py` : « check : tout passe » (194 tests, dont 1 marqué `llm`).
2. `reports/eval-2-qwen2.5-7b.md` : 0 erreur silencieuse, rappel 100 %, champs principaux 94 %.
3. Navigateur : `docs/revision-detail.jpg`, `docs/revision-approbation.jpg` (approbation malgré
   une erreur, raison journalisée), `docs/revision-correction.jpg` (échéance corrigée, approuvée,
   correction gardée).
4. https://github.com/mohamed-ali-akir/invoice-ai (public), CI `check` verte sur `main`.

## Écarts avec le prompt d'origine (et pourquoi)

- « Valider les bons résultats » est interprété comme : approbation automatique seulement si aucune
  règle n'échoue et si chaque champ principal a une confiance suffisante. Tout le reste va en révision.

---

# Phase 2 — Audit de commercialisation (10 décembre 2026)

Demande : « l'app est-elle prête à être commercialisée ? Sinon, audit de toutes les limites et
points fallacieux, et comment les régler. » Cadrage choisi par l'utilisateur : audit complet +
correctifs critiques faisables en local ; cible PME et ETI françaises ; logiciel auto-hébergé
chez le client ; rapport public `AUDIT.md`.

## Définition de « terminé » (audit)

1. `AUDIT.md` : verdict, puis chaque limite avec preuve (fichier:ligne, commande ou mesure),
   impact et correctif ; classée par gravité ; points fallacieux du README et du banc nommés.
2. Les sondes sur le produit réel sont rejouables (`scripts/probes/`) et leurs résultats cités.
3. Les correctifs critiques ont chacun un test qui échouait avant ; `scripts/check.py` renvoie 0.
4. README corrigé : plus aucune affirmation plus forte que ce qui est mesuré.
5. Relecture du rapport par un agent neuf (vérification des affirmations contre le code).

## Jalons

### A1 — Audit (code, sécurité, produit, légal, mesures)
- [x] Relectures neuves sécurité et produit ; sondes : gabarits inédits, IBAN invisible.
### A2 — Correctifs critiques
- [x] Liste arrêtée après A1 ; chaque correctif = test d'abord.
### A3 — Rapport et README
- [x] `AUDIT.md`, README honnête, relecture neuve, commit.

## Décisions prises (audit)

- Correctifs retenus : ceux qui permettaient une perte d'argent ou une fraude sans intervention
  humaine (texte invisible, IBAN fournisseur, comptes, CSRF, Host, verrouillage, quatre yeux,
  limites de ressources, quasi-doublons, relances Ollama, motifs). Le reste (Factur-X, export,
  TVA multi-taux, migrations…) est un chantier produit, listé dans `AUDIT.md` avec sa solution.
- Session signée HMAC maison plutôt que `itsdangerous` : 30 lignes testées, aucune dépendance de
  plus. Mots de passe en scrypt (bibliothèque standard).
- Mémoire des IBAN tirée des factures approuvées, sans table fournisseurs : pas de migration de
  schéma à écrire avant que les migrations existent (O21).
- Mesures LLM hors distribution et sur lot tenu à l'écart **bloquées** : Ollama figé par un autre
  modèle pendant l'audit. Commandes à rejouer dans `AUDIT.md` (O12).

# Phase 3 — Correctifs après le brainstorm (10 décembre 2026)

Demande : « corrige tout ce que tu peux toi-même ». Retenu : tout ce qui se fait et se teste en
local, sans donnée réelle, sans service externe et sans décision commerciale. Exclu, avec la
raison dans `AUDIT.md` : factures réelles, licence, Factur-X/UBL et export comptable (chantiers
produit L), TVA multi-taux, avoirs et acomptes (changent le schéma du LLM : à remesurer),
VIES/Sirene, paquet Docker, multi-sociétés.

## Définition de « terminé »

1. Chaque correctif a un test qui échoue sans lui ; `scripts/check.py` renvoie 0.
2. Preuve sur l'appli lancée pour l'approbation à deux et les comptes révoqués.
3. `AUDIT.md` et README mis à jour (statut de chaque point, désaccords du brainstorm traités).
4. Relecture du diff par un agent neuf ; écarts réels corrigés.

## Jalons

### B1 — Schéma versionné et sauvegarde
- [x] `PRAGMA user_version`, migrations numérotées testées (base vide et base existante) ;
  `invoice-ai backup`.
### B2 — Double approbation et verrou transactionnel
- [x] Motifs sensibles (IBAN nouveau ou changé, texte caché, doublons, identité corrigée à la
  main) : deux approbateurs distincts, dont un qui n'a pas corrigé l'identité. Verrou dans l'UPDATE.
### B3 — Comptes et sessions
- [x] Clé de session hors de la base ; `user disable|passwd|role|list` ; sessions révoquées ;
  limite d'échecs de connexion ; déposant tracé ; journaux configurés.
### B4 — Couche texte contrôlée par OCR (agent, worktree)
- [x] IBAN/TVA de la couche texte relus par Tesseract sur l'image ; gris clair gardé ; PDF mixte
  OCR page par page.
### B5 — Robustesse
- [x] Réponse Ollama malformée = panne passagère ; nouvel essai sans bloquer la file ; document
  trop long refusé ; texte délimité dans la consigne ; `/health`.
### B6 — Règles produit
- [x] Seuil de montant pour l'approbation seule ; taux de TVA français non légal signalé ; lignes
  affichées en révision.
### B7 — Rapport et relecture
- [x] `AUDIT.md`, README, APPRENDRE ; relecture neuve ; commit.

### Décisions prises (phase 3)
- Seuil d'approbation seule à 10 000 (devise de la facture) : ordre de grandeur des circuits
  d'approbation des PME ; réglable par `serve --auto-approve-max`.
- Signes de fraude cumulés sur la vie du document (colonne `flags`) plutôt que recalculés : sinon
  renommer le fournisseur effaçait `iban_changed`. Migration 4 en Python pour réutiliser
  `fraud_flags` au lieu de dupliquer la liste des codes en SQL.
- Échec de connexion compté dès l'essai, effacé au succès : test et réservation atomiques.
- Relecture de B4 confiée à un agent en worktree (fichiers OCR seulement), fusionnée après
  `check.py`.
- Relecture neuve : 12 défauts, 9 corrigés ; les 4 restants notés O33 à O36 dans `AUDIT.md`.
