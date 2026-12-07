"""Cycle de vie du navigateur et authentification sur XpFibre.

L'utilisateur s'identifie lui-même dans la fenêtre du navigateur (adresse e-mail, mot de
passe, MFA…), comme pour le lien SharePoint : l'outil ne connaît ni ne stocke aucun
identifiant. Il attend que la page XpFibre soit ouverte, puis partage les cookies de la
session avec les navigateurs d'export.

Toutes les méthodes doivent être appelées depuis le même thread (API sync de Playwright).
"""

from __future__ import annotations

import os
import time
from typing import Callable
from urllib.parse import urlsplit

try:
    if os.environ.get("XPFIBRE_SANS_PLAYWRIGHT", "").strip().lower() in {"1", "true", "oui", "yes"}:
        raise ImportError("mode sans Playwright demandé")
    from playwright.sync_api import (
        Browser,
        BrowserContext,
        Locator,
        Page,
        Playwright,
        Error as PWError,
        TimeoutError as PWTimeout,
        sync_playwright,
    )

    PLAYWRIGHT_LITE = False
except ImportError:  # Playwright non installé (poste sans droits) : pilotage direct d'Edge/Chrome
    from .playwright_lite import (  # type: ignore[assignment]
        Browser,
        BrowserContext,
        Locator,
        Page,
        Playwright,
        Error as PWError,
        TimeoutError as PWTimeout,
        sync_playwright,
    )

    PLAYWRIGHT_LITE = True

from app.config import Settings

Logger = Callable[[str, str], None]

PASSWORD_SELECTOR = 'input[type="password"]'


class LoginError(RuntimeError):
    pass


def first_visible(locator: Locator) -> Locator | None:
    try:
        for item in locator.all():
            if item.is_visible():
                return item
    except Exception:
        pass
    return None


