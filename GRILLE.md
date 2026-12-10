# Grille de commercialisation — invoice-ai

Grille figée le 10/12/2026. Elle ne se modifie pas pendant la boucle : un critère trop dur reste dur.
Seul l'utilisateur peut la changer, et chaque changement se date en bas du fichier.

## Cible

- **Logiciel installé chez le client** : PME et ETI françaises, licence et maintenance, installation
  par Docker sur une machine du client. Les factures ne quittent pas le client par défaut.
- **Fonctions indispensables** : lecture Factur-X, UBL et CII (le XML fait foi) ; export comptable
  (CSV et écritures d'achat) ; modèle de facture français complet (TVA multi-taux, avoirs, acomptes,
  SIREN/SIRET, mentions de la réforme) ; réception automatique (boîte mail IMAP et dossier surveillé) ;
  et tout ce que l'audit (`AUDIT.md`) classe comme nécessaire à une vente.
- **LLM** : Ollama en local par défaut (`qwen2.5:7b`). Adaptateur Mistral API **en option**, activé
  seulement par une configuration explicite, testé contre un faux client.
- **Budget de développement : 0 €.** Aucun compte payant, aucun achat. Tout service payant se teste
  contre un faux fournisseur qui respecte le même port.
- **Aucun client pilote** pour l'instant : toute mesure se fait sur factures synthétiques ; la mesure
  réelle est une action T.
- Positionnement (audit, « Marché ») : l'outil n'est pas une plateforme agréée et ne le prétend pas. Il
  lit et contrôle les factures reçues, derrière une plateforme agréée ou à côté d'un logiciel
  comptable.

## Deux notes

- **Note code, sur 100** : la somme des critères ci-dessous, moins les pénalités. La boucle peut
  l'atteindre seule, avec Ollama sur la machine de développement.
- **Note vendable** : la note code, plafonnée tant que les actions de l'utilisateur (section T) ne sont
  pas faites. Voir « Plafond vendable ».

## Règles de notation

1. Chaque critère vaut **0**, **la moitié** ou **tous ses points**. Pas d'autre valeur.
2. Tous les points exigent **toutes** les preuves indiquées, exécutées sur le commit noté, sortie à
   l'appui. Si aucune preuve n'est exécutée avec succès, le critère vaut 0, même si le code semble
   correct.
3. La moitié des points : au moins une preuve passe, mais une autre manque ou un cas de la colonne
   « Exigé » n'est pas couvert. Un test sauté (`skip`) compte comme absent.
4. **Régression** : si `scripts/check.py` ne renvoie pas 0, ou si un check GitHub de `main` est rouge,
   la note code du passage vaut 0.
5. **Faille prouvée** : chaque sonde du juge qui réussit (approbation sans droit, IBAN fraudeur
   approuvé, XML qui fait tomber le service, donnée de facture journalisée, export faux, etc.)
   retire 5 points tant qu'elle n'est pas corrigée et transformée en test.
6. **Affirmation fausse** : chaque phrase du README, de `SPEC.md`, d'`AUDIT.md` ou de `docs/`
   contredite par le code ou par une mesure **exécutée** retire 2 points. Le soupçon seul du juge ne
   retire rien : il déclenche une mesure.
7. Le juge ne voit ni la note précédente ni l'avis de l'auteur. Il reçoit un export propre du code
   (`git archive main`), cette grille, la liste **réussi / échoué** de chaque preuve (sans points)
   et le texte des sondes déjà tenues. `AUDIT.md`, `SPEC.md` et le README sont des affirmations de
   l'auteur, à vérifier comme telles.
8. **Note retenue par critère** : toujours le **minimum** entre `scripts/grille.py` et le juge. Pour un
   critère dont une preuve est une relecture (documents de C3, E1, E2), `grille.py` donne « plein
   possible » si ses preuves automatiques passent, et le juge tranche. Chaque désaccord est écrit
   dans le journal de la boucle.
