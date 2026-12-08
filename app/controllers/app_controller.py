"""Contrôleur : fait le lien entre l'interface Tkinter et les services.

Playwright (API sync) impose qu'un navigateur soit piloté par un seul thread. Le
contrôleur possède un thread « worker » (session principale : connexion + liste) qui
consomme une file de tâches ; l'export lance en plus un pipeline parallèle (plusieurs
navigateurs + pool de téléchargements, voir services/export_service.py).
L'interface reçoit les notifications via `events` (file thread-safe consultée
périodiquement par la vue avec `after`).
"""

from __future__ import annotations

import hashlib
import os
import queue
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from app.config import Settings
from app.models import Dossier, DossierState
from app.services import BrowserSession, DossierListScraper, ExportPipeline, StorageService
from app.services.sharepoint import connexion as sp_cx
from app.services.sharepoint import rest as sp_rest
from app.services.sharepoint.depot import SharePointPublisher
from app.services.sharepoint.navigateur import NavigateurFerme, NavigateurIndisponible
from app.services.storage import sanitize


def staging_dir(link: str) -> Path:
    """Dossier de travail local d'une destination SharePoint (copie temporaire avant envoi)."""
    key = hashlib.sha1(sp_cx.analyser_lien(link).url.lower().encode("utf-8")).hexdigest()[:12]
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "XpFibreExport" / "staging" / key


def parse_references(text: str) -> list[str]:
    """Références Dossier saisies par l'utilisateur : une par ligne, ou séparées par des espaces,
    virgules, points-virgules ou tabulations (copier-coller depuis Excel). Doublons retirés."""
    seen: set[str] = set()
    refs: list[str] = []
    for ref in re.split(r"[\s,;]+", text or ""):
        ref = ref.strip().strip("\"'")
        if ref and ref.upper() not in seen:
            seen.add(ref.upper())
            refs.append(ref)
    return refs


@dataclass
class Event:
    kind: str  # log | dossiers | state | progress | busy | connected | summary | activity | sharepoint
    payload: Any


