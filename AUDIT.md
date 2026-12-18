# Audit de commercialisation — invoice-ai

Audit du 10 décembre 2026. Cible : PME et ETI françaises, logiciel installé chez le client.

## Verdict

**Le logiciel n'est pas prêt à être vendu.** C'est un bon prototype de démonstration : une
architecture saine (OCR, LLM contraint par un schéma, règles déterministes, ancrage des valeurs,
révision humaine), un banc d'évaluation et une CI. Mais, avant cet audit, un fraudeur pouvait faire
approuver un IBAN invisible, n'importe qui sur le réseau pouvait approuver une facture, et les
chiffres publiés étaient mesurés sur un banc trop facile et réglé sur son propre jeu de test.

Cet audit a corrigé les failles critiques (section « Corrigé »). Il reste trois chantiers avant
une première vente :

1. **Conformité à la réforme de la facture électronique** (section « Marché ») : à partir de 2026
   et 2027, les factures entre entreprises françaises arrivent structurées (Factur-X, UBL, CII) par
   une plateforme agréée. Un outil qui ne lit que des PDF par OCR vise un marché qui rétrécit.
2. **Mesure honnête sur de vraies factures** : le banc actuel ne contient que des factures
   synthétiques à 3 gabarits.
3. **Exploitation** : rétention RGPD, paquet d'installation, export
   comptable.

Gravité : **Critique** (perte d'argent ou fraude possible), **Élevée** (faille exploitable ou
fonction indispensable absente), **Moyenne** (gêne réelle ou risque limité), **Faible**.

## Corrigé pendant l'audit

Chaque correctif a un test qui échouait sur le code d'avant (constaté pendant l'audit ; test et
correctif sont dans le même commit) ; `scripts/check.py` passe.

