"""Liens SharePoint et connexion par le navigateur, avec l'identité de l'utilisateur.

Repris de dispatch_data_by_id (dispatch_sna/services/sharepoint/connexion.py), lui-même
repris d'audit_validation_finale. Même processus :

1. l'utilisateur colle le **lien du dossier** SharePoint de sortie ;
2. « 🔗 Se connecter » : d'abord **sans fenêtre** (le profil dédié a peut-être encore une
   session valide), sinon une fenêtre **Microsoft Edge** (Chrome à défaut) s'ouvre sur le
   dossier ; l'utilisateur s'identifie normalement (compte professionnel, MFA) ; dès que la
   session ouvre le dossier par l'API, la fenêtre se ferme ;
3. l'outil interroge ensuite l'**API SharePoint** avec cette session (services.sharepoint.rest).

L'outil n'enregistre ni mot de passe ni cookie : la session reste dans le profil dédié du
navigateur (%LOCALAPPDATA%\\XpFibreExport\\navigateur), chiffré par Windows.
"""
from __future__ import annotations

import atexit
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import rest
from .navigateur import NavigateurFerme, NavigateurIndisponible, NavigateurPilote, cookies_pour, trouver_navigateur

_RACINE_WEBDAV = re.compile(r"^\\\\(?P<hote>[^\\@]+)@SSL(?:@\d+)?\\DavWWWRoot(?P<chemin>\\.*)?$", re.I)
_PARTAGE_RESOLUBLE = re.compile(r"^/:[a-z]:/r(/.*)$", re.I)       # /:f:/r/sites/… : chemin lisible
_PARTAGE_OPAQUE = re.compile(r"^/:[a-z]:/[a-z]/", re.I)           # /:f:/s/…/EaBc… : sans chemin


COOKIES_SESSION = ("FedAuth", "rtFa", "SPOIDCRL")   # cookies d'une session SharePoint ouverte
PATIENCE_S = 20        # session présente mais API en échec : arrêt et diagnostic au bout de ce délai
DELAI_ESSAI_S = 15     # délai réseau d'un essai pendant la connexion


class LienInvalide(ValueError):
    """Le texte saisi n'est pas un lien SharePoint de dossier exploitable."""


class AccesImpossible(RuntimeError):
    """Connexion impossible : délai dépassé, dossier introuvable, droits insuffisants."""


@dataclass(frozen=True)
class LienSharePoint:
    """Dossier SharePoint : hôte et chemin serveur décodé (``/sites/X/Shared Documents/Audit``)."""
    hote: str
    chemin: str

    @property
    def url(self) -> str:
        return f"https://{self.hote}{quote(self.chemin, safe='/')}"


def est_lien(texte: str) -> bool:
    """Vrai si le texte saisi est un lien SharePoint (https:// ou chemin WebDAV), pas un dossier local."""
    t = (texte or "").strip().strip('"')
    return bool(re.match(r"^https?://", t, re.I) or _RACINE_WEBDAV.match(t))


def analyser_lien(texte: str) -> LienSharePoint:
    """Lien collé → dossier SharePoint. Acceptés, comme dans audit_validation_finale :

    - l'adresse du dossier : ``https://x.sharepoint.com/sites/S/Shared%20Documents/Audit`` ;
    - la barre d'adresse sur la bibliothèque : ``…/Forms/AllItems.aspx?id=%2Fsites%2FS%2F…`` ;
    - un lien de partage au chemin lisible : ``https://x.sharepoint.com/:f:/r/sites/S/…?csf=1`` ;
    - un chemin WebDAV ``\\\\x.sharepoint.com@SSL\\DavWWWRoot\\sites\\S\\…``.

    Un lien de partage opaque (``/:f:/s/S/EaBc…``) ne contient pas le chemin : refusé, avec la
    marche à suivre.
    """
    brut = (texte or "").strip().strip('"').strip()
    if not brut:
        raise LienInvalide("aucun lien saisi")
    webdav = _RACINE_WEBDAV.match(brut)
    if webdav:
        chemin = (webdav.group("chemin") or "").replace("\\", "/")
        return LienSharePoint(webdav.group("hote").lower(), _nettoyer(unquote(chemin)))
    if not re.match(r"^https?://", brut, re.I):
        raise LienInvalide("le lien doit commencer par https:// (adresse SharePoint du dossier)")
    morceaux = urlsplit(brut)
    hote = (morceaux.hostname or "").lower()
    if not hote:
        raise LienInvalide("adresse sans nom de serveur")
    chemin = morceaux.path
    identifiant = parse_qs(morceaux.query).get("id") or parse_qs(morceaux.query).get("RootFolder")
    if identifiant:
        return LienSharePoint(hote, _nettoyer(unquote(identifiant[0])))
    if _PARTAGE_OPAQUE.match(chemin) and not _PARTAGE_RESOLUBLE.match(chemin):
        raise LienInvalide("lien de partage sans chemin de dossier — ouvrez le dossier dans SharePoint et "
                           "copiez l'adresse de la barre du navigateur")
    partage = _PARTAGE_RESOLUBLE.match(chemin)
    if partage:
        chemin = partage.group(1)
    chemin = unquote(chemin)
    if "/Forms/" in chemin:
        chemin = chemin.split("/Forms/")[0]
    elif chemin.lower().endswith(".aspx"):
        raise LienInvalide("ce lien désigne une page, pas un dossier de documents")
    chemin = _nettoyer(chemin)
    if chemin.count("/") < 2:
        raise LienInvalide("le lien doit désigner un dossier d'une bibliothèque (…/sites/<site>/<bibliothèque>/…)")
    return LienSharePoint(hote, chemin)


