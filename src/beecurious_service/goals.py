"""Observe's code-owned goal cards. Other activities still use their beat tables."""
from dataclasses import dataclass

from beecurious_service.activities import ACTIVITIES


@dataclass(frozen=True)
class GoalCard:
    id: str
    purpose: str
    must_convey: tuple[str, ...]
    optional_question: str | None
    exit_when: str
    max_turns: int
    silence_ms: int
    fallback_lines: tuple[str, ...]


_PURPOSES = {
    "welcome": ("Meet the flowers in the garden", ("garden", "flowers")),
    "show_flower": ("Invite curiosity about a real flower", ("flower", "info")),
    "point_at": ("Open the player's data panel", ("flower", "right")),
    "panel_found": ("Recognize the data panel", ("panel",)),
    "panel_color": ("Understand Color", ("color",)),
    "panel_smell": ("Understand Smell strength", ("smell",)),
    "panel_nectar": ("Understand Nectar sweetness", ("nectar",)),
    "panel_water": ("Understand Water needed", ("water",)),
    "panel_sun": ("Understand Sunlight needed", ("sun", "same")),
    "panel_number": ("Understand Flower number is an identifier", ("number", "name")),
    "panel_meaning": ("Notice flowers have different data", ("flower", "numbers")),
    "explore_ask": ("Describe a flower the player chose", ("flower",)),
    "explore_different": ("Compare a second, different flower", ("different",)),
    "questions": ("Resolve the player's questions", ()),
    "wrap": ("Recognize what the player learned", ("garden",)),
    "next_tease": ("Bridge to the next lesson", ("next",)),
}

_EXITS = {
    "hello": "name_received_or_two_invitations_ignored",
    "point_at": "flower_targeted",
    "rows_check": "correct_water_row_answer",
    "explore_ask": "targeted_flower_described_correctly",
    "explore_different": "different_targeted_flower_compared_correctly",
    "questions": "all_questions_answered_and_declined_or_silence",
}

# Retain every original beat as a card, including hint variants. The sequence below
# chooses their role; an LLM never chooses the sequence or writes completion commands.
OBSERVE_CARDS = {
    beat: GoalCard(
        id=f"observe.{beat}",
        purpose=_PURPOSES.get(beat, (f"Support {beat.replace('_', ' ')}", ()))[0],
        must_convey=_PURPOSES.get(beat, ("", ()))[1],
        optional_question=line.say if beat in _EXITS else None,
        exit_when=_EXITS.get(beat, "speech_finished"),
        max_turns=4,
        silence_ms=60_000 if beat.startswith(("explore", "different")) else 20_000,
        fallback_lines=tuple(s for s in (line.say_before, line.say) if s),
    )
    for beat, line in ACTIVITIES["observe"].items()
}

EXTRA_LINES = {
    "rows_check": "Which row tells you how thirsty this flower is?",
    "rows_hint": "Check Water needed. Which row tells you how thirsty it is?",
    "ack": "Yep, that's what its panel shows!",
    "check": "Let's check this flower's panel together.",
    "question": "What would you like to know about this flower?",
    "redirect": "Let's get back to this flower's panel.",
    "unsafe": "Let's keep exploring the garden together.",
    "friendly": "You've got a playful imagination! What do you notice about this flower?",
    "name_ack": "Nice to meet you, {name}!",
    "compare_ack": "Yep, those flowers have different numbers!",
}
OBSERVE_CARDS["rows_check"] = GoalCard(
    "observe.rows_check", "Check that the player can use a panel row",
    (), EXTRA_LINES["rows_check"], _EXITS["rows_check"], 4, 20_000,
    (EXTRA_LINES["rows_check"],),
)
OBSERVE_CARDS["layout_seed"] = GoalCard(
    "observe.layout_seed", "Acknowledge spontaneous layout noticing without explaining why",
    (), None, "optional_player_noticed_layout", 1, 60_000,
    ("Ooh, good eye. Keep that in mind!",),
)

SEQUENCE = (
    "welcome", "show_flower", "point_at", "panel_found", "panel_color",
    "panel_smell", "panel_nectar", "panel_water", "panel_sun", "panel_number",
    "panel_meaning", "rows_check", "explore_ask", "explore_different",
    "questions", "wrap", "next_tease",
)
REQUIRED_GOALS = frozenset({
    "observe.panel", "observe.rows", "observe.find", "observe.compare",
    "observe.questions", "observe.wrap",
})