| # | Gravité | Défaut constaté | Preuve avant correctif | Correctif | Commit |
|---|---|---|---|---|---|
| C1 | Critique | Le texte invisible d'un PDF (blanc sur blanc, mode de rendu 3, hors page, microscopique) était lu comme du texte visible. Un IBAN fraudeur en blanc, placé avant l'IBAN légitime, était extrait et la facture **approuvée automatiquement**. | Sonde `scripts/probes/hidden_text.py` lancée avant correctif : `invoice-ai ocr` lisait l'IBAN blanc. Tests : `tests/test_ocr_security.py::test_hidden_text_*`. | Chaque mot de la couche texte est confronté à l'image rendue de la page (`ocr/visibility.py`) ; les mots sans encre, hors page ou trop petits sont écartés et signalés par une erreur `hidden_text`, donc révision humaine. Limite : un texte invisible posé **sur** de l'encre (logo, autre texte) n'est pas détecté (O30). | 8ae11a6 |
| C2 | Critique | Aucune mémoire des fournisseurs : un IBAN nouveau ou changé (fraude au changement de RIB, la plus courante en entreprise) passait si sa clé était juste. | Règles de `domain/rules.py` : seule la clé de l'IBAN était contrôlée. | `new_vendor_iban` (avertissement : premier IBAN de ce fournisseur, à confirmer par un autre canal) et `iban_changed` (erreur : IBAN différent de ceux déjà approuvés pour ce nom ou ce n° de TVA). | 8148b21 |
| C3 | Critique | Aucune authentification : toute personne qui atteignait le port pouvait approuver, et le « réviseur » était un champ texte libre. | `api/app.py` avant correctif : aucune dépendance d'authentification ; `ReviewIn.reviewer: str`. | Comptes (`invoice-ai user add NOM --role reviewer|approver`), mots de passe en scrypt, session signée HMAC (HttpOnly, SameSite=Strict, 10 h). Le réviseur est l'utilisateur connecté ; seul un approbateur approuve. | 5d4aa26 |
| C4 | Critique | CSRF : un site tiers ouvert dans le navigateur d'un comptable pouvait poster le formulaire de révision, changer l'IBAN et approuver. | POST de formulaire avec `Origin: https://evil.example` accepté. | POST d'une autre origine refusés (403) ; cookie SameSite=Strict. Test `test_cross_site_form_post_is_refused`. | 5d4aa26 |
| C5 | Élevée | Facture approuvée encore modifiable, IBAN compris. | `POST /api/documents/{id}/review` sur une facture `approved` : 200. | Facture approuvée verrouillée (409). | 5d4aa26 |
| C6 | Élevée | Un IBAN tapé à la main pouvait être approuvé par la personne qui l'avait saisi. | — | Règle des quatre yeux : un IBAN corrigé à la main doit être approuvé par une autre personne. Élargi en phase 3 (P4). | 5d4aa26 |
| C7 | Élevée | Rebinding DNS : aucun contrôle de l'en-tête Host, un site tiers pouvait viser `127.0.0.1`. | `Host: rebind.attacker.example` accepté. | `TrustedHostMiddleware` (`--allowed-host` pour l'intranet), pages non encadrables (`X-Frame-Options: DENY`), `/docs` et `/openapi.json` fermés. | 5d4aa26 |
| C8 | Élevée | Épuisement de ressources : aucune limite de pages, de taille de page, de pixels, de trames TIFF, ni de délai Tesseract. Un PDF de 0,9 Mo et 2 000 pages, ou une page de 14 400 pt, bloquait le travailleur. | Mesures faites pendant l'audit (fichiers forgés, non conservés) : PDF de 2 000 pages accepté ; PNG 13 000² sous la limite de Pillow. Rejouées par `tests/test_ocr_security.py::test_*_fail_fast`. | Limites vérifiées sur les métadonnées avant tout rendu (`ocr/limits.py`, `ocr/settings.py`) : 50 pages, 2 000 pt, 40 Mpx, 50 trames, Tesseract 60 s. | 8ae11a6 |
| C9 | Élevée | Doublon renvoyé sous un autre numéro (« FAC-001-B ») non détecté : les doublons ne comparaient que fournisseur + numéro. | `rules.not_duplicate` seul. | `possible_duplicate` : même fournisseur, même total, à 45 jours près, autre numéro. | 8148b21 |
| C10 | Moyenne | Une panne passagère d'Ollama mettait le document en échec définitif. | Eval-2 : 2 échecs par délai dépassé, relancés à la main. | Remise en file jusqu'à `MAX_ATTEMPTS`, avec attente croissante (l'attente elle-même n'est pas testée). | 8148b21 |
| C11 | Moyenne | Le motif de secours de l'IBAN traversait les fins de ligne (« IBAN … 606 » + « BIC … » sur la ligne suivante = IBAN faux). | `tests/test_patterns.py::test_iban_stops_at_end_of_line` échouait. | Motifs limités à la ligne ; IBAN coupé au plus long préfixe dont la clé est valide. | 8148b21 |
| C12 | Moyenne | « Confiance » affichée comme un pourcentage alors que ce n'est pas une probabilité calibrée (1,0 pour toute couche texte). | `document.html`. | Renommée « ancrage », avec une infobulle qui dit ce que c'est. Elle reste affichée en pourcentage. | 5d4aa26 |

## Corrigé après l'audit (phase 3)

Un relecteur neuf a passé le projet en revue (62 pistes notées). Ce qui pouvait être corrigé sans
compte payant, sans facture réelle et sans décision commerciale l'a été, test d'abord.

