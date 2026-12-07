"""Configuration de l'application.

Les réglages sont écrits directement ci-dessous : modifiez les valeurs puis relancez
l'application. Aucun identifiant n'est stocké ici : l'adresse e-mail et le mot de passe
XpFibre se saisissent dans la fenêtre du navigateur, au moment de la connexion.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# ============================================================================ réglages
# Site XpFibre
XPFIBRE_BASE_URL = "https://oc3.xpfibre.com"
XPFIBRE_LIST_PATH = "/projetimmobiliers/All"

# Dossier de sortie des exports (relatif au dossier du projet, ou chemin absolu)
OUTPUT_DIR = "./exports"

# Navigateur : "msedge" (Edge installé sur Windows), "chrome", ou "chromium"
BROWSER_CHANNEL = "msedge"
# Navigateur principal sans fenêtre. La fenêtre s'affiche de toute façon s'il faut se connecter.
HEADLESS = False
TIMEOUT_MS = 60000

# Parallélisme : navigateurs (pages détail + captures) et téléchargements simultanés
BROWSER_WORKERS = 4
DOWNLOAD_WORKERS = 12

# SharePoint (destination « Lien SharePoint ») : envois simultanés.
# Proxy éventuel de l'entreprise (ex. "http://proxy.entreprise.fr:8080"), vide si aucun : utilisé
# pour SharePoint et pour les téléchargements XpFibre. Facultatif : sans lui, si Python ne joint
# pas les sites, l'outil passe automatiquement par le navigateur.
SHAREPOINT_UPLOAD_WORKERS = 8
SHAREPOINT_PROXY = ""

# Temps laissé à l'utilisateur pour s'identifier dans la fenêtre du navigateur (secondes)
LOGIN_TIMEOUT_S = 600


# ============================================================================ chargement
@dataclass
class Settings:
    base_url: str
    list_path: str
    output_dir: Path
    browser_channel: str
    headless: bool
    timeout_ms: int
    browser_workers: int = 4
    download_workers: int = 12
    upload_workers: int = 8
    sharepoint_proxy: str = ""
    login_timeout_s: int = 600

    @property
    def list_url(self) -> str:
        return self.base_url.rstrip("/") + "/" + self.list_path.lstrip("/")

    def detail_url(self, dossier_id: str) -> str:
        return f"{self.base_url.rstrip('/')}/projetimmobiliers/{dossier_id}"


def load_settings() -> Settings:
    output = Path(OUTPUT_DIR)
    if not output.is_absolute():
        output = PROJECT_ROOT / output

    return Settings(
        base_url=XPFIBRE_BASE_URL,
        list_path=XPFIBRE_LIST_PATH,
        output_dir=output.resolve(),
        browser_channel=BROWSER_CHANNEL.strip(),
        headless=bool(HEADLESS),
        timeout_ms=int(TIMEOUT_MS),
        browser_workers=max(1, int(BROWSER_WORKERS)),
        download_workers=max(1, int(DOWNLOAD_WORKERS)),
        upload_workers=max(1, int(SHAREPOINT_UPLOAD_WORKERS)),
        sharepoint_proxy=SHAREPOINT_PROXY.strip(),
        login_timeout_s=max(60, int(LOGIN_TIMEOUT_S)),
    )
