"""
Keeps a check-up result consistent with itself and with the founder's words.

Two checks, both plain code (no LLM call):

1. CURRENCY
   If the founder wrote their money in one currency ("we make ₦2,500,000 a
   month"), the result must use that same currency. Before this, the LLM
   sometimes wrote "$2,500,000", or made up figures in dollars.
     - currency_rule()      the instruction given to the LLM before it writes
     - fix_currency()       after it writes: a figure the founder gave, written
                            with the wrong currency, is put back in the
                            founder's currency; anything else in the wrong
                            currency is reported (not guessed at)
   Tool cards are left alone: a tool's own price (e.g. "$29 a month") is a real
   price in the currency the tool charges in.

2. TOOL NAMES
   The action plan steps are written BEFORE tools are matched to them, so a
   step could say "build the survey in Typeform" while the card under it
   recommends Tally. The roadmap is written at the same time as the matching,
   so it could repeat "Typeform" too.
     - sync_tool_names()    after matching: a step naming one tool that lost to
                            another is rewritten to name the tool on its card,
                            and the roadmap follows
     - tool_problems()      lists any tool a step or roadmap task still names
                            that is not recommended anywhere (and not one the
                            founder uses)

check_result() runs both checks on a finished result; the tests and
decision_engine/check_result_consistency.py use it to test a saved check-up.
"""
import re
from dataclasses import dataclass
from typing import Any, Optional

# ---------------------------------------------------------------------------
# 1. CURRENCY
# ---------------------------------------------------------------------------

# The currencies we recognise: their symbol and how to name them in a sentence.
CURRENCIES = {
    "NGN": {"symbol": "₦", "name": "naira"},
    "USD": {"symbol": "$", "name": "US dollars"},
    "GBP": {"symbol": "£", "name": "pounds"},
    "EUR": {"symbol": "€", "name": "euros"},
}

# A number such as 2,500,000 or 1.5, then an optional size word (500k, 2m, 3 million).
_NUM = r"(?P<num>\d[\d,]*(?:\.\d+)?)"
_SIZE = r"(?P<size>\s?(?:k|m|bn|million|thousand|billion)\b)?"

# Each way money is written, and how to tell which currency it is.
_SYMBOL_CODE = {"₦": "NGN", "$": "USD", "£": "GBP", "€": "EUR"}
_WORD_CODE = {
    "naira": "NGN", "ngn": "NGN",
    "dollar": "USD", "dollars": "USD", "usd": "USD",
    "pound": "GBP", "pounds": "GBP", "gbp": "GBP", "quid": "GBP",
    "euro": "EUR", "euros": "EUR", "eur": "EUR",
}
_MONEY_PATTERNS = [
    # ₦2,500,000   $40k   £1.5m
    ("symbol", re.compile(r"(?P<cur>[₦$£€])\s?" + _NUM + _SIZE, re.IGNORECASE)),
    # NGN 500,000   USD 40   (the code before the number)
    ("code", re.compile(r"\b(?P<cur>NGN|USD|GBP|EUR)\s?" + _NUM + _SIZE)),
    # N500k  N50,000  (how Nigerians often write naira)
    ("naira_n", re.compile(r"(?<![A-Za-z0-9])(?P<cur>N)" + _NUM + _SIZE)),
    # 500,000 naira   40 dollars   2m pounds
    ("word", re.compile(_NUM + _SIZE + r"\s?(?P<cur>naira|ngn|dollars?|usd|pounds?|gbp|quid|euros?|eur)\b",
                        re.IGNORECASE)),
]

# The result's parts that are tool cards (a tool's own price may be in its own currency).
_TOOL_CARD_KEYS = {"step_tools", "step_stacks", "recommended_tool_stacks", "single_tool_recommendation"}
# Parts that are the founder's own words, never changed.
_FOUNDER_KEYS = {"business_goal", "based_on"}


@dataclass
class Money:
    """One amount of money found in a piece of text."""
    code: str      # NGN, USD, GBP or EUR
    num: str       # the number as written, e.g. "2,500,000"
    size: str      # the size word as written, e.g. "k" or " million" ("" if none)
    start: int     # where it starts in the text
    end: int       # where it ends in the text