| # | Limite d'origine | Correctif | Commit |
|---|---|---|---|
| P1 | O21 : pas de migrations ni de sauvegarde | Schéma versionné par `PRAGMA user_version`, migrations numérotées appliquées dans une transaction ; `invoice-ai backup --out DOSSIER` (API de sauvegarde de SQLite + fichiers, sans la clé de session). | 5b13974 |
| P2 | O32 : comptes impossibles à révoquer | `invoice-ai user disable / enable / passwd / role / list`. Chaque changement de compte invalide ses sessions (numéro de version vérifié à chaque requête). Mot de passe de 12 caractères au moins. La clé de session est dans un fichier `session.key` (droits 600), plus dans la base : une copie de la base ne permet plus de forger une session. | 5b13974 |
| P3 | O20 : connexions illimitées | 5 échecs bloquent le compte 15 minutes (429), échecs journalisés. | 5b13974 |
| P4 | O31, C5, C6 : un seul approbateur suffisait | Dès qu'un signe de fraude apparaît (IBAN nouveau ou changé, texte caché, couche texte contredite, doublon, identité du fournisseur corrigée à la main), il faut deux approbateurs distincts, dont un qui n'a pas corrigé l'identité. Les signes sont cumulés sur toute la vie du document : renommer le fournisseur n'efface pas un IBAN changé. Toute correction efface les approbations déjà données. Statut, approbations et verrou sont décidés dans une seule transaction : une révision tardive ne peut plus réécrire une facture approuvée. | 56c54e6 |
| P5 | O30, O5 : texte invisible posé sur de l'encre, PDF mixte | Sur une page à couche texte qui contient un IBAN ou un n° de TVA, l'image est relue par Tesseract ; un identifiant de la couche texte absent du rendu donne une erreur `text_layer_mismatch`. Le gris clair reste visible. Chaque page d'un PDF est lue à sa façon (couche texte ou OCR). Coût mesuré : +0,36 s par page qui porte un identifiant ; 0 faux positif sur 49 factures synthétiques. Limites levées (C4, `tests/test_antifraude_c4.py`) : un n° de TVA intracommunautaire sans étiquette est relu (pas un SIREN ou SIRET nu, donc pas d'OCR en plus sur une page sans identifiant) ; un IBAN de clé juste à 1 ou 2 caractères près, même confondables, de celui lu sur le rendu est signalé, car une faute de lecture casse la clé. Limite restante : si Tesseract lit mal l'IBAN dessiné, l'IBAN proche passe encore. | c93ccc7 |
| P6 | C10 : l'attente bloquait la file | Après une panne d'Ollama, le document attend son heure de reprise (`retry_after`) pendant que les autres passent. | a41414b |
| P7 | O16 : injection de consigne | Texte de la facture entre balises `<invoice>` qu'il ne peut pas refermer, consigne qui dit que c'est une donnée. | a41414b |
| P8 | O6 : document trop long tronqué en silence | Taille estimée avant l'appel ; au-delà de la fenêtre du modèle, échec explicite (« à découper ou à saisir à la main »). | a41414b |
| P9 | O24 : aucune supervision | `GET /health` sans session : base, modèle, nombre de documents en file et en échec ; 503 si dégradé. Aucune donnée de facture. Journal écrit dans `data/invoice-ai.log` (rotation). | a41414b, 5b13974 |
| P10 | O28 (en partie) : pas de seuil | `serve --auto-approve-max` (10 000 par défaut) : au-delà, un humain approuve toujours. | 8bd4607 |
| P11 | Nouveau : taux de TVA fantaisiste | Un fournisseur français dont le taux n'est pas un taux légal (métropole, DOM, Corse) est signalé (`unusual_vat_rate`). | 8bd4607 |
| P12 | O9 (en partie) | Lignes de la facture affichées en lecture seule dans la page de révision ; toujours pas modifiables. | 8bd4607 |

Une relecture neuve de ces correctifs a trouvé 12 défauts ; 9 sont corrigés (commit 9b8eee9 :
IBAN à tirets ou coupé sur deux lignes, signes de fraude des anciens documents, approbation d'un
compte désactivé, taille du second essai, balises avec attributs, déconnexion, document bloqué
« en cours », limite d'essais non atomique). Restent ouverts :

| # | Gravité | Limite | Comment la régler |
|---|---|---|---|
| O33 | Moyenne | Ollama arrêté : chaque document déposé passe en échec après 3 essais (environ 30 s) et doit être redéposé. Le démarrage l'annonce dans le journal. | Ne pas compter une tentative quand le modèle est injoignable ; bouton « relancer » sur un document en échec. |
| O34 | Faible | Perte d'écriture : la révision part d'une facture lue hors transaction ; deux corrections simultanées, la dernière écrase l'autre (le journal des corrections garde les deux). | Numéro de version de l'extraction comparé dans l'`UPDATE`, 409 si changé. |
| O35 | Faible | Limite d'essais par compte seulement : un mot de passe essayé sur tous les comptes n'est pas freiné ; un flot de noms au hasard peut faire oublier les échecs anciens d'un compte. | Limite par adresse IP (derrière le proxy, en-tête de confiance), alerte au-delà d'un seuil global. |
| O36 | Faible | `/health` sans session donne le volume de la file et lance une sonde vers Ollama à chaque appel. | Réponse mise en cache quelques secondes, ou accès réservé au réseau de supervision. |

## Mesures faites après l'audit (O12)

Mesurées une seule fois, sans réglage ensuite, avec le code d'avant la phase 3 (la double
approbation et la relecture OCR de la couche texte enverraient plus de factures en révision).