def _nettoyer(chemin: str) -> str:
    return re.sub(r"/{2,}", "/", "/" + chemin.strip().strip("/"))


# ── Sessions établies (une par hôte SharePoint) ───────────────────
_CLIENTS: dict[str, rest.ClientSharePoint] = {}
_VERIFIES: set[tuple[str, str]] = set()      # (hôte, dossier) ouverts avec succès : connexion PAR LIEN
_VERROU = threading.Lock()
# Un seul navigateur à la fois : les deux liens partagent le profil dédié, qu'un second
# navigateur ne peut pas ouvrir en même temps. La 2e connexion attend, puis réutilise la session.
_VERROU_NAVIGATEUR = threading.Lock()


def client_pour(lien: str) -> rest.ClientSharePoint:
    hote = analyser_lien(lien).hote
    with _VERROU:
        client = _CLIENTS.get(hote)
    if client is None:
        raise rest.AuthentificationRequise("pas de session SharePoint : cliquez sur « 🔗 Se connecter »")
    return client


def est_connecte(lien: str) -> bool:
    """Vrai si CE lien a été ouvert avec succès (pas seulement un autre lien du même site)."""
    try:
        l = analyser_lien(lien)
    except LienInvalide:
        return False
    with _VERROU:
        return l.hote in _CLIENTS and (l.hote, l.chemin.casefold()) in _VERIFIES


def enregistrer_client(client: rest.ClientSharePoint, chemin: str | None = None) -> None:
    with _VERROU:
        _CLIENTS[client.hote] = client
        if chemin is not None:
            _VERIFIES.add((client.hote, chemin.casefold()))


def oublier_lien(texte: str) -> None:
    """Oublie la connexion d'UN lien ; la session de son site est gardée si un autre lien l'utilise."""
    try:
        l = analyser_lien(texte)
    except LienInvalide:
        return
    with _VERROU:
        _VERIFIES.discard((l.hote, l.chemin.casefold()))
        dernier = not any(h == l.hote for h, _c in _VERIFIES)
        if dernier:
            _CLIENTS.pop(l.hote, None)
    if dernier:
        fermer_navigateurs(l.hote)


def oublier_connexion() -> None:
    """Oublie les sessions de l'outil (mémoire et profil du navigateur dédié)."""
    from .navigateur import dossier_profil
    fermer_navigateurs()
    with _VERROU:
        _CLIENTS.clear()
        _VERIFIES.clear()
    shutil.rmtree(dossier_profil(), ignore_errors=True)


def navigateur_disponible() -> bool:
    return trouver_navigateur() is not None


def connecter_navigateur(texte, on_etape=None, interactif=True, delai_s=300, delai_silencieux_s=15,
                         fabrique=NavigateurPilote, client_factory=rest.ClientSharePoint) -> rest.ClientSharePoint:
    """Connexion au dossier SharePoint avec l'identité de l'utilisateur, via le navigateur.

    Raises:
        LienInvalide, NavigateurIndisponible, NavigateurFerme, AccesImpossible,
        rest.AuthentificationRequise (non interactif et aucune session valide).
    """
    lien = analyser_lien(texte)
    with _VERROU_NAVIGATEUR:
        return _connecter(lien, on_etape, interactif, delai_s, delai_silencieux_s, fabrique, client_factory)


