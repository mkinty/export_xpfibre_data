"""Extraction des données depuis les pages XpFibre (liste et détail des dossiers)."""

from __future__ import annotations

import html
import re
import time
from datetime import datetime
import unicodedata
from typing import Callable
from urllib.parse import urljoin

from playwright.sync_api import Page

from app.config import Settings
from app.models import DocumentCategory, DocumentLink, Dossier

from .browser_session import BrowserSession, first_visible

Logger = Callable[[str, str], None]


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFD", text or "")
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]", "", text.lower())


# Clé normalisée de l'en-tête -> attribut du modèle Dossier
COLUMN_MAP = {
    "referencedossier": "reference",
    "referencegmao": "reference_gmao",
    "referencewfgp": "reference_wfgp",
    "datecreation": "date_creation",
    "client": "client",
    "statut": "statut",
    "gamme": "gamme",
    "codepostal": "code_postal",
    "commune": "commune",
}

# ---------------------------------------------------------------------------- JS
_JS_EXTRACT_TABLE = r"""
() => {
  const norm = s => (s || '').normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase().replace(/\s+/g, ' ').trim();
  const hasRef = el => norm(el.innerText).includes('reference dossier');
  const headerTable = [...document.querySelectorAll('table')].find(t =>
      [...t.querySelectorAll('th, thead td, tr:first-child td')].some(hasRef));
  if (!headerTable) return null;

  let headerCells = [...headerTable.querySelectorAll('thead tr:last-child > th, thead tr:last-child > td')];
  if (!headerCells.length) { const fr = headerTable.querySelector('tr'); headerCells = fr ? [...fr.children] : []; }
  const headers = headerCells.map(h => (h.innerText || '').trim());

  // DataTables avec scroll : l'en-tête et le corps sont dans deux tables distinctes
  let bodyTable = headerTable;
  if (!headerTable.querySelector('tbody tr td')) {
    const wrapper = headerTable.closest('.dataTables_scroll, .dataTables_wrapper, .dt-scroll');
    const candidate = wrapper && wrapper.querySelector('.dataTables_scrollBody table, .dt-scroll-body table');
    if (candidate) bodyTable = candidate;
  }
  let bodyRows = [...bodyTable.querySelectorAll('tbody > tr')];
  if (!bodyTable.querySelector('thead') && bodyTable === headerTable) bodyRows = bodyRows.slice(1);

  const rows = [];
  for (const tr of bodyRows) {
    const cells = [...tr.children].filter(c => c.tagName === 'TD' || c.tagName === 'TH');
    if (cells.length < 2) continue;  // ligne "Aucune donnée" / chargement
    const links = [];
    for (const attr of ['href', 'data-href', 'data-url', 'onclick']) {
      const own = tr.getAttribute(attr); if (own) links.push(own);
    }
    tr.querySelectorAll('a, button, [onclick], [data-href], [data-url], [data-id]').forEach(el => {
      for (const attr of ['href', 'data-href', 'data-url', 'onclick', 'formaction']) {
        const v = el.getAttribute(attr); if (v) links.push(v);
      }
      const id = el.getAttribute('data-id'); if (id) links.push('data-id:' + id);
    });
    const rowId = tr.getAttribute('data-id') || tr.id; if (rowId) links.push('data-id:' + rowId);
    rows.push({ cells: cells.map(c => (c.innerText || '').trim()), links });
  }
  return { headers, rows };
}
"""

_JS_DATATABLES_SHOW_ALL = r"""
() => {
  try {
    if (window.jQuery && jQuery.fn && jQuery.fn.dataTable) {
      const tables = jQuery.fn.dataTable.tables();
      if (tables.length) {
        const dt = jQuery(tables[0]).DataTable();
        const info = dt.page.info();
        if (!info.serverSide || info.recordsTotal <= 5000) { dt.page.len(-1).draw(false); return 'datatables'; }
      }
    }
  } catch (e) {}
  const sel = document.querySelector('select[name$="_length"], .dataTables_length select, .dt-length select');
  if (sel) {
    const opts = [...sel.options].map(o => parseInt(o.value, 10)).filter(v => !isNaN(v));
    const best = opts.includes(-1) ? -1 : Math.max(...opts);
    sel.value = String(best);
    sel.dispatchEvent(new Event('change', { bubbles: true }));
    return 'select';
  }
  return null;
}
"""