def money_mentions(text: str) -> list[Money]:
    """Every amount of money in `text`, in reading order (overlaps removed)."""
    found: list[Money] = []
    if not text:
        return found
    # 1. Run every pattern.
    for kind, pattern in _MONEY_PATTERNS:
        for m in pattern.finditer(text):
            cur = m.group("cur")
            if kind == "symbol":
                code = _SYMBOL_CODE[cur]
            elif kind == "code":
                code = cur.upper()
            elif kind == "naira_n":
                code = "NGN"
            else:
                code = _WORD_CODE[cur.lower()]
            found.append(Money(code, m.group("num"), m.group("size") or "", m.start(), m.end()))
    # 2. Keep one per place in the text (the first, longest match wins).
    found.sort(key=lambda x: (x.start, -(x.end - x.start)))
    kept: list[Money] = []
    for money in found:
        if kept and money.start < kept[-1].end:
            continue
        kept.append(money)
    return kept


def submission_currencies(text: str) -> list[str]:
    """The currencies the founder used, in the order they first appear."""
    codes: list[str] = []
    for money in money_mentions(text):
        if money.code not in codes:
            codes.append(money.code)
    return codes


def currency_rule(user_text: str) -> str:
    """The instruction for the LLM, or "" when the founder named no currency."""
    # 1. Which currencies did the founder write in?
    codes = submission_currencies(user_text)
    if not codes:
        return ""
    # 2. The first one is the business's main currency.
    main = CURRENCIES[codes[0]]
    names = ", ".join(f"{CURRENCIES[c]['name']} ({CURRENCIES[c]['symbol']})" for c in codes)
    return (
        f"CURRENCY RULE: You wrote your money in {names}. Every amount about this business "
        f"must be written in {main['name']} with the {main['symbol']} sign (e.g. {main['symbol']}50,000), "
        f"exactly as you wrote it. Never convert it to or write it in another currency, and never use "
        f"another currency's sign for these amounts. Only a tool's own subscription price may stay in "
        f"the currency the tool charges in."
    )


def _amount_key(num: str, size: str) -> str:
    """The value of an amount as plain digits, so "500k", "500,000" and
    "500 thousand" all compare equal."""
    digits = num.replace(",", "")
    multiplier = {"k": 1_000, "thousand": 1_000, "m": 1_000_000, "million": 1_000_000,
                  "bn": 1_000_000_000, "billion": 1_000_000_000}.get(size.strip().lower(), 1)
    try:
        value = float(digits) * multiplier
    except ValueError:
        return digits
    return f"{value:.2f}"


def _fix_text(text: str, codes: list[str], founder_amounts: set[str], report: dict, where: str) -> str:
    """One piece of result text: put the founder's figures back in their
    currency; report any other amount in a currency they didn't use."""
    pieces: list[str] = []
    last = 0
    for money in money_mentions(text):
        # 1. In a currency the founder used: fine.
        if money.code in codes:
            continue
        # 2. A figure the founder gave, with the wrong currency: put it back.
        if len(codes) == 1 and _amount_key(money.num, money.size) in founder_amounts:
            symbol = CURRENCIES[codes[0]]["symbol"]
            pieces.append(text[last:money.start])
            pieces.append(f"{symbol}{money.num}{money.size}")
            last = money.end
            report["fixed"].append(f"{where}: {text[money.start:money.end]} -> {symbol}{money.num}{money.size}")
            continue
        # 3. Anything else: report it (a made-up conversion can't be undone safely).
        report["mismatches"].append(f"{where}: {text[money.start:money.end]!r} is in {money.code}, "
                                    f"the founder wrote in {', '.join(codes)}")
    pieces.append(text[last:])
    return "".join(pieces)


def fix_currency(value: Any, user_text: str, report: Optional[dict] = None, where: str = "result") -> Any:
    """Check (and where safe, fix) the currency in any part of a result
    (a dict, list or string). Returns the fixed value; `report` collects
    {"fixed": [...], "mismatches": [...]}. Tool cards and the founder's own
    words are skipped."""
    if report is None:
        report = {"fixed": [], "mismatches": []}
    # 1. No currency in the founder's words: nothing to match.
    codes = submission_currencies(user_text)
    if not codes:
        return value
    founder_amounts = {_amount_key(m.num, m.size) for m in money_mentions(user_text)}

    # 2. Walk the result.
    def walk(item: Any, path: str) -> Any:
        if isinstance(item, str):
            return _fix_text(item, codes, founder_amounts, report, path)
        if isinstance(item, list):
            return [walk(x, f"{path}[{i}]") for i, x in enumerate(item)]
        if isinstance(item, dict):
            return {k: (v if k in _TOOL_CARD_KEYS or k in _FOUNDER_KEYS else walk(v, f"{path}.{k}"))
                    for k, v in item.items()}
        return item

    return walk(value, where)


# ---------------------------------------------------------------------------
# 2. TOOL NAMES
# ---------------------------------------------------------------------------