def _connecter(lien, on_etape, interactif, delai_s, delai_silencieux_s, fabrique, client_factory,
               patience_s=None):
    patience_s = PATIENCE_S if patience_s is None else patience_s
    _trace_debut(lien)
    with _VERROU:
        deja = _CLIENTS.get(lien.hote)
    if deja is not None:                     # même site que l'autre lien : même session, sans navigateur
        try:
            deja.verifier(lien.chemin)
            enregistrer_client(deja, lien.chemin)
            _trace("session du même site réutilisée : OK")
            return deja
        except (rest.AuthentificationRequise, NavigateurFerme):
            _trace("session du même site expirée (ou navigateur relais fermé) : nouvelle connexion")
        except FileNotFoundError as exc:
            raise AccesImpossible(f"connecté à SharePoint, mais le dossier est introuvable : {lien.chemin} "
                                  "— vérifiez le lien (il doit ouvrir le dossier dans le navigateur)") from exc

    dits: set[str] = set()

    def dire(message):
        _trace(f"étape : {message}")
        if on_etape is not None:
            on_etape(message)

    def dire_une_fois(message):
        if message not in dits:
            dits.add(message)
            dire(message)

    def verifier(client):
        try:
            client.verifier(lien.chemin)
        except FileNotFoundError as exc:
            enregistrer_client(client)       # session valide : gardée pour l'autre lien (sans fenêtre)
            raise AccesImpossible(f"connecté à SharePoint, mais le dossier est introuvable : {lien.chemin} "
                                  "— vérifiez le lien (il doit ouvrir le dossier dans le navigateur)") from exc
        except rest.TelechargementInterdit as exc:
            raise AccesImpossible(f"{exc}\n\n{rest.TelechargementInterdit.EXPLICATION}") from exc
        return client

    def attendre(nav, limite_s, pas_s, visible):
        """Relève la session du navigateur et essaie l'API, jusqu'au succès. Deux voies, comme
        audit_validation_finale : DIRECTE (cookies du navigateur, réseau de l'outil), puis, si la page
        SharePoint est affichée mais que l'outil ne l'atteint pas (proxy PAC, inspection SSL…), PAR LE
        NAVIGATEUR (la page fait l'appel). Retourne (client, par_navigateur, dernière cause)."""
        fin = time.monotonic() + limite_s
        echec_depuis, cause, n, echecs_page = None, "", 0, 0
        while time.monotonic() < fin:
            if not nav.ouvert():
                raise NavigateurFerme("fenêtre du navigateur fermée avant la fin de la connexion")
            n += 1
            try:
                tous = nav.cookies()
            except NavigateurFerme:
                raise
            except (OSError, RuntimeError, ValueError) as exc:
                _trace(f"essai {n} : lecture des cookies du navigateur impossible ({_court(exc)})")
                time.sleep(pas_s); continue
            cookies = cookies_pour(tous, lien.hote)
            session = [c for c in COOKIES_SESSION if c in cookies]
            page = _page_sur(nav, lien.hote)
            if not session and page is None:
                _trace(f"essai {n} : {len(tous)} cookie(s) dans le navigateur, aucune session pour {lien.hote} "
                       f"(cookies du site : {', '.join(sorted(cookies)) or 'aucun'}) — page : {_page(nav)}")
                echec_depuis = None
                time.sleep(pas_s); continue
            # 1. Voie directe
            client = client_factory(lien.hote, cookies)
            client.reessayer = False          # pendant la connexion : diagnostic rapide, pas de réessais
            delai = getattr(client, "delai_s", None)
            if delai:
                client.delai_s = min(delai, DELAI_ESSAI_S)   # un essai ne bloque pas 60 s
            try:
                verifier(client)
                if delai:
                    client.delai_s = delai
                client.reessayer = True
                _trace(f"essai {n} : accès direct accepté (cookies {', '.join(session) or 'du site'}) : OK")
                return client, False, ""
            except AccesImpossible:
                raise
            except rest.AuthentificationRequise as exc:
                cause = ("SharePoint refuse la session du navigateur quand elle est utilisée par l'outil "
                         f"({_court(exc)})")
            except Exception as exc:   # noqa: BLE001 — réseau, proxy, certificat, réponse inattendue
                cause = _cause_reseau(exc)
            _trace(f"essai {n} : accès direct en échec (cookies : {', '.join(sorted(cookies)) or 'aucun'}) : {cause}")
            # 2. Par le navigateur : la page SharePoint y est affichée, l'utilisateur y est connecté
            if page is not None:
                echecs_page += 1
                if echecs_page >= 2:            # la session vient peut-être juste d'être établie
                    dire_une_fois("🌐 SharePoint est ouvert dans le navigateur, mais l'outil ne l'atteint pas "
                                  f"directement ({cause}) — essai en passant par le navigateur…")
                    relais = client_factory(lien.hote, {})
                    relais.transport = (lambda methode, url, entetes, donnees, delai_r, _nav=nav:
                                        _nav.requete(lien.hote, methode, url, entetes, donnees, delai_r))
                    relais.reessayer = False
                    try:
                        verifier(relais)
                        relais.reessayer = True
                        _trace(f"essai {n} : accès PAR LE NAVIGATEUR accepté : OK")
                        return relais, True, ""
                    except (AccesImpossible, NavigateurFerme):
                        raise
                    except rest.AuthentificationRequise:
                        _trace(f"essai {n} : par le navigateur, identification pas encore terminée")
                        echec_depuis = None
                        time.sleep(pas_s); continue
                    except Exception as exc:   # noqa: BLE001
                        cause = f"même par le navigateur, SharePoint ne répond pas : {_cause_reseau(exc)}"
                        _trace(f"essai {n} : {cause}")
            echec_depuis = echec_depuis or time.monotonic()
            dire_une_fois(f"⚠️ le navigateur est connecté, mais l'outil n'accède pas encore à SharePoint : {cause}")
            relais_essaye = page is None or echecs_page >= 2
            if relais_essaye and time.monotonic() - echec_depuis >= patience_s:
                raise AccesImpossible(
                    f"le navigateur est connecté à SharePoint, mais l'outil n'arrive pas à utiliser cette "
                    f"session : {cause}\n\n{_conseil_reseau()}\n\nJournal détaillé de la connexion : {fichier_trace()}")
            time.sleep(pas_s)
        return None, False, cause

    def ouvrir(visible):
        nav = fabrique(lien.url, visible=visible)
        nav.__enter__()
        return nav

    def finir(nav, par_navigateur):
        if par_navigateur:
            garder_navigateur(lien.hote, nav)          # il reste ouvert : l'outil passe par lui
        else:
            nav.__exit__(None, None, None)

    dire("vérification d'une session SharePoint existante…")
    nav = ouvrir(False)
    try:
        client, par_navigateur, cause = attendre(nav, delai_silencieux_s, 1.0, visible=False)
    except BaseException:
        nav.__exit__(None, None, None)
        raise
    finir(nav, client is not None and par_navigateur)
    if client is None and cause and not cause.startswith("SharePoint refuse") and _page_sur(nav, lien.hote) is None:
        # Session présente mais API injoignable, et aucune page pour passer par le navigateur
        raise AccesImpossible(f"session SharePoint présente, mais l'outil ne joint pas l'API : {cause}\n\n"
                              f"{_conseil_reseau()}\n\nJournal détaillé de la connexion : {fichier_trace()}")
    if client is None:
        if not interactif:
            raise rest.AuthentificationRequise("connexion SharePoint requise : cliquez sur « 🔗 Se connecter »")
        dire("🔑 identifiez-vous dans la fenêtre du navigateur (compte professionnel) — cochez "
             "« Rester connecté » pour ne plus avoir à le faire")
        nav = ouvrir(True)
        try:
            client, par_navigateur, cause = attendre(nav, delai_s, 2.0, visible=True)
            if client is None:
                raise AccesImpossible(f"connexion SharePoint non terminée en {delai_s / 60:.0f} min"
                                      + (f" — dernière réponse : {cause}" if cause else
                                         " — aucune session SharePoint n'est apparue dans le navigateur")
                                      + f"\n\nJournal détaillé de la connexion : {fichier_trace()}")
        except BaseException:
            nav.__exit__(None, None, None)
            raise
        finir(nav, par_navigateur)
        if par_navigateur:
            getattr(nav, "reduire", lambda: None)()
            dire("✅ identification réussie — l'outil passe par le navigateur pour joindre SharePoint : "
                 "laissez sa fenêtre ouverte (elle est réduite)")
        else:
            dire("✅ identification réussie — fermeture du navigateur")
    elif par_navigateur:
        dire("✅ session SharePoint retrouvée — accès par le navigateur (fenêtre invisible)")
    else:
        dire("✅ session SharePoint retrouvée — accès direct")
    enregistrer_client(client, lien.chemin)
    return client


