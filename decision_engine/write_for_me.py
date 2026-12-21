"""
Write it for me (Premium), prototype v37 and prompt pack v3.7, Step 7b.

A Mission whose main job is words (a message, a post, a guide or a script)
carries a "write" tag from Step 7: {"kind": "message", "what": "..."}. On
such a Mission a Premium owner can ask Lavoo to write those words. Lavoo
writes a draft from the check-up; the owner reads it, changes anything, and
sends or uses it themselves. Lavoo never sends anything.

This file holds:
  - WRITE_KINDS: what each kind of writing can be sent through.
  - write_tag(): keeps a Step 7 "write" tag only if its kind is known.
  - write_prompt(): the Step 7b prompt, word for word from the prototype
    (js/voo.js writePrompt), which is the same prompt as the prompt pack.
  - clean_draft(): the same clean-up the prototype does; None if unusable.
  - write_draft(): one call to the model, returning the cleaned draft.
"""
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional

# A function that sends one prompt to the model and returns its text.
AskFn = Callable[[str], Awaitable[str]]

# ── What each kind of writing can be sent through (prototype WRITE_KINDS) ──
# A guide is kept, not sent, so it has no "where" choice.
WRITE_KINDS: Dict[str, List[str]] = {
    "message": ["WhatsApp", "Instagram DM", "Email", "Text message"],
    "post": ["Instagram", "Facebook", "LinkedIn", "WhatsApp Status", "X"],
    "guide": [],
    "script": ["Phone call", "In person", "Voice note"],
}

# The most Missions in one plan that may carry a writing job.
MAX_WRITES = 3

# ── How long and in what shape, for each place (prototype FIT) ─────────────
FIT: Dict[str, str] = {
    "WhatsApp": "WhatsApp: under 80 words. Short lines, warm, easy to reply to. No subject line.",
    "Text message": "Text message: under 50 words. One short paragraph.",
    "Instagram DM": "Instagram DM: under 70 words. Friendly and direct.",
    "Email": 'Email: start with "Subject: " and a subject under 8 words on its own line, then the email in under 140 words.',
    "Instagram": "Instagram post: under 120 words. A first line that makes people stop. One clear ask at the end. At most 2 hashtags.",
    "Facebook": "Facebook post: under 120 words. One clear ask at the end. No hashtags.",
    "LinkedIn": "LinkedIn post: under 150 words. Plain and useful. One clear ask at the end. No hashtags.",
    "WhatsApp Status": "WhatsApp Status: under 30 words. One clear ask.",
    "X": "X post: under 45 words.",
    "Phone call": "Phone call script: what to say first, the questions to ask, how to answer one worry, how to close. Under 200 words. Short lines.",
    "In person": "In-person script: what to say first, the questions to ask, how to answer one worry, how to close. Under 200 words. Short lines.",
    "Voice note": "Voice note script: what to say, under 90 words, as it would sound out loud.",
    "guide": "One-page guide: a plain title, then short headings, each with 1 to 3 short lines. Under 350 words. No tables.",
}

# The two changes the draft page offers (its "Shorter" and "Warmer" buttons).
CHANGES = ("Make it shorter", "Make it warmer and more personal")


def write_tag(value: Any) -> Optional[Dict[str, str]]:
    """A Step 7 "write" tag, kept only if its kind is one the app knows and it
    says what to write. Anything else is dropped, not guessed (prototype writeTag)."""
    # 1. Must be an object with a known kind.
    if not isinstance(value, dict) or value.get("kind") not in WRITE_KINDS:
        return None
    # 2. Must say what to write; kept short for the card.
    what = str(value.get("what") or "").strip()
    if not what:
        return None
    return {"kind": value["kind"], "what": what[:140]}


def cap_write_tags(missions: List[Dict[str, Any]]) -> None:
    """At most three Missions in a plan keep a writing job: the first three, in order."""
    count = 0
    for m in missions:
        # 1. Keep a tag only while fewer than three have been kept.
        if m.get("write"):
            count += 1
            if count > MAX_WRITES:
                m["write"] = None