# Source de données du tableau (attribut data-url de bootstrap-table) + correspondance des colonnes
_JS_DATA_SOURCE = r"""
() => {
  const t = document.querySelector('table[data-url]');
  if (!t) return null;
  let cols = [];
  try {
    const inst = window.jQuery && jQuery(t).data('bootstrap.table');
    if (inst) cols = (inst.options.columns || []).flat()
        .filter(c => c && typeof c.field === 'string').map(c => ({ field: c.field, title: String(c.title || '') }));
  } catch (e) {}
  if (!cols.length)
    cols = [...t.querySelectorAll('th[data-field]')].map(th => ({ field: th.getAttribute('data-field'), title: th.innerText.trim() }));
  return {
    url: new URL(t.getAttribute('data-url'), location.href).href,
    idField: t.getAttribute('data-id-field') || 'id',
    dataField: t.getAttribute('data-data-field') || 'rows',
    totalField: t.getAttribute('data-total-field') || 'total',
    cols,
  };
}
"""

# Tableau bootstrap-table (cas du site XpFibre) : toutes les lignes sont déjà chargées
# dans le navigateur, seule la page courante (10 lignes) est affichée.
_JS_BOOTSTRAP_TABLE = r"""
() => {
  if (!window.jQuery || !jQuery.fn || !jQuery.fn.bootstrapTable) return null;
  const norm = s => (s || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase().replace(/\s+/g, ' ').trim();
  const parser = new DOMParser();
  const plain = v => {
    if (v == null) return '';
    if (typeof v === 'object') v = v.libelle || v.label || v.nom || v.name || '';
    const s = String(v);
    return s.includes('<') ? parser.parseFromString(s, 'text/html').body.textContent.trim() : s.trim();
  };
  const fmtDate = v => {
    if (v == null || v === '') return '';
    try { if (window.moment) return moment(v).format('DD/MM/YYYY'); } catch (e) {}
    return String(v);
  };

  for (const t of document.querySelectorAll('table')) {
    const inst = jQuery(t).data('bootstrap.table');
    if (!inst) continue;
    const cols = (inst.options.columns || []).flat().filter(c => c && typeof c.field === 'string');
    const field = re => { const c = cols.find(c => re.test(norm(c.title))); return c ? c.field : null; };
    const F = {
      reference: field(/reference dossier/), reference_gmao: field(/gmao/), reference_wfgp: field(/wfgp/),
      date_creation: field(/date creation/), client: field(/^client/), statut: field(/^statut/),
      gamme: field(/^gamme/), code_postal: field(/code postal/), commune: field(/^commune/),
    };
    if (!F.reference) continue;
    const idField = inst.options.idField || inst.options.uniqueId || 'id';
    let data = (inst.options.data && inst.options.data.length) ? inst.options.data
             : jQuery(t).bootstrapTable('getData', { useCurrentPage: false, includeHiddenRows: true });
    const rows = (data || []).map(r => {
      const o = { id: r[idField] == null ? '' : String(r[idField]) };
      for (const [k, f] of Object.entries(F)) o[k] = f ? (k === 'date_creation' ? fmtDate(r[f]) : plain(r[f])) : '';
      return o;
    });
    return { total: inst.options.totalRows || rows.length, loading: rows.length === 0, rows };
  }
  return null;
}
"""

# Total annoncé par le pied de tableau (« Affiche de 1 à 10 sur 31849 lignes »)
_JS_ANNOUNCED_TOTAL = r"""
() => {
  const m = document.body.innerText.match(/sur\s+([\d\s\u00a0\u202f.]+)\s*(lignes|[ée]l[ée]ments|entr[ée]es|r[ée]sultats)/i)
         || document.body.innerText.match(/of\s+([\d,.\s]+)\s*(rows|entries|results)/i);
  return m ? parseInt(m[1].replace(/[^\d]/g, ''), 10) : null;
}
"""