def par_le_navigateur(texte: str) -> bool:
    """Vrai si la connexion de ce lien passe par le navigateur (relais), plutôt qu'en direct."""
    try:
        hote = analyser_lien(texte).hote
    except LienInvalide:
        return False
    with _VERROU:
        client = _CLIENTS.get(hote)
    return client is not None and getattr(client, "transport", None) is not None


# ── Navigateurs gardés ouverts (accès par le navigateur) ──────────
_NAVIGATEURS: dict = {}


def garder_navigateur(hote: str, nav) -> None:
    """Garde ouvert le navigateur par lequel passent les requêtes de ``hote``."""
    with _VERROU:
        ancien = _NAVIGATEURS.pop(hote, None)
        _NAVIGATEURS[hote] = nav
    if ancien is not None and ancien is not nav:
        ancien.__exit__(None, None, None)


def fermer_navigateurs(hote: str | None = None) -> None:
    """Ferme les navigateurs gardés ouverts (tous, ou celui d'un site) : fin de l'outil, « Oublier »."""
    with _VERROU:
        navs = list(_NAVIGATEURS.values()) if hote is None else [n for n in [_NAVIGATEURS.get(hote)] if n]
        if hote is None:
            _NAVIGATEURS.clear()
        else:
            _NAVIGATEURS.pop(hote, None)
    for nav in navs:
        try:
            nav.__exit__(None, None, None)
        except Exception:  # noqa: BLE001
            pass


