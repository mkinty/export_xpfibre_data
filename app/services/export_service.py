"""Export parallèle des dossiers.

Pipeline :

    file de dossiers ──► N navigateurs (1 thread + 1 Chromium chacun)
                           │  ouverture page détail, capture pleine page,
                           │  repérage des liens de documents
                           ▼
                         pool de téléchargements HTTP (D threads, partagé)
                           │  tous les fichiers de tous les dossiers en parallèle
                           ▼
                         finalisation (dossier.json, index CSV, état)

Les navigateurs démarrent avec les cookies de la session déjà connectée : une seule
authentification. Un sémaphore limite le nombre de dossiers « en vol » pour que les
navigateurs ne prennent pas trop d'avance sur les téléchargements.
"""

from __future__ import annotations

import queue
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable

from app.config import Settings
from app.models import DocumentLink, Dossier, DossierState, ExportResult

from .browser_session import BrowserSession, LoginError
from .document_downloader import HttpDownloader, NotAFileError
from .dossier_scraper import DossierDetailScraper
from .storage import StorageService, sanitize

Logger = Callable[[str, str], None]
StateCallback = Callable[[Dossier, DossierState], None]
ProgressCallback = Callable[[int, int], None]
ActivityCallback = Callable[[dict], None]

SLOW_FILE_S = 30  # au-delà, le fichier est signalé comme lent dans le journal


# ============================================================================ capture d'une page
class DossierCapture:
    """Partie navigateur d'un export : capture pleine page + liste des documents."""

    def __init__(self, session: BrowserSession, storage: StorageService, log: Logger):
        self.session = session
        self.storage = storage
        self.log = log
        self.detail = DossierDetailScraper(session)

    def capture(self, dossier: Dossier) -> tuple[ExportResult, list[DocumentLink]]:
        if not dossier.detail_url:
            raise RuntimeError("lien de détail introuvable dans la colonne « Actions »")

        folder = self.storage.dossier_dir(dossier)
        result = ExportResult(dossier=dossier, folder=folder)

        self._open_detail_page(dossier)
        self._prepare_page()

        shot = self.storage.screenshot_path(folder, dossier)
        self.session.page.screenshot(path=str(shot), full_page=True)
        result.screenshot = shot

        links = self.detail.collect_documents()
        if not links:
            has_sections = self.session.page.evaluate(
                r"""() => /obligatoire|compl[ée]mentaire/i.test(document.body.innerText)"""
            )
            if has_sections:  # sections présentes mais aucun lien reconnu : à analyser
                diag = self.storage.diagnostic_dir() / f"{sanitize(dossier.reference)}.html"
                diag.write_text(self.session.page.content(), encoding="utf-8")
                self.log("warning", f"{dossier.reference} : sections de documents sans lien reconnu (HTML dans _diagnostic).")
            else:
                self.log("info", f"{dossier.reference} : aucun document sur la page détail.")
        return result, links

    def _open_detail_page(self, dossier: Dossier, attempts: int = 3) -> None:
        """Ouvre la page détail et vérifie qu'il s'agit bien de celle du dossier.

        Sous charge, le serveur renvoie parfois une page « Erreur - OC3 » avec un statut 200 :
        sans ce contrôle, le dossier serait enregistré « sans document » à tort.
        """
        page = self.session.page
        forbidden = 0
        for attempt in range(1, attempts + 1):
            status = self.session.goto(dossier.detail_url)
            try:
                page.wait_for_function(
                    "ref => document.title.startsWith('Erreur') || (document.body && document.body.innerText.includes(ref))",
                    arg=dossier.reference, timeout=20000,
                )
            except Exception:
                pass
            body = page.inner_text("body")
            if not page.title().startswith("Erreur") and dossier.reference in body:
                if attempt > 1:
                    self.log("info", f"{dossier.reference} : page détail obtenue à la tentative {attempt}.")
                return
            if status == 403 or "status=403" in body:
                forbidden += 1
                if forbidden >= 2:  # 403 répété : droits insuffisants, inutile d'insister
                    raise RuntimeError("accès refusé par le site (403) : le compte n'a pas les droits sur ce dossier")
            if attempt < attempts:
                page.wait_for_timeout(3000 * attempt)

        diag = self.storage.diagnostic_dir() / f"{sanitize(dossier.reference)}_page_invalide.html"
        diag.write_text(page.content(), encoding="utf-8")
        raise RuntimeError(f"page détail invalide après {attempts} tentatives (titre « {page.title()} », {page.url})")

    def _prepare_page(self) -> None:
        """Fait défiler la page pour déclencher les chargements différés avant la capture."""
        try:
            self.session.page.evaluate(
                """async () => {
                    const step = window.innerHeight;
                    for (let y = 0; y < document.body.scrollHeight; y += step) {
                        window.scrollTo(0, y); await new Promise(r => setTimeout(r, 60));
                    }
                    window.scrollTo(0, 0);
                }"""
            )
        except Exception:
            pass
        self.session.wait_idle(8000)