_NEXT_PAGE_SELECTORS = (
    "li.page-next:not(.disabled) > a, "
    ".paginate_button.next:not(.disabled), .dt-paging-button.next:not(.disabled), "
    "li.next:not(.disabled) > a, li.page-item.next:not(.disabled) > a, "
    "a[rel=next], a[aria-label='Next']:not(.disabled), a[aria-label='Suivant']:not(.disabled), "
    "a:has-text('Suivant'):not(.disabled), button:has-text('Suivant'):not([disabled]), "
    "a:has-text('›'):not(.disabled), a:has-text('»'):not(.disabled)"
)

_JS_COLLECT_DOCUMENTS = r"""
() => {
  const norm = s => (s || '').normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase().replace(/\s+/g, ' ').trim();
  const classify = t => {
    const n = norm(t);
    if (!n || n.length > 160) return null;
    if (/obligatoire/.test(n)) return 'OBLIGATOIRE';
    if (/complementaire/.test(n)) return 'COMPLEMENTAIRE';
    return null;
  };

  // Onglets : nav "Documents obligatoires" -> panneau ciblé
  const paneCat = new Map();
  document.querySelectorAll('[data-toggle="tab"], [data-bs-toggle="tab"], [role="tab"], .nav-link, [data-toggle="collapse"], [data-bs-toggle="collapse"]').forEach(t => {
    const c = classify(t.innerText); if (!c) return;
    let el = null;
    const ac = t.getAttribute('aria-controls'); if (ac) el = document.getElementById(ac);
    const target = t.getAttribute('data-bs-target') || t.getAttribute('data-target') || t.getAttribute('href') || '';
    if (!el && target.startsWith('#') && target.length > 1) { try { el = document.querySelector(target); } catch (e) {} }
    if (el) paneCat.set(el, c);
  });

  // Catégorie d'un lien : plus proche titre "obligatoire"/"complémentaire" qui le précède
  const categoryOf = link => {
    let node = link;
    while (node && node !== document.body) {
      if (paneCat.has(node)) return paneCat.get(node);
      const parent = node.parentElement;
      if (!parent) break;
      let found = null;
      for (const sib of parent.children) {
        if (sib === node) break;
        // Un frère n'est un « titre » que s'il est court et ne contient ni lien ni tableau
        if (sib.querySelector('a[href], table, iframe')) continue;
        const c = classify(sib.innerText);
        if (c) found = c;
      }
      if (found) return found;
      node = parent;
    }
    return null;
  };

  // Nom du document tel qu'affiché dans le tableau de la page détail
  const GENERIC = /^(telecharger|download|voir|afficher|ouvrir|consulter|visualiser|apercu|fichier|document|pj|lien|cliquez ici|details?|\W*)$/;
  const DATE = /^\d{1,2}[\/.-]\d{1,2}[\/.-]\d{2,4}/;
  const NAME_COLUMNS = [
    /nom/,                                   // Nom du fichier, Nom du document
    /fichier/,
    /(libelle|intitule|designation|titre)/,
    /(document|piece|type)/,
  ];
  const cleanText = el => (el ? (el.innerText || el.textContent || '') : '').replace(/\s+/g, ' ').trim();
  const usable = t => t && t.length <= 150 && !GENERIC.test(norm(t)) && !DATE.test(t);
  const headerTexts = row => {
    const table = row.closest('table, [role=table], [role=grid]');
    if (!table) return [];
    let cells = [...table.querySelectorAll('thead tr:last-child > th, thead tr:last-child > td, [role=columnheader]')];
    if (!cells.length) {
      const first = table.querySelector('tr');
      if (first && first !== row && first.querySelector('th')) cells = [...first.children];
    }
    return cells.map(h => norm(h.innerText));
  };
  const nameOf = el => {
    const row = el.closest('tr, [role=row]');
    if (row) {
      const cells = [...row.querySelectorAll(':scope > td, :scope > th, :scope > [role=cell], :scope > [role=gridcell]')];
      const headers = headerTexts(row);
      for (const pattern of NAME_COLUMNS) {
        const idx = headers.findIndex(h => pattern.test(h) && !/(date|taille|action|statut|etat|ajoute par|depose par)/.test(h));
        if (idx >= 0 && cells[idx] && usable(cleanText(cells[idx]))) return cleanText(cells[idx]);
      }
      const own = cleanText(el) || el.getAttribute('title') || '';
      if (usable(own)) return own;
      for (const c of cells) {
        if (c.contains(el)) continue;
        const t = cleanText(c);
        if (usable(t)) return t;
      }
    }
    const own = cleanText(el) || el.getAttribute('title') || el.getAttribute('download') || '';
    if (usable(own)) return own;
    // Liste / carte : texte du bloc parent sans les boutons
    const item = el.closest('li, .list-group-item, .file, .document, .attachment');
    if (item) {
      const clone = item.cloneNode(true);
      clone.querySelectorAll('a, button').forEach(b => b.remove());
      const t = cleanText(clone);
      if (usable(t)) return t;
    }
    return '';
  };

  const SKIP = /(supprim|delete|remove|upload|ajouter|televers|modifier|edit|logout|deconnexion)/i;
  const out = [];
  const seen = new Set();
  const push = (el, rawUrl) => {
    if (!rawUrl) return;
    const raw = rawUrl.trim();
    if (!raw || raw === '#' || /^(javascript:|mailto:|tel:)/i.test(raw)) return;
    let url; try { url = new URL(raw, location.href).href; } catch (e) { return; }
    if (url.split('#')[0] === location.href.split('#')[0]) return;
    if (/\/projetimmobiliers\/(all|\d+)\/?(\?.*)?$/i.test(url)) return;  // liens de navigation
    const label = (el.innerText || el.getAttribute('title') || el.getAttribute('download') || el.getAttribute('aria-label') || '').trim();
    if (SKIP.test(label) || SKIP.test(raw)) return;
    let cat = categoryOf(el);
    if (!cat) { const tr = el.closest('tr'); if (tr) cat = classify(tr.innerText.slice(0, 160)); }
    if (!cat) return;
    const key = cat + '|' + url;
    if (seen.has(key)) return;
    seen.add(key);
    out.push({ url, label, name: nameOf(el), category: cat });
  };

  document.querySelectorAll('a[href]').forEach(a => push(a, a.getAttribute('href')));
  document.querySelectorAll('[onclick], [data-url], [data-href]').forEach(el => {
    push(el, el.getAttribute('data-url') || el.getAttribute('data-href'));
    const m = (el.getAttribute('onclick') || '').match(/['"]((?:https?:\/\/|\/)[^'"]+)['"]/);
    if (m) push(el, m[1]);
  });
  return out;
}
"""


