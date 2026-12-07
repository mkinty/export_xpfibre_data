"""Téléchargement HTTP parallèle des pièces jointes.

Les fichiers sont récupérés hors navigateur (bibliothèque `requests`) avec les cookies
de la session authentifiée : plusieurs threads peuvent ainsi télécharger en même temps.

Si Python ne joint pas le site (proxy d'entreprise à configuration automatique, DNS
interne… : « getaddrinfo failed »), les fichiers sont demandés par le navigateur, déjà
connecté (cf. ``browser_fetch``) : bascule dès le contrôle de départ (:meth:`probe`) ou au
premier échec réseau.
Chaque fichier est nommé d'après le nom du document affiché dans le tableau de la
page détail ; l'extension est celle du fichier renvoyé par le serveur.
"""

from __future__ import annotations

import hashlib
import mimetypes
import re
import threading
import time
import uuid
from typing import Callable
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from app.models import DocumentLink

from .storage import sanitize, unique_path

_KNOWN_EXT = re.compile(r"\.[A-Za-z0-9]{2,5}$")
_CHUNK = 256 * 1024
_RETRY_STATUS = (403, 429, 500, 502, 503, 504)
_RETRY_DELAYS = (4, 8, 16, 32)  # refus temporaires du serveur sous charge (mode navigateur)


class DocumentDownloadError(RuntimeError):
    pass


class _NetworkError(DocumentDownloadError):
    """Le site est injoignable depuis Python (réseau, proxy, DNS, certificat)."""


class NotAFileError(DocumentDownloadError):
    """Le lien mène à une page web et non à un fichier : ignoré sans être une erreur."""


def build_filename(display_name: str, server_name: str, content_type: str, url: str) -> str:
    """Nom final = nom affiché dans le tableau + extension du fichier réel."""
    url_name = unquote(Path(urlparse(url).path).name)
    original = server_name or (url_name if _KNOWN_EXT.search(url_name) else "")

    ext = Path(original).suffix.lower() if original else ""
    if not ext and content_type:
        ext = mimetypes.guess_extension(content_type) or ""
        ext = {".jpe": ".jpg", ".jpeg": ".jpg"}.get(ext, ext)

    base = display_name.strip() or Path(original).stem or url_name or "document"
    if ext and base.lower().endswith(ext):
        base = base[: -len(ext)]
    return sanitize(base, "document", max_len=120) + ext


def server_filename(disposition: str) -> str:
    match = re.search(r"filename\*\s*=\s*(?:UTF-8|utf-8)?''([^;]+)", disposition)
    if match:
        return unquote(match.group(1).strip().strip('"'))
    match = re.search(r'filename\s*=\s*"?([^";]+)"?', disposition)
    if not match:
        return ""
    name = match.group(1).strip()
    try:  # en-têtes latin-1 mal décodés
        name = name.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass
    return name


def _file_digest(path: Path) -> bytes:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            h.update(chunk)
    return h.digest()


