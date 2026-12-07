"""Remplaçant minimal de Playwright (API « sync »), sans aucune dépendance externe.

Utilisé automatiquement quand le module ``playwright`` n'est pas installé (postes
d'entreprise sans droit d'installation, Spyder…). Il pilote le **Microsoft Edge** (sinon
Google Chrome) déjà présent sur le poste par le protocole de débogage du navigateur
(Chrome DevTools Protocol), ouvert **uniquement sur 127.0.0.1**, avec un **profil
temporaire** supprimé à la fermeture : rien n'est lu ni modifié dans le profil de
l'utilisateur.

Seule la partie de l'API Playwright utilisée par l'application est reproduite, avec les
mêmes noms et le même comportement :

- ``sync_playwright().start()``, ``Playwright.chromium.launch(channel=, headless=)``,
  ``Playwright.stop()`` ;
- ``Browser.new_context(viewport=, locale=, ignore_https_errors=, storage_state=)``,
  ``Browser.close()``, ``Browser.is_connected()`` ;
- ``BrowserContext.new_page()``, ``set_default_timeout()``, ``cookies()``,
  ``storage_state()``, ``request.get()``, ``close()`` ;
- ``Page.goto()``, ``url``, ``wait_for_load_state()``, ``wait_for_url()``,
  ``wait_for_timeout()``, ``wait_for_function()``, ``evaluate()``, ``locator()``,
  ``inner_text()``, ``title()``, ``content()``, ``screenshot(full_page=)``, ``is_closed()`` ;
- ``Locator.all()``, ``first``, ``nth()``, ``count()``, ``is_visible()``, ``wait_for()``,
  ``click()``, ``fill()``, ``press()``, ``inner_text()`` — sélecteurs CSS, plus
  ``:has-text("…")`` comme dans Playwright.

Les erreurs levées sont ``Error`` et ``TimeoutError`` (sous-classe de ``Error``), comme
``playwright.sync_api.Error`` / ``TimeoutError``.
"""

from __future__ import annotations

import base64
import fnmatch
import json
import math
import os
import shutil
import socket
import ssl
import struct
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any, Callable
from urllib.parse import urlsplit

DEFAULT_TIMEOUT_MS = 30_000

_EXECUTABLES = {
    "msedge": [
        r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
        r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
        r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe",
    ],
    "chrome": [
        r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
        r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
        r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
    ],
}

# Noms Playwright des états de chargement -> événements « lifecycle » du navigateur
_ETATS = {"domcontentloaded": "DOMContentLoaded", "load": "load", "networkidle": "networkIdle"}

# Touches reconnues par Locator.press : (code Windows, texte produit)
_TOUCHES = {"Enter": (13, "\r"), "Tab": (9, "\t"), "Escape": (27, ""), "Backspace": (8, ""), "Delete": (46, "")}


class Error(Exception):
    """Équivalent de ``playwright.sync_api.Error``."""


class TimeoutError(Error):  # noqa: A001 — même nom que dans Playwright
    """Équivalent de ``playwright.sync_api.TimeoutError``."""


def _trouver_executable(channel: str | None) -> str | None:
    if channel in _EXECUTABLES:
        modeles = _EXECUTABLES[channel]
    else:  # « chromium » ou rien : n'importe quel navigateur compatible présent
        modeles = _EXECUTABLES["msedge"] + _EXECUTABLES["chrome"]
    for modele in modeles:
        chemin = os.path.expandvars(modele)
        if os.path.isfile(chemin):
            return chemin
    return None


