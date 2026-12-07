"""Dépôt des dossiers exportés sur SharePoint.

Chaque dossier est d'abord préparé dans un dossier de travail local (capture + documents),
puis envoyé sur SharePoint avec la même arborescence :

    <dossier SharePoint>/<Statut>/<Référence Dossier>/
        Capture_<Référence>.png
        Documents Obligatoires/…
        Documents Complementaires/…
        dossier.json                (envoyé en dernier : le dossier est alors complet)
    <dossier SharePoint>/index_exports.csv

La copie locale est supprimée une fois l'envoi réussi. L'index ``index_exports.csv`` est
fusionné avec celui de SharePoint au démarrage et renvoyé régulièrement : c'est lui qui
permet de reprendre un export (« Ignorer les dossiers déjà exportés ») sans relister les
dizaines de milliers de dossiers SharePoint.
"""

from __future__ import annotations

import csv
import io
import os
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Callable

from app.models import ExportResult

from ..storage import INDEX_FILE, METADATA_FILE, sanitize
from . import connexion, rest

Logger = Callable[[str, str], None]

INDEX_UPLOAD_EVERY = 50   # l'index est renvoyé sur SharePoint tous les N dossiers terminés


class SharePointPublisher:
    def __init__(self, lien: str, staging_root: Path, log: Logger):
        self.texte = lien
        self.lien = connexion.analyser_lien(lien)
        self.root = self.lien.chemin
        self.staging_root = staging_root
        self.log = log
        self._folders: set[str] = set()
        self._folders_lock = threading.Lock()
        self._auth_lock = threading.Lock()
        self._index_lock = threading.Lock()
        self._since_index = 0

    @property
    def url(self) -> str:
        return self.lien.url

    # ------------------------------------------------------------------ session
    def _call(self, action: Callable[[rest.ClientSharePoint], object]):
        """Appel à l'API ; si la session a expiré, reconnexion silencieuse puis un nouvel essai."""
        try:
            return action(connexion.client_pour(self.texte))
        except rest.AuthentificationRequise:
            with self._auth_lock:
                try:
                    connexion.connecter_navigateur(self.texte, interactif=False)
                except Exception as exc:
                    raise rest.AuthentificationRequise(
                        f"session SharePoint expirée : cliquez sur « 🔗 Se connecter » ({exc})"
                    ) from exc
            return action(connexion.client_pour(self.texte))

    def _remote(self, relative: str) -> str:
        return f"{self.root}/{relative}".rstrip("/")

    def _ensure_folder(self, path: str) -> None:
        with self._folders_lock:
            if path in self._folders:
                return
        self._call(lambda c: c.creer_dossier(path))
        with self._folders_lock:
            self._folders.add(path)

    # ------------------------------------------------------------------ dossiers
    def publish(self, result: ExportResult) -> None:
        """Envoie le dossier local sur SharePoint puis supprime la copie locale."""
        local = result.folder
        relative = local.relative_to(self.staging_root).as_posix()        # <Statut>/<Référence>
        self._ensure_folder(self._remote(relative.split("/")[0]))          # dossier du statut
        remote_dossier = self._remote(relative)

        subfolders = sorted(p for p in local.rglob("*") if p.is_dir())
        if self._call(lambda c: c.dossier_existe(remote_dossier)):
            for sub in subfolders:
                self._call(lambda c, s=sub: c.creer_dossier(self._remote(s.relative_to(self.staging_root).as_posix())))
        else:  # dossier neuf : création directe, sans vérification préalable
            for path in [remote_dossier] + [self._remote(s.relative_to(self.staging_root).as_posix()) for s in subfolders]:
                self._call(lambda c, p=path: c.creer_dossier_neuf(p))

        files = [p for p in local.rglob("*") if p.is_file() and not p.name.endswith(".part")]
        files.sort(key=lambda p: p.name == METADATA_FILE)                   # dossier.json en dernier
        for f in files:
            parent = self._remote(f.parent.relative_to(self.staging_root).as_posix())
            data = f.read_bytes()
            self._call(lambda c, parent=parent, name=f.name, data=data: c.deposer(parent, name, data))

        result.location = f"{self.lien.url}/{rest.quote(relative, safe='/')}"
        shutil.rmtree(local, ignore_errors=True)
        try:
            os.rmdir(local.parent)          # dossier du statut, s'il est désormais vide
        except OSError:
            pass

    # ------------------------------------------------------------------ index (reprise)
    def _local_index(self) -> Path:
        return self.staging_root / INDEX_FILE

    def load_index(self) -> set[str]:
        """Fusionne l'index SharePoint avec l'index local, et renvoie les références complètes."""
        remote_text = ""
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / INDEX_FILE
            try:
                self._call(lambda c: c.telecharger(f"{self.root}/{INDEX_FILE}", str(target)))
                remote_text = target.read_text(encoding="utf-8-sig")
            except FileNotFoundError:
                pass
        local = self._local_index()
        local_text = local.read_text(encoding="utf-8-sig") if local.exists() else ""

        lines: list[str] = []
        seen: set[str] = set()
        for line in remote_text.splitlines() + local_text.splitlines():
            if line and line not in seen:
                seen.add(line)
                lines.append(line)
        header = next((l for l in lines if l.startswith("Référence Dossier;")), None)
        if header:
            lines = [header] + [l for l in lines if l != header]
        self.staging_root.mkdir(parents=True, exist_ok=True)
        if lines:
            with local.open("w", encoding="utf-8-sig", newline="") as fh:
                fh.write("\r\n".join(lines) + "\r\n")
        else:
            local.unlink(missing_ok=True)     # index vierge : l'en-tête sera écrit au 1er dossier
        return exported_from_index("\n".join(lines))

    def index_updated(self) -> None:
        """Appelé après chaque dossier terminé : renvoie l'index tous les N dossiers."""
        with self._index_lock:
            self._since_index += 1
            if self._since_index < INDEX_UPLOAD_EVERY:
                return
            self._since_index = 0
        self.upload_index()

    def upload_index(self) -> None:
        local = self._local_index()
        if not local.exists():
            return
        with self._index_lock:
            data = local.read_bytes()
        try:
            self._call(lambda c: c.deposer(self.root, INDEX_FILE, data))
        except Exception as exc:
            self.log("warning", f"Index SharePoint non mis à jour ({exc}) : nouvel essai plus tard.")


def exported_from_index(text: str) -> set[str]:
    """Références dont le DERNIER export enregistré dans l'index est sans erreur."""
    last: dict[str, bool] = {}
    for row in csv.DictReader(io.StringIO(text), delimiter=";"):
        ref = (row.get("Référence Dossier") or "").strip()
        if ref:
            last[ref] = not (row.get("Erreurs") or "").strip()
    return {sanitize(ref) for ref, ok in last.items() if ok}