9. **Tests creux** : un test marqué pour un critère ne compte que si le juge confirme qu'il vérifie
   l'« Exigé ». Un test trivial vaut 0 et retire 2 points.
10. **Mesure honnête** : les mesures B2, B3 et B5 se font sur des factures synthétiques. Sont
    **gelés** par empreinte (fichier `GRILLE.sha256`, suivi par git) : tout `src/invoice_ai/synth/`,
    `src/invoice_ai/evaluation.py`, la commande `eval` de `src/invoice_ai/cli.py`,
    `scripts/probes/ood_templates.py`, `scripts/grille.py` et `scripts/mutate.py`. Toute
    modification d'un fichier gelé passe par une relecture neuve sur ce seul critère : « la mesure
    est-elle devenue plus facile ? » (moins de flou, de rotation, de gabarits, d'anomalies ; un champ
    retiré de `SILENT_FIELDS` ou `CORE_FIELDS` ; un code attendu plus lâche). Une modification qui
    facilite la mesure annule B2, B3, B5 et E3 jusqu'à son retrait.
11. **Pas de fuite de vérité** : `invoice-ai eval` ne lit les `.truth.json` que pour noter. Un import
    de fournisseurs (A5) pendant la mesure n'utilise qu'un fichier généré à part, sans aucun IBAN
    ni fournisseur du lot mesuré.

Mention « à créer » : la preuve n'existe pas encore dans le dépôt au 10/12/2026 ; la boucle l'écrit.
Toute autre preuve citée existe déjà (fichier ou test nommé).

## A. Produit (37 points)