class AppController:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.events: queue.Queue[Event] = queue.Queue()
        self._tasks: queue.Queue[Callable[[], None] | None] = queue.Queue()
        self._cancel = threading.Event()
        self._busy = threading.Event()

        self.storage = StorageService(settings.output_dir)
        self.session = BrowserSession(settings, self._log)
        self.list_scraper = DossierListScraper(self.session, settings, self._log)

        # Destination : dossier local ou lien SharePoint (cf. services/sharepoint)
        self.output_mode = "local"
        self.sharepoint_link = ""
        self._sp_connecting = threading.Event()
        sp_rest.configurer_proxy(settings.sharepoint_proxy)

        self._worker = threading.Thread(target=self._run, name="playwright-worker", daemon=True)
        self._worker.start()

    # ------------------------------------------------------------------ API publique (thread UI)
    @property
    def busy(self) -> bool:
        return self._busy.is_set()

    def set_output_dir(self, path: Path) -> None:
        self.settings.output_dir = path
        self.storage.set_root(path)

    def set_destination(self, mode: str, local_dir: Path | None, link: str) -> None:
        self.output_mode = mode
        self.sharepoint_link = link.strip()
        if mode == "local" and local_dir is not None:
            self.set_output_dir(local_dir)

    # ------------------------------------------------------------------ SharePoint
    def sharepoint_connected(self, link: str) -> bool:
        return bool(link) and sp_cx.est_connecte(link)

    def connect_sharepoint(self, link: str, interactive: bool = True) -> None:
        """Connexion au dossier SharePoint (fil dédié : l'identification peut durer plusieurs minutes)."""
        if self._sp_connecting.is_set():
            return
        try:
            sp_cx.analyser_lien(link)
        except sp_cx.LienInvalide as exc:
            self._emit("sharepoint", {"state": "error", "message": f"lien inutilisable : {exc}"})
            return
        if interactive and not sp_cx.navigateur_disponible():
            self._emit("sharepoint", {"state": "error",
                                      "message": "Microsoft Edge ou Google Chrome est nécessaire pour se connecter"})
            return
        self._sp_connecting.set()
        self._emit("sharepoint", {"state": "connecting", "message": "connexion au dossier SharePoint…"})

        def step(message: str) -> None:
            self._emit("sharepoint", {"state": "connecting", "message": message})

        def run() -> None:
            try:
                sp_cx.connecter_navigateur(link, on_etape=step, interactif=interactive)
                self._emit("sharepoint", {"state": "connected", "url": sp_cx.analyser_lien(link).url,
                                          "via_browser": sp_cx.par_le_navigateur(link)})
                self._log("success", f"SharePoint connecté : {sp_cx.analyser_lien(link).url}")
            except NavigateurFerme:
                self._emit("sharepoint", {"state": "error", "message": "fenêtre fermée avant la fin de "
                                          "l'identification — recliquez sur « 🔗 Se connecter »"})
            except NavigateurIndisponible as exc:
                self._emit("sharepoint", {"state": "error", "message": f"navigateur indisponible : {exc}"})
            except sp_rest.AuthentificationRequise as exc:
                message = "" if not interactive else str(exc)   # silencieux : pas de session gardée
                self._emit("sharepoint", {"state": "idle" if not interactive else "error", "message": message})
            except sp_rest.TelechargementInterdit:
                self._emit("sharepoint", {"state": "error", "message": sp_rest.TelechargementInterdit.EXPLICATION})
            except Exception as exc:
                self._emit("sharepoint", {"state": "error", "message": str(exc) or type(exc).__name__})
            finally:
                self._sp_connecting.clear()

        threading.Thread(target=run, name="sharepoint-connect", daemon=True).start()

    def forget_sharepoint(self, link: str, everything: bool) -> None:
        if everything:
            sp_cx.oublier_connexion()
        else:
            sp_cx.oublier_lien(link)
        self._emit("sharepoint", {"state": "idle", "message": ""})
        self._log("info", "Connexion SharePoint oubliée" + (" (session du navigateur comprise)." if everything else "."))

    def _publisher(self) -> SharePointPublisher | None:
        """Destination SharePoint active, ou None (dossier local)."""
        if self.output_mode != "sharepoint":
            return None
        link = self.sharepoint_link
        if not sp_cx.est_connecte(link):
            self._log("info", "Reconnexion à SharePoint…")
            sp_cx.connecter_navigateur(link, interactif=False)   # lève si aucune session n'est gardée
        staging = staging_dir(link)
        staging.mkdir(parents=True, exist_ok=True)
        self.storage.set_root(staging)
        return SharePointPublisher(link, staging, self._log)

    def set_headless(self, headless: bool) -> None:
        if headless != self.settings.headless:
            self.settings.headless = headless
            self._submit(self._restart_browser, "Redémarrage du navigateur…")

    def load_dossiers(self, references: list[str] | None = None) -> None:
        """Charge tous les dossiers, ou seulement les Références Dossier indiquées."""
        refs = list(references or [])
        message = f"Chargement de {len(refs)} dossier(s)…" if refs else "Chargement de la liste des dossiers…"
        self._submit(lambda: self._task_load(refs), message)

    def export(self, dossiers: list[Dossier], skip_existing: bool, browsers: int, downloads: int) -> None:
        if dossiers:
            self.settings.browser_workers, self.settings.download_workers = browsers, downloads
            self._submit(lambda: self._task_export(dossiers, skip_existing, browsers, downloads), "Export en cours…")

    def cancel(self) -> None:
        if self.busy:
            self._cancel.set()
            self._log("warning", "Arrêt demandé : fin après les dossiers en cours…")

    def shutdown(self) -> None:
        self._cancel.set()
        self._tasks.put(None)
        self._worker.join(timeout=10)

    # ------------------------------------------------------------------ worker
    def _submit(self, task: Callable[[], None], message: str) -> None:
        def wrapped():
            self._cancel.clear()
            self._busy.set()
            self._emit("busy", (True, message))
            try:
                task()
            except Exception as exc:  # remonte toute erreur dans le journal
                self._log("error", f"{exc.__class__.__name__} : {exc}")
            finally:
                self._busy.clear()
                self._emit("busy", (False, "Prêt"))

        self._tasks.put(wrapped)

    def _run(self) -> None:
        while True:
            task = self._tasks.get()
            if task is None:
                break
            task()
        self.session.close()

    def _ensure_logged_in(self) -> None:
        if not self.session.logged_in:
            self.session.login(should_stop=self._cancel.is_set)
            self._emit("connected", True)

    def _restart_browser(self) -> None:
        was_started = self.session.started
        self.session.close()
        self._emit("connected", False)
        if was_started:
            self._ensure_logged_in()

    # ------------------------------------------------------------------ tâches
    def _task_load(self, references: list[str] | None = None) -> None:
        self._ensure_logged_in()
        if references:
            self._log("info", f"Recherche de {len(references)} Référence(s) Dossier dans la liste XpFibre…")
        dossiers = self.list_scraper.fetch_all(self._cancel.is_set)
        if self._cancel.is_set():
            self._log("warning", "Chargement interrompu : la liste peut être partielle.")
        if references:
            dossiers = self._keep_references(dossiers, references)
        exported = self.storage.exported_references()
        if self.output_mode == "sharepoint" and self.sharepoint_connected(self.sharepoint_link):
            try:
                exported = SharePointPublisher(self.sharepoint_link, staging_dir(self.sharepoint_link),
                                               self._log).load_index()
            except Exception as exc:
                self._log("warning", f"Index SharePoint illisible ({exc}) : état « déjà exporté » non affiché.")
        for d in dossiers:
            if sanitize(d.reference) in exported:
                d.state = DossierState.SKIPPED
        statuts = {d.statut_label for d in dossiers}
        missing = sum(1 for d in dossiers if not d.detail_url)
        self._log("success", f"{len(dossiers)} dossier(s) chargé(s) répartis sur {len(statuts)} statut(s).")
        if missing:
            self._log("warning", f"{missing} dossier(s) sans lien de détail détecté dans « Actions ».")
        self._emit("dossiers", dossiers)

    def _keep_references(self, dossiers: list[Dossier], references: list[str]) -> list[Dossier]:
        """Ne garde que les dossiers demandés (ordre de saisie) et signale les références introuvables."""
        by_ref = {d.reference.strip().upper(): d for d in dossiers}
        found = [by_ref[r.upper()] for r in references if r.upper() in by_ref]
        missing = [r for r in references if r.upper() not in by_ref]
        self._log("success" if not missing else "warning",
                  f"{len(found)} / {len(references)} Référence(s) Dossier trouvée(s) : seuls ces dossiers sont chargés.")
        if missing:
            shown = ", ".join(missing[:30]) + (f" … (+{len(missing) - 30})" if len(missing) > 30 else "")
            self._log("warning", f"Introuvable(s) dans XpFibre (référence mal saisie, ou dossier non visible "
                                 f"avec votre compte) : {shown}")
        return found

    def _task_export(self, dossiers: list[Dossier], skip_existing: bool, browsers: int, downloads: int) -> None:
        # Vérifie la session (et fait s'identifier l'utilisateur si elle a expiré) avant de la partager
        self.session.login(should_stop=self._cancel.is_set)
        self._emit("connected", True)
        if self._cancel.is_set():
            return
        try:
            publisher = self._publisher()
        except Exception as exc:
            self._log("error", f"SharePoint non connecté : {exc} — cliquez sur « 🔗 Se connecter ».")
            return
        self.storage.root.mkdir(parents=True, exist_ok=True)
        if publisher is not None:
            self._log("info", f"Destination SharePoint : {publisher.url}")
            self._log("info", f"Dossier de travail temporaire : {self.storage.root}")
        else:
            self._log("info", f"Dossier de sortie : {self.storage.root}")

        pipeline = ExportPipeline(
            self.settings, self.storage, self._log,
            on_state=self._set_state,
            on_progress=lambda done, total: self._emit("progress", (done, total)),
            cancel=self._cancel,
            on_activity=lambda activity: self._emit("activity", activity),
            publisher=publisher,
            upload_workers=self.settings.upload_workers,
        )
        started = time.monotonic()
        fetcher = self.session.browser_fetcher()  # relais si Python ne joint pas le site (proxy)
        try:
            stats = pipeline.run(
                dossiers,
                storage_state=self.session.storage_state(),
                user_agent=self.session.user_agent(),
                skip_existing=skip_existing,
                browsers=browsers,
                downloads=downloads,
                browser_fetcher=fetcher,
            )
        finally:
            if fetcher is not None:
                fetcher.close()
        elapsed = time.monotonic() - started
        self._emit("summary", stats)
        self._log(
            "success",
            f"Terminé en {elapsed / 60:.1f} min : {stats.done} exporté(s), {stats.skipped} ignoré(s), "
            f"{stats.errors} erreur(s) — {stats.files} fichier(s), {stats.bytes / 1e9:.2f} Go.",
        )

    # ------------------------------------------------------------------ notifications
    def _set_state(self, dossier: Dossier, state: DossierState) -> None:
        dossier.state = state
        self._emit("state", (dossier.reference, state))

    def _log(self, level: str, message: str) -> None:
        self._emit("log", (level, message))

    def _emit(self, kind: str, payload: Any) -> None:
        self.events.put(Event(kind, payload))
