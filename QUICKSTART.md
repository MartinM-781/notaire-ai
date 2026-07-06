# NotaireAI — Mode d'emploi (5 minutes)

Bonjour ! Tu viens de recevoir un dossier `notaire-ai-demo` à tester. Voici comment l'utiliser.

## Ce que c'est

NotaireAI est un prototype d'assistant IA pour cabinet notarial. Il lit des emails, propose une catégorie ("demande de RDV", "question dossier", "spam"...), génère un brouillon de réponse en français notarial, et propose des créneaux de rendez-vous.

**Pour cette démo, l'app n'est connectée à AUCUNE de tes boîtes mail réelles.** Tu verras 15 emails fictifs déjà fournis (donation, succession, vente, PACS, etc.) pour évaluer la qualité de l'IA en toute sécurité. Aucune de tes données ne sort de ton ordinateur.

## Installation (à faire une seule fois)

1. **Décompresse** le fichier `notaire-ai-demo.zip` dans un dossier de ton choix (par exemple le Bureau ou Documents).
2. Ouvre le dossier décompressé.
3. **Double-clique sur `install.bat`**.

Une fenêtre noire (terminal Windows) va s'ouvrir et installer Python + les dépendances. Ça prend 2 à 3 minutes la première fois.

- Si tu n'as pas Python sur ton ordinateur, le script ouvrira automatiquement la page de téléchargement. Installe Python (clique impérativement sur "Add Python to PATH" pendant l'installation), puis relance `install.bat`.
- Quand tu vois "Installation terminée !", appuie sur n'importe quelle touche pour fermer.

## Lancer l'application

**Tu as 2 raccourcis sur ton Bureau** après l'install :
- 📨 **NotaireAI** — démarre l'app
- ⏹ **Arrêter NotaireAI** — l'arrête proprement

**Pour utiliser** :
1. Double-clique sur le raccourci **NotaireAI** sur ton Bureau.
2. Une petite fenêtre noire s'ouvre puis se minimise dans la barre des tâches en bas (titre : *"NotaireAI (ne pas fermer cette fenêtre)"*). C'est le serveur, laisse-la, c'est normal.
3. Ton navigateur s'ouvre tout seul sur `http://localhost:8765` au bout de quelques secondes.

**Si le navigateur ne s'ouvre pas tout seul** : ouvre Chrome ou Edge et tape `http://localhost:8765` dans la barre d'adresse.

**Pour arrêter** :
- Double-clique sur le raccourci **Arrêter NotaireAI** sur ton Bureau.
- OU clique sur la fenêtre minimisée dans la barre des tâches et ferme-la (croix rouge).

**Pour relancer plus tard** : juste le raccourci NotaireAI à nouveau, l'install est définitive.

## Première étape : personnalise ta signature

En haut à droite, clique **⚙ Paramètres**. Renseigne :
- **Nom de l'étude** (ex : `Étude Dupont & Associés`)
- **Nom du notaire** (ex : `Maître Sophie Dupont`)
- **Titre / fonction** (ex : `Notaire associée`)
- Optionnel : adresse, téléphone, email, mention de chambre.

L'aperçu en bas du formulaire te montre comment l'IA signera tes brouillons. Clique **Enregistrer**.

## Comment utiliser

L'écran est divisé en trois colonnes :

**À gauche : la boîte de réception**
- 15 emails fictifs apparaissent (Sophie Martin, Mme Garnier, etc.).
- Clique sur un email pour le sélectionner.

**Au centre : analyse et brouillon**
- En haut, le mail original.
- Au milieu, la catégorie détectée par l'IA et un résumé.
- En bas, un **brouillon de réponse éditable**. Tu peux le modifier, le réécrire complètement, ou le laisser tel quel.

**À droite : créneaux suggérés**
- Pour les demandes de rendez-vous, l'IA propose 2-3 créneaux.
- Clique sur un créneau pour le sélectionner.

**Boutons en bas du panneau central** :
- **Valider et envoyer** : confirme la réponse (en mode démo, rien n'est réellement envoyé — c'est simulé).
- **Re-générer brouillon IA** : si tu n'aimes pas le brouillon, redemande à l'IA.
- **Analyser ma version** : si tu modifies le brouillon et écris ton propre créneau (genre "le vendredi 5 juin à 14h"), l'IA relit ton texte et met à jour les créneaux de droite. Cette ré-analyse se fait aussi automatiquement quand tu arrêtes de taper.
- **Ignorer** : passer au suivant sans réponse.

## Ce qu'on cherche comme feedback

L'idée est d'évaluer la **qualité IA pour un usage notarial**. Mes questions principales :

- Les catégories sont-elles bien détectées ?
- Les brouillons sont-ils utilisables en l'état ? Ou il faut trop les retoucher ?
- Le français notarial est-il correct ? Y a-t-il des tournures absurdes, des engagements trop fermes, des erreurs juridiques ?
- Les créneaux proposés ont-ils du sens (horaires d'ouverture, durées) ?
- Globalement, est-ce qu'un outil comme ça pourrait te faire gagner du temps en vrai ?

N'hésite pas à noter tes remarques au fil de l'eau et à me les renvoyer (capture d'écran, mail, vocal...).

## Arrêter / désinstaller

- Pour **arrêter** : ferme la fenêtre noire (le terminal) ou Ctrl+C dedans.
- Pour **relancer plus tard** : juste `run.bat`.
- Pour **désinstaller** : supprime le dossier `notaire-ai-demo`, c'est tout. Aucun fichier n'est laissé sur ton système.

## Limitations connues de cette démo

- Aucune connexion à un vrai mail ni à un vrai calendrier (volontairement, pour ne pas toucher à tes données pro).
- Aucune intégration avec un logiciel métier (Genapi, Fiducial, etc.).
- Aucune sécurité production : c'est un MVP local de test, pas un produit déployé. Pour ça il faudrait OAuth, hébergement UE, DPA Anthropic, RGPD, etc.

## Problèmes courants

- **"Python n'est pas reconnu"** → tu as installé Python sans cocher "Add to PATH". Désinstalle, réinstalle en cochant la case, relance `install.bat`.
- **Port 8765 déjà utilisé** → un autre programme l'occupe. Ferme-le et réessaie.
- **L'IA met trop de temps** → c'est normal au premier clic (2-5 sec par mail). Si > 30 sec, vérifie ta connexion Internet.
- **Brouillon vide ou bizarre** → la clé API Claude fournie a peut-être expiré ou atteint sa limite. Dis-le moi.

Merci de prendre le temps de tester !