atexit.register(fermer_navigateurs)


def _page_sur(nav, hote):
    page_sur = getattr(nav, "page_sur", None)
    if page_sur is None:
        return None
    try:
        return page_sur(hote)
    except Exception:   # noqa: BLE001
        return None


# ── Diagnostic de connexion ───────────────────────────────────────


def fichier_trace() -> str:
    from .navigateur import dossier_profil
    return os.path.join(os.path.dirname(dossier_profil()), "connexion_sharepoint.log")


def _trace(message: str) -> None:
    """Journal de connexion (aucun mot de passe ni valeur de cookie : seulement leurs NOMS)."""
    try:
        os.makedirs(os.path.dirname(fichier_trace()), exist_ok=True)
        with open(fichier_trace(), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')}  {message}\n")
    except OSError:
        pass


def _trace_debut(lien) -> None:
    try:
        with open(fichier_trace(), "w", encoding="utf-8") as f:
            f.write(f"Connexion SharePoint — {time.strftime('%d/%m/%Y %H:%M:%S')}\n")
    except OSError:
        pass
    _trace(f"lien : hôte {lien.hote}, dossier {lien.chemin}")
    _trace(f"navigateur : {trouver_navigateur() or 'introuvable'}")
    _trace(f"proxy de l'outil : {rest.proxy_utilise() or 'aucun (connexion directe)'} ; "
           f"script de proxy (PAC) du poste : {_pac() or 'aucun'}")


def _page(nav) -> str:
    try:
        return urlsplit(nav.url_courante()).hostname or "?"
    except Exception:   # noqa: BLE001
        return "?"


def _court(exc) -> str:
    return (str(exc) or type(exc).__name__).splitlines()[0][:200]


def _cause_reseau(exc) -> str:
    """Explication lisible d'un échec d'appel à l'API (réseau, proxy, certificat…)."""
    import socket
    import ssl
    raison = getattr(exc, "reason", exc)
    texte = _court(exc)
    if isinstance(raison, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in texte:
        return f"certificat refusé (inspection TLS par le proxy de l'entreprise ?) — {texte}"
    if " 407" in texte or "Proxy Authentication" in texte:
        return "le proxy de l'entreprise demande une authentification (407)"
    if isinstance(raison, (TimeoutError, socket.timeout)) or "timed out" in texte.lower():
        return "délai dépassé : SharePoint injoignable sans le proxy de l'entreprise ?"
    if isinstance(raison, socket.gaierror) or "getaddrinfo" in texte:
        return f"nom du serveur introuvable (réseau / proxy) — {texte}"
    if isinstance(exc, ValueError):
        return f"réponse inattendue de SharePoint (page de connexion au lieu de l'API ?) — {texte}"
    return texte


def _pac() -> str:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as k:
            return str(winreg.QueryValueEx(k, "AutoConfigURL")[0])
    except Exception:   # noqa: BLE001
        return ""


def _conseil_reseau() -> str:
    proxy = rest.proxy_utilise()
    pac = _pac()
    lignes = [f"Proxy utilisé par l'outil : {proxy or 'aucun (connexion directe)'}."]
    if pac:
        lignes.append(f"Votre poste règle son proxy par un script automatique ({pac}) : le navigateur "
                      "l'utilise, mais pas l'outil.")
    lignes.append("Si votre entreprise impose un proxy, indiquez-le dans le fichier app/config.py : "
                  'SHAREPOINT_PROXY = "http://adresse-du-proxy:port" (demandez l\'adresse au support informatique), '
                  "puis relancez l'outil.")
    return "\n".join(lignes)