class HttpDownloader:
    """Utilisable depuis plusieurs threads : une session HTTP par thread."""

    def __init__(self, timeout_s: float = 120, user_agent: str | None = None, browser_fetcher=None,
                 log: Callable[[str, str], None] | None = None, proxy: str = ""):
        self.timeout_s = timeout_s
        self._proxies = {"http": proxy, "https": proxy} if proxy else None
        self.user_agent = user_agent
        self.browser_fetcher = browser_fetcher  # BrowserFetcher, ou None (Playwright installé)
        self._log = log or (lambda level, message: None)
        self._via_browser = threading.Event()
        self._cookies: list[dict] = []
        self._cookies_version = 0
        self._cookies_lock = threading.Lock()
        self._save_lock = threading.Lock()
        self._local = threading.local()

    # ------------------------------------------------------------------ session
    def update_cookies(self, cookies: list[dict]) -> None:
        """Appelé après chaque (re)connexion d'un navigateur."""
        with self._cookies_lock:
            self._cookies = list(cookies)
            self._cookies_version += 1

    def _session(self) -> requests.Session:
        local = self._local
        if getattr(local, "version", None) != self._cookies_version:
            with self._cookies_lock:
                cookies, version = self._cookies, self._cookies_version
            session = requests.Session()
            # 403/429/5xx : refus temporaires du serveur sous charge -> nouvelles tentatives
            # espacées (4 s, 8 s, 16 s, 32 s), en respectant l'en-tête Retry-After.
            # Échec de connexion (réseau, proxy) : une seule nouvelle tentative, puis bascule navigateur.
            retry = Retry(total=5, connect=1, backoff_factor=2, status_forcelist=_RETRY_STATUS,
                          allowed_methods=("GET",), respect_retry_after_header=True, raise_on_status=False)
            session.mount("https://", HTTPAdapter(max_retries=retry, pool_maxsize=4))
            session.mount("http://", HTTPAdapter(max_retries=retry, pool_maxsize=4))
            if self.user_agent:
                session.headers["User-Agent"] = self.user_agent
            if self._proxies:
                session.proxies.update(self._proxies)
            for c in cookies:
                session.cookies.set(c["name"], c["value"], domain=c.get("domain", ""), path=c.get("path", "/"))
            if getattr(local, "session", None) is not None:
                local.session.close()
            local.session, local.version = session, version
        return local.session

    # ------------------------------------------------------------------ accès au site
    @property
    def via_browser(self) -> bool:
        return self._via_browser.is_set()

    def probe(self, url: str) -> bool:
        """Contrôle de départ : Python joint-il le site ? Sinon, passe par le navigateur.

        Renvoie False si le site est injoignable et qu'aucun navigateur ne peut prendre le relais."""
        try:
            requests.get(url, timeout=(10, 15), allow_redirects=False, proxies=self._proxies,
                         headers={"User-Agent": self.user_agent} if self.user_agent else None).close()
            return True
        except requests.RequestException as exc:
            return self._switch_to_browser(_reason(exc))

    def _switch_to_browser(self, reason: str) -> bool:
        if self.browser_fetcher is None:
            return False
        if not self._via_browser.is_set():
            self._via_browser.set()
            self._log("info", f"🌐 Python n'accède pas directement au site ({reason}) : "
                              "les fichiers sont téléchargés par le navigateur (proxy de l'entreprise).")
        return True

    # ------------------------------------------------------------------ téléchargement
    def download(self, link: DocumentLink, target_dir: Path) -> Path:
        if self._via_browser.is_set():
            return self._download_browser(link, target_dir)
        try:
            return self._download_direct(link, target_dir)
        except _NetworkError as exc:
            if not self._switch_to_browser(str(exc)):
                raise
            return self._download_browser(link, target_dir)

    @staticmethod
    def _check_content(content_type: str, disposition: str, head: Callable[[], str]) -> None:
        if content_type == "text/html" and "attachment" not in disposition.lower():
            html = head()[:20000].lower()
            if 'type="password"' in html or "type=password" in html:
                raise DocumentDownloadError("session expirée (page de connexion reçue)")
            raise NotAFileError("lien vers une page web, pas un fichier")

    def _download_browser(self, link: DocumentLink, target_dir: Path) -> Path:
        from .browser_fetch import BrowserFetchError

        for attempt in range(len(_RETRY_DELAYS) + 1):
            try:
                response = self.browser_fetcher.fetch(link.url, self.timeout_s)
            except BrowserFetchError as exc:
                raise DocumentDownloadError(str(exc)) from exc
            if response.status in _RETRY_STATUS and attempt < len(_RETRY_DELAYS):
                time.sleep(_RETRY_DELAYS[attempt])
                continue
            break
        if response.status >= 400 or response.status == 0:
            raise DocumentDownloadError(f"HTTP {response.status}")

        content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
        disposition = response.headers.get("content-disposition", "")
        self._check_content(content_type, disposition, lambda: response.body[:20000].decode("utf-8", "replace"))
        filename = build_filename(link.name or link.label, server_filename(disposition), content_type,
                                  response.url or link.url)
        tmp = target_dir / f".{uuid.uuid4().hex}.part"
        try:
            tmp.write_bytes(response.body)
            return self._store(tmp, target_dir, filename, len(response.body), hashlib.sha256(response.body).digest())
        finally:
            tmp.unlink(missing_ok=True)

    def _download_direct(self, link: DocumentLink, target_dir: Path) -> Path:
        tmp = target_dir / f".{uuid.uuid4().hex}.part"
        try:
            with self._session().get(link.url, stream=True, timeout=(20, self.timeout_s)) as response:
                if response.status_code >= 400:
                    raise DocumentDownloadError(f"HTTP {response.status_code}")

                content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
                disposition = response.headers.get("content-disposition", "")
                self._check_content(content_type, disposition, lambda: response.text)

                filename = build_filename(link.name or link.label, server_filename(disposition),
                                          content_type, response.url or link.url)
                digest = hashlib.sha256()
                size = 0
                with tmp.open("wb") as fh:
                    for chunk in response.iter_content(_CHUNK):
                        fh.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
            return self._store(tmp, target_dir, filename, size, digest.digest())
        except (requests.ConnectionError, requests.Timeout) as exc:
            raise _NetworkError(_reason(exc)) from exc
        except requests.RequestException as exc:
            raise DocumentDownloadError(f"réseau : {exc.__class__.__name__}") from exc
        finally:
            tmp.unlink(missing_ok=True)

    def _store(self, tmp: Path, target_dir: Path, filename: str, size: int, digest: bytes) -> Path:
        """Renomme le fichier temporaire ; réutilise un fichier identique déjà présent."""
        stem, suffix = Path(filename).stem, Path(filename).suffix
        with self._save_lock:
            for existing in target_dir.glob(f"{_glob_escape(stem)}*{_glob_escape(suffix)}"):
                if existing.is_file() and existing.stat().st_size == size and _file_digest(existing) == digest:
                    return existing  # contenu identique (« Voir » + « Télécharger », réexport…)
            path = unique_path(target_dir / filename)
            tmp.replace(path)
            return path


def _reason(exc: Exception) -> str:
    """Cause lisible d'un échec réseau de ``requests``."""
    text = str(exc)
    if "getaddrinfo" in text or "NameResolution" in text or "11001" in text:
        return "nom du serveur introuvable — réseau / proxy"
    if isinstance(exc, requests.exceptions.SSLError):
        return "certificat refusé — inspection SSL du proxy"
    if isinstance(exc, requests.exceptions.ProxyError):
        return "proxy refusé"
    if isinstance(exc, requests.Timeout):
        return "délai dépassé"
    return exc.__class__.__name__


def _glob_escape(text: str) -> str:
    return re.sub(r"([\[\]*?])", r"[\1]", text)
