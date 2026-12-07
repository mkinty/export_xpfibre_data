"""Tableau des dossiers regroupés par statut.

Chaque ligne de statut porte une case à cocher (colonne ⬇) : « Télécharger les statuts
cochés » exporte tous les dossiers de ces statuts, chacun dans <Statut>/<Référence>/.
"""

from __future__ import annotations

import tkinter as tk
from collections import defaultdict
from typing import Callable
from tkinter import ttk

from app.models import Dossier, DossierState

from .theme import FONT, Colors
from .widgets import Card

CHECKED, UNCHECKED = "☑", "☐"

COLUMNS = (
    ("check", "⬇", 46),
    ("client", "Client", 200),
    ("date", "Date création", 105),
    ("gamme", "Gamme", 95),
    ("cp", "Code postal", 90),
    ("commune", "Commune", 150),
    ("gmao", "Référence GMAO", 170),
    ("etat", "État", 110),
)

STATE_TAGS = {
    DossierState.PENDING: "pending",
    DossierState.RUNNING: "running",
    DossierState.DONE: "done",
    DossierState.SKIPPED: "skipped",
    DossierState.ERROR: "error",
}

STATE_ICONS = {
    DossierState.PENDING: "○",
    DossierState.RUNNING: "◐",
    DossierState.DONE: "●",
    DossierState.SKIPPED: "◉",
    DossierState.ERROR: "✖",
}


