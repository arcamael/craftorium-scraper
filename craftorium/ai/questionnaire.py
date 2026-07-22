"""Dreamer's Questionnaire ("Анкета Мрійника") extraction via Claude.

Ported verbatim from the original ``scraper.py`` (prompt, JSON schema, disk cache), plus
derivation of discrete ``dream_goals`` graph nodes from the aspiration-bearing answers.
"""

import hashlib
import json

import anthropic

from craftorium import config

STEP_KEYS = config.STEP_KEYS

_AI_SYSTEM_PROMPT = """You analyze Ukrainian-language Telegram posts for the "Анкета Мрійника" (Dreamer's Questionnaire) — a 9-question self-introduction format.

The 9 questions, in order:
1. q1_name      — "Як мені би хотілося, щоб мене називали інші люди?" (the name they want to be called)
2. q2_superhero — "На кого я схожий(схожа) із супергероїв?" (which superhero or character they resemble)
3. q3_holiday   — "Моє улюблене свято?" (their favorite holiday)
4. q4_sabbatical — "Як би в мене була оплачувальна відпустка від праці на 3-6 місяців, як би я розвивався(розвивалася)?" (how they'd develop during a paid 3-6 month sabbatical)
5. q5_million   — "Як би в мене було 1 000 000 доларів, що би я купив(купила) в першу чергу?" (what they'd buy first with $1,000,000)
6. q6_auction   — "Як би була можливість прийняти участь у аукціоні, що би я виставив(виставила) на продаж?" (what they'd auction off)
7. q7_share     — "Чим я можу поділитися із людьми і отримав(отримала) би задоволення?" (what they could share with people for personal satisfaction)
8. q8_dream     — "Мрія" (their dream or life aspiration — what they hope to achieve)
9. q9_billion   — "Як би в мене було 1 000 000 000 доларів і купа вільного часу, чим би я займався(займалася)?" (what they'd do with $1,000,000,000 and abundant free time)

You will receive a forwarded message. Decide:

`is_anketa_mriynyka` is TRUE if and only if the user's first three responses, in document order, ATTEMPT to address questions 1, 2, and 3. Responses need not be literal or correct — Q1 needs any name/nickname, Q2 needs any character/figure/emotion/trait, Q3 needs any holiday/celebration/special day.

If `is_anketa_mriynyka` is TRUE, also extract the user's response to each question into the corresponding field. Posts often echo the question text before the answer — extract only the user's response, not the echoed question. Trim hashtags and step labels (e.g. "Перша сходинка"). Use an empty string for any field where no response is present.

If `is_anketa_mriynyka` is FALSE, set every answer field to an empty string."""

_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "is_anketa_mriynyka": {"type": "boolean"},
        **{key: {"type": "string"} for key in STEP_KEYS},
    },
    "required": ["is_anketa_mriynyka", *STEP_KEYS],
    "additionalProperties": False,
}

_ai_client: anthropic.Anthropic | None = None
_ai_cache: dict[str, dict | None] | None = None


def _get_ai_client() -> anthropic.Anthropic:
    global _ai_client
    if _ai_client is None:
        if not config.ANTHROPIC_API_KEY:
            raise RuntimeError("ANTHROPIC_API_KEY is not set in environment")
        _ai_client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)
    return _ai_client


def _load_ai_cache() -> dict[str, dict | None]:
    global _ai_cache
    if _ai_cache is None:
        if config.AI_CACHE_FILE.exists():
            _ai_cache = json.loads(config.AI_CACHE_FILE.read_text())
        else:
            _ai_cache = {}
    return _ai_cache


def _save_ai_cache() -> None:
    if _ai_cache is not None:
        config.AI_CACHE_FILE.write_text(json.dumps(_ai_cache, indent=2, ensure_ascii=False))


def analyze(text: str) -> dict | None:
    """Return dict of q1..q9_billion answers if `text` is Анкета Мрійника, else None.

    Result cached on disk by sha256(text). One Claude call extracts and verifies in a
    single pass. Raises ``anthropic.APIError`` / ``json.JSONDecodeError`` on AI failure.
    """
    cache = _load_ai_cache()
    key = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if key in cache:
        cached = cache[key]
        if cached is None:
            return None
        if isinstance(cached, dict):
            return {k: cached.get(k, "") for k in STEP_KEYS}

    response = _get_ai_client().messages.create(
        model=config.AI_MODEL,
        max_tokens=4096,
        system=[{
            "type": "text",
            "text": _AI_SYSTEM_PROMPT,
            "cache_control": {"type": "ephemeral"},
        }],
        messages=[{"role": "user", "content": text}],
        output_config={"format": {"type": "json_schema", "schema": _OUTPUT_SCHEMA}},
    )
    text_block = next((b.text for b in response.content if b.type == "text"), "")
    parsed = json.loads(text_block)

    if not parsed.get("is_anketa_mriynyka"):
        cache[key] = None
        _save_ai_cache()
        return None

    answers = {k: parsed.get(k, "") for k in STEP_KEYS}
    cache[key] = answers
    _save_ai_cache()
    return answers


def derive_dream_goals(questionnaire: dict) -> list[dict]:
    """Split aspiration-bearing answers into discrete, addressable graph nodes.

    goal_id is stable per (source question) so re-runs update rather than duplicate.
    """
    goals = []
    for qkey in config.GOAL_KEYS:
        text = (questionnaire or {}).get(qkey, "").strip()
        if text:
            goals.append({"goal_id": qkey, "source_q": qkey, "text": text})
    return goals
