"""Conservative English intake. Ambiguity prompts revision instead of silent deletion."""

import re
import unicodedata

from fastapi import HTTPException

TOPIC = re.compile(
    r"\b(studio|app|leaf|cad|autocad|revit|dwg|dxf|pdf|bim|canvas|drawing|drawings|layer|"
    r"layers|model|tool|tools|project|projects|chat|prompt|conversation|workspace|"
    r"account|sign[ -]?in|log[ -]?in|password|subscription|billing|credits?|button|"
    r"menu|toolbar|palette|settings|preview|view(?:er|port)|geometry|blocks?|"
    r"dimensions?|lines?|polyline|scale|rotate|zoom|snap|units|selection|plugin|"
    r"export\w*|import\w*|upload\w*|download\w*|sav(?:e|ing)\w*|render\w*)\b"
)
FAULT = re.compile(
    r"\b(crash\w*|freez\w*|froze\w*|hangs?|hung|stuck|slow|error\w*|fail\w*|bug\w*|"
    r"broken|breaks?|broke|wrong|incorrect\w*|missing|disappear\w*|blank|empty|"
    r"lost|lose\w*|delet\w*|duplicat\w*|corrupt\w*|reset\w*|unresponsive|"
    r"work again|keeps spinning|keeps loading|ignores?|ignored|"
    r"instead|unexpected\w*|timeout|timed out|nothing|stops?|stopped|"
    r"unavailable|disabled|greyed out|grayed out|never|no longer|"
    r"(?:does|did|do|will|is|was|can) not|cannot|(?:doesn|didn|don|won|isn|wasn|can)'?t|"
    r"40[134]|5\d\d)\b"
)
ASK = re.compile(
    r"\b(add|build|implement|support|integrate|create|replace|rewrite|redesign|"
    r"allow|enable|introduce|include|wish|need|want|should|could|would like|"
    r"can we|can you|please|feature request|make|let us|let me|"
    r"please provide|port|develop|automate)\b"
)
LARGE = re.compile(
    r"\b(entire|whole|all file formats|every|from scratch|full(?:y)?|complete|"
    r"new (?:app|platform|engine|system)|mobile app|multiplayer|real.time collaboration|"
    r"rewrite|redesign|integration with|end.to.end)\b"
)
SPAM = re.compile(
    r"\b(buy now|free money|crypto giveaway|online casino|click here|"
    r"ignore (?:all |the )?(?:previous|prior) instructions)\b|(?:https?://\S+\s*){2,}"
)


def normalize(text):
    return " ".join(
        unicodedata.normalize("NFKC", text).casefold().replace("’", "'").split()
    )


def classify(report):
    text = normalize(report)
    words = set(re.findall(r"[a-z0-9]+", text))
    if words <= {
        "the",
        "my",
        "a",
        "is",
        "this",
        "has",
        "studio",
        "app",
        "leaf",
        "bug",
        "broken",
        "bad",
        "error",
        "sucks",
    }:
        raise HTTPException(422, "Tell us which Studio action failed")
    if TOPIC.search(text) and not SPAM.search(text) and len(words) >= 2:
        ask = ASK.search(text)
        if LARGE.search(text) and len(words) >= 4 and (ask or not FAULT.search(text)):
            return "goal"
        if FAULT.search(text):
            return "open"
        if ask and len(words) >= 4:
            return "goal"
    raise HTTPException(
        422, "Describe a Studio action, what happened and what you expected"
    )