| Lot | Documents | Erreurs silencieuses | Borne haute 95 % du taux d'erreur des approuvées | Rappel des anomalies | Exactitude des champs | Approuvées seules | Propres envoyées en révision | Échecs |
|---|---|---|---|---|---|---|---|---|
| Gabarits inconnus (`data/ood`, rapport eval-3) | 15 | 0 | 95 % (1 seule approuvée : la mesure ne dit rien) | — (aucune anomalie plantée) | 96 % | 1 | 93 % | 0 |
| Lot tenu à l'écart (graine 2027, rapport eval-4) | 60 | **1** | 18 % (24 approuvées) | 94 % (`invalid_vat` 2/3) | 94 % | 24 | 41 % | 2 (délai Ollama) |

- **« 0 erreur silencieuse » ne tient plus** : sur le lot tenu à l'écart, un scan (`inv-0050.png`)
  a été approuvé avec un numéro de facture faux. Relancé après coup, le même document part en
  révision (numéro absent) : la sortie du modèle n'est pas stable d'un passage à l'autre. Cause non
  élucidée.
- Sur des gabarits inconnus, l'outil reste prudent (93 % des factures propres en révision,
  surtout `not_grounded` et `new_vendor_iban`) : il ne fait pas gagner de temps sur une mise en
  page qu'il n'a jamais vue.
- Les scans sont le point faible (date à 60 %, n° de TVA à 60 % sur gabarits inconnus).

## Points fallacieux (ce que le projet affirmait et qui ne tenait pas)

| # | Affirmation | Pourquoi c'est trompeur | Correction |
|---|---|---|---|
| F1 | « 0 erreur silencieuse » (README, eval-2) | Sur 19 factures approuvées, 0 erreur ne prouve pas grand-chose : la borne haute à 95 % du vrai taux d'erreur est **14,6 %** (Clopper-Pearson unilatéral). | Le banc calcule désormais cette borne (`evaluation.upper_bound`) ; le rapport eval-2 déjà publié ne la contient pas. |
| F2 | « 12/12 anomalies plantées envoyées en révision (100 %) » | Le rappel comptait **toute** révision, même pour une autre raison (une facture partie en révision pour une confiance OCR basse comptait comme anomalie détectée). Les 8 types d'anomalie correspondent un pour un aux règles écrites pour les attraper : le banc teste les règles contre elles-mêmes. 12 cas donnent une borne basse de rappel d'environ 78 %. | Le rappel exige maintenant le code attendu (`Case.caught`). Le 12/12 n'a pas été remesuré avec cette définition (O12). Reste ouvert : planter des anomalies que les règles ne connaissent pas (O13). |
| F3 | « Erreurs silencieuses = 0 » excluait l'IBAN | Un IBAN faux approuvé, c'est un paiement chez quelqu'un d'autre ; il n'était pas compté. | `SILENT_FIELDS` inclut `vendor.iban`. |
| F4 | Banc réglé sur son jeu de test | `domain/patterns.py` cite eval-1 pour justifier un correctif, et eval-2 tourne sur le même lot : les chiffres d'eval-2 sont optimistes. | Un lot tenu à l'écart (autre graine) doit être mesuré une seule fois (O12). |
| F5 | « Vérifie que chaque valeur figure vraiment sur le document » (README l. 21) | Seuls 10 champs sont ancrés (`grounding.GROUNDED_FIELDS`) : ni le client, ni les lignes, ni le taux, ni la devise. | README corrigé. |
| F6 | « Pour une équipe qui en reçoit des centaines par jour » (README l. 3) | Possible sur le papier (16 s par facture, environ 225 par heure en série sur une RTX 3070), mais jamais mesuré : pas de test de charge, un seul GPU, Ollama en série, et les pannes ou les factures longues ne sont pas comptées. | README reformulé ; mesure de débit à faire (O23). |
| F7 | « Approuve seul les factures sûres » (README l. 23) | « Sûres » au sens des règles connues, sur des factures synthétiques. Une fraude que les règles ne connaissent pas est approuvée. | Formulation corrigée. |
| F8 | Les factures du banc ressemblent à des vraies | 3 gabarits (dont deux miroirs), une page, 1 à 5 lignes, un seul taux de TVA, 8 fournisseurs, pas de mentions légales. Aucune facture réelle. | `scripts/probes/ood_templates.py` produit 3 gabarits inconnus (mentions légales, « Net à payer », multi-page). Mesure bloquée, voir O12. |

## Limites ouvertes

### Produit et données

