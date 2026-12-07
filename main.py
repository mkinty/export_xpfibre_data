"""Point d'entrée : export des dossiers de projets immobiliers XpFibre."""

import sys
import tkinter as tk
from tkinter import messagebox


def _enable_dpi_awareness() -> None:
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass


def main() -> None:
    _enable_dpi_awareness()

    from app.config import load_settings
    from app.controllers import AppController
    from app.views import MainWindow

    root = tk.Tk()
    try:
        settings = load_settings()
    except (ValueError, TypeError) as exc:
        root.withdraw()
        messagebox.showerror("Configuration", f"Valeur invalide dans app/config.py : {exc}")
        return

    controller = AppController(settings)
    MainWindow(root, controller)
    root.mainloop()


if __name__ == "__main__":
    main()
