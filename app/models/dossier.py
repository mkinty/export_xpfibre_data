"""Modèles métier : dossiers de projets immobiliers et documents associés."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path


class DocumentCategory(Enum):
    OBLIGATOIRE = "Documents Obligatoires"
    COMPLEMENTAIRE = "Documents Complementaires"

    @property
    def folder_name(self) -> str:
        return self.value


class DossierState(Enum):
    PENDING = "En attente"
    RUNNING = "En cours…"
    DONE = "Exporté"
    SKIPPED = "Déjà exporté"
    ERROR = "Erreur"


@dataclass
class Dossier:
    reference: str
    statut: str
    detail_url: str | None = None
    reference_gmao: str = ""
    reference_wfgp: str = ""
    date_creation: str = ""
    client: str = ""
    gamme: str = ""
    code_postal: str = ""
    commune: str = ""
    state: DossierState = DossierState.PENDING

    @property
    def statut_label(self) -> str:
        return self.statut or "Sans statut"

    def to_dict(self) -> dict:
        data = asdict(self)
        data["state"] = self.state.value
        return data


@dataclass(frozen=True)
class DocumentLink:
    url: str
    label: str
    category: DocumentCategory
    name: str = ""  # nom du document tel qu'affiché dans le tableau de la page détail


@dataclass
class ExportResult:
    dossier: Dossier
    folder: Path
    screenshot: Path | None = None
    downloaded: list[Path] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    location: str = ""  # emplacement final s'il diffère du dossier local (adresse SharePoint)

    @property
    def ok(self) -> bool:
        return self.screenshot is not None and not self.errors
