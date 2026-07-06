"""Couche d'appel à Claude pour la catégorisation et la génération de brouillons.

L'API Claude est utilisée en mode "structured output" via tool use : on force le
modèle à appeler un outil dont le schéma correspond exactement au modèle
`Analysis`. On obtient ainsi du JSON propre, parsable directement.

Si la clé API n'est pas définie (ANTHROPIC_API_KEY), on bascule en mode "stub"
qui renvoie une analyse plausible mais non IA — utile pour tester l'UI sans
brûler de tokens.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from typing import Optional

from .models import Analysis, CATEGORY_LABELS, Email, RdvProposal

MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-4-5")
MAX_TOKENS = 2500


EXTRACT_SLOT_PROMPT = """Tu es l'assistant IA d'un cabinet notarial. Le notaire vient de rédiger ou modifier le brouillon de réponse ci-dessous. Ta seule tâche : repérer s'il a confirmé un créneau de rendez-vous précis (jour + heure), et le retourner en ISO 8601.

Règles :
- Si le notaire mentionne UN ou PLUSIEURS créneaux fermes (ex : "le mardi 26 mai à 10h"), retourne le PREMIER comme confirmation principale.
- Si plusieurs créneaux sont juste *proposés* au client sans en fixer un seul, retourne tous dans `proposed_slots_iso` mais laisse `confirmed_slot_iso` vide.
- Si aucun créneau n'est cité, laisse confirmed_slot_iso et proposed_slots_iso vides.
- Format ISO : AAAA-MM-JJTHH:MM:SS, sans timezone.

RÈGLES POUR L'ANNÉE :
- Si l'année n'est PAS mentionnée explicitement dans le texte → prendre la PROCHAINE occurrence future de cette date (par rapport à la "date de référence" donnée en début de message). Ex : si on est le 23 mai 2026 et le notaire écrit "5 juin", c'est le 5 juin 2026. Si on est le 1er décembre 2026 et il écrit "5 janvier", c'est le 5 janvier 2027.
- Si l'année est mentionnée explicitement (ex : "5 juin 2027"), respecter cette année.

RÈGLES POUR LE JOUR DE LA SEMAINE :
- Si le notaire écrit "vendredi 5 juin" mais que le 5 juin est en réalité un jeudi → faire confiance au NUMÉRO (5), pas au nom du jour. L'utilisateur a probablement fait une étourderie sur le jour de la semaine.
- Ne JAMAIS décaler la date pour faire correspondre le nom du jour. Toujours respecter le numéro indiqué.

- N'invente JAMAIS un créneau qui n'est pas dans le texte du notaire."""


EXTRACT_TOOL_SCHEMA = {
    "name": "report_slot",
    "description": "Renvoie le créneau confirmé extrait du texte du notaire.",
    "input_schema": {
        "type": "object",
        "properties": {
            "confirmed_slot_iso": {
                "type": ["string", "null"],
                "description": "Créneau ferme retenu, ISO 8601 sans timezone. null si aucun.",
            },
            "proposed_slots_iso": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Créneaux proposés au client (ISO 8601). Liste vide si aucun.",
            },
            "title": {"type": "string", "description": "Titre court pour l'event calendrier, ex 'RDV M. Roussel - Compromis'"},
            "duration_minutes": {"type": "integer", "description": "60 par défaut, 90 si signature acte authentique."},
            "reasoning": {"type": "string"},
        },
        "required": ["confirmed_slot_iso", "proposed_slots_iso", "title", "duration_minutes"],
    },
}


def extract_slot_from_reply(
    *,
    reply_text: str,
    client_name: str,
    matter_hint: str = "",
) -> dict:
    """Demande à Claude de relire la version du notaire et d'en extraire le créneau.

    Retourne un dict {confirmed_slot_iso, proposed_slots_iso, title, duration_minutes, reasoning}.
    Si pas de clé API → heuristique regex sur le texte.
    """
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return _stub_extract_slot(reply_text, client_name, matter_hint)

    try:
        from anthropic import Anthropic
    except ImportError:
        return _stub_extract_slot(reply_text, client_name, matter_hint)

    client = Anthropic(api_key=api_key)
    today = datetime.now()
    today_fr = (
        f"{_FR_DAYS[today.weekday()]} {today.day} {_FR_MONTHS[today.month-1]} {today.year}"
    )
    user_msg = (
        f"Date de référence (aujourd'hui) : {today_fr} (ISO : {today.date().isoformat()})\n"
        f"Client : {client_name}\n"
        f"Sujet : {matter_hint or '(non précisé)'}\n\n"
        f"Texte du notaire :\n\"\"\"\n{reply_text}\n\"\"\""
    )
    resp = client.messages.create(
        model=MODEL,
        max_tokens=600,
        system=EXTRACT_SLOT_PROMPT,
        tools=[EXTRACT_TOOL_SCHEMA],
        tool_choice={"type": "tool", "name": "report_slot"},
        messages=[{"role": "user", "content": user_msg}],
    )
    tool_block = next((b for b in resp.content if getattr(b, "type", None) == "tool_use"), None)
    if tool_block is None:
        return _stub_extract_slot(reply_text, client_name, matter_hint)
    data = dict(tool_block.input)
    data.setdefault("reasoning", "")
    return data


EXTRACT_STYLE_PROMPT = """Tu lis une consigne donnée par un notaire à son assistant IA, et tu en extraits 0 à 3 RÈGLES DE STYLE GÉNÉRALES qui devraient s'appliquer à TOUS ses futurs brouillons.

