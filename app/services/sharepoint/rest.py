"""(Repris de dispatch_data_by_id, dispatch_sna/services/sharepoint/rest.py : seules les fonctions
propres au Dispatcher — fichiers audit, arborescence Dep/communes — ont été retirées.)

Accès au dossier SharePoint par son API (REST), avec la session ouverte dans le navigateur.

Après l'identification dans le navigateur (``services.navigateur``), les cookies
de session SharePoint suffisent pour appeler l'API du site, exactement comme le
fait la page SharePoint elle-même :

    GET {site}/_api/web/GetFolderByServerRelativePath(decodedurl='…')/Folders
    GET {site}/_api/web/GetFolderByServerRelativePath(decodedurl='…')/Files
    GET {site}/_api/web/GetFileByServerRelativePath(decodedurl='…')/$value

C'est la version **serveur** des fichiers qui est lue : ni OneDrive, ni WebDAV,
ni Excel.

Écriture (mise à jour, cf. ``services.sharepoint.sources``) :

    POST {site}/_api/contextinfo                              → jeton de formulaire
    POST {site}/_api/web/GetFileByServerRelativePath(…)/$value
         X-HTTP-Method: PUT, If-Match: <ETag lu au téléchargement>

``If-Match`` garantit qu'on ne remplace jamais une version que l'on n'a pas
lue : si quelqu'un a enregistré le fichier entre-temps, SharePoint refuse
(:class:`VersionModifiee`) et la mise à jour repart de la nouvelle version. Un
fichier extrait ou verrouillé (ouvert en co-édition) est signalé
(:class:`FichierVerrouille`) plutôt qu'écrasé. SharePoint garde l'historique
des versions : chaque mise à jour en crée une nouvelle.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import re
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import quote, unquote, urlsplit

_SITE = re.compile(r"^/(sites|teams|personal|portals)/[^/]+", re.I)


class AuthentificationRequise(PermissionError):
    """La session SharePoint est absente, expirée, ou n'ouvre pas ce dossier."""


class TelechargementInterdit(PermissionError):
    """Accès conditionnel de l'organisation : téléchargement interdit depuis cet appareil.

    SharePoint laisse lister les dossiers mais refuse le contenu des fichiers
    (« vous ne pouvez pas télécharger ces ressources à partir de cet appareil »,
    code ``conditionalAccessPolicyEnforced``) — typiquement sur un poste non géré
    (ni joint ni enregistré dans l'annuaire de l'organisation). C'est une règle de
    sécurité de l'organisation : l'outil la signale, il ne la contourne pas.
    """

    EXPLICATION = (
        "Votre organisation interdit le téléchargement des fichiers SharePoint depuis cet "
        "appareil (accès conditionnel : poste non géré). La liste des dossiers reste lisible, "
        "mais pas le contenu des fichiers audit.\n\n"
        "• Utilisez l'outil sur un poste de l'entreprise (géré), ou\n"
        "• demandez à votre service informatique d'enregistrer ce poste ou d'autoriser cet usage, ou\n"
        "• auditez une copie locale des fichiers (source « Dossier local »)."
    )


class ServeurOccupe(OSError):
    """SharePoint limite le débit (429) ou est momentanément indisponible (502/503/504)."""

    def __init__(self, message: str, attente_s: float | None = None):
        super().__init__(message)
        self.attente_s = attente_s


PAUSES_REESSAI = (1.0, 3.0, 8.0, 15.0)   # erreurs passagères : 4 nouveaux essais, pauses croissantes
DUREE_JETON_S = 25 * 60                  # jeton de formulaire : valable 30 min, repris avant
_MOTIFS_PASSAGERS = ("failed to fetch", "timed out", "délai", "10054", "10053", "10060", "connection reset",
                     "connection aborted", "remote end closed", "n'a pas répondu", "temporarily", "networkerror")


def _dormir(secondes: float) -> None:     # remplaçable en test
    time.sleep(secondes)