| # | Gravité | Limite | Preuve | Comment la régler |
|---|---|---|---|---|
| O1 | Élevée | Un seul taux de TVA par facture. Une facture à 20 % et 5,5 % part toujours en révision, et `parse_rate` prend le premier taux trouvé sans le dire. | `models.Invoice.tax_rate: Decimal`, `normalize.parse_rate` (l. 219). | Ventilation de TVA par taux (`tax_breakdown: list[{rate, base, amount}]`), règles par taux. |
| O2 | Élevée | Avoirs non gérés : un total négatif n'est qu'un avertissement, pas de lien vers la facture d'origine. | `rules.total_positive` (l. 278). | Type de document (facture, avoir, acompte), champ `refers_to`, règles propres. |
| O3 | Élevée | Mentions françaises absentes : SIREN/SIRET, RCS, escompte, pénalités de retard, indemnité de 40 €, et les nouvelles mentions de la réforme (SIREN du client, adresse de livraison, catégorie d'opération, option TVA sur les débits). | `models.Invoice`. | Ajouter ces champs, ancrés et contrôlés (clé Luhn du SIREN/SIRET). |
| O4 | Élevée | Acomptes, « Net à payer », remise globale non modélisés : le total à payer peut différer du TTC. | `models.Invoice`. | Champs `prepaid` et `amount_due`, règle TTC − acomptes = net à payer. |
| O5 | Corrigé (P5) | PDF mixte : si une page a du texte, les pages scannées ne passent pas par l'OCR. | `ocr/pdf.has_text_layer` (l. 40). | Décision par page. |
| O6 | Corrigé (P8) | Fenêtre du LLM de 8 192 jetons, sans contrôle de dépassement : une longue facture est tronquée sans le savoir. | `extraction/ollama.py` l. 30. | Compter les jetons avant l'appel ; découper par page ou signaler. |
| O7 | Moyenne | Langues : français et anglais seulement. Une date allemande est ambiguë. | `models.Language = Literal["fr", "en"]`. | Ajouter de, es, it, nl avec les formats de date et de montant correspondants. |
| O8 | Moyenne | Client non ancré, et rien ne vérifie que la facture est bien adressée à l'entreprise. | `grounding.GROUNDED_FIELDS`. | Paramétrer les entités du client (raison sociale, SIREN, TVA) et vérifier le destinataire. |
| O9 | Moyenne, en partie (P12) | Lignes et adresse du client non modifiables dans la page de révision (l'adresse du fournisseur l'est). | `api.app.EDITABLE_FIELDS`. | Édition des lignes, avec recalcul des contrôles. |
| O10 | Moyenne | Le motif de secours de la TVA prend le premier numéro étiqueté « TVA », qui peut être celui du client s'il n'est pas marqué « client ». | `domain/patterns.py`. | Ne chercher que dans le bloc fournisseur (positions des mots) ; comparer au n° de TVA du client paramétré. |
| O11 | Faible | Doublons rapprochés par le nom normalisé du fournisseur : un changement de raison sociale casse le rapprochement. | `storage.db.match_key`. | Table fournisseurs avec identifiants (SIREN, TVA). |

### Mesure

| # | Gravité | Limite | Comment la régler |
|---|---|---|---|
| O12 | Faite (voir « Mesures ») | Mesure sur gabarits inconnus et sur un lot tenu à l'écart **non faite** : Ollama était bloqué pendant l'audit (un autre modèle coincé en « Stopping… », chaque requête expirait à 180 s). | `python scripts/probes/ood_templates.py data/ood 15 && invoice-ai eval data/ood` puis `invoice-ai synth --n 60 --seed 2027 --out data/heldout && invoice-ai eval data/heldout`, une seule fois, sans réglage ensuite. |
| O13 | Élevée | Anomalies plantées = règles existantes (banc circulaire), `invalid_vat` jamais plantée. | Planter des anomalies hors règles (montant d'une ligne modifié avec total cohérent, fournisseur inconnu au bon IBAN, date future proche) et mesurer ce qui passe. |
| O14 | Élevée | Aucune facture réelle. | Constituer avec un client pilote un lot anonymisé de 200 à 500 factures annotées ; publier précision par champ et taux d'erreur silencieuse avec intervalles. |
| O15 | Moyenne | Taux de révision des factures propres : 27 % sur eval-2, et la première facture de chaque fournisseur part désormais en révision (C2). | Import initial des IBAN connus (fichier fournisseurs de la comptabilité) pour éviter cette vague de révisions au démarrage. |

### Sécurité restante

| # | Gravité | Limite | Comment la régler |
|---|---|---|---|
| O16 | Corrigé (P7) | Injection de consigne : le texte du document est donné au LLM sans délimiteurs. Les règles et l'ancrage limitent l'effet (une valeur inventée n'est pas ancrée), mais pas tout. | Délimiter le texte, rappeler dans la consigne qu'il s'agit de données ; test avec une facture qui contient « ignore les consignes ». |
| O17 | Corrigé (boucle, C2) | Journal d'audit modifiable : pas de chaînage, `INSERT OR REPLACE` sur les extractions. | Table `audit_log` chaînée par SHA-256 (événements, corrections, approbations) ; `UPDATE` et `DELETE` refusés par déclencheurs sur `audit_log`, `events` et `corrections` ; `invoice-ai audit verify` détecte une entrée modifiée, supprimée ou insérée (`tests/test_audit_log.py`). Limites : une troncature en fin de chaîne ne se voit que si l'empreinte de tête a été notée ailleurs ; l'extraction courante reste modifiable (chaque correction, elle, est journalisée). |
| O18 | Moyenne | RGPD : base et fichiers en clair, texte OCR complet conservé, ni suppression ni durée de rétention, erreurs d'Ollama journalisées avec le corps de réponse. | Durée de rétention paramétrable et purge, chiffrement du disque documenté, registre des traitements, suppression sur demande. |
| O19 | Faible | Chaîne d'approvisionnement : dépendances en `>=` sans fichier de verrouillage, actions GitHub épinglées par étiquette. `INVOICE_AI_OLLAMA_URL` accepte un serveur distant en http. | Fichier de verrouillage (`uv lock` ou `pip-tools`), actions épinglées par empreinte, refus d'une URL distante non https. |
| O20 | Corrigé (P3) | Pas de limitation des tentatives de connexion. | Limite par compte et par adresse, journalisée. |
| O30 | Corrigé (P5) | Texte invisible posé sur de l'encre (sur un logo, ou en blanc sur l'IBAN légitime) : `ocr/visibility.py` ne mesure que l'encre dans la boîte du mot, il est gardé. Les tests ne couvrent que du texte caché sur une zone vide. | Lire la couleur de remplissage et le mode de rendu de chaque caractère (API objet de PDFium) au lieu de l'encre sous la boîte ; test avec texte blanc posé sur un logo. |
| O31 | Corrigé (P4) | Un seul approbateur peut approuver une facture marquée `iban_changed`, `hidden_text` ou `duplicate` en tapant une raison quelconque, et `new_vendor_iban` ou `possible_duplicate` (avertissements) sans raison. Les quatre yeux ne couvrent que l'IBAN tapé à la main. Un fraudeur qui change aussi le nom et le n° de TVA du fournisseur ne déclenche que l'avertissement. | Double approbation obligatoire pour ces motifs ; un nouvel IBAN ne devient « connu » qu'après confirmation hors bande enregistrée. |
| O32 | Corrigé (P2) | Comptes : création seulement. Ni désactivation, ni suppression, ni changement de mot de passe ou de rôle ; une session signée ne peut pas être révoquée avant 10 h. Un salarié qui part garde l'accès. | Commandes `user disable / passwd / role`, numéro de version de session par compte vérifié à chaque requête. |

### Exploitation

| # | Gravité | Limite | Comment la régler |
|---|---|---|---|
| O21 | Corrigé (P1) | Pas de migrations de schéma (`CREATE TABLE IF NOT EXISTS` seulement) ni de sauvegarde. Une mise à jour qui ajoute une colonne casse les installations existantes. | `PRAGMA user_version` et migrations numérotées testées ; commande `invoice-ai backup` (API de sauvegarde de SQLite). |
| O22 | Élevée | Installation lourde (Python, Tesseract, Ollama, modèle de 4,7 Go, GPU conseillé), sans paquet ni service. | Image Docker Compose (application + Ollama), service Windows/systemd, vérification de l'installation au démarrage. |
| O23 | Moyenne | Débit : un processus, travailleurs en fils, Ollama en série ; aucune mesure de charge. | Mesurer factures/heure sur le matériel cible ; file et travailleurs séparés si besoin. |
| O24 | En partie (P9 : /health, pas de métriques) | Aucune supervision : pas de `/health`, pas de métriques, Ollama non vérifié au démarrage. | Points `/health` et `/metrics`, alerte quand la file grossit ou qu'Ollama ne répond plus. |
| O25 | Faible | Liste limitée aux 200 derniers documents, sans pagination ni recherche ; dates affichées en UTC brut. | Pagination, recherche, fuseau Europe/Paris. |

### Fonctions attendues par un service comptable

| # | Gravité | Manque | Comment le régler |
|---|---|---|---|
| O26 | Élevée | Export comptable : ni FEC, ni CSV, ni connecteur (Sage, Cegid, Pennylane, EBP). Sans export, l'outil ne fait gagner aucun temps. | Export CSV paramétrable puis écritures d'achat (compte de charge, TVA déductible, compte fournisseur). |
| O27 | Élevée | Réception : envoi manuel seulement. Ni boîte mail (IMAP), ni dossier surveillé, ni lecture du XML Factur-X embarqué. | Lecture du Factur-X (le XML fait foi, sans OCR), puis IMAP et dossier surveillé. |
| O28 | Moyenne, en partie (P10) | Pas de rapprochement avec les bons de commande ni de circuit de validation (seuils, plusieurs niveaux), pas de statut « rejetée ». | Statut rejeté, circuit par montant, rapprochement commande/réception. |
| O29 | Faible | Les corrections humaines ne servent jamais à améliorer l'extraction ; pas de notifications. | Exemples par fournisseur dans la consigne ; notification des factures en attente. |

## Marché et réglementation

- **Réception obligatoire depuis le 1er septembre 2026** : toutes les entreprises assujetties à la TVA
  doivent pouvoir recevoir des factures électroniques par une plateforme agréée par la DGFiP.
- **Émission** : obligatoire depuis le 1er septembre 2026 pour les grandes entreprises et les ETI ;
  le 1er septembre 2027 pour les PME et micro-entreprises. Le e-reporting suit le même calendrier.
- **Format** : la facture électronique est une donnée structurée (Factur-X, UBL ou CII), pas un PDF.
  Les nouvelles mentions obligatoires doivent figurer dans cette donnée.
- Des amendes sont prévues en cas de manquement ; leurs montants diffèrent selon les sources
  consultées et n'ont pas été vérifiés ici.

Sources : service-public.gouv.fr (actualité A15683 et fiche F31808), economie.gouv.fr (page de la
réforme), impots.gouv.fr (FAQ facturation électronique et données de facture).

**Conséquence.** Pour les factures entre entreprises françaises, l'OCR deviendra un cas résiduel :
la donnée arrivera structurée. Le marché qui reste :

- les fournisseurs étrangers (hors réforme), les tickets et notes de frais ;
- la période de transition (PME jusqu'en septembre 2027) ;
- le contrôle des factures reçues, même structurées : IBAN, doublons, cohérence, circuit
  d'approbation. Les contrôles de cet outil gardent leur valeur sur une donnée structurée.

Repositionnement conseillé : lire d'abord le Factur-X, UBL et CII (le XML fait foi), garder l'OCR
pour le reste, et se brancher derrière une plateforme agréée ou un logiciel comptable plutôt que de
les concurrencer. Concurrents à étudier (non analysés dans cet audit) : Yooz, Pennylane, Dext,
Libeo, Mindee, Rossum.

## Feuille de route conseillée

1. Mesure sur factures réelles (O14) et anomalies hors règles (O13) : la seule erreur silencieuse mesurée vient d'un scan.
2. Lecture Factur-X / UBL / CII (O27) et export comptable (O26) : sans eux, pas de valeur vendable.
3. Modèle de facture français complet : TVA multi-taux, avoirs, acomptes, mentions (O1 à O4).
4. Exploitation : paquet Docker, métriques (O22, O24).
5. RGPD et journal infalsifiable (O17, O18), puis le reste par gravité.

## Rejouer l'audit

```bash
.venv/Scripts/python scripts/check.py                       # tests des correctifs C1 à C12
python scripts/probes/hidden_text.py data/hidden            # factures à IBAN invisible
.venv/Scripts/invoice-ai ocr data/hidden/b-cache-seul.pdf   # l'IBAN fraudeur n'est plus lu
python scripts/probes/ood_templates.py data/ood 15          # gabarits inconnus
.venv/Scripts/invoice-ai eval data/ood                      # nécessite Ollama et qwen2.5:7b
```
