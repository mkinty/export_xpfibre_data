"""Téléchargement HTTP parallèle des pièces jointes.

Les fichiers sont récupérés hors navigateur (bibliothèque `requests`) avec les cookies
de la session authentifiée : plusieurs threads peuvent ainsi télécharger en même temps.
Chaque fichier est nommé d'après le nom du document affiché dans le tableau de la
page détail ; l'extension est celle du fichier renvoyé par le serveur.
"""

from __future__ import annotations

import hashlib
import mimetypes
import re
import threading
import uuid
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from app.models import DocumentLink

from .storage import sanitize, unique_path

_KNOWN_EXT = re.compile(r"\.[A-Za-z0-9]{2,5}$")
_CHUNK = 256 * 1024


class DocumentDownloadError(RuntimeError):
    pass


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

    def __init__(self, timeout_s: float = 120, user_agent: str | None = None):
        self.timeout_s = timeout_s
        self.user_agent = user_agent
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
            retry = Retry(total=5, backoff_factor=2, status_forcelist=(403, 429, 500, 502, 503, 504),
                          allowed_methods=("GET",), respect_retry_after_header=True, raise_on_status=False)
            session.mount("https://", HTTPAdapter(max_retries=retry, pool_maxsize=4))
            session.mount("http://", HTTPAdapter(max_retries=retry, pool_maxsize=4))
            if self.user_agent:
                session.headers["User-Agent"] = self.user_agent
            for c in cookies:
                session.cookies.set(c["name"], c["value"], domain=c.get("domain", ""), path=c.get("path", "/"))
            if getattr(local, "session", None) is not None:
                local.session.close()
            local.session, local.version = session, version
        return local.session

    # ------------------------------------------------------------------ téléchargement
    def download(self, link: DocumentLink, target_dir: Path) -> Path:
        tmp = target_dir / f".{uuid.uuid4().hex}.part"
        try:
            with self._session().get(link.url, stream=True, timeout=(20, self.timeout_s)) as response:
                if response.status_code >= 400:
                    raise DocumentDownloadError(f"HTTP {response.status_code}")

                content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
                disposition = response.headers.get("content-disposition", "")
                if content_type == "text/html" and "attachment" not in disposition.lower():
                    html = response.text[:20000].lower()
                    if 'type="password"' in html or "type=password" in html:
                        raise DocumentDownloadError("session expirée (page de connexion reçue)")
                    raise NotAFileError("lien vers une page web, pas un fichier")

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


def _glob_escape(text: str) -> str:
    return re.sub(r"([\[\]*?])", r"[\1]", text)
