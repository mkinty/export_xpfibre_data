"""Choix de l'utilisateur conservés entre deux lancements (config_export.json)."""

from __future__ import annotations

import json
from pathlib import Path

from app.config import PROJECT_ROOT

PREFS_FILE = PROJECT_ROOT / "config_export.json"

DEFAULTS = {
    "output_mode": "local",      # local | sharepoint
    "local_dir": "",
    "sharepoint_link": "",
    "browsers": None,            # None : valeur de app/config.py
    "downloads": None,
    "skip_existing": True,
    "statuts": [],               # statuts cochés pour le téléchargement par statut
    "references": "",            # Références Dossier à charger (vide : tous les dossiers)
}


def load_preferences(path: Path = PREFS_FILE) -> dict:
    prefs = dict(DEFAULTS)
    try:
        prefs.update({k: v for k, v in json.loads(path.read_text(encoding="utf-8")).items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass
    return prefs


def save_preferences(prefs: dict, path: Path = PREFS_FILE) -> None:
    try:
        path.write_text(json.dumps({k: prefs.get(k) for k in DEFAULTS}, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    except OSError:
        pass