def _passagere(exc: BaseException) -> bool:
    """Erreur réseau passagère (à réessayer), par opposition à une réponse définitive de SharePoint."""
    if isinstance(exc, (AuthentificationRequise, FileNotFoundError, TelechargementInterdit)):
        return False
    texte = f"{exc} {getattr(exc, 'reason', '')}".lower()
    return isinstance(exc, (TimeoutError, ConnectionError)) or any(m in texte for m in _MOTIFS_PASSAGERS)


def _attente(entetes: dict | None) -> float | None:
    for k, v in (entetes or {}).items():
        if k.lower() == "retry-after":
            try:
                return min(float(v), 120.0)
            except ValueError:
                return None
    return None


class SeuilListe(OSError):
    """« Seuil d'affichage de liste » : SharePoint refuse une requête qui porte sur plus de
    5 000 éléments d'un coup (ex. lister les fichiers d'un dossier de 6 000 PPT). Contourné par une
    lecture PAR PAGES (:meth:`ClientSharePoint._lister_gros_dossier`), comme l'affichage SharePoint."""


SEUIL_LISTE = 5000
PAGE_LISTE = 2000                   # éléments par page (≤ 5 000) pour la lecture d'un gros dossier
_MOTIFS_SEUIL = ("spquerythrottledexception", "-2147024860", "seuil d'affichage", "seuil d’affichage",
                 "list view threshold")


def _est_seuil(corps: str, message: str) -> bool:
    texte = f"{corps} {message}".lower()
    return any(m in texte for m in _MOTIFS_SEUIL)


class VersionModifiee(RuntimeError):
    """Le fichier a été enregistré par quelqu'un d'autre depuis sa lecture (``If-Match``)."""


class FichierVerrouille(RuntimeError):
    """Fichier extrait ou verrouillé (ouvert en co-édition) : SharePoint refuse l'écriture."""


def site_de(chemin_serveur: str) -> str:
    """Chemin du site qui contient un chemin serveur (``/sites/X/Docs/…`` → ``/sites/X``)."""
    correspondance = _SITE.match(chemin_serveur)
    return correspondance.group(0) if correspondance else ""


def chemin_serveur(url: str) -> str:
    """Adresse https d'un dossier ou d'un fichier → chemin serveur décodé."""
    return unquote(urlsplit(url).path).rstrip("/")


# ── Proxy de l'entreprise ─────────────────────────────────────────
# Par défaut : proxy du poste lu par Python (paramètres Windows « manuels », variables HTTPS_PROXY).
# Un proxy réglé par script automatique (PAC) n'est pas lu par Python : le préciser alors dans
# app/config.py (SHAREPOINT_PROXY), appliqué par configurer_proxy().
_PROXY: str | None = None
_OUVREUR = None


def configurer_proxy(adresse: str | None) -> None:
    global _PROXY, _OUVREUR
    _PROXY = (adresse or "").strip() or None
    _OUVREUR = (urllib.request.build_opener(urllib.request.ProxyHandler({"http": _PROXY, "https": _PROXY}))
                if _PROXY else None)


def proxy_utilise() -> str:
    if _PROXY:
        return f"{_PROXY} (app/config.py : SHAREPOINT_PROXY)"
    proxies = urllib.request.getproxies()
    return proxies.get("https") or proxies.get("http") or ""


def _ouvrir(requete, delai):
    if _OUVREUR is not None and not requete.full_url.startswith(("http://127.0.0.1", "http://localhost")):
        return _OUVREUR.open(requete, timeout=delai)
    return urllib.request.urlopen(requete, timeout=delai)


