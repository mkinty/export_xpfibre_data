"""Téléchargements faits **par le navigateur** (mode sans Playwright).

Sur certains postes d'entreprise, Python ne peut pas joindre Internet alors que le
navigateur y arrive : proxy à configuration automatique (PAC) que seul le navigateur sait
lire, inspection SSL… (erreur typique : ``getaddrinfo failed``). Les fichiers sont alors
demandés par un onglet XpFibre du navigateur principal, déjà connecté : même réseau, même
proxy, mêmes cookies que l'utilisateur. Rien n'est contourné : c'est la page XpFibre de
l'utilisateur qui télécharge les fichiers de son propre site.

Utilisable depuis plusieurs threads : chaque requête ouvre sa propre connexion de débogage
vers l'onglet (le protocole l'autorise).
"""

from __future__ import annotations

import base64
import json
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from . import playwright_lite as lite


class BrowserFetchError(RuntimeError):
    pass


@dataclass
class FetchResponse:
    status: int
    url: str
    headers: dict[str, str]  # noms en minuscules
    body: bytes


# fetch() dans la page XpFibre ; le corps revient en base64 (FileReader : rapide, même pour de gros fichiers)
_JS_FETCH = r"""(async (a) => {
  const ctrl = new AbortController();
  const minuteur = setTimeout(() => ctrl.abort(), a.timeout);
  try {
    const r = await fetch(a.url, {credentials: 'include', signal: ctrl.signal});
    const blob = await r.blob();
    const b64 = await new Promise((ok, ko) => {
      const fr = new FileReader();
      fr.onload = () => ok(String(fr.result).split(',', 2)[1] || '');
      fr.onerror = () => ko(fr.error);
      fr.readAsDataURL(blob);
    });
    return JSON.stringify({status: r.status, url: r.url, headers: Object.fromEntries(r.headers.entries()), body: b64});
  } finally { clearTimeout(minuteur); }
})(%s)"""


class BrowserFetcher:
    """Onglet XpFibre (en arrière-plan) du navigateur principal, dédié aux téléchargements."""

    def __init__(self, browser: "lite.Browser", origin_url: str):
        self._browser = browser
        self._origin_url = origin_url
        parts = urlsplit(origin_url)
        self._origin = f"{parts.scheme}://{parts.netloc}"
        self._target_id: str | None = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ onglet
    def _ws(self, target_id: str, delai_s: float = 15) -> "lite._Connexion":
        return lite._Connexion(f"ws://127.0.0.1:{self._browser._port}/devtools/page/{target_id}", delai_s=delai_s)

    def _tab_exists(self, target_id: str) -> bool:
        try:
            return any(p.get("id") == target_id for p in self._browser._json("list"))
        except (OSError, ValueError):
            return False

    def _tab(self) -> str:
        with self._lock:
            if self._target_id and self._tab_exists(self._target_id):
                return self._target_id
            if not self._browser.is_connected():
                raise BrowserFetchError("navigateur principal fermé")
            # Page légère du site (même origine que les fichiers) : sert seulement de point de départ.
            target = self._browser._appel("Target.createTarget",
                                          {"url": self._origin + "/favicon.ico", "background": True})["targetId"]
            limite = time.monotonic() + 30
            while time.monotonic() < limite:
                try:
                    with self._ws(target) as ws:
                        res = ws.appel("Runtime.evaluate", {
                            "expression": "document.readyState !== 'loading' && location.href !== 'about:blank'",
                            "returnByValue": True})
                    if res.get("result", {}).get("value"):
                        break
                except lite.Error:
                    pass
                time.sleep(0.3)
            self._target_id = target
            return target

    def close(self) -> None:
        with self._lock:
            if self._target_id:
                try:
                    self._browser._appel("Target.closeTarget", {"targetId": self._target_id}, delai_s=5)
                except Exception:  # noqa: BLE001
                    pass
                self._target_id = None

    # ------------------------------------------------------------------ téléchargement
    def fetch(self, url: str, timeout_s: float = 180) -> FetchResponse:
        target = self._tab()
        script = _JS_FETCH % json.dumps({"url": url, "timeout": int(timeout_s * 1000)})
        try:
            with self._ws(target, delai_s=30) as ws:
                res = ws.appel("Runtime.evaluate", {"expression": script, "awaitPromise": True,
                                                    "returnByValue": True}, delai_s=timeout_s + 30)
                if "exceptionDetails" not in res:
                    data = json.loads(res["result"]["value"])
                    return FetchResponse(int(data["status"]), data.get("url") or url,
                                         {k.lower(): v for k, v in data["headers"].items()},
                                         base64.b64decode(data["body"]))
                details = res["exceptionDetails"]
                texte = (details.get("exception") or {}).get("description") or details.get("text") or "erreur"
                if "AbortError" in texte:
                    raise BrowserFetchError(f"délai de {timeout_s:.0f} s dépassé")
                # Refus de la page (fichier sur un autre site, sans autorisation CORS…) :
                # chargement direct par le navigateur, toujours avec ses cookies et son réseau.
                return self._load_resource(ws, target, url, timeout_s, texte.splitlines()[0])
        except lite.Error as exc:  # onglet fermé entre-temps : recréé à la requête suivante (cf. _tab)
            raise BrowserFetchError(f"navigateur : {exc}") from exc

    def _load_resource(self, ws: "lite._Connexion", target: str, url: str, timeout_s: float,
                       cause: str) -> FetchResponse:
        try:
            res = ws.appel("Network.loadNetworkResource", {
                "frameId": target, "url": url,
                "options": {"disableCache": False, "includeCredentials": True},
            }, delai_s=timeout_s + 30)["resource"]
        except lite.Error as exc:
            raise BrowserFetchError(f"téléchargement refusé par le navigateur ({cause})") from exc
        if not res.get("success"):
            raise BrowserFetchError(f"réseau du navigateur : {res.get('netErrorName') or cause}")
        body = bytearray()
        handle = res.get("stream")
        if handle:
            try:
                while True:
                    chunk = ws.appel("IO.read", {"handle": handle, "size": 1 << 20}, delai_s=timeout_s + 30)
                    data = chunk.get("data", "")
                    body += base64.b64decode(data) if chunk.get("base64Encoded") else data.encode("utf-8")
                    if chunk.get("eof"):
                        break
            finally:
                try:
                    ws.appel("IO.close", {"handle": handle}, delai_s=10)
                except lite.Error:
                    pass
        headers = {k.lower(): v for k, v in (res.get("headers") or {}).items()}
        return FetchResponse(int(res.get("httpStatusCode") or 0), url, headers, bytes(body))
