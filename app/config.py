"""Chargement de la configuration depuis le fichier .env."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _parse_env_line(line: str) -> tuple[str, str] | None:
    """Analyse une ligne « CLE=valeur » ; renvoie None pour les lignes vides ou commentées."""
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        return None
    if line.startswith("export "):
        line = line[len("export "):].lstrip()

    key, _, value = line.partition("=")
    key = key.strip()
    if not key:
        return None
    value = value.strip()

    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        quote = value[0]
        value = value[1:-1]
        if quote == '"':
            value = (
                value.replace("\\n", "\n")
                .replace("\\t", "\t")
                .replace('\\"', '"')
                .replace("\\\\", "\\")
            )
    else:
        # Commentaire en fin de ligne : « CLE=valeur  # commentaire »
        for marker in (" #", "\t#"):
            idx = value.find(marker)
            if idx != -1:
                value = value[:idx].rstrip()
                break
    return key, value


def _load_env_file(path: Path, override: bool = True) -> bool:
    """Charge un fichier .env dans os.environ sans dépendance externe."""
    if not path.is_file():
        return False
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        parsed = _parse_env_line(raw_line)
        if parsed is None:
            continue
        key, value = parsed
        if override or key not in os.environ:
            os.environ[key] = value
    return True


try:  # python-dotenv est utilisé s'il est disponible...
    from dotenv import load_dotenv
except ImportError:  # ...sinon on se rabat sur le lecteur intégré (postes sans droits d'installation)
    def load_dotenv(dotenv_path: Path | str, override: bool = False) -> bool:
        return _load_env_file(Path(dotenv_path), override=override)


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