def write_prompt(*, checkup: Dict[str, Any], told: str, mission: Dict[str, Any], market: Optional[str],
                 owner: Optional[str], where: str, note: str, change: str = "", last: str = "") -> str:
    """The Step 7b prompt, word for word from the prototype (js/voo.js writePrompt).
    checkup: the saved v3.5 check-up. told: what the owner wrote. mission: the
    Mission (with its "write" tag). where: the place it will go ("" for a guide).
    note: anything new from the owner. change/last: a rewrite of the last draft."""
    # 1. The pieces the prompt names.
    w = mission.get("write") or {}
    steps = " ".join(str(b.get("t") or "") for b in (mission.get("bites") or []))
    fit = FIT.get(where) or FIT.get(w.get("kind", "")) or "Under 150 words."
    rewrite = (f'\nTHE LAST DRAFT:\n"""{last}"""\nCHANGE IT LIKE THIS: {change}. '
               f"Keep every fact and the ask. Change nothing else.\n") if change else ""
    # 2. The prompt itself.
    return f"""You are Lavoo. Write the words for one Mission, ready for the owner to use. The owner will read them, change anything they want, and send or use them themselves.

THE BUSINESS: {checkup.get("business") or "Not shared"}
WHAT THEY TOLD LAVOO: \"\"\"{str(told or "")[:1200]}\"\"\"
THE MAIN PROBLEM: {(checkup.get("primary") or {}).get("title") or ""}
WHERE MOST CUSTOMERS ARE: {market or "Not shared"}
THE OWNER'S NAME: {owner or "Not shared"}
THE MISSION: {mission.get("title") or ""} Done looks like: {mission.get("done") or ""}
THE STEPS: {steps}
WHAT TO WRITE: {w.get("what") or ""}
TYPE: {w.get("kind") or ""}
WHERE IT WILL GO: {where or "Not chosen"}
ANYTHING NEW FROM THE OWNER: \"\"\"{note or "None"}\"\"\"
{rewrite}
RULES
- Write as the owner, in the first person. Never mention Lavoo, AI or a Mission.
- Use only the facts above. Never invent a price, date, result, discount, review or promise.
- Anything you need but do not know, such as a price, a date or a person's name, goes in square brackets, like [price] or [name]. At most 3. Never write a real customer's name or number.
- Fit the place. {fit}
- Fit the market. Use the local money and the polite, natural way people there write to each other. For Nigeria, warm and respectful, and plain English unless the owner wrote in Pidgin. For the United Kingdom, polite and understated. For the United States, friendly and direct. If the market is not shared, write so it works anywhere.
- One clear ask, easy to answer.
- Easy, everyday words and short sentences. It should sound like a real person, not an advert. No hype words such as "amazing", "exclusive", "game-changer" or "unlock". No emoji. No long dashes.
- Reply with the words only, ready to copy. No title, notes or quotes around them."""


def clean_draft(text: str) -> Optional[str]:
    """Cleans a draft the same way the prototype does (js/voo.js cleanDraft).
    Returns None if it cannot be used."""
    # 1. Long dashes become plain hyphens and extra blank lines go (prototype clean()).
    x = re.sub(r"[\u2013\u2014]", "-", str(text or ""))
    x = re.sub(r"\n{3,}", "\n\n", x).strip()
    # 2. Drop a chatty opening line ("Here is your message:").
    x = re.sub(r"^(here is|here's|sure|of course)[^\n]*\n+", "", x, flags=re.I)
    # 3. Drop quotes wrapped around the whole draft, and bold marks.
    x = re.sub(r'^["\u201c]([\s\S]*)["\u201d]$', r"\1", x).replace("**", "").strip()
    # 4. Too short, or it talks about itself: unusable.
    if not x or len(x) < 20 or re.search(r"\b(as an ai|lavoo)\b", x, flags=re.I):
        return None
    return x[:3000]


async def write_draft(ask: AskFn, **prompt_args: Any) -> Optional[str]:
    """Writes one draft: the Step 7b prompt, then the clean-up. None if unusable."""
    # 1. One call to the model.
    raw = await ask(write_prompt(**prompt_args))
    # 2. The cleaned draft (None when it cannot be used).
    return clean_draft(raw)


def writing_model_ask(analyzer: Any) -> AskFn:
    """The Step 7b caller: the analyzer's main model (the prototype moved writing
    from the quick model to the default one, for better words)."""
    async def ask(prompt: str) -> str:
        # 1. Send the prompt; some warmth so it reads like a person.
        response = await analyzer._llm(
            model=analyzer.model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.6,
            max_tokens=2500,
        )
        # 2. The answer text.
        return response.choices[0].message.content or ""
    return ask
