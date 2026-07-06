# NotaireAI — Boîte de réception assistée pour cabinet notarial

[![CI](https://github.com/MartinM-781/notaire-ai/actions/workflows/ci.yml/badge.svg)](https://github.com/MartinM-781/notaire-ai/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.10%2B-blue)
![FastAPI](https://img.shields.io/badge/FastAPI-0.110%2B-009688)
![Claude](https://img.shields.io/badge/LLM-Claude%20Sonnet-d97757)

Assistant IA qui lit les emails entrants d'une étude notariale, les **catégorise** (demande de RDV, succession, transmission de pièces, spam…), rédige un **brouillon de réponse en français notarial**, propose des **créneaux de rendez-vous** compatibles avec l'agenda réel du notaire, et **apprend de ses corrections**.

Rien ne part sans validation humaine : le notaire relit, modifie, puis valide chaque réponse.

![Interface NotaireAI](docs/screenshot.png)

## Fonctionnalités

- **Catégorisation automatique** des emails en 10 catégories métier (demande de RDV, question dossier, transmission de pièces, question juridique, relance, devis, spam…).
- **Brouillon de réponse** en français notarial généré par Claude, avec sortie structurée fiable (*tool use* forcé sur un JSON schema strict — pas de parsing fragile).
- **Proposition de créneaux** : l'IA lit les disponibilités réelles (free/busy Outlook ou Google Calendar) et propose des créneaux en horaires d'ouverture. À la validation, l'événement est créé dans le vrai calendrier.
- **Connexion boîte mail réelle** au choix : **Outlook via Microsoft Graph** (OAuth), **Gmail via l'API Google** (OAuth), ou **IMAP/SMTP** générique. Ou aucun : un jeu de 15 emails simulés permet de tester sans rien connecter.
- **Boucle d'apprentissage** : chaque brouillon corrigé par le notaire est stocké et réinjecté en exemples *few-shot* pour les prochains emails de la même catégorie. Les consignes de réécriture ("plus court", "jamais de montant ferme"…) sont distillées en règles de style permanentes, gérables depuis l'interface.
- **Multi-utilisateurs** : comptes email + mot de passe, isolation stricte des données par utilisateur.
- **Ré-analyse de la version du notaire** : s'il écrit lui-même un créneau dans sa réponse ("je vous propose vendredi à 15h"), l'IA l'extrait et le synchronise avec le calendrier.
- **Fonctionne sans clé API** : bascule sur une heuristique locale (mode "stub") pour tester l'interface.

## Sécurité et confidentialité

Le courrier d'un notaire relève du secret professionnel ; le stockage a été conçu en conséquence :

- **Chiffrement au repos par utilisateur** : les corps de mails, brouillons, tokens OAuth et paramètres sont chiffrés (Fernet/AES) avec une clé **dérivée du mot de passe de l'utilisateur** (PBKDF2, 250 000 itérations). Ni la base SQLite ni l'administrateur du serveur ne peuvent lire ces données sans le mot de passe — la clé n'existe qu'en RAM, entre le login et le logout.
- **Mots de passe hashés bcrypt** (12 rounds), messages d'erreur volontairement vagues (pas d'énumération d'emails).
- **Rate limiting** sur le login (5 essais / 15 min / IP).
- **Journal d'audit** append-only (connexions, envois, suppressions), consultable par l'utilisateur.
- **Droit à l'effacement (RGPD)** : suppression de compte en un appel, avec purge de toutes les données et anonymisation de l'audit.
- **Aucun envoi automatique** : tout passe par la validation explicite du notaire.

⚠️ Cela reste un **MVP de validation produit**, pas une version production : voir la [roadmap](#limites-connues--roadmap).

## Démarrage rapide

```bash
git clone https://github.com/MartinM-781/notaire-ai.git
cd notaire-ai
python -m venv .venv
.venv\Scripts\activate          # Windows  (Linux/macOS : source .venv/bin/activate)
pip install -r requirements.txt
copy .env.example .env          # Linux/macOS : cp .env.example .env
uvicorn backend.main:app --reload --port 8765
```

Ouvre **http://localhost:8765**, crée un compte, et c'est parti : 15 emails simulés (donation, succession, vente, PACS, spam…) sont fournis.

- **Avec une clé Claude** (`ANTHROPIC_API_KEY` dans `.env`) : analyses et brouillons réels.
- **Sans clé** : mode "stub" heuristique, suffisant pour découvrir l'interface (bandeau jaune affiché).

Sous Windows, `install.bat` automatise tout (détection Python, venv, dépendances, raccourcis Bureau) et `run.bat` lance l'app.

## Architecture

```
notaire-ai/
├── backend/
│   ├── main.py             FastAPI : emails, validation, calendrier, settings, audit
│   ├── llm.py              Couche Claude (tool use JSON schema) + fallback stub
│   ├── auth.py             Signup/login (bcrypt, sessions signées)
│   ├── crypto.py           Chiffrement par utilisateur (PBKDF2 → Fernet, clé en RAM)
│   ├── storage.py          SQLite : analyses, corrections, événements, audit (chiffrés)
│   ├── microsoft_graph.py  Outlook : lecture, envoi, free/busy, événements (OAuth)
│   ├── gmail.py            Gmail : lecture, envoi (OAuth)
│   ├── google_calendar.py  Google Calendar : free/busy, création d'événements
│   ├── mail_imap.py        Fallback IMAP/SMTP générique
│   └── models.py           Modèles Pydantic (Email, Analysis, RdvProposal…)
├── frontend/
│   ├── index.html          Interface 3 colonnes (inbox / brouillon / agenda)
│   └── login.html          Connexion / création de compte
├── data/emails*.json       Jeux d'emails simulés (100 % fictifs)
├── tests/                  44 tests pytest (API, auth, crypto, heuristiques)
└── send_test_mails.py      Seed d'une vraie boîte avec les scénarios de test
```

### Choix techniques

- **Claude Sonnet** plutôt qu'OpenAI : meilleur français juridique, plus prudent, meilleur respect des consignes longues (style notarial).
- **Tool use forcé** pour la sortie : Claude doit appeler un outil `submit_analysis` défini par un JSON schema strict → du JSON propre, sans regex de rattrapage.
- **Few-shot plutôt que fine-tuning** pour l'apprentissage : coût quasi nul, débogage trivial, et suffisant en dessous de ~100 corrections. Évolution naturelle : RAG vectoriel (pgvector) au-delà.
- **SQLite** pour le MVP, à remplacer par PostgreSQL en production.

## Connecter une vraie boîte mail

### Outlook (Microsoft Graph — recommandé)

1. [portal.azure.com](https://portal.azure.com) → Entra ID → App registrations → New registration (comptes multi-tenant + personnels).
2. Redirect URI (Web) : `http://localhost:8765/auth/microsoft/callback`.
3. Certificates & secrets → New client secret.
4. Dans `.env` : `MAIL_MODE=graph`, `MICROSOFT_CLIENT_ID`, `MICROSOFT_CLIENT_SECRET`.
5. Relance l'app → bouton "Connecter Outlook" dans le header → OAuth → les mails réels remplacent les simulés. L'envoi, le free/busy et la création d'événements passent par le même compte.

### Gmail

1. [console.cloud.google.com](https://console.cloud.google.com) → APIs & Services → activer **Gmail API** (+ **Calendar API** si souhaité).
2. OAuth consent screen (External) → ajouter ton adresse en *Test user*.
3. Credentials → OAuth client ID (Web) → redirect URI `http://localhost:8765/auth/gmail/callback`.
4. Dans `.env` : `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`.

### IMAP/SMTP (générique)

`MAIL_MODE=imap` + identifiants dans `.env` (mot de passe d'application recommandé). Voir [.env.example](.env.example).

> ⚠️ `.env` et `client_secret.json` contiennent des secrets : ils sont dans le `.gitignore` et ne doivent **jamais** être commités.

### Seeder ta boîte avec les scénarios de test

```bash
python send_test_mails.py            # envoie les 15 scénarios dans ta boîte
python send_test_mails.py --only 3 --dry-run
```

## Tests

```bash
pip install -r requirements-dev.txt
pytest tests -v
```

44 tests couvrent l'API (mode simulé, aucun appel réseau), l'authentification (dont rate limiting), le chiffrement par utilisateur (y compris la vérification qu'aucune donnée en clair ne touche le disque), l'isolation entre utilisateurs et les heuristiques du mode stub.

## API

| Méthode | Route | Description |
|---|---|---|
| POST | `/auth/signup` · `/auth/login` · `/auth/logout` | Gestion de session |
| DELETE | `/auth/me` | Suppression de compte (RGPD) |
| GET | `/api/emails` | Liste des emails (+ catégorie si analysés) |
| POST | `/api/emails/{id}/process` | Catégorise + génère un brouillon |
| POST | `/api/emails/{id}/regenerate` | Régénère selon les consignes du notaire |
| POST | `/api/emails/{id}/reanalyze` | Extrait le créneau d'une réponse manuelle |
| POST | `/api/emails/{id}/validate` | Envoie, apprend si modifié, crée le RDV |
| GET/POST | `/api/calendar` | Événements |
| GET | `/api/learning` | Corrections stockées (few-shot) |
| GET/DELETE | `/api/style-rules` | Règles de style apprises |
| GET | `/api/audit` | Journal d'audit de l'utilisateur |
| GET/PUT | `/api/settings` | Paramètres de l'étude (signature…) |

## Limites connues / roadmap

- **Hébergement** : conçu pour tourner en local. Une prod exigerait un hébergement UE (RGPD), TLS, `https_only` sur les cookies, un DPA avec Anthropic (ou Claude via AWS Bedrock région Paris/Francfort).
- **Récupération de compte impossible par design** : les données étant chiffrées par le mot de passe, un mot de passe oublié = données perdues. Une prod ajouterait une clé de récupération séquestrée.
- **Logiciels métier** (Genapi/iNot, Fiducial…) : pas d'API ouverte ; l'approche réaliste serait un import CSV des dossiers pour que l'IA réponde avec le numéro de dossier et l'étape en cours.
- **Évaluation qualité** : panel de mails annotés + scoring précision/rappel par catégorie, relecture des brouillons par un notaire, garde-fous renforcés (jamais de montant définitif ni de conseil juridique tranché).
