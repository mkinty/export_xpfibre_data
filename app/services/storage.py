"""Gestion de l'arborescence d'export sur disque.

    <sortie>/<Statut>/<Référence Dossier>/
        Capture_<Référence>.png
        Documents Obligatoires/
        Documents Complementaires/
        dossier.json
"""

from __future__ import annotations

import csv
import json
import re
import threading
from datetime import datetime
from pathlib import Path

from app.models import DocumentCategory, Dossier, ExportResult

_INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}

METADATA_FILE = "dossier.json"
INDEX_FILE = "index_exports.csv"


def sanitize(name: str, fallback: str = "sans_nom", max_len: int = 150) -> str:
    cleaned = _INVALID_CHARS.sub("_", name or "").strip().strip(".")
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        cleaned = fallback
    if cleaned.split(".")[0].upper() in _RESERVED:
        cleaned = "_" + cleaned
    return cleaned[:max_len].rstrip(" .")


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    i = 2
    while True:
        candidate = path.with_name(f"{stem} ({i}){suffix}")
        if not candidate.exists():
            return candidate
        i += 1


class StorageService:
    def __init__(self, root: Path):
        self.root = root
        self._index_lock = threading.Lock()

    def set_root(self, root: Path) -> None:
        self.root = root

    def dossier_dir(self, dossier: Dossier) -> Path:
        folder = self.root / sanitize(dossier.statut_label, "Sans statut") / sanitize(dossier.reference)
        folder.mkdir(parents=True, exist_ok=True)
        for category in DocumentCategory:
            (folder / category.folder_name).mkdir(exist_ok=True)
        return folder

    def category_dir(self, folder: Path, category: DocumentCategory) -> Path:
        path = folder / category.folder_name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def screenshot_path(self, folder: Path, dossier: Dossier) -> Path:
        return folder / f"Capture_{sanitize(dossier.reference)}.png"

    def diagnostic_dir(self) -> Path:
        path = self.root / "_diagnostic"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def exported_references(self) -> set[str]:
        """Références (nom de dossier) ayant un export complet — un seul parcours du disque."""
        refs: set[str] = set()
        if not self.root.exists():
            return refs
        for meta in self.root.glob(f"*/*/{METADATA_FILE}"):
            try:
                if json.loads(meta.read_text(encoding="utf-8")).get("complete"):
                    refs.add(meta.parent.name)
            except (OSError, json.JSONDecodeError):
                continue
        return refs

    def write_metadata(self, result: ExportResult) -> None:
        payload = {
            "dossier": result.dossier.to_dict(),
            "exporte_le": datetime.now().isoformat(timespec="seconds"),
            "capture": result.screenshot.name if result.screenshot else None,
            "documents": [str(p.relative_to(result.folder)) for p in result.downloaded],
            "erreurs": result.errors,
            "complete": result.ok,
        }
        (result.folder / METADATA_FILE).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def append_index(self, result: ExportResult) -> None:
        index = self.root / INDEX_FILE
        d = result.dossier
        count = lambda cat: sum(1 for p in result.downloaded if p.parent.name == cat.folder_name)  # noqa: E731
        with self._index_lock, index.open("a", newline="", encoding="utf-8-sig") as fh:
            writer = csv.writer(fh, delimiter=";")
            if fh.tell() == 0:
                writer.writerow([
                    "Référence Dossier", "Statut", "Client", "Date Création", "Commune",
                    "Docs obligatoires", "Docs complémentaires", "Erreurs", "Dossier", "Exporté le",
                ])
            writer.writerow([
                d.reference, d.statut, d.client, d.date_creation, d.commune,
                count(DocumentCategory.OBLIGATOIRE), count(DocumentCategory.COMPLEMENTAIRE),
                " | ".join(result.errors), result.location or str(result.folder),
                datetime.now().strftime("%d/%m/%Y %H:%M"),
            ])
