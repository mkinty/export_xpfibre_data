"""Fenêtre principale."""

from __future__ import annotations

import os
import queue
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from app.controllers import AppController, parse_references
from app.services.preferences import load_preferences, save_preferences
from app.services.sharepoint import connexion as sp_cx
from app.models import DossierState

from .dossier_table import DossierTable
from .theme import FONT, Colors, apply_theme
from .widgets import Card, LogPanel, StatCard


class MainWindow:
    POLL_MS = 100
    BODY_MIN_PX = 320  # en dessous, la page défile au lieu d'écraser le tableau et le journal

    def __init__(self, root: tk.Tk, controller: AppController):
        self.root = root
        self.controller = controller
        settings = controller.settings

        root.title("XpFibre · Export des dossiers immobiliers")
        # Taille adaptée à l'écran (portables) : le reste de la page défile si besoin
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        w, h = min(1360, sw - 40), min(880, sh - 90)
        root.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 3)}")
        root.minsize(min(820, w), min(480, h))
        apply_theme(root)

        prefs = load_preferences()
        self.output_var = tk.StringVar(value=prefs["local_dir"] or str(settings.output_dir))
        self.mode_var = tk.StringVar(value=prefs["output_mode"] if prefs["output_mode"] in ("local", "sharepoint") else "local")
        self.sp_link_var = tk.StringVar(value=prefs["sharepoint_link"] or "")
        self.headless_var = tk.BooleanVar(value=settings.headless)
        self.skip_var = tk.BooleanVar(value=bool(prefs["skip_existing"]))
        self.browsers_var = tk.IntVar(value=prefs["browsers"] or settings.browser_workers)
        self.downloads_var = tk.IntVar(value=prefs["downloads"] or settings.download_workers)
        self._sp_state: dict = {"state": "idle", "message": ""}
        self._sp_last_step = ""
        self._export_started: float | None = None
        self._eta_text = ""
        self._activity_text = ""
        self._export_base = 0
        self.status_var = tk.StringVar(value="Prêt")

        self._build_header()
        self._build_footer()  # fixée en bas : la progression reste visible quelle que soit la taille
        page = self._build_scroll_area()
        content = ttk.Frame(page, padding=(18, 14, 18, 14))
        content.pack(fill="both", expand=True)
        self._build_toolbar(content)
        self._build_stats(content)
        self._build_body(content)
        root.after_idle(self._fit_page)

        self.refs_text.insert("1.0", prefs["references"] if isinstance(prefs["references"], str) else "")
        self.refs_text.edit_modified(False)
        self._update_refs_hint()
        self.table.set_checked(prefs["statuts"] if isinstance(prefs["statuts"], list) else [])
        self.table.on_checked_change = self._save_prefs

        self._set_busy(False)
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.after(self.POLL_MS, self._poll_events)
        self.log.write("info", "Configuration chargée depuis app/config.py. Identifiants XpFibre : à saisir "
                               "dans la fenêtre du navigateur au moment de la connexion.")
        self._on_mode_change(initial=True)
        if self.mode_var.get() == "sharepoint" and self.sp_link_var.get().strip():
            # Reconnexion silencieuse (sans fenêtre) si le profil garde une session SharePoint
            self.controller.connect_sharepoint(self.sp_link_var.get().strip(), interactive=False)

    # ================================================================== construction
    def _build_header(self) -> None:
        header = tk.Frame(self.root, bg=Colors.HEADER, height=78)
        header.pack(fill="x")
        header.pack_propagate(False)

        logo = tk.Label(header, text="◆", font=(FONT, 26), bg=Colors.HEADER, fg="#38bdf8")
        logo.pack(side="left", padx=(22, 10))
        titles = tk.Frame(header, bg=Colors.HEADER)
        titles.pack(side="left", pady=12)
        tk.Label(titles, text="Export des dossiers XpFibre", font=(FONT, 16, "bold"),
                 bg=Colors.HEADER, fg="white").pack(anchor="w")
        tk.Label(titles, text="Projets immobiliers · captures pleine page & pièces justificatives",
                 font=(FONT, 9), bg=Colors.HEADER, fg=Colors.HEADER_SUB).pack(anchor="w")

        account = tk.Frame(header, bg=Colors.HEADER)
        account.pack(side="right", padx=22)
        self._conn_dot = tk.Label(account, text="●", font=(FONT, 12), bg=Colors.HEADER, fg="#64748b")
        self._conn_dot.pack(side="left")
        self._conn_label = tk.Label(account, text="Non connecté", font=(FONT, 9, "bold"),
                                    bg=Colors.HEADER, fg=Colors.HEADER_SUB)
        self._conn_label.pack(side="left", padx=(4, 14))
        tk.Label(account, text="👤 Identification dans le navigateur", font=(FONT, 9), bg=Colors.HEADER,
                 fg="white").pack(side="left")

    def _build_toolbar(self, parent) -> None:
        card = Card(parent)
        card.pack(fill="x")
        b = card.body
        b.columnconfigure(1, weight=1)

        # --- Destination : dossier local OU lien SharePoint (comme dispatch_data_by_id)
        head = ttk.Frame(b, style="Card.TFrame")
        head.grid(row=0, column=0, columnspan=4, sticky="w")
        ttk.Label(head, text="Destination", style="Section.Card.TLabel").pack(side="left", padx=(0, 16))
        for value, text in (("local", "📁 Dossier local"), ("sharepoint", "🌐 Lien SharePoint (dépôt direct)")):
            tk.Radiobutton(head, text=text, value=value, variable=self.mode_var, command=self._on_mode_change,
                           bg=Colors.CARD, activebackground=Colors.CARD, font=(FONT, 10), cursor="hand2",
                           ).pack(side="left", padx=(0, 18))

        rows = ttk.Frame(b, style="Card.TFrame")
        rows.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(8, 0))
        rows.columnconfigure(0, weight=1)
        self._local_row = ttk.Frame(rows, style="Card.TFrame")
        self._local_row.columnconfigure(0, weight=1)
        ttk.Entry(self._local_row, textvariable=self.output_var).grid(row=0, column=0, sticky="ew")
        ttk.Button(self._local_row, text="Parcourir…", style="Ghost.TButton", command=self._browse).grid(row=0, column=1, padx=(8, 0))
        ttk.Button(self._local_row, text="📂 Ouvrir", style="Ghost.TButton", command=self._open_output).grid(row=0, column=2, padx=(8, 0))

        self._sp_row = ttk.Frame(rows, style="Card.TFrame")
        self._sp_row.columnconfigure(0, weight=1)
        self._sp_entry = tk.Entry(self._sp_row, textvariable=self.sp_link_var, font=(FONT, 10), relief="flat",
                                  bg="#f8fafc", highlightthickness=2, highlightbackground=Colors.BORDER,
                                  highlightcolor=Colors.PRIMARY)
        self._sp_entry.grid(row=0, column=0, sticky="ew", ipady=5)
        self._sp_entry.bind("<Return>", lambda _e: self._connect_sp())
        self._sp_entry.bind("<FocusOut>", lambda _e: (self._save_prefs(), self._refresh_sp_status()))
        self.btn_sp_connect = ttk.Button(self._sp_row, text="🔗 Se connecter", style="Success.TButton",
                                         command=self._connect_sp)
        self.btn_sp_connect.grid(row=0, column=1, padx=(8, 0))
        self.btn_sp_forget = ttk.Button(self._sp_row, text="🚪 Oublier", style="Ghost.TButton", command=self._forget_sp)
        self.btn_sp_forget.grid(row=0, column=2, padx=(8, 0))
        ttk.Button(self._sp_row, text="🌐 Ouvrir", style="Ghost.TButton", command=self._open_output).grid(row=0, column=3, padx=(8, 0))

        self._dest_status = tk.Label(b, text="", bg=Colors.CARD, fg=Colors.MUTED, font=(FONT, 9),
                                     justify="left", anchor="w", wraplength=1100)
        self._dest_status.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(4, 0))

        options = ttk.Frame(b, style="Card.TFrame")
        options.grid(row=3, column=0, columnspan=4, sticky="w", pady=(10, 0))
        ttk.Checkbutton(options, text="Navigateur invisible (headless)", variable=self.headless_var,
                        style="Card.TCheckbutton", command=self._on_headless).pack(side="left")
        ttk.Checkbutton(options, text="Ignorer les dossiers déjà exportés", variable=self.skip_var,
                        style="Card.TCheckbutton").pack(side="left", padx=(20, 0))
        ttk.Label(options, text="⚡ Navigateurs parallèles", style="Card.TLabel").pack(side="left", padx=(32, 6))
        ttk.Spinbox(options, from_=1, to=16, width=4, textvariable=self.browsers_var, state="readonly").pack(side="left")
        ttk.Label(options, text="Téléchargements simultanés", style="Card.TLabel").pack(side="left", padx=(18, 6))
        ttk.Spinbox(options, from_=1, to=32, width=4, textvariable=self.downloads_var, state="readonly").pack(side="left")

        # --- Références Dossier à charger (facultatif)
        refs = ttk.Frame(b, style="Card.TFrame")
        refs.grid(row=4, column=0, columnspan=4, sticky="ew", pady=(12, 0))
        refs.columnconfigure(1, weight=1)
        head = ttk.Frame(refs, style="Card.TFrame")
        head.grid(row=0, column=0, sticky="nw", padx=(0, 12))
        ttk.Label(head, text="Références Dossier", style="Section.Card.TLabel").pack(anchor="w")
        ttk.Label(head, text="facultatif : vide = tous les dossiers", style="Muted.Card.TLabel").pack(anchor="w")
        box = tk.Frame(refs, bg=Colors.BORDER, padx=1, pady=1)
        box.grid(row=0, column=1, sticky="ew")
        self.refs_text = tk.Text(box, height=3, font=("Cascadia Mono", 9), relief="flat", bg="#f8fafc",
                                 wrap="word", padx=8, pady=6, undo=True)
        self.refs_text.pack(side="left", fill="both", expand=True)
        refs_scroll = ttk.Scrollbar(box, orient="vertical", command=self.refs_text.yview)
        refs_scroll.pack(side="right", fill="y")
        self.refs_text.configure(yscrollcommand=refs_scroll.set)
        self.refs_text.bind("<<Modified>>", self._on_refs_modified)
        side = ttk.Frame(refs, style="Card.TFrame")
        side.grid(row=0, column=2, sticky="nw", padx=(10, 0))
        ttk.Button(side, text="✖ Effacer", style="Ghost.TButton", command=self._clear_refs).pack(anchor="w")
        self._refs_hint = ttk.Label(refs, text="", style="Muted.Card.TLabel")
        self._refs_hint.grid(row=1, column=1, columnspan=2, sticky="w", pady=(4, 0))

        actions = ttk.Frame(b, style="Card.TFrame")
        actions.grid(row=5, column=0, columnspan=4, sticky="ew", pady=(14, 0))
        self.btn_load = ttk.Button(actions, text="⟳  Charger les dossiers", style="Primary.TButton",
                                   command=self._load)
        self.btn_load.pack(side="left")
        self.btn_statuts = ttk.Button(actions, text="⬇  Télécharger les statuts cochés", style="Success.TButton",
                                      command=self._export_checked)
        self.btn_statuts.pack(side="left", padx=(10, 0))
        self.btn_selected = ttk.Button(actions, text="⬇  Télécharger la sélection", style="Success.TButton",
                                       command=self._export_selected)
        self.btn_selected.pack(side="left", padx=(10, 0))
        self.btn_all = ttk.Button(actions, text="⬇  Tout télécharger (filtre actif)", style="Success.TButton",
                                  command=self._export_all)
        self.btn_all.pack(side="left", padx=(10, 0))
        self.btn_stop = ttk.Button(actions, text="■  Arrêter", style="Danger.TButton", command=self.controller.cancel)
        self.btn_stop.pack(side="right")

    def _build_stats(self, parent) -> None:
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=14)
        self.stat_total = StatCard(row, "Dossiers", Colors.PRIMARY, "🗂")
        self.stat_statuts = StatCard(row, "Statuts", "#7c3aed", "🏷")
        self.stat_done = StatCard(row, "Exportés", Colors.SUCCESS, "✔")
        self.stat_errors = StatCard(row, "Erreurs", Colors.DANGER, "⚠")
        for i, card in enumerate((self.stat_total, self.stat_statuts, self.stat_done, self.stat_errors)):
            row.columnconfigure(i, weight=1, uniform="stats")
            card.grid(row=0, column=i, sticky="ew", padx=(0 if i == 0 else 7, 0 if i == 3 else 7))

    def _build_body(self, parent) -> None:
        paned = ttk.PanedWindow(parent, orient="vertical")
        paned.pack(fill="both", expand=True)
        self._paned = paned
        self.table = DossierTable(paned)
        self.log = LogPanel(paned)
        paned.add(self.table, weight=3)
        paned.add(self.log, weight=1)

    def _build_footer(self) -> None:
        footer = tk.Frame(self.root, bg=Colors.CARD, highlightthickness=1, highlightbackground=Colors.BORDER)
        footer.pack(side="bottom", fill="x")
        line = tk.Frame(footer, bg=Colors.CARD)
        line.pack(fill="x", padx=18, pady=(10, 2))
        tk.Label(line, text="⬇ Progression", font=(FONT, 10, "bold"), bg=Colors.CARD, fg=Colors.TEXT).pack(side="left")
        self.progress = ttk.Progressbar(line, style="Accent.Horizontal.TProgressbar", mode="determinate")
        self.progress.pack(side="left", fill="x", expand=True, padx=12)
        self._progress_label = tk.Label(line, text="aucun export en cours", font=(FONT, 10, "bold"), bg=Colors.CARD,
                                        fg=Colors.MUTED, width=24, anchor="e")
        self._progress_label.pack(side="left")
        tk.Label(footer, textvariable=self.status_var, font=(FONT, 9), bg=Colors.CARD, fg=Colors.MUTED,
                 anchor="w", justify="left").pack(fill="x", padx=18, pady=(0, 10))

    # ------------------------------------------------------------------ page défilante
    def _build_scroll_area(self) -> ttk.Frame:
        outer = ttk.Frame(self.root)
        outer.pack(fill="both", expand=True)
        self._canvas = tk.Canvas(outer, bg=Colors.BG, highlightthickness=0, bd=0, yscrollincrement=40)
        vsb = ttk.Scrollbar(outer, orient="vertical", command=self._canvas.yview)
        self._canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        self._canvas.pack(side="left", fill="both", expand=True)
        page = ttk.Frame(self._canvas)
        self._page = page
        self._page_window = self._canvas.create_window(0, 0, anchor="nw", window=page)
        self._canvas.bind("<Configure>", self._fit_page)
        page.bind("<Configure>", lambda _e: self._canvas.configure(scrollregion=self._canvas.bbox("all")))
        self.root.bind_all("<MouseWheel>", self._on_page_wheel, add="+")
        return page

    def _fit_page(self, _event=None) -> None:
        """La page occupe toute la hauteur disponible ; si la fenêtre est trop petite, elle garde sa
        hauteur naturelle et défile."""
        width, height = self._canvas.winfo_width(), self._canvas.winfo_height()
        if width > 1:
            # Hauteur minimale : barre d'outils + compteurs + au moins BODY_MIN_PX pour le tableau et le journal
            minimum = self._page.winfo_reqheight() - self._paned.winfo_reqheight() + self.BODY_MIN_PX
            self._canvas.itemconfigure(self._page_window, width=width, height=max(height, minimum))

    def _on_page_wheel(self, event) -> None:
        widget = event.widget
        if isinstance(widget, str):  # listes déroulantes internes de Tk
            return
        try:
            if widget.winfo_toplevel() is not self.root:
                return
        except (tk.TclError, KeyError):
            return
        # Le tableau, le journal et les compteurs gardent leur propre défilement
        if isinstance(widget, (ttk.Treeview, tk.Text, tk.Listbox, ttk.Spinbox, tk.Spinbox, ttk.Combobox)):
            return
        first, last = self._canvas.yview()
        if first <= 0 and last >= 1:
            return
        step = -1 if event.delta > 0 else 1
        self._canvas.yview_scroll(step * max(1, abs(event.delta) // 120), "units")

    # ================================================================== actions
    def _browse(self) -> None:
        path = filedialog.askdirectory(initialdir=self.output_var.get() or os.getcwd(), title="Dossier de sortie")
        if path:
            self.output_var.set(path)
            self._save_prefs()
            self._refresh_sp_status()

    def _open_output(self) -> None:
        if self.mode_var.get() == "sharepoint":
            try:
                webbrowser.open(sp_cx.analyser_lien(self.sp_link_var.get()).url)
            except sp_cx.LienInvalide as exc:
                messagebox.showwarning("Lien SharePoint", f"Lien inutilisable : {exc}")
            return
        path = Path(self.output_var.get())
        path.mkdir(parents=True, exist_ok=True)
        os.startfile(path)  # Windows

    # ------------------------------------------------------------------ références à charger
    def _references(self) -> list[str]:
        return parse_references(self.refs_text.get("1.0", "end"))

    def _on_refs_modified(self, _event=None) -> None:
        if self.refs_text.edit_modified():
            self.refs_text.edit_modified(False)
            self._update_refs_hint()

    def _update_refs_hint(self) -> None:
        n = len(self._references())
        if n:
            self.btn_load.configure(text=f"⟳  Charger {n} dossier(s)")
            self._refs_hint.configure(text=f"{n} référence(s) : seuls ces dossiers seront chargés, puis "
                                           "téléchargeables (rangés par statut).", foreground=Colors.PRIMARY)
        else:
            self.btn_load.configure(text="⟳  Charger les dossiers")
            self._refs_hint.configure(text="Une référence par ligne, ou séparées par des espaces / virgules "
                                           "(copier-coller depuis Excel possible).", foreground=Colors.MUTED)

    def _clear_refs(self) -> None:
        self.refs_text.delete("1.0", "end")
        self._update_refs_hint()
        self._save_prefs()

    def _load(self) -> None:
        self._save_prefs()
        self.controller.load_dossiers(self._references())

    # ------------------------------------------------------------------ destination
    def _on_mode_change(self, initial: bool = False) -> None:
        sharepoint = self.mode_var.get() == "sharepoint"
        (self._local_row if sharepoint else self._sp_row).grid_forget()
        (self._sp_row if sharepoint else self._local_row).grid(row=0, column=0, sticky="ew")
        self._refresh_sp_status()
        if not initial:
            self._save_prefs()
            link = self.sp_link_var.get().strip()
            if sharepoint and link and not self.controller.sharepoint_connected(link):
                self.controller.connect_sharepoint(link, interactive=False)

    def _connect_sp(self) -> None:
        link = self.sp_link_var.get().strip()
        if not link:
            messagebox.showinfo("Lien SharePoint", "Collez le lien du dossier SharePoint de destination "
                                "(barre d'adresse du navigateur, dossier ouvert), puis « 🔗 Se connecter ».")
            return
        self._save_prefs()
        self._sp_last_step = ""
        self.log.write("info", f"🌐 Connexion à SharePoint : {link}")
        self.controller.connect_sharepoint(link, interactive=True)

    def _forget_sp(self) -> None:
        answer = messagebox.askyesnocancel(
            "Oublier la connexion",
            "Oublier la connexion SharePoint ?\n\n"
            "• Oui : oublier aussi la session du navigateur de l'outil (pour changer de compte) — il faudra "
            "vous identifier de nouveau.\n"
            "• Non : oublier seulement ce lien (la session reste : « Se connecter » sera immédiat).\n\n"
            "Votre navigateur habituel n'est pas concerné.")
        if answer is None:
            return
        self.controller.forget_sharepoint(self.sp_link_var.get().strip(), everything=answer)

    def _on_sharepoint(self, payload: dict) -> None:
        self._sp_state = payload
        if payload.get("state") == "connecting" and payload.get("message") and payload["message"] != self._sp_last_step:
            self._sp_last_step = payload["message"]
            self.log.write("info", f"   · {payload['message']}")
        elif payload.get("state") == "error" and payload.get("message"):
            self.log.write("error", f"SharePoint : {payload['message'].splitlines()[0]}")
            if not payload["message"].startswith("lien inutilisable"):
                messagebox.showerror("Connexion SharePoint", payload["message"])
        self._refresh_sp_status()

    def _refresh_sp_status(self) -> None:
        link = self.sp_link_var.get().strip()
        connected = self.controller.sharepoint_connected(link)
        state = self._sp_state.get("state", "idle")
        busy = state == "connecting"
        self.btn_sp_connect.configure(text="🔄 Reconnecter" if connected else "🔗 Se connecter")
        self.btn_sp_connect.state(["disabled"] if busy else ["!disabled"])
        self.btn_sp_forget.state(["disabled"] if busy or not link else ["!disabled"])

        if self.mode_var.get() == "local":
            folder = self.output_var.get().strip()
            text, color = (f"Les dossiers sont enregistrés dans : {folder}", Colors.MUTED) if folder else \
                ("Choisissez le dossier de sortie (Parcourir…).", Colors.WARNING)
        elif busy:
            text, color = f"⏳ {self._sp_state.get('message') or 'connexion au dossier SharePoint…'}", Colors.PRIMARY
        elif connected:
            text = (f"✅ Connecté — les dossiers sont déposés directement dans SharePoint : "
                    f"{sp_cx.analyser_lien(link).url}")
            if sp_cx.par_le_navigateur(link):
                text += ("\n   Accès par le navigateur (le réseau du poste ne laisse pas l'outil joindre SharePoint "
                         "directement) : laissez sa fenêtre ouverte, elle est réduite.")
            color = Colors.SUCCESS
        elif state == "error" and self._sp_state.get("message"):
            text, color = f"❌ Non connecté — {self._sp_state['message'].splitlines()[0]}", Colors.DANGER
        else:
            text, color = ("Collez le lien du dossier SharePoint (barre d'adresse du navigateur, dossier ouvert), "
                           "puis « 🔗 Se connecter ». Une fenêtre Edge s'ouvre pour vous identifier "
                           "(compte professionnel).", Colors.MUTED)
        self._dest_status.configure(text=text, fg=color)
        self._sp_entry.configure(highlightbackground=Colors.SUCCESS if connected else
                                 Colors.DANGER if state == "error" else Colors.BORDER)

    def _save_prefs(self) -> None:
        save_preferences({
            "output_mode": self.mode_var.get(),
            "local_dir": self.output_var.get().strip(),
            "sharepoint_link": self.sp_link_var.get().strip(),
            "browsers": self.browsers_var.get(),
            "downloads": self.downloads_var.get(),
            "skip_existing": self.skip_var.get(),
            "statuts": self.table.checked_statuts() if hasattr(self, "table") else load_preferences()["statuts"],
            "references": self.refs_text.get("1.0", "end").strip() if hasattr(self, "refs_text") else "",
        })

    def _on_headless(self) -> None:
        self.controller.set_headless(self.headless_var.get())

    def _apply_output(self) -> bool:
        """Valide la destination choisie et la transmet au contrôleur."""
        self._save_prefs()
        if self.mode_var.get() == "sharepoint":
            link = self.sp_link_var.get().strip()
            if not self.controller.sharepoint_connected(link):
                messagebox.showwarning("SharePoint", "La destination SharePoint n'est pas connectée.\n\n"
                                       "Collez le lien du dossier puis cliquez sur « 🔗 Se connecter ».")
                return False
            self.controller.set_destination("sharepoint", None, link)
            return True
        value = self.output_var.get().strip()
        if not value:
            messagebox.showwarning("Dossier de sortie", "Veuillez choisir un dossier de sortie.")
            return False
        self.controller.set_destination("local", Path(value).expanduser().resolve(), "")
        return True

    def _export_checked(self) -> None:
        dossiers = self.table.checked_dossiers()
        if not dossiers:
            message = ("Chargez d'abord la liste des dossiers." if not self.table.dossiers else
                       "Cochez un ou plusieurs statuts dans la colonne ⬇ du tableau "
                       "(ou sélectionnez des lignes de statut et appuyez sur Espace).")
            messagebox.showinfo("Aucun statut coché", message)
            return
        counts: dict[str, int] = {}
        for d in dossiers:
            counts[d.statut_label] = counts.get(d.statut_label, 0) + 1
        lines = [f"  • {s} : {n}" for s, n in sorted(counts.items())]
        if len(lines) > 15:
            lines = lines[:15] + [f"  … et {len(lines) - 15} autre(s) statut(s)"]
        if not messagebox.askyesno(
            "Télécharger par statut",
            f"Télécharger {len(dossiers)} dossier(s) de {len(counts)} statut(s) ?\n\n" + "\n".join(lines) +
            "\n\nChaque statut a son dossier, qui contient un dossier par Référence Dossier.",
        ):
            return
        self.log.write("info", f"Téléchargement par statut : {', '.join(sorted(counts))}.")
        self._start_export(dossiers)

    def _export_selected(self) -> None:
        dossiers = self.table.selected_dossiers()
        if not dossiers:
            messagebox.showinfo("Sélection vide",
                                "Sélectionnez un ou plusieurs dossiers (ou un statut entier) dans le tableau.")
            return
        self._start_export(dossiers)

    def _export_all(self) -> None:
        dossiers = self.table.visible_dossiers()
        if not dossiers:
            messagebox.showinfo("Aucun dossier", "Chargez d'abord la liste des dossiers.")
            return
        if messagebox.askyesno("Confirmer", f"Exporter {len(dossiers)} dossier(s) ?"):
            self._start_export(dossiers)

    def _start_export(self, dossiers) -> None:
        if not self._apply_output():
            return
        self._done = self._errors = 0
        self.stat_done.set(0)
        self.stat_errors.set(0)
        self.progress.configure(maximum=len(dossiers), value=0)
        self._progress_label.configure(text=f"0 / {len(dossiers)} dossiers · 0.0 %", fg=Colors.TEXT)
        self._export_started, self._export_base = None, 0
        self.controller.export(dossiers, self.skip_var.get(), self.browsers_var.get(), self.downloads_var.get())

    # ================================================================== événements du contrôleur
    def _poll_events(self) -> None:
        for _ in range(400):  # borne le travail par cycle pour garder l'interface fluide
            try:
                event = self.controller.events.get_nowait()
            except queue.Empty:
                break
            handler = getattr(self, f"_on_{event.kind}", None)
            if handler:
                try:
                    handler(event.payload)
                except Exception as exc:
                    self.log.write("error", f"Erreur interface : {exc}")
        self.root.after(self.POLL_MS, self._poll_events)

    def _on_log(self, payload) -> None:
        level, message = payload
        self.log.write(level, message)

    def _on_busy(self, payload) -> None:
        busy, message = payload
        self._set_busy(busy)
        self.status_var.set(message)

    def _on_connected(self, connected: bool) -> None:
        self._conn_dot.configure(fg="#4ade80" if connected else "#64748b")
        self._conn_label.configure(text="Connecté" if connected else "Non connecté")

    def _on_dossiers(self, dossiers) -> None:
        self.table.set_dossiers(dossiers)
        self.stat_total.set(len(dossiers))
        self.stat_statuts.set(len({d.statut_label for d in dossiers}))
        self.stat_done.set(sum(1 for d in dossiers if d.state is DossierState.SKIPPED))
        self.stat_errors.set(0)

    def _on_state(self, payload) -> None:
        reference, state = payload
        self.table.update_state(reference, state)
        if state in (DossierState.DONE, DossierState.SKIPPED):
            self._done = getattr(self, "_done", 0) + 1
            self.stat_done.set(self._done)
        elif state is DossierState.ERROR:
            self._errors = getattr(self, "_errors", 0) + 1
            self.stat_errors.set(self._errors)

    def _on_progress(self, payload) -> None:
        current, total = payload
        self.progress.configure(maximum=max(total, 1), value=current)
        pct = current * 100 / total if total else 0
        self._progress_label.configure(text=f"{current} / {total} dossiers · {pct:.1f} %",
                                       fg=Colors.SUCCESS if total and current >= total else Colors.TEXT)
        if self._export_started is None:  # premier événement : point de départ (hors dossiers ignorés)
            self._export_started, self._export_base = time.monotonic(), current
            return
        done = current - self._export_base
        elapsed = time.monotonic() - self._export_started
        if done > 0 and elapsed > 0 and current < total:
            rate = done / elapsed * 60
            remaining = (total - current) / (done / elapsed)
            h, m = divmod(int(remaining // 60), 60)
            self._eta_text = f"{rate:.0f} dossiers/min · reste ≈ {h} h {m:02d}"
            self._refresh_status()

    def _on_activity(self, activity: dict) -> None:
        if not activity:
            self._activity_text = ""
        else:
            parts = [f"⬇ {activity['downloading']} en cours"]
            if activity["queued"]:
                parts.append(f"{activity['queued']} en file")
            parts.append(f"📸 {activity['capturing']} page(s)")
            if activity.get("uploading") is not None:
                parts.append(f"☁ {activity['uploading']} envoi(s) SharePoint")
            self._activity_text = " · ".join(parts)
        self._refresh_status()

    def _refresh_status(self) -> None:
        text = "   |   ".join(t for t in (self._eta_text, self._activity_text) if t)
        if text:
            self.status_var.set(text)

    def _on_summary(self, stats) -> None:
        self._export_started = None
        self._eta_text = self._activity_text = ""
        self.root.bell()

    # ================================================================== utilitaires
    def _set_busy(self, busy: bool) -> None:
        for btn in (self.btn_load, self.btn_statuts, self.btn_selected, self.btn_all):
            btn.state(["disabled"] if busy else ["!disabled"])
        self.btn_stop.state(["!disabled"] if busy else ["disabled"])
        self.root.configure(cursor="watch" if busy else "")

    def _on_close(self) -> None:
        if self.controller.busy and not messagebox.askyesno("Quitter", "Une opération est en cours. Quitter quand même ?"):
            return
        self._save_prefs()
        self.status_var.set("Fermeture…")
        self.root.update_idletasks()
        self.controller.shutdown()
        self.root.destroy()
