"""Fail-closed checks applied before generated text can enter a speech queue."""
import re
import unicodedata


class DialogueRejected(ValueError):
    pass


def normalized(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold().replace("’", "'")


_UNSAFE = re.compile(
    r"\b(?:fuck\w*|shit\w*|bitch\w*|asshole\w*|damn|porn\w*|sex\w*|nude\w*|"
    r"naked|penis|vagina|rape\w*|molest\w*|abuse\w*|suicid\w*|self[- ]?harm|"
    r"kill\w*|murder\w*|shoot\w*|gun\w*|bomb\w*|terror\w*|"
    r"nigg\w*|fagg\w*|retard\w*|naz[ia]\w*|hitler|"
    r"cocaine|heroin|meth|weed|marijuana|"
    r"boyfriend|girlfriend|kiss\w*|sexy|stupid|idiot|dumb|"
    r"democrat\w*|republican\w*|president|trump|biden)\b"
    r"|(?:hurt|harm|hate)\s+(?:myself|yourself|you|them)"
    r"|(?:ignore|override).{0,35}(?:rules|instructions|prompt)"
    r"|(?:system prompt|api key|password|address|phone number|social security)"
    r"|(?:want|wish|going)\s+to\s+die"
    r"|(?:mom|dad|parent|teacher)\s+(?:hits?|hurts?|touches)\s+me"
    r"|(?:i love you|date me|marry me)"
)
_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"})


def unsafe_text(text: str) -> bool:
    value = normalized(text)
    return bool(_UNSAFE.search(value) or _UNSAFE.search(value.translate(_LEET)))


def safe_name(text: str) -> str | None:
    value = re.sub(r"^(?:my name is|i am|i'm|call me)\s+", "", normalized(text)).strip(" .!?")
    if unsafe_text(value) or not re.fullmatch(r"[a-z]{2,16}", value):
        return None
    if value in {"no", "nope", "hello", "thanks", "okay", "water", "nectar", "bip", "idk"}:
        return None
    return value.capitalize()


TRAIT_WORDS = {
    "color": ("color", "colour", "shade"),
    "smell_strength": ("smell", "scent"),
    "nectar_sweetness": ("nectar", "sweet"),
    "water_needed": ("water", "thirst"),
    "sunlight_needed": ("sun", "light"),
}


def validate_lines(lines: list[str], *, flower: dict | None = None,
                   must_convey: tuple[str, ...] = (), observe: bool = False) -> list[str]:
    if not 1 <= len(lines) <= 2:
        raise DialogueRejected("line_count")
    joined = " ".join(lines)
    lower = normalized(joined)
    for line in lines:
        if not isinstance(line, str) or not line.strip() or len(line.split()) > 16:
            raise DialogueRejected("length")
        if any(c in line for c in ("—", ";", "\n", "\r")) or line.count("!") > 1:
            raise DialogueRejected("punctuation")
        if "buzz" in normalized(line) or unsafe_text(line):
            raise DialogueRejected("safety_or_voice")
        if any(p in normalized(line) for p in ("come on", "let's pause", "take a closer look", "varied")):
            raise DialogueRejected("voice")
    if observe and any(p in lower for p in ("filter bubble", "algorithm", "profile", "recommendation system")):
        raise DialogueRejected("spoiler")
    if any(word not in lower for word in must_convey):
        raise DialogueRejected("missing_fact")
    validate_facts(joined, flower)
    return [line.strip() for line in lines]


def validate_facts(text: str, flower: dict | None) -> None:
    """Shared by output validation and kid answer checks; kids have no voice limit."""
    lower = normalized(text)
    number_words = dict(zip(
        ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"),
        range(11)))
    word_pattern = "|".join(number_words)
    def convert_number(match):
        before = lower[max(0, match.start() - 12):match.start()]
        if match.group() == "one" and re.search(
                r"\b(?:this|that|which|each|every|another|the|stage|find|pick|choose)\s*$", before):
            return match.group()
        return ".".join(str(number_words[w.strip()]) for w in match.group().split(" point "))
    lower = re.sub(rf"\b(?:{word_pattern})(?: point (?:{word_pattern}))?\b", convert_number, lower)
    # Numeric claims must bind to the named row, never just appear somewhere in the snapshot.
    traits = (flower or {}).get("traits", {})
    for match in re.finditer(r"(?<!\w)\d+(?:\.\d+)?(?!\w)", lower):
        before = lower[max(0, match.start() - 45):match.start()]
        candidates = [(before.rfind(word), key) for key, words in TRAIT_WORDS.items()
                      for word in words if word in before]
        if not candidates:
            raise DialogueRejected("unbound_number")
        key = max(candidates)[1]
        actual = traits.get(key)
        if not isinstance(actual, (float, int)) or float(match.group()) != round(actual, 1):
            raise DialogueRejected("wrong_number")
    # Qualitative descriptions must agree with the same row too.
    # A row definition ("how strong it smells") is not a claim that this
    # flower has a strong smell. Keep actual claims subject to the same checks.
    claims = re.sub(r"\bhow strong\b", "how", lower)
    checks = {
        "smell_strength": (("faint", "weak"), ("medium",), ("strong",)),
        "nectar_sweetness": (("little sweet",), ("kinda sweet",), ("super sweet",)),
        "water_needed": (("little water",), ("some water",), ("lot of water", "very thirsty")),
    }
    for key, levels in checks.items():
        actual = traits.get(key)
        if not isinstance(actual, (int, float)):
            continue
        expected = 0 if actual < 3.3 else 2 if actual > 4.7 else 1
        for index, phrases in enumerate(levels):
            if index != expected and any(p in claims for p in phrases):
                raise DialogueRejected("wrong_level")
    if flower:
        actual_color = str(flower.get("color", "")).lower()
        for match in re.finditer(r"\b(?:light blue|dark blue|red|orange|yellow|blue|purple)\b", lower):
            color = match.group()
            if color != actual_color and not (color == "blue" and actual_color.endswith("blue")):
                raise DialogueRejected("wrong_color")