class DossierTable(Card):
    def __init__(self, master):
        super().__init__(master, padding=0)
        self._dossiers: list[Dossier] = []
        self._by_ref: dict[str, Dossier] = {}
        self._checked: set[str] = set()  # statuts cochés (conservés même s'ils sont masqués par la recherche)
        self.on_checked_change: Callable[[], None] | None = None

        header = ttk.Frame(self.body, style="Card.TFrame", padding=(14, 10))
        header.pack(fill="x")
        ttk.Label(header, text="Dossiers par statut", style="Section.Card.TLabel").pack(side="left")
        self._count = ttk.Label(header, text="", style="Muted.Card.TLabel")
        self._count.pack(side="left", padx=10)

        self.search_var = tk.StringVar()
        self._search_job: str | None = None
        self.search_var.trace_add("write", lambda *_: self._schedule_refresh())
        search = ttk.Entry(header, textvariable=self.search_var, width=34)
        search.pack(side="right")
        ttk.Label(header, text="🔎", style="Card.TLabel").pack(side="right", padx=(0, 6))
        ttk.Button(header, text="Tout replier", style="Ghost.TButton", command=lambda: self._expand(False)).pack(
            side="right", padx=(0, 12)
        )
        ttk.Button(header, text="Tout déplier", style="Ghost.TButton", command=lambda: self._expand(True)).pack(
            side="right", padx=(0, 6)
        )

        checks = ttk.Frame(self.body, style="Card.TFrame", padding=(14, 0, 14, 8))
        checks.pack(fill="x")
        ttk.Button(checks, text=f"{CHECKED} Tout cocher", style="Ghost.TButton",
                   command=lambda: self.set_all_checked(True)).pack(side="left")
        ttk.Button(checks, text=f"{UNCHECKED} Tout décocher", style="Ghost.TButton",
                   command=lambda: self.set_all_checked(False)).pack(side="left", padx=(6, 0))
        self._checked_label = ttk.Label(checks, text="", style="Muted.Card.TLabel")
        self._checked_label.pack(side="left", padx=12)

        frame = ttk.Frame(self.body, style="Card.TFrame")
        frame.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(frame, columns=[c[0] for c in COLUMNS], selectmode="extended")
        self.tree.heading("#0", text="Statut  /  Référence dossier", anchor="w")
        self.tree.column("#0", width=280, minwidth=220, stretch=False)
        for key, title, width in COLUMNS:
            self.tree.heading(key, text=title, anchor="center" if key == "check" else "w")
            self.tree.column(key, width=width, minwidth=40 if key == "check" else 60,
                             anchor="center" if key == "check" else "w", stretch=key != "check")
        self.tree.bind("<Button-1>", self._on_click)
        self.tree.bind("<space>", self._on_space)

        vsb = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)

        self.tree.tag_configure("group", font=(FONT, 10, "bold"), background="#f8fafc")
        self.tree.tag_configure("checked", font=(FONT, 10, "bold"), background="#eff6ff", foreground=Colors.PRIMARY)
        self.tree.tag_configure("pending", foreground=Colors.TEXT)
        self.tree.tag_configure("running", foreground=Colors.PRIMARY)
        self.tree.tag_configure("done", foreground=Colors.SUCCESS)
        self.tree.tag_configure("skipped", foreground=Colors.MUTED)
        self.tree.tag_configure("error", foreground=Colors.DANGER)

        self._empty = tk.Label(
            self.tree, text="Aucun dossier chargé.\nCliquez sur « Charger les dossiers » pour commencer.",
            bg=Colors.CARD, fg=Colors.MUTED, font=(FONT, 11), justify="center",
        )
        self._empty.place(relx=0.5, rely=0.45, anchor="center")

    # ------------------------------------------------------------------ données
    def set_dossiers(self, dossiers: list[Dossier]) -> None:
        self._dossiers = dossiers
        self._by_ref = {d.reference: d for d in dossiers}
        self.refresh()

    @property
    def dossiers(self) -> list[Dossier]:
        return self._dossiers

    def refresh(self) -> None:
        open_groups = {iid for iid in self.tree.get_children() if self.tree.item(iid, "open")}
        first_load = not self.tree.get_children()
        self.tree.delete(*self.tree.get_children())

        term = self.search_var.get().strip().lower()
        groups: dict[str, list[Dossier]] = defaultdict(list)
        for d in self._dossiers:
            haystack = f"{d.reference} {d.client} {d.commune} {d.code_postal} {d.statut} {d.reference_gmao}".lower()
            if not term or term in haystack:
                groups[d.statut_label].append(d)

        for statut in sorted(groups, key=lambda s: (-len(groups[s]), s)):
            iid = f"group::{statut}"
            items = groups[statut]
            self.tree.insert(
                "", "end", iid=iid, text=f"  {statut}  ({len(items)})", values=self._group_values(statut),
                tags=self._group_tags(statut), open=bool(term) or (first_load and len(groups) <= 3) or iid in open_groups,
            )
            for d in sorted(items, key=lambda x: x.date_creation[6:] + x.date_creation[3:5] + x.date_creation[:2], reverse=True):
                self.tree.insert(iid, "end", iid=d.reference, text=d.reference, values=self._values(d),
                                 tags=(STATE_TAGS[d.state],))

        shown = sum(len(v) for v in groups.values())
        self._count.configure(text=f"{shown} affiché(s) sur {len(self._dossiers)}" if self._dossiers else "")
        if self._dossiers:
            self._empty.place_forget()
        else:
            self._empty.place(relx=0.5, rely=0.45, anchor="center")
        self._update_checked_label()

    # ------------------------------------------------------------------ statuts cochés
    def statuts(self) -> list[str]:
        return sorted({d.statut_label for d in self._dossiers})

    def checked_statuts(self) -> list[str]:
        return sorted(self._checked)

    def set_checked(self, statuts) -> None:
        self._checked = {s for s in (statuts or []) if s}
        self._refresh_groups()

    def set_all_checked(self, checked: bool) -> None:
        self._checked = set(self.statuts()) if checked else set()
        self._refresh_groups()
        self._notify()

    def toggle(self, statut: str) -> None:
        self._checked.symmetric_difference_update({statut})
        self._refresh_groups()
        self._notify()

    def checked_dossiers(self) -> list[Dossier]:
        """Tous les dossiers des statuts cochés (recherche ignorée), regroupés par statut."""
        chosen = [d for d in self._dossiers if d.statut_label in self._checked]
        return sorted(chosen, key=lambda d: d.statut_label)

    def _group_values(self, statut: str) -> tuple:
        return (CHECKED if statut in self._checked else UNCHECKED,) + ("",) * (len(COLUMNS) - 1)

    def _group_tags(self, statut: str) -> tuple:
        return ("checked",) if statut in self._checked else ("group",)

    def _refresh_groups(self) -> None:
        for iid in self.tree.get_children():
            statut = iid[len("group::"):]
            self.tree.item(iid, values=self._group_values(statut), tags=self._group_tags(statut))
        self._update_checked_label()

    def _update_checked_label(self) -> None:
        present = set(self.statuts())
        statuts = self._checked & present if self._dossiers else self._checked
        if not statuts:
            text = "Cochez les statuts à télécharger (colonne ⬇, ou touche Espace sur une ligne de statut)."
        else:
            n = sum(1 for d in self._dossiers if d.statut_label in statuts)
            text = f"{len(statuts)} statut(s) coché(s)" + (f" · {n} dossier(s)" if self._dossiers else "")
        self._checked_label.configure(text=text)

    def _notify(self) -> None:
        if self.on_checked_change:
            self.on_checked_change()

    def _on_click(self, event) -> str | None:
        iid = self.tree.identify_row(event.y)
        if (iid.startswith("group::") and self.tree.identify_region(event.x, event.y) == "cell"
                and self.tree.identify_column(event.x) == "#1"):
            self.toggle(iid[len("group::"):])
            return "break"  # ni sélection ni dépliage
        return None

    def _on_space(self, _event) -> str:
        groups = {iid if iid.startswith("group::") else self.tree.parent(iid) for iid in self.tree.selection()}
        statuts = [g[len("group::"):] for g in groups if g]
        if statuts:
            # Même état pour toute la sélection : tout coché si au moins un ne l'est pas
            check = any(s not in self._checked for s in statuts)
            for s in statuts:
                (self._checked.add if check else self._checked.discard)(s)
            self._refresh_groups()
            self._notify()
        return "break"

    def update_state(self, reference: str, state: DossierState) -> None:
        dossier = self._by_ref.get(reference)
        if dossier:
            dossier.state = state
        if self.tree.exists(reference):
            self.tree.item(reference, values=self._values(dossier), tags=(STATE_TAGS[state],))

    def selected_dossiers(self) -> list[Dossier]:
        refs: list[str] = []
        for iid in self.tree.selection():
            if iid.startswith("group::"):
                refs.extend(self.tree.get_children(iid))
            else:
                refs.append(iid)
        seen, result = set(), []
        for ref in refs:
            if ref not in seen and ref in self._by_ref:
                seen.add(ref)
                result.append(self._by_ref[ref])
        return result

    def visible_dossiers(self) -> list[Dossier]:
        return [self._by_ref[r] for g in self.tree.get_children() for r in self.tree.get_children(g)]

    # ------------------------------------------------------------------ helpers
    def _schedule_refresh(self) -> None:
        if self._search_job:
            self.after_cancel(self._search_job)
        self._search_job = self.after(300, self.refresh)

    def _expand(self, open_: bool) -> None:
        for iid in self.tree.get_children():
            self.tree.item(iid, open=open_)

    @staticmethod
    def _values(d: Dossier) -> tuple:
        return (
            "", d.client, d.date_creation, d.gamme, d.code_postal, d.commune, d.reference_gmao,
            f"{STATE_ICONS[d.state]}  {d.state.value}",
        )