# Words that come just before a tool's name when the text really means the
# tool: "in Loom", "with Stripe", "using Daily", "connect Close".
_TOOL_LEAD_WORDS = {"in", "on", "with", "using", "via", "into", "through", "from", "to", "inside",
                    "use", "open", "connect", "install", "try", "and", "or", "up", "like", "as"}

# Our own product: the result may always mention it.
_ALWAYS_ALLOWED = {"lavoo", "lavoo.io"}


def _word_before(text: str, start: int) -> str:
    """The word just before position `start` (lower case, "" if none)."""
    words = re.findall(r"[A-Za-z]+", text[:start][-30:])
    return words[-1].lower() if words else ""


def same_tool(a: str, b: str) -> bool:
    """Are two names the same tool? "WhatsApp" = "WhatsApp Business",
    "Notion" = "Notion AI" (one is the other plus whole words), but
    "Loom" != "Interloom" and "Square POS" != "Squarespace"."""
    a, b = a.lower().strip(), b.lower().strip()
    if a == b:
        return True
    short, long = sorted((a, b), key=len)
    return re.search(r"(?<![a-z0-9])" + re.escape(short) + r"(?![a-z0-9])", long) is not None


def _in(name: str, names) -> bool:
    """Is `name` the same tool as any of `names`?"""
    return name.lower() in _ALWAYS_ALLOWED or any(same_tool(name, n) for n in names)


def tool_mentions(text: str, compiled) -> list[tuple[str, int, int]]:
    """The catalog tools named in `text`: (real name, start, end).

    `compiled` is recommender_db.compile_catalog_name_pattern(...). Many
    tools are ordinary words ("Daily", "Route", "Close", "Adjust", "Make"),
    so a one-word name only counts when it is written with a capital letter
    AND comes straight after a word like "in", "with" or "using" ("record it
    in Loom" is the tool; "your Daily Sales sheet" is not)."""
    if not text or not compiled:
        return []
    pattern, alias_map = compiled
    found: list[tuple[str, int, int]] = []
    for m in pattern.finditer(text):
        surface = m.group(0)
        canonical = alias_map.get(surface.lower())
        if not canonical:
            continue
        plain_word = surface.isalpha() and " " not in surface
        if plain_word and surface[:1].islower() and canonical[:1].isupper():
            continue  # "make" is the verb, not the tool Make
        if plain_word and surface == surface.capitalize() and _word_before(text, m.start()) not in _TOOL_LEAD_WORDS:
            continue  # "Adjust your prices", "the Daily Sales sheet": ordinary words
        found.append((canonical, m.start(), m.end()))
    return found


def _card_names(card: Any) -> list[str]:
    """The tool name(s) on one card: a single tool, a stack, or nothing."""
    if not card or not isinstance(card, dict):
        return []
    if isinstance(card.get("tools"), list):
        return [t.get("tool_name") or t.get("name") for t in card["tools"] if isinstance(t, dict)
                and (t.get("tool_name") or t.get("name"))]
    name = card.get("tool_name") or card.get("name")
    return [name] if name else []


def recommended_tools(data: dict) -> set[str]:
    """Every tool the result recommends anywhere (lower case)."""
    names: list[str] = []
    for plan in data.get("action_plans") or []:
        for card in (plan.get("step_tools") or []) + (plan.get("step_stacks") or []):
            names += _card_names(card)
    for stack in data.get("recommended_tool_stacks") or []:
        names += _card_names(stack)
    names += _card_names(data.get("single_tool_recommendation"))
    return {n.lower() for n in names if n}


def _replace_spans(text: str, spans: list[tuple[int, int]], new: str) -> str:
    """`text` with each (start, end) span replaced by `new`."""
    for start, end in sorted(spans, reverse=True):
        text = text[:start] + new + text[end:]
    return text


