# Modèle de clauses de sous-traitance (article 28 du RGPD)

À annexer au contrat d'installation et de maintenance d'invoice-ai. Ce modèle **n'est pas un avis
juridique** : à faire relire avant signature. Les passages entre crochets sont à compléter.

**Entre** *[client, raison sociale, SIREN]*, responsable de traitement (« le Client »),
**et** *[prestataire, raison sociale, SIREN]*, sous-traitant (« le Prestataire »).

## 1. Objet

Le Prestataire installe invoice-ai sur un serveur du Client, le met à jour et le dépanne. Le
traitement lui-même (lecture des factures, extraction, validation, export) tourne sur ce serveur,
sous le contrôle du Client. Le Prestataire n'accède aux données que pour ces interventions.

## 2. Description du traitement

Finalités, catégories de données et de personnes : celles du registre du Client
(`registre-des-traitements.md`). Durée : celle du contrat d'installation et de maintenance.

## 3. Obligations du Prestataire

Le Prestataire s'engage à :

1. ne traiter les données que sur instruction écrite du Client, y compris pour un transfert hors
   de l'Union européenne ; il informe le Client si une instruction lui semble contraire au RGPD ;
2. garantir la confidentialité des données et faire signer un engagement de confidentialité à
   toute personne qui intervient ;
3. n'accéder aux données qu'au moment d'une intervention demandée ou acceptée par le Client, et
   ne pas en garder de copie après l'intervention (pas de copie de la base ni des factures sur ses
   propres postes, sauf accord écrit pour un diagnostic, effacée à la fin de celui-ci) ;
4. ne pas activer l'option d'extraction par un service externe (Mistral) sans instruction écrite
   du Client ;
5. ne pas faire appel à un autre sous-traitant sans l'accord écrit préalable du Client ;
6. aider le Client à répondre aux demandes d'exercice des droits (effacement par
   `invoice-ai erase`, accès, rectification) ;
7. notifier au Client toute violation de données dont il a connaissance dans un délai de
   *[48]* heures, avec les informations utiles à la notification à la CNIL ;
8. aider le Client à mener une analyse d'impact si elle est requise ;
9. à la fin du contrat, au choix du Client, lui laisser l'outil en place ou effacer les copies
   qu'il détiendrait, et le lui confirmer par écrit ;
10. mettre à disposition du Client les informations nécessaires pour démontrer le respect de ces
    obligations, et permettre des audits.

## 4. Sécurité

Mesures fournies par l'outil : contrôle d'accès par rôle, journal d'audit chaîné et vérifiable,
quatre yeux sur les signes de fraude, purge automatique selon les durées de conservation,
journal applicatif sans données de facture. Mesures à la charge du Client : chiffrement du disque
du serveur (`chiffrement-du-disque.md`), sauvegardes, mises à jour du système, accès réseau
restreint.

## 5. Obligations du Client

Fournir les instructions de traitement, fixer les durées de conservation, tenir son registre,
informer les personnes concernées.

Fait à *[ville]*, le *[date]*, en deux exemplaires.
