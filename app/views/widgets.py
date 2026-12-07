"""Composants graphiques réutilisables."""

from __future__ import annotations

import tkinter as tk
from datetime import datetime
from tkinter import ttk

from .theme import FONT, Colors


class Card(tk.Frame):
    """Conteneur blanc avec une fine bordure."""

    def __init__(self, master, padding: int = 14, **kw):
        super().__init__(master, bg=Colors.CARD, highlightthickness=1, highlightbackground=Colors.BORDER, **kw)
        self.body = ttk.Frame(self, style="Card.TFrame", padding=padding)
        self.body.pack(fill="both", expand=True)


class StatCard(Card):
    def __init__(self, master, title: str, accent: str, icon: str):
        super().__init__(master, padding=12)
        tk.Frame(self, bg=accent, width=4).place(x=0, y=0, relheight=1)
        row = ttk.Frame(self.body, style="Card.TFrame")
        row.pack(fill="x")
        tk.Label(row, text=icon, font=(FONT, 18), bg=Colors.CARD, fg=accent).pack(side="left", padx=(4, 10))
        text = ttk.Frame(row, style="Card.TFrame")
        text.pack(side="left", fill="x")
        ttk.Label(text, text=title.upper(), style="Muted.Card.TLabel").pack(anchor="w")
        self._value = tk.Label(text, text="0", font=(FONT, 20, "bold"), bg=Colors.CARD, fg=Colors.TEXT)
        self._value.pack(anchor="w")

    def set(self, value) -> None:
        self._value.configure(text=str(value))


class LogPanel(Card):
    LEVELS = {
        "info": Colors.LOG_FG,
        "success": "#4ade80",
        "warning": "#fbbf24",
        "error": "#f87171",
    }

    def __init__(self, master):
        super().__init__(master, padding=0)
        header = ttk.Frame(self.body, style="Card.TFrame", padding=(14, 10))
        header.pack(fill="x")
        ttk.Label(header, text="Journal d'activité", style="Section.Card.TLabel").pack(side="left")
        ttk.Button(header, text="Effacer", style="Ghost.TButton", command=self.clear).pack(side="right")

        frame = tk.Frame(self.body, bg=Colors.LOG_BG)
        frame.pack(fill="both", expand=True)
        self.text = tk.Text(
            frame, bg=Colors.LOG_BG, fg=Colors.LOG_FG, insertbackground=Colors.LOG_FG, relief="flat",
            font=("Cascadia Mono", 9), wrap="word", padx=12, pady=8, height=8, state="disabled",
        )
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        for level, color in self.LEVELS.items():
            self.text.tag_configure(level, foreground=color)
        self.text.tag_configure("time", foreground="#475569")

    def write(self, level: str, message: str) -> None:
        self.text.configure(state="normal")
        self.text.insert("end", datetime.now().strftime("%H:%M:%S  "), "time")
        self.text.insert("end", message + "\n", level if level in self.LEVELS else "info")
        # Limite la taille du journal
        if int(self.text.index("end-1c").split(".")[0]) > 5000:
            self.text.delete("1.0", "500.0")
        self.text.see("end")
        self.text.configure(state="disabled")

    def clear(self) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")
