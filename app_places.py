"""The PLUK apps' places, for "where is…?" (the idea comes from Taby: ask where a setting is, and be shown it).

When the user asks where something is in PLUK, or how to turn a feature on, the turn gets the list of the apps' places as
context, each with its link ``pluk://open/<key>``. The agent answers with the link; in the phone app and the Cockpit a tap
on it opens that place and frames it on screen ("It's here"). The agent never touches the app: it only gives a link, which
the app checks against its own list. Nothing is given to other turns, so their prompts stay as they were.
"""

from __future__ import annotations

import re
from typing import Any, Optional

# key -> what is there (the same keys as the apps' catalogue, android core/Discover.kt).
PLACES = {
    "catalogue": "le catalogue « Ce que PLUK sait faire » (toutes les fonctions, de quoi les essayer)",
    "call": "le bouton rond pour parler à voix haute avec l'agent principal",
    "main_agent": "le choix de l'agent principal (Réglages › Voix)",
    "live": "les voix en direct : Gemini Live, GPT, Qwen, Grok, voix locale (Réglages › Voix)",
    "widgets": "les widgets de l'écran d'accueil et la tuile Parler à PLUK",
    "new_chat": "écrire à un agent dans une nouvelle conversation",
    "mini_app": "les mini-apps (appui long sur Envoyer, Demander une mini-app)",
    "explain": "les explications animées (appui long sur Envoyer, Demander une explication ; ou appui long sur une réponse, Dessine ça)",
    "forms": "les questions qu'un agent envoie en formulaire : une carte dans sa conversation, une pastille dans la liste, réponse quand on veut",
    "send_later": "envoyer un message plus tard (appui long sur Envoyer)",
    "search": "chercher une conversation ou un mot dans les messages (la loupe des Sessions)",
    "incognito": "le chat incognito (appui long sur + dans Sessions)",
    "groups": "les groupes de bots (le + des Bots)",
    "share": "partager vers PLUK depuis une autre app",
    "telegram": "l'onglet Telegram",
    "brief": "le Brief, la journée en cartes",
    "pulse": "Pulse, les cartes de ce qui mérite l'attention",
    "tasks": "le tableau des tâches (Kanban)",
    "work": "le travail délégué par le Bot Chat",
    "schedule": "les tâches planifiées",
    "goal": "le travail continu d'une conversation : objectif ou répétition",
    "approve": "les notifications : répondre depuis la notification, ce qu'elles montrent (Réglages › Notifications)",
    "watch": "la montre et sa mise à jour (Réglages › Mises à jour)",
    "look": "l'apparence : thème, taille du texte, visages, fonds d'écran (Réglages › Apparence)",
    "lock": "verrouiller l'app avec l'empreinte, la cacher des apps récentes",
    "devices": "configurer un autre appareil ou associer l'ordinateur par QR code (Réglages › Connexion)",
}

# A question about the app itself: where something is, how to turn it on, which setting.
_ASKS = re.compile(
    r"\b(o[uù] (est|sont|se trouve|trouver|je (trouve|r[eéè]gle|change|active))|comment (j'?|est-ce que j'?|on )?(active|activer|r[eéè]gle|r[eéè]gler|change|changer|trouve|ouvr)"
    r"|quel r[eéè]glage|dans (les|quels?) r[eéè]glages?|where (is|are|do i|can i)|how (do|can) i (turn|enable|change|set|find|open)|which setting)",
    re.IGNORECASE,
)
_APP = re.compile(r"\b(pluk|l'?app|l'?appli|application|cockpit|r[eéè]glages?|settings?|t[eé]l[eé]phone|phone|montre|watch|th[eè]me|notification|widget|tuile|voix|voice|pulse|brief|kanban|mini-?app|incognito|telegram)s?\b", re.IGNORECASE)

MAX_TEXT = 2000


def asks_where(text: Any) -> bool:
    """Whether this message asks where something is in the PLUK apps, or how to turn it on."""
    if not isinstance(text, str) or not text.strip():
        return False
    head = text[:MAX_TEXT]
    return bool(_ASKS.search(head) and _APP.search(head))


def note() -> str:
    lines = "\n".join(f"- pluk://open/{key} : {what}" for key, what in PLACES.items())
    return ("(L'utilisateur demande où se trouve quelque chose dans les apps PLUK, ou comment l'activer. Réponds en une ou "
            "deux phrases et donne le lien Markdown de l'endroit, par exemple [Ouvrir l'apparence](pluk://open/look) : dans "
            "l'app, toucher le lien ouvre cet endroit et le montre à l'écran. N'utilise que ces liens :\n" + lines + ")")


def context_for(text: Any) -> Optional[str]:
    return note() if asks_where(text) else None