def sync_tool_names(data: dict, compiled, user_text: str = "") -> list[str]:
    """Make the step text and roadmap name the tools that were actually
    recommended. Changes `data` in place; returns what was changed.

    A step is only rewritten when it is clearly a swap: the step names
    exactly ONE tool, that tool is not on the step's card, is not
    recommended anywhere else, and is not one the founder said they use;
    and the card has a tool the step doesn't name yet."""
    changes: list[str] = []
    if not compiled:
        return changes
    # 1. What is recommended, and which tools the founder already uses.
    recommended = recommended_tools(data)
    founder_tools = {name.lower() for name, _, _ in tool_mentions(user_text, compiled)}
    renamed: dict[str, set[str]] = {}  # old name -> the new name(s) it became

    # 2. Each step: does its text name the tool on its card?
    for p_idx, plan in enumerate(data.get("action_plans") or []):
        steps = plan.get("what_to_do") or []
        tools = plan.get("step_tools") or []
        stacks = plan.get("step_stacks") or []
        for s_idx, step in enumerate(steps):
            if not isinstance(step, str):
                continue
            card = (tools[s_idx] if s_idx < len(tools) else None) or (stacks[s_idx] if s_idx < len(stacks) else None)
            on_card = _card_names(card)
            if not on_card:
                continue
            named = tool_mentions(step, compiled)
            named_names = {n.lower() for n, _, _ in named}
            # 2a. The step already names a tool on its card: in sync.
            if any(_in(n, on_card) for n in named_names):
                continue
            # 2b. Only a clear one-for-one swap is rewritten.
            if len(named_names) != 1:
                continue
            old = named[0][0]
            if _in(old, recommended) or _in(old, founder_tools):
                continue
            new = on_card[0]
            plan["what_to_do"][s_idx] = _replace_spans(step, [(s, e) for _, s, e in named], new)
            renamed.setdefault(old.lower(), set()).add(new)
            changes.append(f"plan {p_idx + 1} step {s_idx + 1}: {old} -> {new}")
            # 2c. The card's explanation follows the step.
            for t in ([card] if "tools" not in (card or {}) else card["tools"]):
                text = t.get("what_it_helps") if isinstance(t, dict) else None
                if isinstance(text, str):
                    spans = [(s, e) for n, s, e in tool_mentions(text, compiled) if n.lower() == old.lower()]
                    if spans:
                        t["what_it_helps"] = _replace_spans(text, spans, new)

    # 3. The roadmap follows each swap (only when the old name became one new name).
    for phase in data.get("execution_roadmap") or []:
        if not isinstance(phase, dict):
            continue
        tasks = phase.get("tasks") or []
        for t_idx, task in enumerate(tasks):
            if not isinstance(task, str):
                continue
            new_task = task
            for name, s, e in sorted(tool_mentions(task, compiled), key=lambda x: -x[1]):
                targets = renamed.get(name.lower())
                if targets and len(targets) == 1:
                    new_task = new_task[:s] + next(iter(targets)) + new_task[e:]
            if new_task != task:
                tasks[t_idx] = new_task
                changes.append(f"roadmap: {task[:60]!r} now names the recommended tool")
    return changes


def tool_problems(data: dict, compiled) -> list[str]:
    """Every place the result names a tool that it does not recommend (and
    the founder didn't name). Empty list = in sync."""
    problems: list[str] = []
    if not compiled:
        return problems
    recommended = recommended_tools(data)
    allowed = recommended | {n.lower() for n, _, _ in tool_mentions(data.get("business_goal") or "", compiled)}

    def check(text: Any, where: str) -> None:
        """One piece of text: report each tool it names that isn't allowed."""
        if not isinstance(text, str):
            return
        for name, _, _ in tool_mentions(text, compiled):
            if not _in(name, allowed):
                problems.append(f"{where} names {name}, which is not recommended")

    # 1. The steps. (A tool card's own explanation may mention what the tool
    #    works with, e.g. "Manychat answers your WhatsApp messages", so cards
    #    are not checked: a card that doesn't fit its step shows up here, as
    #    a step naming a tool that isn't recommended.)
    for p_idx, plan in enumerate(data.get("action_plans") or []):
        for s_idx, step in enumerate(plan.get("what_to_do") or []):
            check(step, f"plan {p_idx + 1} step {s_idx + 1}")
    # 2. The roadmap.
    for phase in data.get("execution_roadmap") or []:
        for task in (phase.get("tasks") or []) if isinstance(phase, dict) else []:
            check(task, "roadmap")
    return problems


# ---------------------------------------------------------------------------
# 3. BOTH CHECKS ON A FINISHED RESULT
# ---------------------------------------------------------------------------

def check_result(data: dict, compiled) -> dict:
    """Test a finished result (the result page's data). Nothing is changed.
    Returns {"currency": [...], "tools": [...], "ok": bool}."""
    report = {"fixed": [], "mismatches": []}
    fix_currency(data, data.get("business_goal") or "", report)
    # A figure that WOULD be fixed is still a problem in a saved result.
    currency = report["mismatches"] + [f"wrong currency: {x}" for x in report["fixed"]]
    tools = tool_problems(data, compiled)
    return {"currency": currency, "tools": tools, "ok": not currency and not tools}