# ============================================================================ pipeline parallèle
@dataclass
class _Job:
    result: ExportResult
    remaining: int
    started: float
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass
class ExportStats:
    total: int = 0
    done: int = 0
    skipped: int = 0
    errors: int = 0
    files: int = 0
    bytes: int = 0

    @property
    def finished(self) -> int:
        return self.done + self.skipped + self.errors


class ExportPipeline:
    def __init__(
        self,
        settings: Settings,
        storage: StorageService,
        log: Logger,
        on_state: StateCallback,
        on_progress: ProgressCallback,
        cancel: threading.Event,
        on_activity: ActivityCallback | None = None,
        publisher=None,
        upload_workers: int = 8,
    ):
        self.settings = settings
        self.storage = storage
        self.log = log
        self.on_state = on_state
        self.on_progress = on_progress
        self.on_activity = on_activity or (lambda _: None)
        # Destination SharePoint (facultative) : chaque dossier terminé y est envoyé, puis supprimé
        # du dossier de travail local (cf. services/sharepoint/depot.py).
        self.publisher = publisher
        self.upload_workers = upload_workers
        self._uploads_active = 0
        self._dl_submitted = 0
        self._dl_finished = 0
        self._captures_active = 0
        self.cancel = cancel

        self.stats = ExportStats()
        self._stats_lock = threading.Lock()
        self._pending = 0
        self._pending_cv = threading.Condition()

    # ------------------------------------------------------------------ point d'entrée
    def run(
        self,
        dossiers: list[Dossier],
        storage_state: dict,
        user_agent: str,
        skip_existing: bool,
        browsers: int,
        downloads: int,
        browser_fetcher=None,
    ) -> ExportStats:
        self.stats = ExportStats(total=len(dossiers))
        if not skip_existing:
            exported = set()
        elif self.publisher is not None:
            self.log("info", "Lecture de l'index des dossiers déjà déposés sur SharePoint…")
            exported = self.publisher.load_index()
        else:
            exported = self.storage.exported_references()

        todo: queue.Queue[Dossier] = queue.Queue()
        for d in dossiers:
            if skip_existing and sanitize(d.reference) in exported:
                self.on_state(d, DossierState.SKIPPED)
                self.stats.skipped += 1
            else:
                todo.put(d)
        self.on_progress(self.stats.finished, self.stats.total)

        n_todo = todo.qsize()
        if not n_todo:
            self.log("info", "Tous les dossiers sélectionnés sont déjà exportés.")
            return self.stats
        browsers = max(1, min(browsers, n_todo))
        self.log(
            "info",
            f"Export de {n_todo} dossier(s) — {browsers} navigateur(s) en parallèle, "
            f"{downloads} téléchargement(s) simultané(s).",
        )

        self.downloader = HttpDownloader(timeout_s=max(self.settings.timeout_ms / 1000, 60) * 3, user_agent=user_agent,
                                         browser_fetcher=browser_fetcher, log=self.log,
                                         proxy=self.settings.sharepoint_proxy)
        self.downloader.update_cookies(storage_state.get("cookies", []))
        if not self.downloader.probe(self.settings.base_url):
            self.log("warning", "Python n'accède pas directement au site XpFibre (réseau / proxy) : les "
                                "téléchargements risquent d'échouer. Indiquez le proxy de l'entreprise dans "
                                "app/config.py (SHAREPOINT_PROXY).")
        # Dossiers « en vol » (capturés, en attente de leurs fichiers) : assez pour que les
        # navigateurs continuent d'avancer pendant que le serveur tarde à répondre.
        self._in_flight = threading.BoundedSemaphore(browsers * 2 + downloads)
        self._downloads = downloads
        monitor_stop = threading.Event()
        threading.Thread(target=self._monitor, args=(monitor_stop,), name="monitor", daemon=True).start()

        with ThreadPoolExecutor(max_workers=max(1, self.upload_workers), thread_name_prefix="upload") as uploads,                 ThreadPoolExecutor(max_workers=downloads, thread_name_prefix="download") as pool:
            self._uploads = uploads
            self._pool = pool
            workers = [
                threading.Thread(target=self._browser_worker, args=(i + 1, todo, storage_state),
                                 name=f"browser-{i + 1}", daemon=True)
                for i in range(browsers)
            ]
            for w in workers:
                w.start()
                time.sleep(0.3)  # démarrages échelonnés
            for w in workers:
                w.join()
            # Attend la fin des téléchargements des dossiers déjà capturés
            with self._pending_cv:
                self._pending_cv.wait_for(lambda: self._pending == 0)
        monitor_stop.set()
        self.on_activity({})
        if self.publisher is not None:
            self.publisher.upload_index()

        if self.cancel.is_set():
            self.log("warning", "Export interrompu par l'utilisateur (dossiers en cours terminés).")
        return self.stats

    # ------------------------------------------------------------------ navigateurs
    def _browser_worker(self, index: int, todo: queue.Queue, storage_state: dict) -> None:
        session = BrowserSession(
            self.settings, self.log, storage_state=storage_state, headless=True,
            on_authenticated=self.downloader.update_cookies, quiet=True,
        )
        capture = DossierCapture(session, self.storage, self.log)
        try:
            session.start()
            while not self.cancel.is_set():
                try:
                    dossier = todo.get_nowait()
                except queue.Empty:
                    break
                while not self._in_flight.acquire(timeout=0.5):  # contre-pression
                    if self.cancel.is_set():
                        return
                self._process(dossier, session, capture)
        except Exception as exc:
            self.log("error", f"Navigateur {index} arrêté : {exc}")
        finally:
            session.close()

    def _process(self, dossier: Dossier, session: BrowserSession, capture: DossierCapture) -> None:
        self.on_state(dossier, DossierState.RUNNING)
        started = time.monotonic()
        with self._pending_cv:
            self._pending += 1
        with self._stats_lock:
            self._captures_active += 1
        try:
            result, links = capture.capture(dossier)
        except Exception as exc:
            with self._stats_lock:
                self._captures_active -= 1
            self._fail(dossier, exc)
            if isinstance(exc, LoginError):
                if not self.cancel.is_set():
                    self.cancel.set()
                    self.log("error", f"Export arrêté : {exc}")
                return
            if not session.healthy():
                self.log("warning", "Navigateur bloqué : redémarrage…")
                session.restart()
            return

        with self._stats_lock:
            self._captures_active -= 1
        # Dédoublonne les liens identiques d'une même catégorie
        unique = list(dict.fromkeys(links))
        job = _Job(result=result, remaining=len(unique), started=started)
        if not unique:
            self._finalize(job)
            return
        try:
            targets = [(link, self.storage.category_dir(result.folder, link.category)) for link in unique]
        except Exception as exc:
            self._fail(dossier, exc)
            return
        for link, target in targets:
            with self._stats_lock:
                self._dl_submitted += 1
            future = self._pool.submit(self._timed_download, link, target)
            future.add_done_callback(lambda f, l=link: self._on_file_done(job, l, f))

    # ------------------------------------------------------------------ téléchargements
    def _timed_download(self, link: DocumentLink, target):
        started = time.monotonic()
        path = self.downloader.download(link, target)
        return path, time.monotonic() - started

    def _monitor(self, stop: threading.Event) -> None:
        """Publie l'activité en cours toutes les 2 s (l'interface montre que l'outil travaille)."""
        while not stop.wait(2):
            with self._stats_lock:
                waiting = self._dl_submitted - self._dl_finished
                captures = self._captures_active
                uploading = self._uploads_active
            self.on_activity({
                "uploading": uploading if self.publisher is not None else None,
                "downloading": min(waiting, self._downloads),
                "queued": max(0, waiting - self._downloads),
                "capturing": captures,
            })

    def _on_file_done(self, job: _Job, link: DocumentLink, future: Future) -> None:
        name = link.name or link.label or link.url
        with self._stats_lock:
            self._dl_finished += 1
        try:
            path, elapsed = future.result()
            if elapsed > SLOW_FILE_S:
                self.log("warning", f"{job.result.dossier.reference} : serveur lent pour « {name} » ({elapsed:.0f} s)")
            with job.lock:
                is_new = path not in job.result.downloaded
                if is_new:
                    job.result.downloaded.append(path)
            if is_new:
                with self._stats_lock:
                    self.stats.files += 1
                    self.stats.bytes += path.stat().st_size
        except NotAFileError as exc:
            self.log("warning", f"{job.result.dossier.reference} : « {name} » ignoré — {exc}")
        except Exception as exc:
            with job.lock:
                job.result.errors.append(f"{name} : {exc}")
            self.log("error", f"{job.result.dossier.reference} : « {name} » — {exc}")

        with job.lock:
            job.remaining -= 1
            last = job.remaining == 0
        if last:
            self._finalize(job)

    def _finalize(self, job: _Job) -> None:
        result = job.result
        try:
            self.storage.write_metadata(result)
        except Exception as exc:
            result.errors.append(f"écriture des métadonnées : {exc}")
        if self.publisher is None:
            self._complete(job)
        else:
            self._uploads.submit(self._publish, job)

    def _publish(self, job: _Job) -> None:
        """Envoi du dossier sur SharePoint (pool dédié : n'occupe pas les téléchargements)."""
        with self._stats_lock:
            self._uploads_active += 1
        try:
            self.publisher.publish(job.result)
        except Exception as exc:
            job.result.errors.append(f"dépôt SharePoint : {exc}")
            self.log("error", f"✖ {job.result.dossier.reference} : dépôt SharePoint impossible — {exc}")
        finally:
            with self._stats_lock:
                self._uploads_active -= 1
        self._complete(job)

    def _complete(self, job: _Job) -> None:
        result, dossier = job.result, job.result.dossier
        try:
            self.storage.append_index(result)
            if self.publisher is not None:
                self.publisher.index_updated()
        except Exception as exc:
            self.log("warning", f"{dossier.reference} : index non mis à jour ({exc})")

        elapsed = time.monotonic() - job.started
        if result.ok:
            with self._stats_lock:
                self.stats.done += 1
            self.on_state(dossier, DossierState.DONE)
            where = " → SharePoint" if self.publisher is not None else ""
            self.log("success", f"✔ {dossier.reference} — {len(result.downloaded)} document(s){where} — {elapsed:.1f}s")
        else:
            with self._stats_lock:
                self.stats.errors += 1
            self.on_state(dossier, DossierState.ERROR)
        self._release()

    def _fail(self, dossier: Dossier, exc: Exception) -> None:
        with self._stats_lock:
            self.stats.errors += 1
        self.on_state(dossier, DossierState.ERROR)
        self.log("error", f"✖ {dossier.reference} : {exc}")
        self._release()

    def _release(self) -> None:
        self._in_flight.release()
        self.on_progress(self.stats.finished, self.stats.total)
        with self._pending_cv:
            self._pending -= 1
            self._pending_cv.notify_all()
