# Export des dossiers XpFibre

Application Tkinter qui se connecte à `https://oc3.xpfibre.com`, lit le tableau des projets immobiliers
(`/projetimmobiliers/All`) et, pour chaque **Référence Dossier** :

- prend une **capture d'écran pleine page** de la page de détail ;
- télécharge les documents obligatoires dans `Documents Obligatoires/` ;
- télécharge les documents complémentaires dans `Documents Complementaires/`.

## Arborescence produite

```
exports/
├── index_exports.csv                      # récapitulatif (ouvrable dans Excel)
├── Bâtiment Eligible/
│   └── PLI-25080704590585/
│       ├── Capture_PLI-25080704590585.png
│       ├── Documents Obligatoires/
│       ├── Documents Complementaires/
│       └── dossier.json                   # métadonnées + état de l'export
├── Abandon/
└── _diagnostic/                           # HTML des pages où aucun document n'a été détecté
```

## Installation

```powershell
py -m venv .venv
.venv\Scripts\python -m pip install playwright python-dotenv requests
# Uniquement si Microsoft Edge n'est pas disponible :
.venv\Scripts\python -m playwright install chromium
```

Renseigner les identifiants dans `.env` (voir `.env.example`).

## Lancement

```powershell
.venv\Scripts\python main.py
```

1. **Charger les dossiers** : connexion puis lecture de toutes les pages du tableau.
2. Sélectionner des dossiers ou un statut entier (Ctrl/Maj + clic), ou filtrer avec la recherche.
3. **Télécharger la sélection** ou **Tout télécharger**. L'option « Ignorer les dossiers déjà exportés »
   permet de reprendre un export interrompu.

## Destination SharePoint (dépôt direct)

Bloc **Destination** de l'interface : `📁 Dossier local` ou `🌐 Lien SharePoint (dépôt direct)`.
La connexion reprend celle de l'outil `dispatch_data_by_id` :

1. ouvrez le dossier de destination dans SharePoint et copiez l'adresse de la barre du navigateur ;
2. collez-la dans le champ, puis **🔗 Se connecter** : une fenêtre Edge s'ouvre, identifiez-vous
   (compte professionnel, MFA ; cochez « Rester connecté ») ; elle se ferme une fois le dossier ouvert ;
3. la ligne d'état passe au vert « ✅ Connecté ». Aux lancements suivants, la reconnexion est automatique.

Chaque dossier est préparé dans un dossier de travail local (`%LOCALAPPDATA%\XpFibreExport\staging`), envoyé
sur SharePoint (`<Statut>/<Référence>/…`, `dossier.json` en dernier), puis supprimé du poste. `index_exports.csv`
est tenu à jour à la racine du dossier SharePoint : il sert à la reprise (« Ignorer les dossiers déjà exportés »).

- Aucun mot de passe ni cookie n'est enregistré par l'outil : la session reste dans le profil dédié du navigateur
  (`%LOCALAPPDATA%\XpFibreExport\navigateur`). **🚪 Oublier** la supprime (pour changer de compte).
- Poste d'entreprise avec proxy : si l'outil ne joint pas SharePoint directement, il passe par la page ouverte
  dans le navigateur (fenêtre réduite, à laisser ouverte). Proxy explicite : `SHAREPOINT_PROXY` dans `.env`.
- Journal détaillé de la connexion : `%LOCALAPPDATA%\XpFibreExport\connexion_sharepoint.log`.

## Performances

L'export est parallélisé : plusieurs navigateurs headless (captures + repérage des documents)
alimentent un pool de téléchargements HTTP partagé. Mesuré sur le site réel : 30 à 60 dossiers/min avec
4 navigateurs et 12 téléchargements (contre ~10 dossiers/min en séquentiel). Au-delà (10 navigateurs), le serveur
XpFibre ralentit et renvoie des erreurs 500 : le débit baisse (23 dossiers/min mesurés). Réglable dans l'interface
ou via `BROWSER_WORKERS` / `DOWNLOAD_WORKERS` dans `.env`.

## Architecture

```
app/
├── config.py                 # lecture du .env
├── models/                   # Dossier, DocumentLink, ExportResult, états
├── services/                 # logique métier (aucune dépendance à Tkinter)
│   ├── browser_session.py    # Playwright + authentification
│   ├── dossier_scraper.py    # lecture du tableau et des liens de documents
│   ├── document_downloader.py
│   ├── storage.py            # arborescence, noms de fichiers, index CSV
│   ├── preferences.py        # choix de l'utilisateur (config_export.json)
│   ├── sharepoint/           # connexion (reprise de dispatch_data_by_id) + dépôt des dossiers
│   └── export_service.py     # orchestration d'un dossier
├── controllers/              # thread Playwright + file d'événements vers l'UI
└── views/                    # interface Tkinter (thème, tableau, journal, fenêtre)
```
