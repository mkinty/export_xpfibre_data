"""Palette et styles ttk de l'application."""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk

FONT = "Segoe UI"


class Colors:
    HEADER = "#0f172a"
    HEADER_SUB = "#94a3b8"
    BG = "#f1f5f9"
    CARD = "#ffffff"
    BORDER = "#e2e8f0"
    TEXT = "#0f172a"
    MUTED = "#64748b"
    PRIMARY = "#2563eb"
    PRIMARY_HOVER = "#1d4ed8"
    SUCCESS = "#16a34a"
    SUCCESS_HOVER = "#15803d"
    DANGER = "#dc2626"
    DANGER_HOVER = "#b91c1c"
    WARNING = "#d97706"
    SELECT = "#dbeafe"
    LOG_BG = "#0b1220"
    LOG_FG = "#cbd5e1"


def apply_theme(root: tk.Tk) -> None:
    root.configure(bg=Colors.BG)
    style = ttk.Style(root)
    style.theme_use("clam")

    style.configure(".", font=(FONT, 10), background=Colors.BG, foreground=Colors.TEXT)
    style.configure("TFrame", background=Colors.BG)
    style.configure("Card.TFrame", background=Colors.CARD)
    style.configure("TLabel", background=Colors.BG, foreground=Colors.TEXT)
    style.configure("Card.TLabel", background=Colors.CARD)
    style.configure("Muted.Card.TLabel", background=Colors.CARD, foreground=Colors.MUTED, font=(FONT, 9))
    style.configure("Section.Card.TLabel", background=Colors.CARD, font=(FONT, 11, "bold"))
    style.configure("Card.TCheckbutton", background=Colors.CARD)
    style.map("Card.TCheckbutton", background=[("active", Colors.CARD)])

    style.configure(
        "TEntry", fieldbackground="#f8fafc", bordercolor=Colors.BORDER, lightcolor=Colors.BORDER,
        darkcolor=Colors.BORDER, padding=6,
    )
    style.map("TEntry", bordercolor=[("focus", Colors.PRIMARY)], lightcolor=[("focus", Colors.PRIMARY)])

    def button(name: str, bg: str, hover: str, fg: str = "white") -> None:
        style.configure(
            name, background=bg, foreground=fg, borderwidth=0, focusthickness=0,
            padding=(14, 8), font=(FONT, 10, "bold"),
        )
        style.map(
            name,
            background=[("disabled", "#cbd5e1"), ("pressed", hover), ("active", hover)],
            foreground=[("disabled", "#f8fafc")],
        )

    button("Primary.TButton", Colors.PRIMARY, Colors.PRIMARY_HOVER)
    button("Success.TButton", Colors.SUCCESS, Colors.SUCCESS_HOVER)
    button("Danger.TButton", Colors.DANGER, Colors.DANGER_HOVER)
    button("Ghost.TButton", "#e2e8f0", "#cbd5e1", Colors.TEXT)

    style.configure(
        "Treeview", background=Colors.CARD, fieldbackground=Colors.CARD, foreground=Colors.TEXT,
        rowheight=28, borderwidth=0, font=(FONT, 10),
    )
    style.map("Treeview", background=[("selected", Colors.SELECT)], foreground=[("selected", Colors.TEXT)])
    style.configure(
        "Treeview.Heading", background="#f8fafc", foreground=Colors.MUTED, relief="flat",
        font=(FONT, 9, "bold"), padding=(8, 6),
    )
    style.map("Treeview.Heading", background=[("active", "#eef2f7")])

    style.configure(
        "Accent.Horizontal.TProgressbar", troughcolor="#e2e8f0", background=Colors.SUCCESS,
        bordercolor="#e2e8f0", lightcolor=Colors.SUCCESS, darkcolor=Colors.SUCCESS, thickness=16,
    )
    style.configure("Vertical.TScrollbar", background="#e2e8f0", troughcolor=Colors.CARD, borderwidth=0, arrowsize=12)
    style.configure("TPanedwindow", background=Colors.BG)