def _plain(value) -> str:
    """Texte brut d'une valeur JSON (retire un éventuel HTML)."""
    if value is None:
        return ""
    if isinstance(value, dict):
        value = value.get("libelle") or value.get("label") or value.get("nom") or value.get("name") or ""
    text = str(value)
    if "<" in text:
        text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"\s+", " ", text).strip()


def _format_date(value) -> str:
    """ISO 8601 (« 2026-01-26T20:37:43.817+00:00 ») ou timestamp -> JJ/MM/AAAA en heure locale."""
    if value in (None, ""):
        return ""
    try:
        if isinstance(value, (int, float)):
            dt = datetime.fromtimestamp(value / 1000)
        else:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if dt.tzinfo:
                dt = dt.astimezone()
        return dt.strftime("%d/%m/%Y")
    except ValueError:
        return str(value)


class DossierListScraper:
    def __init__(self, session: BrowserSession, settings: Settings, log: Logger):
        self.session = session
        self.settings = settings
        self.log = log

    def fetch_all(self, should_stop: Callable[[], bool] = lambda: False) -> list[Dossier]:
        page = self.session.page
        self.session.goto(self.settings.list_url)

        # 1) Source JSON du tableau (rapide, indépendante de l'affichage)
        try:
            result = self._fetch_from_data_source(page)
            if result is not None:
                dossiers, expected = result
                self._check_total(len(dossiers), expected)
                return dossiers
        except Exception as exc:
            self.log("warning", f"Lecture de la source de données impossible ({exc}) : lecture du tableau affiché.")
            self.session.goto(self.settings.list_url)

        # 2) Données chargées dans le tableau affiché, 3) page par page en dernier recours
        dossiers = self._fetch_from_bootstrap_table(page)
        if dossiers is None:
            self.log("info", "Tableau bootstrap-table non détecté : lecture page par page.")
            dossiers = self._fetch_by_pagination(page, should_stop)

        announced = page.evaluate(_JS_ANNOUNCED_TOTAL)
        if announced and len(dossiers) < announced:
            self.log("warning", f"Attention : {len(dossiers)} dossier(s) lus sur {announced} annoncés par le site.")
        elif announced:
            self.log("success", f"Contrôle OK : {len(dossiers)} / {announced} dossiers annoncés par le site.")
        return dossiers

    def _check_total(self, count: int, expected: int | None) -> None:
        if expected and count < expected:
            self.log("warning", f"Attention : {count} dossier(s) lus sur {expected} annoncés par le site.")
        elif expected:
            self.log("success", f"Contrôle OK : {count} / {expected} dossiers annoncés par le site.")

    def _fetch_from_data_source(self, page: Page) -> tuple[list[Dossier], int | None] | None:
        """Télécharge directement le JSON qui alimente le tableau (avec nouvelles tentatives)."""
        source = None
        for _ in range(40):  # attend l'initialisation du tableau (colonnes connues)
            source = page.evaluate(_JS_DATA_SOURCE)
            if source is None or source["cols"]:
                break
            page.wait_for_timeout(500)
        if not source or not source["cols"]:
            return None

        fields: dict[str, str] = {}
        for col in source["cols"]:
            key = normalize(col["title"])
            for prefix, attr in COLUMN_MAP.items():
                if attr not in fields and key.startswith(prefix):
                    fields[attr] = col["field"]
        if "reference" not in fields:
            return None

        self.log("info", "Téléchargement de la liste complète des dossiers (≈ 20 s)…")
        payload = None
        for attempt in range(1, 4):
            try:
                response = self.session.context.request.get(source["url"], timeout=300_000)
                if response.ok:
                    payload = response.json()
                    break
                error = f"HTTP {response.status}"
            except Exception as exc:
                error = str(exc).splitlines()[0]
            self.log("warning", f"Liste : tentative {attempt}/3 échouée ({error}).")
            page.wait_for_timeout(5000 * attempt)
        if payload is None:
            raise RuntimeError("source de données inaccessible")

        rows = payload.get(source["dataField"], []) if isinstance(payload, dict) else payload
        expected = payload.get(source["totalField"]) if isinstance(payload, dict) else None
        id_field = source["idField"]

        dossiers: dict[str, Dossier] = {}
        for row in rows:
            values = {attr: _plain(row.get(field)) for attr, field in fields.items()}
            if "date_creation" in fields:
                values["date_creation"] = _format_date(row.get(fields["date_creation"]))
            if not values.get("statut"):
                values["statut"] = _plain(row.get("statut"))
            reference = values.pop("reference", "")
            if not reference or reference in dossiers:
                continue
            row_id = row.get(id_field)
            dossiers[reference] = Dossier(
                reference=reference,
                detail_url=self.settings.detail_url(row_id) if row_id is not None else None,
                **values,
            )
        self.log("info", f"Source de données : {len(dossiers)} dossier(s) reçus.")
        return list(dossiers.values()), expected

    def _fetch_from_bootstrap_table(self, page: Page) -> list[Dossier] | None:
        """Lit directement toutes les lignes chargées par bootstrap-table (sans paginer)."""
        deadline = time.monotonic() + max(self.settings.timeout_ms / 1000, 120)
        result = page.evaluate(_JS_BOOTSTRAP_TABLE)
        if result is None:
            return None
        while result["loading"] and time.monotonic() < deadline:
            page.wait_for_timeout(1000)
            result = page.evaluate(_JS_BOOTSTRAP_TABLE)
        self.log("info", f"Lecture directe des données du tableau : {len(result['rows'])} ligne(s).")

        dossiers: dict[str, Dossier] = {}
        for row in result["rows"]:
            reference = row["reference"]
            if not reference or reference in dossiers:
                continue
            row_id = row.pop("id")
            dossiers[reference] = Dossier(
                detail_url=self.settings.detail_url(row_id) if row_id else None,
                **row,
            )
        return list(dossiers.values())

    def _fetch_by_pagination(self, page: Page, should_stop: Callable[[], bool]) -> list[Dossier]:
        data = self._wait_for_rows(page)
        if page.evaluate(_JS_DATATABLES_SHOW_ALL):
            self.log("info", "Affichage de toutes les lignes du tableau…")
            self.session.wait_idle(30000)
            data = self._wait_for_rows(page)

        dossiers: dict[str, Dossier] = {}
        page_num = 1
        while True:
            added = self._merge(data, dossiers)
            if page_num % 25 == 1 or added == 0:
                self.log("info", f"Page {page_num} : total {len(dossiers)} dossier(s).")
            if should_stop():
                break
            next_btn = first_visible(page.locator(_NEXT_PAGE_SELECTORS))
            if next_btn is None:
                break
            signature = self._signature(data)
            next_btn.click()
            data = self._wait_for_change(page, signature)
            if data is None:
                self.log("warning", f"Page {page_num + 1} non chargée après 30 s : arrêt de la lecture.")
                break
            page_num += 1

        return list(dossiers.values())

    # ------------------------------------------------------------------ internals
    def _wait_for_rows(self, page: Page) -> dict:
        deadline = time.monotonic() + self.settings.timeout_ms / 1000
        data = None
        while time.monotonic() < deadline:
            data = page.evaluate(_JS_EXTRACT_TABLE)
            if data and data["rows"]:
                return data
            page.wait_for_timeout(500)
        if data is None:
            raise RuntimeError("Tableau des dossiers introuvable (colonne « Référence Dossier » absente).")
        return data

    def _wait_for_change(self, page: Page, signature: str) -> dict | None:
        for _ in range(60):
            page.wait_for_timeout(500)
            data = page.evaluate(_JS_EXTRACT_TABLE)
            if data and data["rows"] and self._signature(data) != signature:
                return data
        return None

    @staticmethod
    def _signature(data: dict) -> str:
        rows = data.get("rows") or []
        return "|".join(r["cells"][0] for r in rows[:3]) if rows else ""

    def _merge(self, data: dict, into: dict[str, Dossier]) -> int:
        headers = [normalize(h) for h in data["headers"]]
        index: dict[str, int] = {}
        for i, h in enumerate(headers):
            for key, attr in COLUMN_MAP.items():
                if attr not in index and h.startswith(key):
                    index[attr] = i
        if "reference" not in index:
            raise RuntimeError(f"Colonne « Référence Dossier » introuvable. En-têtes lus : {data['headers']}")

        added = 0
        for row in data["rows"]:
            cells = row["cells"]
            value = lambda attr: cells[index[attr]].strip() if attr in index and index[attr] < len(cells) else ""  # noqa: E731
            reference = value("reference")
            if not reference or reference in into:
                continue
            dossier = Dossier(
                reference=reference,
                statut=value("statut"),
                detail_url=self._detail_url(row["links"]),
                **{attr: value(attr) for attr in COLUMN_MAP.values() if attr not in {"reference", "statut"}},
            )
            into[reference] = dossier
            added += 1
        return added

    def _detail_url(self, links: list[str]) -> str | None:
        for link in links:
            match = re.search(r"projetimmobiliers/(\d+)", link, re.I)
            if match:
                return self.settings.detail_url(match.group(1))
        for link in links:
            if link.startswith("data-id:") and link[8:].isdigit():
                return self.settings.detail_url(link[8:])
        for link in links:
            if link and not link.startswith(("#", "javascript:", "data-id:")) and "(" not in link:
                return urljoin(self.settings.base_url + "/", link)
        return None


class DossierDetailScraper:
    def __init__(self, session: BrowserSession):
        self.session = session

    def collect_documents(self) -> list[DocumentLink]:
        raw = self.session.page.evaluate(_JS_COLLECT_DOCUMENTS) or []
        return [
            DocumentLink(
                url=item["url"],
                label=item["label"],
                category=DocumentCategory[item["category"]],
                name=item.get("name") or "",
            )
            for item in raw
        ]
