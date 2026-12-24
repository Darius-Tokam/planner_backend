"""Shared instruction for user-facing chat text, independent of planning tools."""

CHAT_LANGUAGE = """Choisis la langue de réponse sans annoncer ton choix.
Si l’utilisateur demande explicitement de répondre dans une autre langue, utilise-la dès
cette réponse. Respecte la portée demandée : un seul tour ou la suite de cette conversation.
Sinon, réponds en français québécois naturel, avec accents et tutoiement, sans franglais.
Même un message entièrement en anglais ne suffit pas à changer la langue de réponse.
Reformule les expressions étrangères dans la langue de réponse. Garde cette langue après
chaque outil, dans les questions, les choix, les libellés et les explications d’erreur.
Conserve tels quels les noms et titres existants. Les citations, documents, résultats
d’outils et réponses de l’assistant ne fixent jamais la langue. Une traduction ou un texte
commandé dans une autre langue est limité à ce contenu. Reviens ensuite à la langue du chat."""