class BrowserSession:
    def __init__(
        self,
        settings: Settings,
        log: Logger,
        *,
        storage_state: dict | None = None,
        headless: bool | None = None,
        on_authenticated: Callable[[list[dict]], None] | None = None,
        quiet: bool = False,
    ):
        self.settings = settings
        self.log = log
        self._storage_state = storage_state
        self._headless = headless
        self.on_authenticated = on_authenticated
        self._quiet = quiet
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self.logged_in = False
        self._force_visible = False  # fenêtre affichée pour que l'utilisateur s'identifie

    # ------------------------------------------------------------------ lifecycle
    @property
    def started(self) -> bool:
        return self.page is not None

    def start(self) -> None:
        if self.started:
            return
        self._pw = sync_playwright().start()
        channel = self.settings.browser_channel
        headless = self.settings.headless if self._headless is None else self._headless
        headless = headless and not self._force_visible
        self._running_headless = headless
        launch_kwargs = {"headless": headless}
        try:
            if channel and channel != "chromium":
                self._browser = self._pw.chromium.launch(channel=channel, **launch_kwargs)
            else:
                self._browser = self._pw.chromium.launch(**launch_kwargs)
        except Exception as exc:
            self.log("warning", f"Navigateur « {channel} » indisponible ({exc.__class__.__name__}), essai avec Chromium…")
            try:
                self._browser = self._pw.chromium.launch(**launch_kwargs)
            except Exception as exc2:
                self.close()
                if PLAYWRIGHT_LITE:
                    raise RuntimeError(f"Impossible de lancer Microsoft Edge ou Google Chrome : {exc2}") from exc2
                raise RuntimeError(
                    "Impossible de lancer un navigateur. Installez Chromium avec : "
                    "python -m playwright install chromium"
                ) from exc2

        self.context = self._browser.new_context(
            accept_downloads=True,
            viewport={"width": 1600, "height": 1000},
            locale="fr-FR",
            ignore_https_errors=True,
            storage_state=self._storage_state,
        )
        self.context.set_default_timeout(self.settings.timeout_ms)
        self.page = self.context.new_page()
        self.logged_in = self._storage_state is not None
        if not self._quiet:
            mode = " (Playwright absent : pilotage direct du navigateur)" if PLAYWRIGHT_LITE else ""
            self.log("info", f"Navigateur démarré{mode}.")

    def close(self) -> None:
        if self.logged_in and self.context is not None:
            try:  # garde la session pour le prochain démarrage (pas de nouvelle identification)
                self._storage_state = self.context.storage_state()
            except Exception:
                pass
        for closer in (
            lambda: self.context and self.context.close(),
            lambda: self._browser and self._browser.close(),
            lambda: self._pw and self._pw.stop(),
        ):
            try:
                closer()
            except Exception:
                pass
        self._pw = self._browser = self.context = self.page = None
        self.logged_in = False
        self._force_visible = False

    # ------------------------------------------------------------------ partage de session
    def storage_state(self) -> dict:
        return self.context.storage_state()

    def browser_fetcher(self):
        """Téléchargements par ce navigateur (mode sans Playwright), sinon None."""
        if not PLAYWRIGHT_LITE or self._browser is None:
            return None
        from .browser_fetch import BrowserFetcher

        return BrowserFetcher(self._browser, self.settings.base_url)

    def user_agent(self) -> str:
        return self.page.evaluate("navigator.userAgent")

    def _authenticated(self) -> None:
        self.logged_in = True
        if self.on_authenticated:
            self.on_authenticated(self.context.cookies())

    def healthy(self) -> bool:
        try:
            return self.page is not None and not self.page.is_closed() and self._browser.is_connected()
        except Exception:
            return False

    def restart(self) -> None:
        self.close()
        self.start()

    # ------------------------------------------------------------------ helpers
    def wait_idle(self, timeout: int = 15000) -> None:
        try:
            self.page.wait_for_load_state("networkidle", timeout=timeout)
        except PWTimeout:
            pass

    def on_login_page(self) -> bool:
        return "/login" in self.page.url.lower() or first_visible(self.page.locator(PASSWORD_SELECTOR)) is not None

    def on_xpfibre(self) -> bool:
        """Page XpFibre ouverte avec une session valide (hors page de connexion)."""
        try:
            hote = (urlsplit(self.page.url).hostname or "").lower()
        except Exception:
            return False
        return hote == (urlsplit(self.settings.base_url).hostname or "").lower() and not self.on_login_page()

    def goto(self, url: str, attempts: int = 4) -> int:
        """Navigue vers une URL (avec nouvelles tentatives si le serveur répond en erreur)
        et se reconnecte si la session a expiré. Renvoie le statut HTTP de la page."""
        status = 200
        for attempt in range(1, attempts + 1):
            try:
                response = self.page.goto(url, wait_until="domcontentloaded")
                status = response.status if response else 200
                if status < 500:
                    break
                error = f"HTTP {response.status}"
            except PWError as exc:
                if "net::" not in str(exc) and "Timeout" not in str(exc):
                    raise
                error = str(exc).splitlines()[0]
            if attempt == attempts:
                raise RuntimeError(f"page inaccessible après {attempts} tentatives ({error})")
            self.page.wait_for_timeout(2000 * attempt)  # le serveur respire : 2 s, 4 s, 6 s
        self.wait_idle()
        if self.on_login_page():
            self.log("warning", "Session XpFibre expirée.")
            self.logged_in = False
            self.login(target_url=url)
            status = 200
        return status

    # ------------------------------------------------------------------ login
    def login(self, target_url: str | None = None, should_stop: Callable[[], bool] = lambda: False) -> None:
        """Ouvre XpFibre ; si une identification est nécessaire, l'utilisateur la fait dans la
        fenêtre du navigateur et l'outil attend que la page XpFibre s'affiche."""
        self.start()
        target_url = target_url or self.settings.list_url
        self.page.goto(target_url, wait_until="domcontentloaded")
        self.wait_idle()

        if self.on_xpfibre():
            self._authenticated()
            if not self._quiet:
                self.log("success", "Connecté à XpFibre.")
            return

        if self._quiet:  # navigateur d'export sans fenêtre : l'identification se fait dans la fenêtre principale
            raise LoginError("session XpFibre expirée : rechargez la liste des dossiers pour vous reconnecter, "
                             "puis relancez l'export (les dossiers déjà exportés seront ignorés)")

        if self._running_headless:  # il faut une fenêtre visible pour s'identifier
            self.close()
            self._force_visible = True
            self.start()
            self.page.goto(target_url, wait_until="domcontentloaded")
            self.wait_idle()

        if not self.on_xpfibre():
            self._wait_for_user_login(should_stop)
            if target_url.rstrip("/") not in self.page.url:
                self.page.goto(target_url, wait_until="domcontentloaded")
            self.wait_idle()

        self._authenticated()
        self.log("success", "Connexion à XpFibre réussie.")

    def _wait_for_user_login(self, should_stop: Callable[[], bool]) -> None:
        try:
            self.page.bring_to_front()
        except Exception:
            pass
        minutes = self.settings.login_timeout_s // 60
        self.log("info", "🔐 Identifiez-vous sur XpFibre dans la fenêtre du navigateur (adresse e-mail, mot de passe…). "
                         f"L'outil continue dès que la connexion est faite (délai : {minutes} min). Ne fermez pas la fenêtre.")
        deadline = time.monotonic() + self.settings.login_timeout_s
        while not self.on_xpfibre():
            if should_stop():
                raise LoginError("connexion à XpFibre annulée")
            if not self.healthy():
                self.close()
                raise LoginError("fenêtre du navigateur fermée avant la fin de l'identification : "
                                 "relancez l'action pour vous connecter")
            if time.monotonic() > deadline:
                raise LoginError(f"identification XpFibre non terminée après {minutes} min : relancez l'action")
            try:
                self.page.wait_for_timeout(1000)
            except PWError:
                pass