class ClientSharePoint:
    """Appels en lecture à l'API SharePoint, avec les cookies de la session navigateur."""

    def __init__(self, hote: str, cookies: dict[str, str], delai_s: float = 60, base: str | None = None,
                 transport=None):
        """``transport`` (facultatif) : ``(méthode, url, en-têtes, données, délai) → (statut, corps,
        en-têtes)`` — les requêtes passent alors par le navigateur (cf. ``NavigateurPilote.requete``)
        au lieu d'aller directement à SharePoint (poste dont le proxy / l'inspection SSL bloque l'outil)."""
        self.transport = transport
        self.reessais = 0            # nouveaux essais faits (affichés : cause de lenteur)
        self.reessayer = True        # erreurs passagères réessayées (coupé pendant la connexion : diagnostic rapide)
        self.hote = hote.lower()
        self.cookies = dict(cookies)
        self.delai_s = delai_s
        self.base = (base or f"https://{self.hote}").rstrip("/")   # remplaçable en test
        self._arborescences: dict[str, tuple[float, dict[str, list[dict]]]] = {}
        self._verrou_arbo = threading.Lock()
        self._jetons: dict[str, tuple[float, str]] = {}

    # ── Requêtes ──────────────────────────────────────────────────
    def _requete(self, chemin: str, binaire: bool = False) -> bytes:
        return self._echange(chemin, binaire=binaire)[0]

    def _echange(self, chemin: str, binaire: bool = False, methode: str = "GET",
                 donnees: bytes | None = None, entetes: dict | None = None) -> tuple[bytes, dict]:
        """Requête à l'API ; renvoie ``(corps, en-têtes de réponse)``.

        Une erreur PASSAGÈRE (réseau coupé un instant, « Failed to fetch » du navigateur relais,
        délai dépassé, SharePoint occupé 429/503) est réessayée après une pause croissante
        (ou celle demandée par SharePoint) : sur des milliers de fichiers, un seul incident ne
        fait plus échouer toute la commune."""
        pauses = PAUSES_REESSAI if self.reessayer else ()
        for essai, pause in enumerate(pauses + (None,), 1):
            try:
                return self._echange_une_fois(chemin, binaire, methode, donnees, entetes)
            except ServeurOccupe as exc:
                if pause is None:
                    raise
                self.reessais += 1
                _dormir(max(pause, exc.attente_s or 0))
            except OSError as exc:
                if pause is None or not _passagere(exc):
                    raise
                self.reessais += 1
                _dormir(pause)
        raise AssertionError("inaccessible")  # pragma: no cover

    def _echange_une_fois(self, chemin, binaire, methode, donnees, entetes) -> tuple[bytes, dict]:
        accept = {"Accept": "application/octet-stream" if binaire else "application/json;odata=nometadata"}
        if self.transport is not None:
            statut, corps, reponse = self.transport(methode, f"{self.base}{chemin}", {**accept, **(entetes or {})},
                                                    donnees, self.delai_s)
            if statut == 0:
                raise AuthentificationRequise("session SharePoint absente ou expirée")
            if statut >= 400:
                self._erreur(statut, corps.decode("utf-8", errors="replace"), "", chemin,
                             _attente(reponse))
            return corps, reponse
        requete = urllib.request.Request(f"{self.base}{chemin}", data=donnees, method=methode, headers={
            "Cookie": "; ".join(f"{k}={v}" for k, v in self.cookies.items()),
            **accept,
            "User-Agent": "XpFibreExport",
            **(entetes or {}),
        })
        try:
            with _ouvrir(requete, self.delai_s) as reponse:
                if urlsplit(reponse.geturl()).hostname != urlsplit(self.base).hostname:
                    raise AuthentificationRequise("session SharePoint absente ou expirée")
                return reponse.read(), dict(reponse.headers.items())
        except urllib.error.HTTPError as exc:
            self._erreur(exc.code, _corps(exc), exc.reason, chemin, _attente(dict(exc.headers.items())))

    @staticmethod
    def _erreur(code: int, corps: str, raison, chemin: str, attente_s: float | None = None):
        """Réponse d'erreur de SharePoint → exception parlante (lève toujours)."""
        message = _message_erreur(corps, raison)
        if code in (429, 502, 503, 504):
            raise ServeurOccupe(f"SharePoint est occupé ({code}) : nouvel essai", attente_s)
        if code == 403 and "conditionalaccesspolicyenforced" in corps.lower():
            raise TelechargementInterdit(
                f"téléchargement interdit depuis cet appareil par les stratégies de l'organisation "
                f"({message})") from None
        if code == 412:
            raise VersionModifiee("fichier enregistré par quelqu'un d'autre depuis sa lecture") from None
        if code == 423 or _est_verrou(message):
            raise FichierVerrouille(f"fichier verrouillé sur SharePoint ({message or 'ouvert ou extrait'})") from None
        if code in (401, 403):
            raise AuthentificationRequise(
                "session SharePoint absente ou expirée (ou droits insuffisants sur ce dossier)"
            ) from None
        if code == 404:
            raise FileNotFoundError(f"introuvable sur SharePoint : {chemin}") from None
        if _est_seuil(corps, message):
            raise SeuilListe(f"plus de {SEUIL_LISTE} éléments d'un coup : SharePoint refuse (seuil d'affichage "
                             f"de liste) — {message}") from None
        raise OSError(f"SharePoint a répondu {code} : {message}") from None

    def _api(self, chemin_serveur: str, ressource: str, suite: str = "") -> str:
        valeur = quote(chemin_serveur.replace("'", "''"), safe="/")
        return f"{site_de(chemin_serveur)}/_api/web/{ressource}(decodedurl='{valeur}'){suite}"

    def _json(self, chemin: str) -> dict:
        return json.loads(self._requete(chemin).decode("utf-8"))

    # ── Dossiers et fichiers ──────────────────────────────────────
    def dossier_existe(self, chemin_serveur: str) -> bool:
        try:
            return bool(self._json(self._api(chemin_serveur, "GetFolderByServerRelativePath",
                                              "?$select=Exists")).get("Exists"))
        except FileNotFoundError:
            return False

    def verifier(self, chemin_serveur: str) -> None:
        """Lève si la session n'ouvre pas ce dossier (ou s'il n'existe pas)."""
        if not self.dossier_existe(chemin_serveur):
            raise FileNotFoundError(f"dossier introuvable sur SharePoint : {chemin_serveur}")

    def dossiers(self, chemin_serveur: str) -> list[str]:
        try:
            donnees = self._json(self._api(chemin_serveur, "GetFolderByServerRelativePath",
                                           "/Folders?$select=Name&$top=5000"))
        except SeuilListe:                       # dossier de plus de 5 000 éléments : lecture par pages
            return sorted(e["Name"] for e in self._lister_gros_dossier(chemin_serveur) if e["dossier"])
        return sorted(d["Name"] for d in donnees.get("value", []))

    def fichiers(self, chemin_serveur: str) -> list[dict]:
        """``[{"Name", "TimeLastModified"}]`` des fichiers d'un dossier, triés par nom."""
        try:
            donnees = self._json(self._api(chemin_serveur, "GetFolderByServerRelativePath",
                                           "/Files?$select=Name,TimeLastModified&$top=5000"))
        except SeuilListe:                       # dossier de plus de 5 000 éléments : lecture par pages
            return sorted(({"Name": e["Name"], "TimeLastModified": e["TimeLastModified"]}
                           for e in self._lister_gros_dossier(chemin_serveur) if not e["dossier"]),
                          key=lambda f: f["Name"])
        return sorted(donnees.get("value", []), key=lambda f: f["Name"])

    def _lister_gros_dossier(self, chemin_serveur: str) -> list[dict]:
        """Contenu DIRECT d'un dossier, lu PAR PAGES de 2 000 (``RenderListDataAsStream``, l'appel de
        l'affichage SharePoint lui-même) : contourne le « seuil d'affichage de liste » des dossiers de
        plus de 5 000 éléments. → ``[{"Name", "TimeLastModified", "dossier"}]``."""
        site = site_de(chemin_serveur)
        biblio = chemin_serveur[len(site):].strip("/").split("/")[0]
        liste = quote(f"{site}/{biblio}".replace("'", "''"), safe="/")
        adresse = f"{site}/_api/web/GetList(@l)/RenderListDataAsStream?@l='{liste}'"
        vue = ("<View><ViewFields><FieldRef Name='FileLeafRef'/><FieldRef Name='FSObjType'/>"
               "<FieldRef Name='Modified'/></ViewFields>"
               f"<RowLimit Paged='TRUE'>{PAGE_LISTE}</RowLimit></View>")
        corps = json.dumps({"parameters": {"__metadata": {"type": "SP.RenderListDataParameters"},
                                           "RenderOptions": 2, "FolderServerRelativeUrl": chemin_serveur,
                                           "ViewXml": vue}}).encode("utf-8")
        elements, suite = [], ""
        for _ in range(1000):                    # garde-fou : 2 millions d'éléments
            reponse, _e = self._echange(adresse + suite, methode="POST", donnees=corps, entetes={
                "Content-Type": "application/json;odata=verbose", "X-RequestDigest": self.jeton(chemin_serveur)})
            donnees = json.loads(reponse.decode("utf-8"))
            for ligne in donnees.get("Row", []):
                nom = ligne.get("FileLeafRef") or ""
                if nom:
                    elements.append({"Name": nom, "dossier": str(ligne.get("FSObjType")) == "1",
                                     "TimeLastModified": ligne.get("Modified.") or ligne.get("Modified")})
            suivant = donnees.get("NextHref") or ""
            if not suivant:
                return elements
            suite = "&" + suivant.lstrip("?")
        return elements

    def dossiers_et_fichiers(self, chemin_serveur: str) -> dict[str, list[dict]]:
        """Sous-dossiers d'un dossier et leurs fichiers, en **une** requête."""
        try:
            donnees = self._json(self._api(
                chemin_serveur, "GetFolderByServerRelativePath",
                "/Folders?$select=Name,Files/Name,Files/TimeLastModified&$expand=Files&$top=5000",
            ))
        except SeuilListe:                       # trop d'éléments d'un coup : dossier par dossier
            return {d: self.fichiers(f"{chemin_serveur}/{d}") for d in self.dossiers(chemin_serveur)}
        return {d["Name"]: sorted(d.get("Files", []), key=lambda f: f["Name"]) for d in donnees.get("value", [])}

    def telecharger(self, chemin_fichier: str, destination: str) -> str:
        contenu = self._requete(self._api(chemin_fichier, "GetFileByServerRelativePath", "/$value"),
                                binaire=True)
        with open(destination, "wb") as f:
            f.write(contenu)
        return destination

    # ── Écriture ──────────────────────────────────────────────────
    def telecharger_version(self, chemin_fichier: str, destination: str) -> str:
        """Télécharge le fichier et renvoie l'ETag **du contenu téléchargé**.

        L'ETag vient de la réponse elle-même quand SharePoint le fournit ; sinon il
        est lu avant et après le téléchargement, qui est refait s'il a changé
        entre les deux (enregistrement concurrent).
        """
        for _ in range(3):
            avant = self.etat_fichier(chemin_fichier)["ETag"]
            contenu, entetes = self._echange(
                self._api(chemin_fichier, "GetFileByServerRelativePath", "/$value"), binaire=True)
            etag = next((v for k, v in entetes.items() if k.lower() == "etag"), "") or ""
            if not etag:
                etag = self.etat_fichier(chemin_fichier)["ETag"]
                if etag != avant:
                    continue
            with open(destination, "wb") as f:
                f.write(contenu)
            return etag
        raise VersionModifiee("fichier enregistré en continu par quelqu'un d'autre : rejouez plus tard")

    def etat_fichier(self, chemin_fichier: str) -> dict:
        """``{"ETag", "CheckOutType", "CheckedOutBy"}`` : version courante et extraction."""
        donnees = self._json(self._api(chemin_fichier, "GetFileByServerRelativePath",
                                       "?$select=ETag,CheckOutType&$expand=CheckedOutByUser"))
        qui = (donnees.get("CheckedOutByUser") or {}).get("Title", "")
        return {"ETag": donnees.get("ETag", ""), "CheckOutType": donnees.get("CheckOutType", 2),
                "CheckedOutBy": qui}

    def verrou_par(self, chemin_fichier: str) -> str:
        """Nom de la personne qui a le fichier ouvert (verrou de co-édition / d'édition),
        ``""`` si SharePoint ne le dit pas. Ne lève jamais : sert à expliquer un refus."""
        try:
            donnees = self._json(self._api(chemin_fichier, "GetFileByServerRelativePath",
                                           "/LockedByUser?$select=Title,Email"))
        except Exception:  # noqa: BLE001
            return ""
        return str(donnees.get("Title") or donnees.get("Email") or "").strip()

    def jeton(self, chemin_serveur: str) -> str:
        """Jeton de formulaire (« request digest ») exigé par SharePoint pour écrire."""
        site = site_de(chemin_serveur)
        with self._verrou_arbo:
            memo = self._jetons.get(site)
            if memo and time.monotonic() - memo[0] < DUREE_JETON_S:
                return memo[1]
        corps, _ = self._echange(f"{site}/_api/contextinfo", methode="POST", donnees=b"")
        jeton = json.loads(corps.decode("utf-8"))["FormDigestValue"]
        with self._verrou_arbo:
            self._jetons[site] = (time.monotonic(), jeton)
        return jeton

    def remplacer(self, chemin_fichier: str, contenu: bytes, etag: str) -> None:
        """Remplace le contenu du fichier, **seulement** s'il est encore à la version ``etag``.

        Raises:
            VersionModifiee: quelqu'un l'a enregistré depuis.
            FichierVerrouille: fichier extrait / verrouillé.
        """
        self._echange(
            self._api(chemin_fichier, "GetFileByServerRelativePath", "/$value"),
            methode="POST", donnees=contenu,
            entetes={"X-HTTP-Method": "PUT", "If-Match": etag or "*",
                     "X-RequestDigest": self.jeton(chemin_fichier),
                     "Content-Type": "application/octet-stream"},
        )

    # ── Ajouts du Dispatcher ──────────────────────────────────────
    def deposer(self, chemin_dossier: str, nom: str, contenu: bytes) -> None:
        """Dépose un fichier (le crée, ou le remplace s'il existe). Pour remplacer un fichier
        qu'on a LU, préférer :meth:`remplacer` (If-Match : ne jamais écraser la version d'un autre).

        Raises:
            FichierVerrouille: fichier existant ouvert / extrait.
        """
        nom_api = quote(nom.replace("'", "''"), safe="")
        self._echange(
            self._api(chemin_dossier, "GetFolderByServerRelativePath",
                      f"/Files/AddUsingPath(decodedurl='{nom_api}',overwrite=true)"),
            methode="POST", donnees=contenu,
            entetes={"X-RequestDigest": self.jeton(chemin_dossier), "Content-Type": "application/octet-stream"},
        )

    def creer_dossier(self, chemin_dossier: str) -> None:
        """Crée le dossier s'il n'existe pas (ex. ``…/Dep74/74143/analyse``)."""
        if self.dossier_existe(chemin_dossier):
            return
        valeur = quote(chemin_dossier.replace("'", "''"), safe="/")
        self._echange(f"{site_de(chemin_dossier)}/_api/web/Folders/AddUsingPath(decodedurl='{valeur}')",
                      methode="POST", donnees=b"", entetes={"X-RequestDigest": self.jeton(chemin_dossier)})

    def creer_dossier_neuf(self, chemin_dossier: str) -> None:
        """Crée un dossier dont on sait qu'il n'existe pas (sans vérification préalable :
        une requête de moins par dossier, sur des dizaines de milliers de dossiers)."""
        valeur = quote(chemin_dossier.replace("'", "''"), safe="/")
        self._echange(f"{site_de(chemin_dossier)}/_api/web/Folders/AddUsingPath(decodedurl='{valeur}')",
                      methode="POST", donnees=b"", entetes={"X-RequestDigest": self.jeton(chemin_dossier)})

    def copier_serveur(self, chemin_fichier: str, chemin_cible: str) -> None:
        """Copie un fichier SUR le serveur (même site), en remplaçant la cible : aucun octet ne
        transite par le poste. Raises: FichierVerrouille (cible ouverte / extraite)."""
        cible = quote(chemin_cible.replace("'", "''"), safe="/")
        self._echange(self._api(chemin_fichier, "GetFileByServerRelativePath",
                                f"/copyTo(strnewurl='{cible}',boverwrite=true)"),
                      methode="POST", donnees=b"", entetes={"X-RequestDigest": self.jeton(chemin_fichier)})

    def lister_arbre(self, chemin_dossier: str, profondeur: int = 3) -> list[str]:
        """Chemins RELATIFS (« a.pptx », « sous/b.pptx ») des fichiers d'un dossier et de ses sous-dossiers."""
        res = [f["Name"] for f in self.fichiers(chemin_dossier) if not f["Name"].startswith("~$")]
        if profondeur > 1:
            for d in self.dossiers(chemin_dossier):
                res += [f"{d}/{r}" for r in self.lister_arbre(f"{chemin_dossier}/{d}", profondeur - 1)]
        return res

    def recycler_dossier(self, chemin_dossier: str) -> None:
        """Met le dossier à la **corbeille** du site (restaurable), plutôt que de le supprimer.
        Dossier de plus de 5 000 éléments (refusé d'un bloc) : ses fichiers sont mis à la corbeille
        un par un (en parallèle), puis le dossier vide."""
        def recycler():
            self._echange(self._api(chemin_dossier, "GetFolderByServerRelativePath", "/recycle()"),
                          methode="POST", donnees=b"", entetes={"X-RequestDigest": self.jeton(chemin_dossier)})
        try:
            recycler()
            return
        except SeuilListe:
            pass
        elements = self._lister_gros_dossier(chemin_dossier)
        for e in elements:
            if e["dossier"]:
                self.recycler_dossier(f"{chemin_dossier}/{e['Name']}")

        def un_fichier(nom):
            chemin = f"{chemin_dossier}/{nom}"
            self._echange(self._api(chemin, "GetFileByServerRelativePath", "/recycle()"),
                          methode="POST", donnees=b"", entetes={"X-RequestDigest": self.jeton(chemin)})
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(un_fichier, [e["Name"] for e in elements if not e["dossier"]]))
        recycler()

    def telecharger_dossier(self, chemin_dossier: str, destination: str, profondeur: int = 3,
                            garder=None, arbre: list[str] | None = None) -> list[str]:
        """Reproduit un dossier (et ses sous-dossiers) dans ``destination``, pour LECTURE seule.

        ``garder(chemin relatif) → bool`` : seuls ces fichiers sont téléchargés ; les autres sont
        créés VIDES (même nom, même place) — la logique de rangement voit ainsi tout le contenu du
        dossier (pour ne jamais supprimer un dossier qui contient d'autres PPT) sans télécharger des
        gigaoctets inutiles. Retourne les chemins locaux des fichiers TÉLÉCHARGÉS."""
        import os
        locaux: list[str] = []
        for rel in (arbre if arbre is not None else self.lister_arbre(chemin_dossier, profondeur)):
            local = os.path.join(destination, *rel.split("/"))
            os.makedirs(os.path.dirname(local), exist_ok=True)
            if garder is None or garder(rel):
                locaux.append(self.telecharger(f"{chemin_dossier}/{rel}", local))
            else:
                open(local, "wb").close()
        os.makedirs(destination, exist_ok=True)
        return locaux

    def url(self, chemin_serveur: str) -> str:
        return f"https://{self.hote}{quote(chemin_serveur, safe='/')}"


def _est_verrou(message: str) -> bool:
    texte = (message or "").lower()
    return any(m in texte for m in ("locked", "verrouill", "checked out", "extrait"))


def _corps(exc: urllib.error.HTTPError) -> str:
    try:
        return exc.read().decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return ""


def _message_erreur(corps: str, raison: str = "") -> str:
    """Message d'une réponse d'erreur SharePoint (formats « odata.error » et « error »)."""
    try:
        donnees = json.loads(corps)
    except ValueError:
        return raison or corps[:200]
    message = donnees.get("odata.error", {}).get("message", {})
    if isinstance(message, dict) and message.get("value"):
        return message["value"]
    erreur = donnees.get("error", {})
    return erreur.get("message") or str(donnees)[:200]
