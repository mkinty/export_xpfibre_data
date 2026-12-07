"""Chargement de la configuration depuis le fichier .env."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "oui", "on"}


@dataclass
class Settings:
    email: str
    password: str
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

    @property
    def list_url(self) -> str:
        return self.base_url.rstrip("/") + "/" + self.list_path.lstrip("/")

    def detail_url(self, dossier_id: str) -> str:
        return f"{self.base_url.rstrip('/')}/projetimmobiliers/{dossier_id}"


def load_settings(env_file: Path | None = None) -> Settings:
    load_dotenv(env_file or PROJECT_ROOT / ".env", override=True)

    email = os.getenv("XPFIBRE_EMAIL", "").strip()
    password = os.getenv("XPFIBRE_PASSWORD", "")
    if not email or not password:
        raise RuntimeError(
            "Identifiants manquants : renseignez XPFIBRE_EMAIL et XPFIBRE_PASSWORD dans le fichier .env"
        )

    output = Path(os.getenv("OUTPUT_DIR", "./exports"))
    if not output.is_absolute():
        output = PROJECT_ROOT / output

    return Settings(
        email=email,
        password=password,
        base_url=os.getenv("XPFIBRE_BASE_URL", "https://oc3.xpfibre.com"),
        list_path=os.getenv("XPFIBRE_LIST_PATH", "/projetimmobiliers/All"),
        output_dir=output.resolve(),
        browser_channel=os.getenv("BROWSER_CHANNEL", "msedge").strip(),
        headless=_as_bool(os.getenv("HEADLESS"), False),
        timeout_ms=int(os.getenv("TIMEOUT_MS", "60000")),
        browser_workers=max(1, int(os.getenv("BROWSER_WORKERS", "4"))),
        download_workers=max(1, int(os.getenv("DOWNLOAD_WORKERS", "12"))),
        upload_workers=max(1, int(os.getenv("SHAREPOINT_UPLOAD_WORKERS", "8"))),
        sharepoint_proxy=os.getenv("SHAREPOINT_PROXY", "").strip(),
    )
