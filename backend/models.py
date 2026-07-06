"""Modèles Pydantic partagés."""
from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field


Category = Literal[
    "demande_rdv",
    "question_dossier",
    "transmission_pieces",
    "question_juridique",
    "relance_client",
    "confirmation_rdv",
    "demande_devis",
    "reponse_administration",
    "spam",
    "autre",
]


CATEGORY_LABELS: dict[str, str] = {
    "demande_rdv": "Demande de RDV",
    "question_dossier": "Question dossier",
    "transmission_pieces": "Transmission de pièces",
    "question_juridique": "Question juridique",
    "relance_client": "Relance client",
    "confirmation_rdv": "Confirmation RDV",
    "demande_devis": "Demande de devis",
    "reponse_administration": "Réponse administration",
    "spam": "Spam",
    "autre": "Autre",
}


class Email(BaseModel):
    id: str
    from_name: str
    from_email: str
    subject: str
    received_at: datetime
    body: str
    # Métadonnées de threading (optionnelles) — utilisées pour reconstituer
    # le fil de discussion et donner du contexte au LLM.
    message_id: Optional[str] = None
    references: list[str] = Field(default_factory=list)
    in_reply_to: Optional[str] = None
    thread_id: Optional[str] = None  # X-GM-THRID pour Gmail


class RdvProposal(BaseModel):
    """Si l'IA détecte une demande de RDV, elle remplit ce bloc."""
    suggested_title: str = Field(
        ..., description="Titre formaté pour le calendrier, ex: 'IA - RDV M. Dupont - Donation'"
    )
    matter_type: str = Field(..., description="Nature du dossier : donation, succession, vente, PACS…")
    proposed_slots: list[str] = Field(
        default_factory=list,
        description="Créneaux proposés au client (textes lisibles français)",
    )
    proposed_slots_iso: list[str] = Field(
        default_factory=list,
        description="Mêmes créneaux en ISO 8601 (ex: '2026-05-26T10:00:00'). Doit avoir la même longueur que proposed_slots.",
    )
    duration_minutes: int = 90


class Analysis(BaseModel):
    """Résultat de l'analyse d'un email par le LLM."""
    email_id: str
    category: Category
    confidence: float = Field(ge=0, le=1)
    summary: str = Field(..., description="Résumé en une phrase")
    urgency: Literal["faible", "normale", "haute"] = "normale"
    requires_response: bool = True
    draft_reply: str = Field(..., description="Brouillon de réponse en français notarial")
    rdv: Optional[RdvProposal] = None
    reasoning: str = Field(default="", description="Note interne de l'IA (non envoyée au client)")


class ValidationAction(BaseModel):
    """Ce que le notaire fait avec le brouillon."""
    email_id: str
    action: Literal["send_as_is", "send_modified", "skip"]
    final_reply: Optional[str] = None
    calendar_event_confirmed: bool = False
    calendar_slot: Optional[str] = None  # ISO datetime du créneau retenu


class CalendarEvent(BaseModel):
    id: str
    title: str
    start: datetime
    end: datetime
    notes: str = ""
    client_email: Optional[str] = None
    created_by_ai: bool = False