| ID | Critère | Pts | Exigé | Preuve |
|---|---|---|---|---|
| A1 | Factur-X, UBL et CII | 8 | Détecte le XML embarqué d'un PDF/A-3 (Factur-X, profils MINIMUM à EN 16931) et accepte un fichier UBL ou CII seul. Le XML fait foi : aucun appel au LLM. Les mêmes règles s'appliquent (IBAN, doublons, quatre yeux). Un écart entre le XML et le texte visible du PDF (IBAN, total, n° de TVA) donne une erreur et une révision. Un XML hostile (entité externe, expansion d'entités, taille démesurée) est refusé sans faire tomber le travailleur. Le XML est validé contre son schéma. Moitié : seulement des fichiers produits par le générateur du dépôt. Tout : en plus au moins 3 fichiers d'exemple officiels publics (Factur-X de la FNFE-MPE, UBL et CII de la norme EN 16931) lus avec les bonnes valeurs | Tests sur fichiers du générateur (à créer : Factur-X, UBL, CII, et un PDF dont le XML contredit le texte visible) ; tests sur les exemples officiels, licence citée dans `tests/fixtures/README.md` (à créer ; leur téléchargement est demandé à l'utilisateur) ; test XXE et « billion laughs » ; validation de schéma |
| A2 | Modèle français complet | 8 | Ventilation de TVA par taux (`base`, `taux`, `montant`) et règles par taux ; type de document (facture, avoir, acompte) avec lien `refers_to` ; acomptes et net à payer (TTC − acomptes = net à payer) ; SIREN et SIRET avec clé de Luhn ; remise globale ; mentions légales (RCS, escompte, pénalités de retard, indemnité forfaitaire de 40 €) ; mentions de la réforme (SIREN du client, adresse de livraison, catégorie d'opération, option TVA sur les débits). Champs ancrés quand ils sont lus par OCR. Le générateur produit ces cas | Tests du domaine (à créer) ; tests du générateur ; `tests/test_domain_on_synth.py` étendu |
| A3 | Export comptable | 7 | Export CSV paramétrable des factures approuvées ; écritures d'achat équilibrées (charge, TVA déductible par taux, fournisseur 401) ; format du fichier des écritures comptables conforme à l'article A47 A-1 du LPF : les 18 colonnes dans cet ordre (`JournalCode`, `JournalLib`, `EcritureNum`, `EcritureDate`, `CompteNum`, `CompteLib`, `CompAuxNum`, `CompAuxLib`, `PieceRef`, `PieceDate`, `EcritureLib`, `Debit`, `Credit`, `EcritureLet`, `DateLet`, `ValidDate`, `Montantdevise`, `Idevise`), dates `AAAAMMJJ`, virgule décimale, séparateur tabulation ou barre verticale ; avoirs en sens inverse ; une facture n'est jamais exportée deux fois sans le demander ; une facture non approuvée n'est jamais exportée | Tests (à créer) dont un contrôle d'équilibre débit = crédit sur un lot généré, et un contrôle de format ligne par ligne |
| A4 | Réception automatique | 5 | Dossier surveillé et boîte IMAP (TLS obligatoire) ; pièces jointes PDF, images et XML acceptées ; un même fichier n'est traité qu'une fois ; un courriel sans pièce jointe valide est ignoré et journalisé sans son contenu ; le mot de passe IMAP n'est ni en base, ni dans le journal | Tests avec un faux serveur IMAP local et un dossier temporaire (à créer) |
| A5 | Circuit de validation et fournisseurs | 4 | Statut « rejetée » avec motif ; seuils d'approbation par montant sur plusieurs niveaux ; table des fournisseurs identifiés par SIREN ou n° de TVA (O11) ; import d'un fichier fournisseurs avec IBAN connus (O15) ; contrôle que la facture est adressée à l'entreprise paramétrée (O8) ; rapprochement avec un fichier de bons de commande importé (n° de commande, montant à une tolérance près, O28) | Tests (à créer) |
| A6 | Révision complète | 3 | Lignes et client modifiables, contrôles recalculés (O9) ; bouton « relancer » sur un document en échec ; pagination, recherche et dates en Europe/Paris (O25) | Tests HTTP (à créer) ; `tests/test_api.py::test_review_page_shows_the_invoice_lines` conservé |
| A7 | Fournisseurs étrangers | 2 | Langues de, es, it, nl : formats de date et de montant ; une date ambiguë est signalée, jamais devinée (O7) | Tests de `domain/normalize.py` (à créer) |

## B. IA et extraction (18 points)

| ID | Critère | Pts | Exigé | Preuve |
|---|---|---|---|---|
| B1 | Mistral en option | 3 | Port d'extraction unique ; adaptateur Mistral avec le même schéma de sortie ; désactivé tant qu'il n'est pas configuré explicitement ; l'interface et le journal disent que les factures sortent chez Mistral ; `invoice-ai doctor` (à créer, voir D5) explique une clé manquante sans lire le vrai `.env` ; délai, quota (429) et panne gérés comme pour Ollama | Tests avec faux client Mistral (à créer) ; test de `doctor` sur un environnement vide fourni par le test |
| B2 | Mesure sur un lot neuf | 6 | `invoice-ai eval` sur un lot **jamais vu**, généré au moment de la mesure avec une graine neuve (voir `.claude/BOUCLE.md`), d'au moins 150 documents : au moins 40 % de scans dégradés, 25 % de gabarits inconnus (`scripts/probes/ood_templates.py`, qui doit accepter une graine et tirer des mises en page nouvelles à chaque graine : à créer, sous relecture règle 10), 20 % multi-taux, 10 % d'avoirs ou d'acomptes. Tout : 0 erreur silencieuse sur au moins 60 approuvées (borne haute à 95 % ≤ 5 %), exactitude des champs ≥ 95 %, factures propres en révision ≤ 30 %. Moitié : 0 erreur silencieuse, autres seuils manqués | `invoice-ai eval --seed --json` (à créer) : rapport et JSON brut avec la graine et le SHA de `main`, gardés hors git et copiés dans l'export du juge. `grille.py` recalcule les seuils depuis le JSON et recompte la composition depuis les `.truth.json` (un document peut compter dans plusieurs quotas ; composition manquée = 0). Exige Ollama local ; hors CI |
| B3 | Anomalies hors règles | 4 | Le banc plante des anomalies que les règles n'ont pas été écrites pour attraper (O13), dont : montant d'une ligne modifié avec total cohérent, `invalid_vat`, date future proche, fournisseur inconnu au bon IBAN, IBAN à deux caractères d'un IBAN connu, plus chaque type proposé par le juge. Un type proposé par le juge entre dans le générateur et se mesure **avant** toute règle qui le vise. Au moins 30 anomalies plantées ; rappel par code attendu (`Case.caught`) ≥ 90 % et borne basse à 95 % ≥ 80 % sur le lot de B2 | Même rapport que B2 ; `tests/test_evaluation.py::test_review_for_the_wrong_reason_does_not_count_as_caught` conservé |
| B4 | Stabilité et pannes | 3 | Sortie stable : même document traité 5 fois, même extraction (température 0, graine fixe) ; cause de l'erreur silencieuse `inv-0050` établie, d'abord reproduite sur le commit 9930255 (le générateur changera), puis figée par un test ; un modèle injoignable ne consomme pas de tentative (O33) ; l'attente croissante entre essais est testée (C10) | Test `@pytest.mark.llm` de stabilité (à créer, lancé par `grille.py` en mode complet) ; test d'O33 sans Ollama (à créer) |
| B5 | Débit mesuré | 2 | Factures par heure mesurées sur la machine de développement, par type (PDF texte, scan, Factur-X) ; le script échoue sous ces planchers, sur la machine de développement (RTX 3070) : 150 factures/h en PDF texte, 100/h en scan, 1 000/h en Factur-X (O23) | Script de mesure et rapport daté (à créer) |

## C. Sécurité et données (20 points)

| ID | Critère | Pts | Exigé | Preuve |
|---|---|---|---|---|
| C1 | Aucune route ouverte par erreur | 3 | Un test énumère **toutes** les routes de l'application et exige pour chacune une session, sauf cette liste blanche, fermée et comparée par `grille.py` : `GET /login`, `POST /login`, `GET /health`. `/metrics` exige un jeton porteur configuré ; les routes d'écriture exigent le bon rôle et refusent une autre origine | Test d'inventaire des routes (à créer) ; `tests/test_api.py::test_everything_requires_a_session`, `test_cross_site_form_post_is_refused` conservés |
| C2 | Journal infalsifiable | 4 | Journal en ajout seul, chaîné par empreinte ; `UPDATE` et `DELETE` refusés par la base (déclencheurs) ; commande `invoice-ai audit verify` qui détecte une entrée modifiée, supprimée ou insérée (O17) | Tests (à créer), dont une modification directe du fichier SQLite |
| C3 | RGPD | 5 | Durée de rétention paramétrable et purge automatique (fichiers, texte OCR, extractions) en gardant ce que la loi impose de conserver ; suppression sur demande ; aucun corps de réponse du LLM ni texte de facture dans le journal ; dans `docs/` : registre des traitements, modèle de contrat de sous-traitance, mention du chiffrement du disque (O18) | Tests avec horloge simulée (à créer) ; test qui traite une facture puis cherche ses valeurs dans le journal ; fichiers relus par le juge |
| C4 | Anti-fraude | 4 | Les sondes de l'audit restent tenues (texte caché, IBAN changé, quatre yeux, doublon renommé) ; le n° de TVA n'est cherché que dans le bloc fournisseur (O10) ; IBAN à deux caractères ou moins d'un IBAN connu d'un **autre** fournisseur signalé ; un IBAN de la couche texte à deux caractères près de celui du rendu est signalé, et un n° de TVA sans étiquette est contrôlé (limites de P5) ; limite de connexion par adresse IP en plus du compte, alerte au-delà d'un seuil global d'échecs (O35) | `tests/test_ocr_security.py`, `tests/test_approval.py`, `tests/test_api.py::test_renaming_the_vendor_does_not_hide_a_changed_iban` conservés ; tests des nouveaux cas (à créer) |
| C5 | Chaîne de dépendances | 2 | Dépendances verrouillées ; `pip-audit` vert ; actions GitHub épinglées par empreinte ; `INVOICE_AI_OLLAMA_URL` distante en `http` refusée ; image Docker sans root (O19) | `scripts/audit_deps.py` (à créer) ; test de l'URL ; job de CI qui vérifie l'utilisateur de l'image |
| C6 | Secrets | 2 | Clé de session, clé Mistral et mot de passe IMAP : fichier à droits restreints ou variable d'environnement, jamais en base ni dans le journal ni dans `backup` | Test qui configure de faux secrets, fait tourner le service, puis les cherche dans la base, le journal et la sauvegarde (à créer) ; `tests/test_cli.py::test_backup_copies_database_and_files_but_not_the_session_key` conservé |

## D. Exploitation (15 points)

| ID | Critère | Pts | Exigé | Preuve |
|---|---|---|---|---|
| D1 | Installation Docker | 5 | `docker compose up` : application et Ollama, volume de données, `restart`, utilisateur non root ; configuration et dépendances (Tesseract, modèle, droits du dossier) vérifiées au démarrage avec un message clair (O22) | Job de CI (à créer) qui construit l'image, lance le compose sans modèle, vérifie que `/health` répond 503 « modèle absent », puis traite une facture Factur-X de bout en bout (pas de LLM) |
| D2 | Mise à jour et restauration | 3 | Sauvegarde automatique avant migration ; montée de version depuis la base de la version précédente ; restauration écrite et testée ; arrêt progressif du travailleur | `tests/test_storage.py::test_old_database_is_migrated_without_losing_data` conservé ; test sauvegarder, effacer, restaurer, retrouver les factures (à créer) ; test d'arrêt (à créer) |
| D3 | Supervision | 3 | `/metrics` avec jeton porteur (file, échecs, durée par étape) ; `/health` mis en cache quelques secondes (O36) ; alerte par webhook quand la file grossit ou que le modèle ne répond plus (O24) | Tests (à créer) avec faux webhook |
| D4 | Concurrence | 2 | Deux révisions simultanées : la seconde reçoit 409 (version dans l'`UPDATE`, O34) ; une seconde instance sur la même base refuse de démarrer | Tests (à créer) |
| D5 | Diagnostic | 2 | `invoice-ai doctor` : Tesseract, modèles OCR, Ollama, modèle tiré, droits, espace disque, horloge ; code de sortie non nul si un point bloque | Tests sur environnements fabriqués par le test (à créer) |

## E. Qualité et vérité (10 points)

| ID | Critère | Pts | Exigé | Preuve |
|---|---|---|---|---|
| E1 | Documentation exacte | 4 | Le README contient au moins une affirmation sur chaque sujet : Factur-X, OCR, extraction, règles, fraude, export, réception, sécurité, données personnelles, mesures. Chacune indique son mode de preuve (test, factures synthétiques, réel). Le juge vérifie 10 affirmations tirées au hasard ; la boucle mesure celles qu'il conteste | Rapport du juge et mesures |
| E2 | Kit pilote | 2 | Guide d'installation pour le vendeur ; fiche d'une page pour le comptable ; protocole de pilote de deux semaines (indicateurs : temps par facture, erreurs silencieuses, taux de révision, export accepté par le cabinet) ; script d'anonymisation de vraies factures pour constituer le lot de T2 | Fichiers dans `docs/pilote/` relus par le juge ; test du script d'anonymisation (à créer) |
| E3 | Rigueur | 4 | `scripts/check.py` vert avec un plancher de couverture de 90 % (`COVERAGE_FLOOR` et `pytest-cov`, à créer), sans `pragma: no cover` ni `omit` (compté par `grille.py`) ; `scripts/mutate.py` (à créer, gelé) sur `domain/rules.py`, `domain/approval.py`, `domain/decision.py`, `domain/grounding.py` et le module d'export, avec ces opérateurs : comparaisons inversées, constantes changées, booléens inversés, appels retirés ; au moins 85 % des mutants tués | Sorties des deux commandes |

## T. Actions de l'utilisateur (hors note code)

| ID | Action | Débloque |
|---|---|---|
| T1 | Cinq entretiens avec des PME ou des cabinets comptables : volume de factures, part de Factur-X reçue, logiciel comptable, prix acceptable ; comparaison avec Yooz, Pennylane, Dext, Libeo, Mindee, Rossum | Prix et priorités confirmés |
| T2 | Un client pilote et un lot de 200 à 500 vraies factures anonymisées (script E2), annotées (O14) | Mesure réelle : exactitude et erreurs silencieuses avec intervalles |
| T3 | Avis d'un juriste ou d'un expert-comptable : réforme de la facturation électronique (rôle de l'outil face aux plateformes agréées), format d'export, RGPD et sous-traitance, conservation | Vente |
| T4 | Pilote de deux semaines chez le client, sur son matériel, selon le protocole E2 | Preuve d'usage et de débit réel |
| T5 | Clé Mistral (offre gratuite) dans `.env`, pour un essai réel de l'option | Option Mistral prouvée en réel |
| T6 | Statut pour facturer (micro-entreprise), licence commerciale (le dépôt est sous MIT : vendre la maintenance et l'installation, ou changer de licence), conditions générales de vente, assurance responsabilité civile professionnelle | Encaisser |

## Plafond vendable

- T1 manquant : note vendable plafonnée à 60.
- T2 manquant : plafonnée à 70.
- T3 manquant : plafonnée à 75.
- T4 manquant : plafonnée à 85.
- T5 manquant : plafonnée à 88.
- T6 manquant : plafonnée à 89.

Le produit est **commercialisable** quand la note vendable atteint 90 : note code ≥ 90 et T1 à T6 faits.

## Couverture de l'audit

Chaque limite ouverte d'`AUDIT.md` est couverte par un critère ou par une action T :
O1 à O4 → A2 ; O7 → A7 ; O8, O11, O15, O28 → A5 ; O9, O25 → A6 ; O10, O35 → C4 ; O13 → B3 ;
O14 → T2 ; O17 → C2 ; O18 → C3 ; O19 → C5 ; O22 → D1 ; O23 → B5 ; O24, O36 → D3 ; O26 → A3 ;
O27 → A1 et A4 ; O33 → B4 ; O34 → D4 ; erreur silencieuse `inv-0050` → B4 ; points fallacieux
F1 à F8 → E1 ; positionnement face à la réforme → A1 et T3.
O3 et O4 complets → A2 ; limites de P5 → C4 ; C10 → B4.
Hors grille, par choix : O29 (apprentissage par les corrections, notifications) ; connecteurs Sage,
Cegid, Pennylane et EBP (O26 : l'export CSV paramétrable et le FEC suffisent à une première vente) ;
service Windows ou systemd (O22 : Docker couvre l'installation) ; C12 (ancrage affiché en
pourcentage, gravité faible).

## Historique des changements de la grille

- 10/12/2026 : création, puis relecture par un agent neuf (23 écarts). Ajouts : règles 10 et 11 (gel
  de toute la mesure, pas de fuite de vérité), règles 2, 3 et 8 précisées, liste blanche de C1 fermée,
  colonnes FEC fixées, planchers de B5, seuils de mutation de E3, B3 à 30 anomalies avec borne basse,
  exemples officiels pour A1, couverture de l'audit complétée.
