"""Cycle de vie du navigateur Playwright et authentification sur XpFibre.

Toutes les méthodes doivent être appelées depuis le même thread (API sync de Playwright).
"""

from __future__ import annotations

import os
from typing import Callable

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

EMAIL_SELECTORS = (
    'input[type="email"], input[name*="mail" i], input[id*="mail" i], '
    'input[name*="user" i], input[id*="user" i], input[name*="login" i], input[id*="login" i]'
)
PASSWORD_SELECTOR = 'input[type="password"]'
SUBMIT_SELECTORS = (
    'button[type="submit"], input[type="submit"], '
    'button:has-text("Connexion"), button:has-text("Se connecter"), '
    'button:has-text("Suivant"), button:has-text("Login"), button:has-text("Next")'
)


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

    # ------------------------------------------------------------------ partage de session
    def storage_state(self) -> dict:
        return self.context.storage_state()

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
            self.log("warning", "Session expirée, reconnexion…")
            self.logged_in = False
            self.login(target_url=url)
            status = 200
        return status

    # ------------------------------------------------------------------ login
    def login(self, target_url: str | None = None) -> None:
        self.start()
        page = self.page
        target_url = target_url or self.settings.list_url
        if not self._quiet:
            self.log("info", f"Connexion à {self.settings.base_url} avec {self.settings.email}…")

        page.goto(target_url, wait_until="domcontentloaded")
        self.wait_idle()

        if not self.on_login_page():
            self._authenticated()
            if not self._quiet:
                self.log("success", "Déjà authentifié.")
            return

        before = page.url
        try:
            self._fill_credentials()
        except PWTimeout as exc:
            raise LoginError("Formulaire de connexion introuvable ou non reconnu.") from exc

        # Attend la réponse réelle du serveur (redirection), et non un simple « réseau au repos »
        try:
            page.wait_for_url(lambda u: u != before, timeout=self.settings.timeout_ms)
            page.wait_for_load_state("domcontentloaded")
        except PWTimeout:
            pass
        # Page Microsoft « Rester connecté ? » éventuelle
        stay = first_visible(page.locator('#idSIButton9, input[value="Oui"], input[value="Yes"]'))
        if stay is not None and "microsoft" in page.url:
            stay.click()
            self.wait_idle()

        if self.on_login_page():
            error = first_visible(page.locator(".validation-summary-errors, .alert-danger, .error, [role=alert]"))
            detail = f" ({error.inner_text().strip()})" if error else ""
            raise LoginError(f"Échec de l'authentification{detail}. Vérifiez les identifiants du fichier .env.")

        if target_url.rstrip("/") not in page.url:
            page.goto(target_url, wait_until="domcontentloaded")
            self.wait_idle()

        self._authenticated()
        self.log("success", "Authentification réussie.")

    def _fill_credentials(self) -> None:
        page = self.page
        page.locator(f"{EMAIL_SELECTORS}, {PASSWORD_SELECTOR}").first.wait_for(state="visible", timeout=20000)

        email_input = first_visible(page.locator(EMAIL_SELECTORS))
        if email_input is not None:
            email_input.fill(self.settings.email)

        password_input = first_visible(page.locator(PASSWORD_SELECTOR))
        if password_input is None:
            # Connexion en deux étapes (email puis mot de passe)
            self._submit(email_input)
            page.locator(PASSWORD_SELECTOR).first.wait_for(state="visible", timeout=30000)
            password_input = first_visible(page.locator(PASSWORD_SELECTOR))

        password_input.fill(self.settings.password)
        self._submit(password_input)

    def _submit(self, field: Locator | None) -> None:
        button = first_visible(self.page.locator(SUBMIT_SELECTORS))
        if button is not None:
            button.click()
        elif field is not None:
            field.press("Enter")