# ============================================================================ WebSocket
class _Connexion:
    """Client WebSocket minimal (RFC 6455) vers le protocole de débogage local.

    Les messages sans ``id`` (événements) sont transmis à ``on_event``.
    """

    def __init__(self, adresse: str, on_event: Callable[[dict], None] | None = None, delai_s: float = 15):
        morceaux = urlsplit(adresse)
        if morceaux.hostname not in ("127.0.0.1", "localhost"):
            raise ValueError("le protocole de débogage n'est utilisé qu'en local")
        self.on_event = on_event
        self.fermee = False
        self._id = 0
        self._fragments = bytearray()
        try:
            self._socket = socket.create_connection((morceaux.hostname, morceaux.port), timeout=delai_s)
            self._socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            cle = base64.b64encode(os.urandom(16)).decode()
            chemin = morceaux.path + (f"?{morceaux.query}" if morceaux.query else "")
            self._socket.sendall((
                f"GET {chemin} HTTP/1.1\r\nHost: {morceaux.hostname}:{morceaux.port}\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {cle}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode())
            entete = b""
            while b"\r\n\r\n" not in entete:
                morceau = self._socket.recv(4096)
                if not morceau:
                    raise ConnectionError("poignée de main WebSocket interrompue")
                entete += morceau
        except OSError as exc:
            raise Error(f"connexion au navigateur impossible ({exc})") from exc
        entete, reste = entete.split(b"\r\n\r\n", 1)
        if b" 101 " not in entete.split(b"\r\n", 1)[0]:
            raise Error(f"poignée de main WebSocket refusée : {entete[:80]!r}")
        self._tampon = bytearray(reste)

    def __enter__(self) -> "_Connexion":
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False

    def close(self) -> None:
        if self.fermee:
            return
        self.fermee = True
        try:
            self._trame(0x8, b"")
        except OSError:
            pass
        try:
            self._socket.close()
        except OSError:
            pass

    # ------------------------------------------------------------------ trames
    def _trame(self, code: int, donnees: bytes) -> None:
        masque = os.urandom(4)
        n = len(donnees)
        entete = bytes([0x80 | code])
        if n < 126:
            entete += bytes([0x80 | n])
        elif n < 65536:
            entete += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            entete += bytes([0x80 | 127]) + struct.pack(">Q", n)
        cle = int.from_bytes((masque * (n // 4 + 1))[:n], "big") if n else 0
        masque_donnees = (int.from_bytes(donnees, "big") ^ cle).to_bytes(n, "big") if n else b""
        self._socket.sendall(entete + masque + masque_donnees)

    def _extraire_trame(self) -> tuple[int, bool, bytes] | None:
        """Trame complète en tête du tampon (consommée), sinon ``None`` (tampon intact)."""
        b = self._tampon
        if len(b) < 2:
            return None
        fin, code = bool(b[0] & 0x80), b[0] & 0x0F
        masquee, n, pos = b[1] & 0x80, b[1] & 0x7F, 2
        if n == 126:
            if len(b) < 4:
                return None
            n, pos = struct.unpack_from(">H", b, 2)[0], 4
        elif n == 127:
            if len(b) < 10:
                return None
            n, pos = struct.unpack_from(">Q", b, 2)[0], 10
        masque = None
        if masquee:
            if len(b) < pos + 4:
                return None
            masque, pos = bytes(b[pos:pos + 4]), pos + 4
        if len(b) < pos + n:
            return None
        donnees = bytes(b[pos:pos + n])
        del b[:pos + n]
        if masque:
            donnees = bytes(x ^ masque[i % 4] for i, x in enumerate(donnees))
        return code, fin, donnees

    def _message(self, delai_s: float) -> dict | None:
        """Prochain message JSON, ou ``None`` si rien n'arrive dans le délai."""
        limite = time.monotonic() + delai_s
        while True:
            trame = self._extraire_trame()
            if trame is not None:
                code, fin, donnees = trame
                if code == 0x9:  # ping -> pong
                    self._trame(0xA, donnees)
                    continue
                if code == 0xA:
                    continue
                if code == 0x8:
                    self.fermee = True
                    raise ConnectionError("connexion fermée par le navigateur")
                self._fragments += donnees
                if fin:
                    texte = bytes(self._fragments).decode("utf-8")
                    self._fragments.clear()
                    return json.loads(texte)
                continue
            reste = limite - time.monotonic()
            if reste <= 0:
                return None
            self._socket.settimeout(reste)
            try:
                morceau = self._socket.recv(1 << 20)
            except socket.timeout:
                return None
            if not morceau:
                self.fermee = True
                raise ConnectionError("connexion fermée par le navigateur")
            self._tampon += morceau

    # ------------------------------------------------------------------ protocole
    def envoyer(self, methode: str, params: dict | None = None) -> int:
        self._id += 1
        try:
            self._trame(0x1, json.dumps({"id": self._id, "method": methode, "params": params or {}}).encode())
        except OSError as exc:
            self.fermee = True
            raise Error("Target page, context or browser has been closed") from exc
        return self._id

    def appel(self, methode: str, params: dict | None = None, delai_s: float = 30) -> dict:
        ident = self.envoyer(methode, params)
        limite = time.monotonic() + delai_s
        while True:
            reste = limite - time.monotonic()
            if reste <= 0:
                raise TimeoutError(f"Timeout {delai_s * 1000:.0f}ms exceeded ({methode} : pas de réponse du navigateur)")
            try:
                message = self._message(reste)
            except (OSError, ValueError) as exc:
                self.fermee = True
                raise Error("Target page, context or browser has been closed") from exc
            if message is None:
                continue
            if message.get("id") == ident:
                if "error" in message:
                    raise Error(f"{methode} : {message['error'].get('message')}")
                return message.get("result", {})
            if "method" in message and self.on_event:
                self.on_event(message)

    def pomper(self, delai_s: float) -> None:
        """Traite les événements reçus pendant au plus ``delai_s`` secondes."""
        limite = time.monotonic() + delai_s
        while True:
            reste = limite - time.monotonic()
            if reste <= 0:
                return
            try:
                message = self._message(reste)
            except (OSError, ValueError) as exc:
                self.fermee = True
                raise Error("Target page, context or browser has been closed") from exc
            if message is None:
                return
            if "method" in message and self.on_event:
                self.on_event(message)


# ============================================================================ JavaScript des sélecteurs
# Sélecteurs CSS séparés par des virgules ; chaque partie peut porter :has-text("…")
# (texte contenu, sans tenir compte de la casse ni des espaces, comme dans Playwright).
_JS_SELECTEURS = r"""
const __pwq = (sel) => {
  const parties = []; let prof = 0, guill = null, cour = '';
  for (const ch of sel) {
    if (guill) { cour += ch; if (ch === guill) guill = null; continue; }
    if (ch === '"' || ch === "'") { guill = ch; cour += ch; continue; }
    if (ch === '(' || ch === '[') prof++; else if (ch === ')' || ch === ']') prof--;
    if (ch === ',' && prof === 0) { parties.push(cour); cour = ''; continue; }
    cour += ch;
  }
  parties.push(cour);
  const norm = s => (s || '').toLowerCase().replace(/\s+/g, ' ').trim();
  const trouves = new Set();
  for (let p of parties) {
    p = p.trim(); if (!p) continue;
    const textes = [];
    p = p.replace(/:has-text\(\s*(["'])(.*?)\1\s*\)/g, (_, q, t) => { textes.push(norm(t)); return ''; });
    let els = Array.from(document.querySelectorAll(p || '*'));
    if (textes.length) els = els.filter(e => { const s = norm(e.innerText || e.textContent); return textes.every(t => s.includes(t)); });
    els.forEach(e => trouves.add(e));
  }
  return Array.from(trouves).sort((a, b) =>
    a === b ? 0 : (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING) ? -1 : 1);
};
const __pwvis = (e) => {
  if (!e || !e.isConnected) return false;
  const st = getComputedStyle(e);
  if (st.visibility === 'hidden' || st.display === 'none') return false;
  const r = e.getBoundingClientRect();
  return r.width > 0 && r.height > 0;
};
"""

_JS_CONTENU = (
    "() => (document.doctype ? new XMLSerializer().serializeToString(document.doctype) + '\\n' : '')"
    " + document.documentElement.outerHTML"
)

_JS_FETCH = r"""async (a) => {
  const ctrl = new AbortController();
  const minuteur = setTimeout(() => ctrl.abort(), a.timeout);
  try {
    const r = await fetch(a.url, {credentials: 'include', signal: ctrl.signal, headers: a.headers || {}});
    const octets = new Uint8Array(await r.arrayBuffer());
    let texte = '';
    for (let i = 0; i < octets.length; i += 0x8000) texte += String.fromCharCode.apply(null, octets.subarray(i, i + 0x8000));
    return {status: r.status, url: r.url, headers: Object.fromEntries(r.headers.entries()), corps: btoa(texte)};
  } finally { clearTimeout(minuteur); }
}"""


# ============================================================================ réponses
class Response:
    """Réponse de navigation (``Page.goto``)."""

    def __init__(self, status: int, url: str):
        self.status = status
        self.url = url

    @property
    def ok(self) -> bool:
        return 200 <= self.status <= 299


class APIResponse:
    """Réponse de ``BrowserContext.request.get``."""

    def __init__(self, status: int, url: str, corps: bytes, headers: dict):
        self.status = status
        self.url = url
        self.headers = headers
        self._corps = corps

    @property
    def ok(self) -> bool:
        return 200 <= self.status <= 299

    def body(self) -> bytes:
        return self._corps

    def text(self) -> str:
        return self._corps.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.text())


# ============================================================================ Locator
class Locator:
    def __init__(self, page: "Page", selector: str, index: int | None = None):
        self._page = page
        self._selector = selector
        self._index = index

    def __repr__(self) -> str:
        return f"<Locator {self._selector!r}" + (f" nth={self._index}" if self._index is not None else "") + ">"

    @property
    def first(self) -> "Locator":
        return Locator(self._page, self._selector, 0)

    def nth(self, index: int) -> "Locator":
        return Locator(self._page, self._selector, index)

    def _executer(self, corps: str, extra: Any = None) -> Any:
        script = "(args) => { " + _JS_SELECTEURS + " const els = __pwq(args.sel); const el = els[args.idx]; " + corps + " }"
        return self._page.evaluate(script, {"sel": self._selector, "idx": self._index or 0, "extra": extra})

    def _attendre(self, corps: str, delai_ms: float | None, quoi: str, extra: Any = None) -> Any:
        """Répète ``corps`` jusqu'à un résultat non nul (navigation en cours tolérée)."""
        delai_ms = self._page._delai(delai_ms)
        limite = time.monotonic() + delai_ms / 1000
        while True:
            try:
                valeur = self._executer(corps, extra)
            except TimeoutError:
                raise
            except Error:
                if self._page.is_closed():
                    raise
                valeur = None
            if valeur:
                return valeur
            if time.monotonic() >= limite:
                raise TimeoutError(f"Timeout {delai_ms:.0f}ms exceeded ({quoi} : {self._selector})")
            self._page.wait_for_timeout(100)

    def count(self) -> int:
        return int(self._page.evaluate(
            "(args) => { " + _JS_SELECTEURS + " return __pwq(args.sel).length; }", {"sel": self._selector}))

    def all(self) -> list["Locator"]:
        return [Locator(self._page, self._selector, i) for i in range(self.count())]

    def is_visible(self) -> bool:
        try:
            return bool(self._executer("return __pwvis(el);"))
        except Error:
            return False

    def wait_for(self, state: str = "visible", timeout: float | None = None) -> None:
        corps = {
            "visible": "return __pwvis(el);",
            "attached": "return !!el;",
            "hidden": "return !__pwvis(el);",
            "detached": "return !el;",
        }[state]
        self._attendre(corps, timeout, f"attente de l'état « {state} »")

    def inner_text(self, timeout: float | None = None) -> str:
        return self._attendre("return el ? {t: el.innerText} : null;", timeout, "lecture du texte")["t"]

    def click(self, timeout: float | None = None) -> None:
        pos = self._attendre(
            "if (!__pwvis(el)) return null;"
            "el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});"
            "const r = el.getBoundingClientRect();"
            "return {x: r.left + r.width / 2, y: r.top + r.height / 2};",
            timeout, "clic",
        )
        page = self._page
        page._appel("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": pos["x"], "y": pos["y"]})
        for type_ in ("mousePressed", "mouseReleased"):
            page._appel("Input.dispatchMouseEvent",
                        {"type": type_, "x": pos["x"], "y": pos["y"], "button": "left", "clickCount": 1})

    def fill(self, value: str, timeout: float | None = None) -> None:
        self._attendre(
            "if (!__pwvis(el)) return false; el.focus();"
            "try { el.select(); } catch (e) {}"
            "return true;",
            timeout, "saisie",
        )
        if value:
            self._page._appel("Input.insertText", {"text": value})
        # Contrôle : si le champ refuse la saisie clavier, on fixe la valeur directement.
        self._executer(
            "if (!el || !('value' in el) || el.value === args.extra) return true;"
            "const proto = Object.getPrototypeOf(el);"
            "const desc = Object.getOwnPropertyDescriptor(proto, 'value');"
            "if (desc && desc.set) desc.set.call(el, args.extra); else el.value = args.extra;"
            "el.dispatchEvent(new Event('input', {bubbles: true}));"
            "el.dispatchEvent(new Event('change', {bubbles: true}));"
            "return true;",
            value,
        )

    def press(self, key: str, timeout: float | None = None) -> None:
        self._attendre("if (!el) return false; el.focus(); return true;", timeout, "touche")
        page = self._page
        if key in _TOUCHES:
            code, texte = _TOUCHES[key]
            base = {"key": key, "code": key, "windowsVirtualKeyCode": code, "nativeVirtualKeyCode": code}
            page._appel("Input.dispatchKeyEvent", {"type": "keyDown", **base, **({"text": texte} if texte else {})})
            page._appel("Input.dispatchKeyEvent", {"type": "keyUp", **base})
        else:
            page._appel("Input.insertText", {"text": key})


# ============================================================================ Page
class Page:
    def __init__(self, context: "BrowserContext", target_id: str):
        self._context = context
        self._target_id = target_id
        self._ferme = False
        self._lifecycle: dict[str, set[str]] = {}  # loaderId -> états atteints
        self._ordre: dict[str, int] = {}  # loaderId -> numéro d'ordre
        self._compteur = 0
        self._loader: str | None = None
        self._statuts: dict[str, int] = {}
        self._url = "about:blank"
        self._frame_id = target_id  # cadre principal = onglet (précisé par Page.getFrameTree)

        navigateur = context._browser
        self._conn = _Connexion(f"ws://127.0.0.1:{navigateur._port}/devtools/page/{target_id}", self._evenement)
        self._conn.appel("Page.enable")
        self._conn.appel("Network.enable")
        self._conn.appel("Page.setLifecycleEventsEnabled", {"enabled": True})
        cadre = self._conn.appel("Page.getFrameTree")["frameTree"]["frame"]
        self._frame_id = cadre["id"]
        self._url = cadre.get("url", "about:blank") + cadre.get("urlFragment", "")
        if cadre.get("loaderId"):  # document initial : considéré comme chargé
            self._nouveau_loader(cadre["loaderId"])
            self._lifecycle[cadre["loaderId"]].update(_ETATS.values())

        if context._viewport:
            self._conn.appel("Emulation.setDeviceMetricsOverride", {
                "width": int(context._viewport["width"]), "height": int(context._viewport["height"]),
                "deviceScaleFactor": 1, "mobile": False,
            })
        if context._locale:
            try:
                self._conn.appel("Emulation.setLocaleOverride", {"locale": context._locale})
            except Error:
                pass
        agent = navigateur._user_agent.replace("Headless", "")  # même identité qu'une fenêtre visible
        if agent or context._locale:
            params: dict[str, Any] = {"userAgent": agent}
            if context._locale:
                params["acceptLanguage"] = f"{context._locale},{context._locale.split('-')[0]}"
            try:
                self._conn.appel("Network.setUserAgentOverride", params)
            except Error:
                pass

    # ------------------------------------------------------------------ interne
    def _nouveau_loader(self, loader: str) -> None:
        if loader not in self._lifecycle:
            self._compteur += 1
            self._lifecycle[loader] = set()
            self._ordre[loader] = self._compteur
        self._loader = loader

    def _evenement(self, message: dict) -> None:
        methode, p = message["method"], message.get("params", {})
        if methode == "Page.lifecycleEvent":
            if p.get("frameId") != self._frame_id or not p.get("loaderId"):
                return
            loader = p["loaderId"]
            if p.get("name") == "init" or loader not in self._lifecycle:
                self._nouveau_loader(loader)
            self._lifecycle[loader].add(p.get("name", ""))
        elif methode == "Page.frameNavigated":
            cadre = p.get("frame", {})
            if not cadre.get("parentId"):
                self._url = cadre.get("url", "") + cadre.get("urlFragment", "")
        elif methode == "Page.navigatedWithinDocument":
            if p.get("frameId") == self._frame_id:
                self._url = p.get("url", self._url)
        elif methode == "Network.responseReceived":
            if p.get("type") == "Document" and p.get("frameId") == self._frame_id and p.get("loaderId"):
                self._statuts[p["loaderId"]] = int(p.get("response", {}).get("status", 0))
        elif methode == "Page.javascriptDialogOpening":  # comme Playwright : boîtes de dialogue refusées
            try:
                self._conn.envoyer("Page.handleJavaScriptDialog", {"accept": False})
            except Error:
                pass
        elif methode in ("Inspector.detached", "Inspector.targetCrashed"):
            self._ferme = True

    def _delai(self, delai_ms: float | None) -> float:
        return float(self._context._timeout_ms if delai_ms is None else delai_ms) or 10 ** 9

    def _appel(self, methode: str, params: dict | None = None, delai_s: float = 30) -> dict:
        if self._ferme:
            raise Error("Target page, context or browser has been closed")
        try:
            return self._conn.appel(methode, params, delai_s)
        except TimeoutError:
            raise
        except Error:
            if self._conn.fermee:
                self._ferme = True
            raise

    def _attendre(self, condition: Callable[[], bool], delai_ms: float, quoi: str) -> None:
        limite = time.monotonic() + delai_ms / 1000
        while not condition():
            if self._ferme:
                raise Error("Target page, context or browser has been closed")
            reste = limite - time.monotonic()
            if reste <= 0:
                raise TimeoutError(f"Timeout {delai_ms:.0f}ms exceeded ({quoi})")
            try:
                self._conn.pomper(min(reste, 0.1))
            except Error:
                self._ferme = True
                raise

    def _etat_atteint(self, loader: str, etat: str) -> bool:
        """``etat`` atteint par ``loader`` ou par une navigation plus récente (redirection)."""
        rang = self._ordre.get(loader)
        if rang is None:
            return False
        return any(r >= rang and etat in self._lifecycle[l] for l, r in self._ordre.items())

    # ------------------------------------------------------------------ navigation
    @property
    def url(self) -> str:
        return self._url

    def is_closed(self) -> bool:
        return self._ferme

    def bring_to_front(self) -> None:
        self._appel("Page.bringToFront")

    def goto(self, url: str, wait_until: str = "load", timeout: float | None = None) -> Response | None:
        delai_ms = self._delai(timeout)
        resultat = self._appel("Page.navigate", {"url": url}, delai_s=delai_ms / 1000)
        if resultat.get("errorText"):
            raise Error(f"page.goto: {resultat['errorText']} at {url}")
        loader = resultat.get("loaderId")
        if not loader:  # navigation dans le même document (#ancre)
            return None
        if wait_until in _ETATS:
            etat = _ETATS[wait_until]
            self._attendre(lambda: self._etat_atteint(loader, etat), delai_ms, f"navigation vers {url}")
        statut = self._statuts.get(loader)
        return Response(statut, self._url) if statut is not None else None

    def wait_for_load_state(self, state: str = "load", timeout: float | None = None) -> None:
        etat = _ETATS.get(state, "load")
        self._attendre(lambda: self._loader is None or etat in self._lifecycle.get(self._loader, set()),
                       self._delai(timeout), f"état « {state} »")

    def wait_for_url(self, url: Any, timeout: float | None = None, wait_until: str = "load") -> None:
        if callable(url):
            correspond = url
        elif hasattr(url, "search"):  # expression régulière compilée
            correspond = lambda u: bool(url.search(u))  # noqa: E731
        else:
            correspond = lambda u: u == url or fnmatch.fnmatchcase(u, url)  # noqa: E731
        delai_ms = self._delai(timeout)
        debut = time.monotonic()
        self._attendre(lambda: bool(correspond(self._url)), delai_ms, "attente de l'URL")
        if wait_until in _ETATS:
            reste = max(delai_ms - (time.monotonic() - debut) * 1000, 1)
            self.wait_for_load_state(wait_until, timeout=reste)

    def wait_for_timeout(self, timeout: float) -> None:
        limite = time.monotonic() + timeout / 1000
        while (reste := limite - time.monotonic()) > 0:
            if self._ferme:
                time.sleep(reste)
                return
            try:
                self._conn.pomper(min(reste, 0.1))
            except Error:
                self._ferme = True

    # ------------------------------------------------------------------ JavaScript
    def evaluate(self, expression: str, arg: Any = None) -> Any:
        """Évalue une expression, ou appelle une fonction JavaScript avec ``arg``."""
        script = (
            "(() => { const __f = (" + expression + "\n);"
            " return typeof __f === 'function' ? __f(" + json.dumps(arg, ensure_ascii=False) + ") : __f; })()"
        )
        resultat = self._appel("Runtime.evaluate", {
            "expression": script, "returnByValue": True, "awaitPromise": True, "userGesture": True,
        }, delai_s=600)
        if "exceptionDetails" in resultat:
            details = resultat["exceptionDetails"]
            texte = (details.get("exception") or {}).get("description") or details.get("text") or "erreur JavaScript"
            raise Error(f"page.evaluate: {texte}")
        return resultat.get("result", {}).get("value")

    def wait_for_function(self, expression: str, arg: Any = None, timeout: float | None = None,
                          polling: float = 100) -> Any:
        delai_ms = self._delai(timeout)
        limite = time.monotonic() + delai_ms / 1000
        while True:
            try:
                valeur = self.evaluate(expression, arg)
            except TimeoutError:
                raise
            except Error:
                if self._ferme:
                    raise
                valeur = None  # navigation en cours
            if valeur:
                return valeur
            if time.monotonic() >= limite:
                raise TimeoutError(f"Timeout {delai_ms:.0f}ms exceeded (wait_for_function)")
            self.wait_for_timeout(polling if isinstance(polling, (int, float)) else 100)

    # ------------------------------------------------------------------ contenu
    def locator(self, selector: str) -> Locator:
        return Locator(self, selector)

    def inner_text(self, selector: str, timeout: float | None = None) -> str:
        return Locator(self, selector).first.inner_text(timeout=timeout)

    def title(self) -> str:
        return self.evaluate("document.title") or ""

    def content(self) -> str:
        return self.evaluate(_JS_CONTENU) or ""

    def screenshot(self, path: str | None = None, full_page: bool = False, **_: Any) -> bytes:
        params: dict[str, Any] = {"format": "png"}
        if full_page:
            mesures = self._appel("Page.getLayoutMetrics")
            taille = mesures.get("cssContentSize") or mesures.get("contentSize")
            params["captureBeyondViewport"] = True
            params["clip"] = {"x": 0, "y": 0, "width": math.ceil(taille["width"]),
                              "height": math.ceil(taille["height"]), "scale": 1}
        image = base64.b64decode(self._appel("Page.captureScreenshot", params, delai_s=180)["data"])
        if path:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            with open(path, "wb") as f:
                f.write(image)
        return image

    def close(self) -> None:
        if not self._ferme:
            try:
                self._context._browser._appel("Target.closeTarget", {"targetId": self._target_id}, delai_s=5)
            except Exception:  # noqa: BLE001
                pass
        self._ferme = True
        self._conn.close()


# ============================================================================ requêtes HTTP
class APIRequestContext:
    """``context.request`` : requêtes HTTP avec la session (cookies) du navigateur."""

    def __init__(self, context: "BrowserContext"):
        self._context = context

    def get(self, url: str, timeout: float | None = None, headers: dict | None = None, **_: Any) -> APIResponse:
        delai_ms = float(timeout or self._context._timeout_ms or DEFAULT_TIMEOUT_MS)
        page = next((p for p in self._context._pages if not p.is_closed()), None)
        if page is not None:
            # La page fait elle-même la requête : mêmes cookies, même proxy, même réseau.
            try:
                r = page.evaluate(_JS_FETCH, {"url": url, "timeout": delai_ms, "headers": headers or {}})
                return APIResponse(r["status"], r["url"], base64.b64decode(r["corps"]), r["headers"])
            except TimeoutError:
                raise
            except Error:
                pass  # requête refusée par la page (autre site…) : envoi direct ci-dessous
        return self._direct(url, delai_ms, headers or {})

    def _direct(self, url: str, delai_ms: float, headers: dict) -> APIResponse:
        hote = (urlsplit(url).hostname or "").lower()
        cookies = []
        for c in self._context.cookies():
            domaine = c.get("domain", "").lower().lstrip(".")
            if hote == domaine or hote.endswith("." + domaine):
                cookies.append(f"{c['name']}={c['value']}")
        entetes = {"User-Agent": self._context._browser._user_agent.replace("Headless", ""), **headers}
        if cookies:
            entetes["Cookie"] = "; ".join(cookies)
        contexte_ssl = ssl._create_unverified_context() if self._context._ignore_https else None
        requete = urllib.request.Request(url, headers=entetes)
        try:
            with urllib.request.urlopen(requete, timeout=delai_ms / 1000, context=contexte_ssl) as reponse:
                return APIResponse(reponse.status, reponse.geturl(), reponse.read(), dict(reponse.headers))
        except urllib.error.HTTPError as exc:
            return APIResponse(exc.code, url, exc.read() or b"", dict(exc.headers or {}))
        except (OSError, ValueError) as exc:
            raise Error(f"apiRequestContext.get: {exc}") from exc


# ============================================================================ contexte
_CHAMPS_COOKIE = ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")


def _cookie_playwright(c: dict) -> dict:
    cookie = {k: c[k] for k in _CHAMPS_COOKIE if k in c}
    cookie.setdefault("path", "/")
    cookie.setdefault("expires", -1)
    cookie.setdefault("httpOnly", False)
    cookie.setdefault("secure", False)
    cookie.setdefault("sameSite", "Lax")
    return cookie


def _cookie_navigateur(c: dict) -> dict:
    cookie = {k: c[k] for k in ("name", "value", "domain", "path", "secure", "httpOnly") if k in c}
    if c.get("sameSite") in ("Strict", "Lax", "None"):
        cookie["sameSite"] = c["sameSite"]
    if isinstance(c.get("expires"), (int, float)) and c["expires"] > 0:
        cookie["expires"] = c["expires"]
    return cookie


class BrowserContext:
    def __init__(self, browser: "Browser", viewport: dict | None = None, locale: str | None = None,
                 ignore_https_errors: bool = False, storage_state: dict | None = None, **_: Any):
        self._browser = browser
        self._viewport = viewport
        self._locale = locale
        self._ignore_https = ignore_https_errors
        self._timeout_ms: float = DEFAULT_TIMEOUT_MS
        self._pages: list[Page] = []
        self.request = APIRequestContext(self)
        if ignore_https_errors:
            try:
                browser._appel("Security.setIgnoreCertificateErrors", {"ignore": True})
            except Error:
                pass
        if storage_state and storage_state.get("cookies"):
            browser._appel("Storage.setCookies",
                           {"cookies": [_cookie_navigateur(c) for c in storage_state["cookies"]]})

    @property
    def pages(self) -> list[Page]:
        return [p for p in self._pages if not p.is_closed()]

    def set_default_timeout(self, timeout: float) -> None:
        self._timeout_ms = timeout

    def new_page(self) -> Page:
        page = Page(self, self._browser._nouvel_onglet())
        self._pages.append(page)
        return page

    def cookies(self) -> list[dict]:
        return [_cookie_playwright(c) for c in self._browser._appel("Storage.getCookies").get("cookies", [])]

    def storage_state(self) -> dict:
        return {"cookies": self.cookies(), "origins": []}

    def close(self) -> None:
        for page in self._pages:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass
        self._pages.clear()
        if self in self._browser._contextes:
            self._browser._contextes.remove(self)


# ============================================================================ navigateur
class Browser:
    """Edge / Chrome lancé avec le protocole de débogage sur un profil temporaire."""

    def __init__(self, executable: str, headless: bool, delai_demarrage_s: float = 30, args: list | None = None):
        self._profil = tempfile.mkdtemp(prefix="xpfibre-navigateur-")
        self._contextes: list[BrowserContext] = []
        self._port: int | None = None
        self._detache = False
        arguments = [
            executable, "--remote-debugging-port=0", "--remote-allow-origins=http://127.0.0.1",
            f"--user-data-dir={self._profil}", "--no-first-run", "--no-default-browser-check",
            "--disable-sync", "--disable-extensions", "--disable-popup-blocking",
            "--disable-background-networking", "--disable-features=msEdgeSidebarV2,msUndersideButton,Translate",
            "--lang=fr-FR",
        ]
        if headless:
            arguments += ["--headless=new", "--hide-scrollbars", "--mute-audio", "--window-size=1600,1000"]
        arguments += list(args or []) + ["about:blank"]
        try:
            self._processus = subprocess.Popen(
                arguments, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if headless else 0,
            )
        except OSError as exc:
            shutil.rmtree(self._profil, ignore_errors=True)
            raise Error(f"lancement du navigateur impossible ({exc})") from exc

        fichier_port = os.path.join(self._profil, "DevToolsActivePort")
        limite = time.monotonic() + delai_demarrage_s
        while True:
            code = self._processus.poll()
            if code is not None and code != 0:
                self.close()
                raise Error(f"le navigateur s'est arrêté au démarrage (code {code})")
            self._detache = code == 0  # le lanceur a passé la main à un autre processus
            try:
                with open(fichier_port, encoding="utf-8") as f:
                    self._port = int(f.readline().strip())
                version = self._json("version")
                break
            except (OSError, ValueError):
                if time.monotonic() > limite:
                    self.close()
                    raise Error(
                        f"le navigateur n'a pas ouvert son port de débogage en {delai_demarrage_s:.0f} s "
                        "(débogage à distance peut-être interdit par une stratégie de l'entreprise)"
                    ) from None
                time.sleep(0.2)
        self._user_agent: str = version.get("User-Agent", "")
        self._onglets_libres = [p["id"] for p in self._attendre_onglets()]

    def _json(self, chemin: str) -> Any:
        with urllib.request.urlopen(f"http://127.0.0.1:{self._port}/json/{chemin}", timeout=5) as reponse:
            return json.loads(reponse.read().decode("utf-8"))

    def _attendre_onglets(self) -> list[dict]:
        limite = time.monotonic() + 10
        while True:
            try:
                pages = [p for p in self._json("list") if p.get("type") == "page"]
            except (OSError, ValueError):
                pages = []
            if pages or time.monotonic() > limite:
                return sorted(pages, key=lambda p: p.get("url") != "about:blank")
            time.sleep(0.2)

    def _appel(self, methode: str, params: dict | None = None, delai_s: float = 30) -> dict:
        try:
            adresse = self._json("version")["webSocketDebuggerUrl"]
        except (OSError, ValueError, KeyError) as exc:
            raise Error("Target page, context or browser has been closed") from exc
        with _Connexion(adresse) as connexion:
            return connexion.appel(methode, params, delai_s)

    def _nouvel_onglet(self) -> str:
        if self._onglets_libres:
            return self._onglets_libres.pop(0)
        return self._appel("Target.createTarget", {"url": "about:blank"})["targetId"]

    def new_context(self, **kwargs: Any) -> BrowserContext:
        contexte = BrowserContext(self, **kwargs)
        self._contextes.append(contexte)
        return contexte

    def is_connected(self) -> bool:
        if self._port is None:
            return False
        if self._processus.poll() is None and not self._detache:
            return True
        try:
            self._json("version")
            return True
        except (OSError, ValueError):
            return False

    def close(self) -> None:
        for contexte in list(self._contextes):
            contexte.close()
        if self._port is not None and self.is_connected():
            try:
                self._appel("Browser.close", delai_s=5)
            except Exception:  # noqa: BLE001
                pass
        try:
            self._processus.wait(10)
        except subprocess.TimeoutExpired:
            self._processus.kill()
        if self._detache:
            limite = time.monotonic() + 10
            while time.monotonic() < limite and self.is_connected():
                time.sleep(0.2)
        self._port = None
        for _ in range(20):  # fichiers du profil parfois encore verrouillés un court instant
            shutil.rmtree(self._profil, ignore_errors=True)
            if not os.path.exists(self._profil):
                break
            time.sleep(0.25)


# ============================================================================ point d'entrée
class _Chromium:
    def __init__(self, owner: "Playwright"):
        self._owner = owner

    def launch(self, channel: str | None = None, headless: bool = True, executable_path: str | None = None,
               timeout: float = 30_000, args: list | None = None, **_: Any) -> Browser:
        executable = executable_path or _trouver_executable(channel)
        if not executable:
            nom = {"msedge": "Microsoft Edge", "chrome": "Google Chrome"}.get(channel or "", "Edge ou Chrome")
            raise Error(f"{nom} introuvable sur ce poste")
        browser = Browser(executable, headless, timeout / 1000 if timeout else 30, args)
        self._owner._navigateurs.append(browser)
        return browser


class Playwright:
    def __init__(self) -> None:
        self._navigateurs: list[Browser] = []
        self.chromium = _Chromium(self)

    def stop(self) -> None:
        for browser in self._navigateurs:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass
        self._navigateurs.clear()


class _SyncPlaywright:
    def start(self) -> Playwright:
        self._pw = Playwright()
        return self._pw

    def __enter__(self) -> Playwright:
        return self.start()

    def __exit__(self, *exc) -> bool:
        self._pw.stop()
        return False


def sync_playwright() -> _SyncPlaywright:
    return _SyncPlaywright()


__all__ = [
    "APIResponse", "Browser", "BrowserContext", "Error", "Locator", "Page", "Playwright",
    "Response", "TimeoutError", "sync_playwright",
]