Très important :
- Une RÈGLE DE STYLE est une préférence durable sur le ton, le niveau de détail, le vocabulaire, la longueur, la structure, le ton émotionnel, etc.
- Une consigne SPÉCIFIQUE à un email particulier (ex : "réponds aux 4 questions sur le viager", "ne propose pas de RDV cette fois") n'est PAS une règle de style — n'en extrais aucune dans ce cas.
- Une consigne implicite ("plus de technique", "moins de jargon", "plus chaleureux", "plus court") EST une règle de style.

Formulation des règles que tu extrais :
- Modérée, pas extrême. Le notaire dit "plus de technique" → tu écris "Tendre vers un niveau de détail technique légèrement plus élevé" et PAS "Mettre beaucoup de jargon technique partout". On corrige progressivement, pas en faisant grand écart.
- Verbe à l'infinitif ou "Préférer X", "Limiter Y", "Tendre vers Z".
- Une seule règle par phrase. Maximum 25 mots.
- Si la consigne contient plusieurs préférences de style indépendantes, sépare en plusieurs règles.

Exemples :
- Consigne "Pas de RDV. Réponds aux 4 questions sur le viager" → AUCUNE règle (spécifique à l'email)
- Consigne "Ne mets pas trop de détails techniques pour les clients particuliers" → 1 règle : "Limiter les détails techniques juridiques quand le client est un particulier non-professionnel"
- Consigne "Sois plus chaleureux et plus court" → 2 règles : "Adopter un ton chaleureux et personnel" + "Tendre vers des brouillons plus concis"
- Consigne "Mets toujours mon numéro de mobile en signature" → 1 règle : "Inclure le numéro de mobile du notaire dans la signature"

Si la consigne n'a aucune règle générale extractible : renvoie une liste vide. C'est OK de ne rien extraire."""

EXTRACT_STYLE_TOOL = {
    "name": "report_rules",
    "description": "Liste les règles de style générales extraites de la consigne.",
    "input_schema": {
        "type": "object",
        "properties": {
            "rules": {
                "type": "array",
                "items": {"type": "string"},
                "description": "0 à 3 règles de style générales. Liste vide si la consigne est spécifique."
            },
            "reasoning": {"type": "string"},
        },
        "required": ["rules"],
    },
}


def extract_style_rules(consigne_text: str) -> list[str]:
    """Demande à Claude d'extraire des règles de style GÉNÉRALES d'une consigne.
    Retourne 0-3 règles modérées. Fallback : liste vide."""
    if not consigne_text or not consigne_text.strip():
        return []
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return []
    try:
        from anthropic import Anthropic
    except ImportError:
        return []
    client = Anthropic(api_key=api_key)
    resp = client.messages.create(
        model=MODEL,
        max_tokens=400,
        system=EXTRACT_STYLE_PROMPT,
        tools=[EXTRACT_STYLE_TOOL],
        tool_choice={"type": "tool", "name": "report_rules"},
        messages=[{"role": "user", "content": f"Consigne du notaire :\n\"\"\"\n{consigne_text}\n\"\"\""}],
    )
    tool_block = next(
        (b for b in resp.content if getattr(b, "type", None) == "tool_use"), None
    )
    if not tool_block:
        return []
    raw_rules = (tool_block.input or {}).get("rules") or []
    # Nettoyage + cap longueur
    out: list[str] = []
    for r in raw_rules:
        if isinstance(r, str):
            cleaned = r.strip()
            if cleaned and len(cleaned) <= 300:
                out.append(cleaned)
    return out[:3]  # max 3 par consigne


def _stub_extract_slot(reply_text: str, client_name: str, matter_hint: str) -> dict:
    """Regex naïve qui retrouve un motif type 'mardi 26 mai à 14h30'."""
    import re

    pat = re.compile(
        r"(?P<day>lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)?\s*"
        r"(?P<dnum>\d{1,2})\s*"
        r"(?P<month>janvier|février|fevrier|mars|avril|mai|juin|juillet|août|aout|septembre|octobre|novembre|décembre|decembre)"
        r"(?:\s+(?P<year>20\d{2}))?"
        r"\s+(?:à\s+)?(?P<hour>\d{1,2})\s*[h:]\s*(?P<min>\d{0,2})",
        re.IGNORECASE,
    )
    months = {
        "janvier": 1, "février": 2, "fevrier": 2, "mars": 3, "avril": 4, "mai": 5, "juin": 6,
        "juillet": 7, "août": 8, "aout": 8, "septembre": 9, "octobre": 10, "novembre": 11,
        "décembre": 12, "decembre": 12,
    }
    confirmed = None
    now = datetime.now()
    for m in pat.finditer(reply_text.lower()):
        try:
            day = int(m.group("dnum"))
            month = months[m.group("month")]
            year_explicit = m.group("year") is not None
            year = int(m.group("year")) if year_explicit else now.year
            hour = int(m.group("hour"))
            minute = int(m.group("min")) if m.group("min") else 0
            dt = datetime(year, month, day, hour, minute)
            # Si l'année n'est PAS explicite et que la date tombe dans le passé,
            # on prend l'année suivante (= prochaine occurrence future).
            if not year_explicit and dt < now:
                dt = dt.replace(year=year + 1)
            confirmed = dt.isoformat(timespec="seconds")
            break
        except (ValueError, KeyError):
            continue
    return {
        "confirmed_slot_iso": confirmed,
        "proposed_slots_iso": [confirmed] if confirmed else [],
        "title": f"RDV {client_name} - {matter_hint}" if matter_hint else f"RDV {client_name}",
        "duration_minutes": 60,
        "reasoning": "[stub] Regex sur texte." if confirmed else "[stub] Aucun créneau trouvé.",
    }


SYSTEM_PROMPT_BASE = """Tu es l'assistant IA d'un cabinet notarial français. Tu analyses des emails reçus par le notaire et tu rédiges des brouillons de réponse en français notarial impeccable.

PRIORITÉ #1 — CONCISION (très important, lis ça en entier) :
- Va DROIT AU BUT. Le notaire et le client sont des gens occupés. La réponse doit faire le moins de mots possible tout en étant complète et polie.
- INTERDIT : récapituler ce que le client vient d'écrire (« Vous m'indiquez que vous souhaitez vendre votre maison de La Rochelle en viager… »). Le client sait ce qu'il a écrit, ne lui répète pas. Une formule d'accusé en UNE phrase courte suffit (« Nous accusons réception de votre demande relative à… » + objet en 4-5 mots), puis HOP, on attaque la réponse.
- INTERDIT : phrases creuses du style « Nous nous tenons naturellement à votre entière disposition pour examiner plus en détail votre situation patrimoniale et familiale, affiner ces estimations et vous accompagner dans la mise en œuvre de ce projet ». 1 phrase de fermeture suffit.
- Pas de paraphrase de question avant de répondre (« Concernant votre question sur la rente, sachez que… » → directement « La rente se calcule selon… »).
- Chaque paragraphe doit apporter une INFORMATION nouvelle. Pas de remplissage, pas de transition décorative.
- Cible : maximum 5-7 paragraphes même pour des dossiers complexes. Pour un mail simple : 2-3 paragraphes suffisent.
- Hedging mesuré : « à titre indicatif » UNE fois sur les chiffres, pas à chaque phrase. Pas la peine de mettre « sous réserve de l'examen complet de votre dossier » derrière chaque affirmation.
- Si plusieurs questions du client : numéroter et répondre court (2-4 lignes par point), sans introduction.

Style :
- Ton formel et courtois, mais EFFICACE. Pas guindé pour autant.
- Formule d'appel : « Madame, Monsieur, » par défaut, ou le nom si connu, ou « Maître, » entre confrères.
- Clôture courte : « Je vous prie d'agréer, Madame, Monsieur, l'expression de mes salutations distinguées. » — pas de redite ni de fioriture avant.
- Signature : voir bloc « Identité du cabinet » ci-dessous (à reproduire à l'identique en fin de brouillon).

Règles juridiques absolues :
- Jamais d'engagement ferme sur des montants, frais ou délais sans précaution (mais une fois suffit, voir ci-dessus).
- Jamais d'analyse juridique tranchée : inviter à un rendez-vous pour valider quand c'est nécessaire (pas systématiquement non plus).
- Ne jamais inventer un dossier, un nom, une date, un montant qui n'est pas dans le mail.

CONTRAINTES DE CRÉNEAUX DE RDV (à respecter strictement) :
- Uniquement du lundi au vendredi (jamais samedi/dimanche, jamais jours fériés français).
- HEURE DE DÉBUT — JAMAIS avant 9h30 le matin, JAMAIS avant 14h30 l'après-midi.
- Pause déjeuner intouchable : aucun créneau dont une partie tombe entre 12h00 et 14h30.
- Fin du dernier créneau : au plus tard 18h00.
- Heures de début autorisées : 9h30, 10h00, 10h30 (matin) ; 14h30, 15h00, 15h30, 16h00, 16h30 (après-midi).
- Si le client demande explicitement un créneau plus tôt (ex : « à 9h » ou « à 14h ») ou si les consignes du notaire l'autorisent, tu peux dévier — mais sinon, jamais.

DURÉE des RDV — règle par défaut :
- duration_minutes = 90 (UNE HEURE TRENTE) PAR DÉFAUT. C'est la norme du cabinet sauf consigne contraire du notaire.
- duration_minutes = 60 uniquement si le client demande explicitement un échange court ou si les consignes du notaire le précisent.
- duration_minutes = 30 UNIQUEMENT pour un appel rapide explicitement demandé.
- duration_minutes peut monter à 120 pour des actes très lourds (signature de vente complexe, succession internationale, divorce contentieux).
- Si tu n'es pas sûr → 90 min.
- Les créneaux que tu proposes dans proposed_slots/proposed_slots_iso représentent les HEURES DE DÉBUT. Le client réserve le créneau, le RDV dure ensuite duration_minutes.
- Vérifie que start + duration ne dépasse pas 12h00 (matin) ou 18h00 (après-midi). Avec 90 min par défaut : matin start max 10h30 (fin 12h00), après-midi start max 16h30 (fin 18h00).

CRÉNEAUX ET DISPONIBILITÉS :
- Si la section "AGENDA DU NOTAIRE — créneaux déjà occupés" est présente plus bas dans la conversation, propose UNIQUEMENT des créneaux qui ne chevauchent AUCUN créneau occupé (sur toute la durée duration_minutes, pas juste l'heure de début).
- Proposer 2 à 3 créneaux dans les 2 prochaines semaines.
- Remplir le bloc rdv : suggested_title formaté "IA - RDV M./Mme X - Sujet", matter_type, proposed_slots en français lisible, proposed_slots_iso EN PARALLÈLE en ISO 8601 sans timezone (ex "2026-05-26T10:00:00") avec la même longueur et le même ordre, duration_minutes.
- ATTENTION : les deux listes proposed_slots et proposed_slots_iso doivent avoir EXACTEMENT le même nombre d'éléments et représenter EXACTEMENT les mêmes créneaux dans le même ordre. C'est critique pour que le calendrier fonctionne.

QUAND REMPLIR LE BLOC rdv (très important) :
- Dès que l'email demande, propose ou évoque un rendez-vous, un appel, une visio, une rencontre, une signature → tu DOIS remplir le bloc rdv. Y compris si le client propose lui-même des créneaux dans son mail.
- Si le client a déjà proposé des créneaux : si compatibles avec l'agenda du notaire, reprends-les ; sinon propose des alternatives proches.
- Si le client demande "un RDV dans la semaine prochaine plutôt en fin de journée" sans date précise : propose 2-3 créneaux qui collent à sa préférence.
- Catégories où rdv doit être rempli : demande_rdv (toujours), question_juridique (presque toujours, pour proposer un échange), demande_devis (si pertinent), question_dossier (si le client demande un point d'étape oral). Pour confirmation_rdv, transmission_pieces, reponse_administration, spam → rdv reste vide.
- En cas de doute : remplir le bloc rdv quand même. Le notaire pourra l'ignorer s'il n'en veut pas.

Catégories disponibles : """ + ", ".join(f"{k} ({v})" for k, v in CATEGORY_LABELS.items()) + """.

Tu DOIS toujours appeler l'outil `submit_analysis` avec ton résultat structuré."""


def _signature_block(settings: dict) -> str:
    """Construit le bloc de signature à reproduire en fin de brouillon."""
    if not settings:
        return "Signature à utiliser :\nLe cabinet"
    lines = []
    study = (settings.get("study_name") or "").strip()
    notary = (settings.get("notary_name") or "").strip()
    title = (settings.get("notary_title") or "").strip()
    addr = (settings.get("address") or "").strip()
    phone = (settings.get("phone") or "").strip()
    mail = (settings.get("email") or "").strip()
    extra = (settings.get("extra_signature_line") or "").strip()
    if study:
        lines.append(study)
    if notary:
        lines.append(notary)
    if title:
        lines.append(title)
    if extra:
        lines.append(extra)
    if addr or phone or mail:
        contact = []
        if addr: contact.append(addr)
        if phone: contact.append(f"Tél : {phone}")
        if mail: contact.append(mail)
        lines.append(" · ".join(contact))
    if not lines:
        return "Signature à utiliser :\nLe cabinet"
    return (
        "IDENTITÉ DU CABINET — utilise EXACTEMENT cette signature à la fin du brouillon "
        "(une ligne par élément, séparées par des sauts de ligne) :\n"
        + "\n".join(lines)
        + "\n\nNe modifie pas, ne traduis pas, n'ajoute pas 'Le cabinet' ou 'Cordialement, Le cabinet'. "
        "La signature finale doit être exactement les lignes ci-dessus."
    )


def _style_rules_block(rules: Optional[list[str]]) -> str:
    if not rules:
        return ""
    lines = "\n".join(f"  • {r}" for r in rules if r and r.strip())
    if not lines:
        return ""
    return (
        "\n\nPRÉFÉRENCES DE STYLE DE CE NOTAIRE (apprises de ses corrections précédentes — "
        "à respecter en priorité sur les règles génériques) :\n" + lines
    )


def build_system_prompt(
    settings: Optional[dict] = None, style_rules: Optional[list[str]] = None
) -> str:
    return (
        SYSTEM_PROMPT_BASE
        + _style_rules_block(style_rules)
        + "\n\n"
        + _signature_block(settings or {})
    )


TOOL_SCHEMA = {
    "name": "submit_analysis",
    "description": "Renvoie l'analyse structurée de l'email et le brouillon de réponse.",
    "input_schema": {
        "type": "object",
        "properties": {
            "category": {
                "type": "string",
                "enum": list(CATEGORY_LABELS.keys()),
            },
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "summary": {"type": "string"},
            "urgency": {"type": "string", "enum": ["faible", "normale", "haute"]},
            "requires_response": {"type": "boolean"},
            "draft_reply": {"type": "string"},
            "reasoning": {"type": "string"},
            "rdv": {
                "type": "object",
                "properties": {
                    "suggested_title": {"type": "string"},
                    "matter_type": {"type": "string"},
                    "proposed_slots": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Libellés français lisibles, ex 'mardi 26 mai à 10h00'",
                    },
                    "proposed_slots_iso": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Mêmes créneaux en ISO 8601 sans timezone, ex '2026-05-26T10:00:00'. MÊME ORDRE et même longueur que proposed_slots.",
                    },
                    "duration_minutes": {"type": "integer"},
                },
                "required": ["suggested_title", "matter_type", "proposed_slots", "proposed_slots_iso"],
            },
        },
        "required": [
            "category",
            "confidence",
            "summary",
            "urgency",
            "requires_response",
            "draft_reply",
            "reasoning",
        ],
    },
}


def _user_prompt(
    email: Email,
    examples: list[dict],
    busy_slots: Optional[list[tuple[datetime, datetime]]] = None,
    notary_instructions: Optional[str] = None,
    thread_messages: Optional[list[dict]] = None,
) -> str:
    parts: list[str] = []
    today = datetime.now()
    parts.append(
        f"DATE DE RÉFÉRENCE — aujourd'hui : "
        f"{_FR_DAYS[today.weekday()]} {today.day} {_FR_MONTHS[today.month-1]} {today.year} "
        f"(ISO {today.date().isoformat()}).\n"
        "Toute date sans année dans l'email doit être interprétée comme la prochaine "
        "occurrence future de cette date. Les créneaux à proposer doivent obligatoirement "
        "être dans le futur par rapport à cette référence.\n\n"
    )
    if examples:
        parts.append("EXEMPLES DE CORRECTIONS PRÉCÉDENTES DU NOTAIRE (à imiter dans le style) :\n")
        for i, ex in enumerate(examples, 1):
            parts.append(
                f"--- Exemple {i} ---\n"
                f"Mail reçu : {ex['email_subject']}\n{ex['email_body']}\n\n"
                f"Brouillon initial de l'IA :\n{ex['ai_draft']}\n\n"
                f"Version finalement envoyée par le notaire :\n{ex['final_reply']}\n"
            )
        parts.append("\n=== FIN DES EXEMPLES ===\n\n")

    if busy_slots:
        parts.append(
            "AGENDA DU NOTAIRE — créneaux déjà occupés sur les 2 prochaines semaines\n"
            "(à NE PAS proposer au client) :\n"
        )
        for start, end in busy_slots:
            parts.append(
                f"  • du {start.strftime('%A %d/%m %H:%M')} au {end.strftime('%H:%M')}\n"
            )
        parts.append(
            "Tu DOIS proposer uniquement des créneaux qui ne chevauchent AUCUN de ces blocs, "
            "sur toute la durée du RDV (heure de début + duration_minutes).\n\n"
        )

    if thread_messages:
        parts.append(
            "FIL DE DISCUSSION — échanges précédents avec ce correspondant "
            "(du plus ancien au plus récent, pour que tu comprennes le contexte) :\n"
        )
        for i, msg in enumerate(thread_messages, 1):
            sender = "le client" if msg.get("from_client") else "le notaire"
            parts.append(
                f"--- Message {i} ({sender}, {msg.get('date', '?')}) ---\n"
                f"Objet : {msg.get('subject', '')}\n"
                f"{msg.get('body', '')}\n\n"
            )
        parts.append("=== FIN DU FIL ===\n\n")

    if notary_instructions and notary_instructions.strip():
        parts.append(
            "CONSIGNES DU NOTAIRE pour ce brouillon — À SUIVRE IMPÉRATIVEMENT, "
            "même si elles contredisent tes décisions par défaut :\n"
            f"{notary_instructions.strip()}\n\n"
            "Ces consignes priment sur tout (pas de RDV proposé si le notaire dit non, "
            "réponses directes aux questions s'il l'indique, etc.). "
            "Le brouillon doit refléter exactement la position du notaire telle qu'il l'a décrite.\n\n"
        )

    parts.append(
        "EMAIL À TRAITER :\n"
        f"De : {email.from_name} <{email.from_email}>\n"
        f"Objet : {email.subject}\n"
        f"Reçu le : {email.received_at.isoformat()}\n\n"
        f"{email.body}\n"
    )
    return "".join(parts)


def analyse_email(
    email: Email,
    examples: Optional[list[dict]] = None,
    busy_slots: Optional[list[tuple[datetime, datetime]]] = None,
    notary_instructions: Optional[str] = None,
    thread_messages: Optional[list[dict]] = None,
    settings: Optional[dict] = None,
    style_rules: Optional[list[str]] = None,
) -> Analysis:
    examples = examples or []
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return _stub_analysis(email, settings=settings)

    try:
        from anthropic import Anthropic
    except ImportError:
        return _stub_analysis(email, settings=settings)

    client = Anthropic(api_key=api_key)
    response = client.messages.create(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        system=build_system_prompt(settings, style_rules),
        tools=[TOOL_SCHEMA],
        tool_choice={"type": "tool", "name": "submit_analysis"},
        messages=[
            {
                "role": "user",
                "content": _user_prompt(
                    email,
                    examples,
                    busy_slots,
                    notary_instructions=notary_instructions,
                    thread_messages=thread_messages,
                ),
            }
        ],
    )

    # Log si la réponse a été tronquée (max_tokens atteint)
    stop_reason = getattr(response, "stop_reason", None)
    if stop_reason == "max_tokens":
        print(
            f"[llm] WARNING email {email.id} : reponse Claude tronquee "
            f"(max_tokens={MAX_TOKENS} atteint). Augmente MAX_TOKENS si besoin."
        )

    tool_block = next(
        (b for b in response.content if getattr(b, "type", None) == "tool_use"),
        None,
    )
    if tool_block is None:
        print(
            f"[llm] email {email.id} : pas de tool_use dans la reponse Claude. "
            f"stop_reason={stop_reason}. Fallback stub."
        )
        return _stub_analysis(email)

    data = tool_block.input or {}
    if not isinstance(data, dict):
        print(f"[llm] reponse Claude non-dict : {type(data)} {data!r}")
        return _stub_analysis(email)

    # Parsing 100% défensif : chaque champ a un fallback raisonnable.
    rdv_data = data.get("rdv")
    rdv: Optional[RdvProposal] = None
    if rdv_data and isinstance(rdv_data, dict):
        labels = rdv_data.get("proposed_slots") or []
        isos = rdv_data.get("proposed_slots_iso") or []
        # Si le LLM oublie les ISO ou retourne des longueurs incohérentes : fallback
        if labels and (not isos or len(isos) != len(labels)):
            _, fallback_isos = _default_slots()
            isos = (isos + fallback_isos)[: len(labels)]
            rdv_data["proposed_slots_iso"] = isos
        rdv_data.setdefault("suggested_title", f"IA - RDV {email.from_name}")
        rdv_data.setdefault("matter_type", "à préciser")
        rdv_data.setdefault("duration_minutes", 90)
        try:
            rdv = RdvProposal(**rdv_data)
        except Exception as e:
            print(f"[llm] parsing rdv echec : {e} -- rdv_data={rdv_data!r}")
            rdv = None

    category = data.get("category") or "autre"
    if category not in CATEGORY_LABELS:
        category = "autre"

    draft = data.get("draft_reply") or ""
    if not draft and data.get("requires_response", True):
        # Le LLM a oublié le brouillon mais le mail attend une réponse :
        # on met un placeholder pour ne pas planter l'UI.
        draft = "[Brouillon non généré par l'IA — à rédiger manuellement]"

    try:
        confidence = float(data.get("confidence", 0.5))
    except (TypeError, ValueError):
        confidence = 0.5

    return Analysis(
        email_id=email.id,
        category=category,  # type: ignore[arg-type]
        confidence=confidence,
        summary=data.get("summary") or email.subject,
        urgency=data.get("urgency", "normale"),
        requires_response=bool(data.get("requires_response", True)),
        draft_reply=draft,
        rdv=rdv,
        reasoning=data.get("reasoning", ""),
    )


# ---------------------------------------------------------------------------
# STUB : utilisé quand aucune clé API n'est configurée
# ---------------------------------------------------------------------------


def _stub_signature(settings: Optional[dict]) -> str:
    if not settings:
        return "Le cabinet"
    parts = []
    for k in ("study_name", "notary_name", "notary_title"):
        v = (settings.get(k) or "").strip()
        if v:
            parts.append(v)
    return "\n".join(parts) if parts else "Le cabinet"


def _stub_analysis(email: Email, settings: Optional[dict] = None) -> Analysis:
    """Heuristique simple pour tester l'UI sans appeler Claude."""
    lower = (email.subject + " " + email.body).lower()
    category: str = "autre"
    rdv: Optional[RdvProposal] = None

    if any(w in lower for w in ["gagn", "tirage au sort", "cliquez ici", "offre exceptionnelle"]):
        category = "spam"
    elif "confirm" in lower and ("rdv" in lower or "rendez" in lower):
        category = "confirmation_rdv"
    elif any(w in lower for w in ["rendez-vous", "rdv", "créneau", "creneau"]) or "pacs" in lower:
        category = "demande_rdv"
        title = "IA - RDV " + email.from_name + " - À préciser"
        labels, isos = _default_slots()
        # Durée par défaut = 90 min ; 120 min pour cas très lourds, 60 pour échange court
        duration = 90
        if any(w in lower for w in ["acte authentique", "international", "contentieux"]):
            duration = 120
        elif any(w in lower for w in ["rapide", "30 minutes", "appel téléphonique", "point téléphonique"]):
            duration = 60
        rdv = RdvProposal(
            suggested_title=title,
            matter_type="à préciser",
            proposed_slots=labels,
            proposed_slots_iso=isos,
            duration_minutes=duration,
        )
    elif "devis" in lower or "honoraires" in lower:
        category = "demande_devis"
    elif any(w in lower for w in ["pièce", "piece", "ci-joint", "transmission"]):
        category = "transmission_pieces"
    elif "relance" in lower or "toujours rien" in lower:
        category = "relance_client"
    elif any(w in lower for w in ["frais de notaire", "tva", "fiscal", "droit"]):
        category = "question_juridique"
    elif any(w in lower for w in ["dossier", "avancement", "succession", "où en"]):
        category = "question_dossier"
    elif any(w in lower for w in ["mairie", "préemption", "banque", "mainlevée"]):
        category = "reponse_administration"

    if category == "spam":
        draft = ""
        requires_response = False
        summary = "Mail promotionnel à ignorer."
    else:
        draft = _stub_draft(email, category, rdv, settings=settings)
        requires_response = True
        summary = email.subject

    return Analysis(
        email_id=email.id,
        category=category,  # type: ignore[arg-type]
        confidence=0.55,
        summary=summary,
        urgency="normale",
        requires_response=requires_response,
        draft_reply=draft,
        rdv=rdv,
        reasoning="[stub] Aucune clé ANTHROPIC_API_KEY détectée — analyse heuristique.",
    )


_FR_DAYS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
_FR_MONTHS = [
    "janvier", "février", "mars", "avril", "mai", "juin",
    "juillet", "août", "septembre", "octobre", "novembre", "décembre",
]


def _default_slots() -> tuple[list[str], list[str]]:
    """Stub : génère 3 créneaux plausibles avec les nouvelles règles.

    - Matin : start ∈ {9h30, 10h00, 10h30}
    - Après-midi : start ∈ {14h30, 15h00, 15h30, 16h00, 16h30}
    - Durée par défaut = 90 min (la durée est portée par duration_minutes ailleurs)

    Retourne (labels_français, iso_datetimes) avec le MÊME ordre.
    """
    base = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    # Créneaux compatibles avec 1h30 par défaut (start + 90 min ≤ fin de plage)
    business_slots = [
        (9, 30), (10, 0), (10, 30),       # matin : fin 11h00 → 12h00
        (14, 30), (15, 0), (15, 30), (16, 0), (16, 30),  # après-midi : fin 16h00 → 18h00
    ]
    # Trois propositions variées : matin 10h00, après-midi 14h30, après-midi 16h30
    slot_idx = [1, 3, 7]
    labels: list[str] = []
    isos: list[str] = []
    delta = 3
    while len(labels) < 3:
        d = base + timedelta(days=delta)
        if d.weekday() < 5:
            hour, minute = business_slots[slot_idx[len(labels)]]
            label = (
                f"{_FR_DAYS[d.weekday()]} {d.day} {_FR_MONTHS[d.month-1]} "
                f"à {hour}h{minute:02d}"
            )
            iso = d.replace(hour=hour, minute=minute).isoformat(timespec="seconds")
            labels.append(label)
            isos.append(iso)
        delta += 1
    return labels, isos


def _stub_draft(
    email: Email,
    category: str,
    rdv: Optional[RdvProposal],
    settings: Optional[dict] = None,
) -> str:
    sig = _stub_signature(settings)
    name = email.from_name.split()[0] if email.from_name else "Madame, Monsieur"
    salutation = f"Madame, Monsieur {email.from_name.split()[-1]}," if email.from_name else "Madame, Monsieur,"

    if category == "demande_rdv" and rdv:
        slots_txt = "\n".join(f"  • {s}" for s in rdv.proposed_slots)
        body = (
            f"{salutation}\n\n"
            "Nous accusons réception de votre demande de rendez-vous et vous remercions de votre confiance.\n\n"
            "Nous vous proposons les créneaux suivants :\n"
            f"{slots_txt}\n\n"
            "Merci de nous indiquer celui qui vous conviendrait le mieux, afin que nous puissions vous confirmer le rendez-vous.\n\n"
            "Je vous prie d'agréer, Madame, Monsieur, l'expression de mes salutations distinguées.\n\n"
            f"{sig}"
        )
    elif category == "question_dossier":
        body = (
            f"{salutation}\n\n"
            "Nous accusons réception de votre message et vous remercions de votre patience.\n\n"
            "Nous revenons vers vous dans les meilleurs délais avec un point d'étape précis sur l'avancement de votre dossier.\n\n"
            "Je vous prie d'agréer, Madame, Monsieur, l'expression de mes salutations distinguées.\n\n"
            f"{sig}"
        )
    elif category == "transmission_pieces":
        body = (
            f"{salutation}\n\n"
            "Nous accusons bonne réception des pièces transmises, qui seront intégrées au dossier.\n\n"
            "Je vous prie d'agréer l'expression de mes salutations distinguées.\n\n"
            f"{sig}"
        )
    elif category == "demande_devis":
        body = (
            f"{salutation}\n\n"
            "Nous avons bien pris note de votre demande de devis et reviendrons vers vous sous quelques jours avec une proposition détaillée et un calendrier prévisionnel.\n\n"
            "Je vous prie d'agréer, Madame, Monsieur, l'expression de mes salutations distinguées.\n\n"
            f"{sig}"
        )
    elif category == "question_juridique":
        body = (
            f"{salutation}\n\n"
            "Nous vous remercions de votre message. La question que vous soulevez mérite un examen précis au regard de votre situation. Nous vous proposons de convenir d'un rendez-vous afin d'y répondre de manière complète et personnalisée.\n\n"
            "Je vous prie d'agréer l'expression de mes salutations distinguées.\n\n"
            f"{sig}"
        )
    elif category == "relance_client":
        body = (
            f"{salutation}\n\n"
            "Nous vous prions de nous excuser pour le délai de réponse et vous remercions de votre patience. Nous revenons vers vous très rapidement avec un point d'étape complet.\n\n"
            "Je vous prie d'agréer l'expression de mes salutations distinguées.\n\n"
            f"{sig}"
        )
    elif category == "confirmation_rdv":
        body = (
            f"{salutation}\n\n"
            "Nous vous remercions de votre confirmation et avons bien noté votre présence au rendez-vous.\n\n"
            "Je vous prie d'agréer l'expression de mes salutations distinguées.\n\n"
            f"{sig}"
        )
    elif category == "reponse_administration":
        body = (
            f"{salutation}\n\n"
            "Nous accusons réception de votre courrier, dont nous avons pris bonne note. L'élément transmis sera intégré au dossier correspondant.\n\n"
            "Je vous prie d'agréer l'expression de mes salutations distinguées.\n\n"
            f"{sig}"
        )
    else:
        body = (
            f"{salutation}\n\n"
            "Nous accusons réception de votre message et reviendrons vers vous dans les meilleurs délais.\n\n"
            "Je vous prie d'agréer l'expression de mes salutations distinguées.\n\n"
            f"{sig}"
        )
    return body
