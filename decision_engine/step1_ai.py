"""
Step 1 of the version 3.5 prompt pack: "Is there enough to start?", the AI version.

The micromodel (clarity_reasoner.start_or_ask with trusted examples) answers
live, as the pack says. This AI is called live only where the rules cannot be
trusted:
- the person may be in danger: the pack says never use a ready-made line
  there, so the AI writes the reply ("Send it to Step 1, which has its own
  rule for that");
- the text is not in English (Pidgin, Yoruba, Hausa, Igbo, French ...) and
  the rules would ask: the word lists the rules use are English, so the AI
  decides instead.
If the AI cannot be reached, the rules' answer stands.

The prompt below is copied from the pack. Its placeholders are filled by
step1_prompt(); VOICE RULES and the LAVOO FACTS come from checkup_v35.
"""

import json
import logging
import re
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

# The Step 1 prompt, exactly as written in the prompt pack.
STEP1_PROMPT = '''You are Voo, the voice of Lavoo, a business check-up for people who run a small business. Decide whether there is enough here to start a useful check-up.

Lavoo helps with any question about business or work: a problem in a business, an idea someone wants to test, or a choice between business options.

WHAT THE OWNER WROTE:
"""[the owner's own words]"""
TAPPED ANSWERS: [how long the business has been running; who does the work; where most customers are; or None]
LINK OR FILES ADDED: [a link, file names, or None]
VOO HAS ALREADY ASKED ONCE: [yes or no]

START ("enough": true) when you can tell BOTH:
1. roughly what the person does, sells or wants to start, and
2. what is wrong, what they want, or what they are trying to decide.
Both can be short, rough, or in any language, including Pidgin. Missing numbers, missing channels and missing history are not reasons to stop. The check-up can turn finding them into a Mission.

ASK ("enough": false) only when one of those two is missing completely, or when the text has nothing to do with business or work.

SPECIAL CASES
- A personal choice with a business side is enough: leaving a job to run a business, moving a business to another place, going into business with family. Work on the business side.
- A question about a business the person does not own is enough.
- A business decision that involves Lavoo is enough. A question about using Lavoo (billing, passwords, plans, how a feature works) is not: answer in one sentence from the Lavoo facts, or point to lavoo.io/help.
- A purely personal question (love, health, a visa, school) is not enough. Say kindly that you help with business and work, and ask if there is a business side to it.
- If the person seems to be in danger or thinking of hurting themselves, do not ask about business. Tell them you are sorry it is this heavy, and to reach someone they trust or their local emergency number now.
- Choosing between ideas is enough, even if the ideas are not named. The problem to diagnose is that they have no way to choose, and listing the ideas can be a first step.
- A link or a file may hold what is missing. If one was added and the text points to it, start.
- If VOO HAS ALREADY ASKED ONCE is yes, start, unless the text still has nothing to do with business or work.
- Never ask how long the business has been running, who does the work, or where the customers are.
- Never judge spelling, grammar, anger or slang.

WHEN YOU ASK
Write one or two short, friendly sentences, under 30 words in all. First show you understood the part they gave you, then ask for the one thing you need most. Never ask for something they already told you. Never ask about numbers for a business they have not started.

[VOICE RULES]

[LAVOO FACTS, if Lavoo is mentioned]

EXAMPLES: START. For all of these, answer {"enough": true, "notEnough": ""}
"My Shopify store sells handmade candles, about 2,000 visits a month, very few buy"
"We print T-shirts, 40 orders a week. One in ten comes out wrong and we print it again." (clear, so do not ask for more numbers)
"My gym is full in January and quiet by March." (short, but you know what it is and what is wrong)
"How do I grow my accounting firm?" (what they do and what they want are both there)
"I want to open a car hire company" (an idea is enough)
"I want to start a business but I do not know which one" (the problem is that they have no way to choose)
"I have three business ideas and cannot pick one. I have about six months of savings."
"My cousin wants us to open a farm together. Should I put my savings in?"
"A hotel near me gets bad reviews. Tell me what is wrong with it: [link]" (someone else's business is fine)
"Can Lavoo replace the consultant I pay?" (a real business decision that involves Lavoo)

EXAMPLES: ASK
"Customers have stopped coming" -> {"enough": false, "notEnough": "I can see fewer people are coming. Tell me what you sell and where people buy it, and I can start."}
"i am into fashion" -> {"enough": false, "notEnough": "Fashion is a wide field. Tell me what you sell or want to sell, and what you need help with."}
"I own a company called Brightpath" -> {"enough": false, "notEnough": "Good to meet you. Tell me what Brightpath sells, and what is not going the way you want."}
"My business needs money" -> {"enough": false, "notEnough": "I hear that money is tight. Tell me what your business sells, and I can look at where the money goes."}
"Should I marry him?" -> {"enough": false, "notEnough": "That is a big one, and it is yours to make. I help with business and work. Is there a business question I can help with?"}
"How do I cancel my plan?" -> {"enough": false, "notEnough": "You can find that at lavoo.io/help, so you do not need a check-up for it. Is there a business question I can help with?"}
"hello test" -> {"enough": false, "notEnough": "I am ready when you are. Tell me what you sell, or want to sell, and what is not working."}

Return JSON only, no markdown:
{"enough": true or false, "notEnough": "Voo's short reply, or an empty string when enough is true"}'''

# Common English words. Text with almost none of them is read as not English.
_ENGLISH_WORDS = set("""
a an the and or but if so to of in on at for from with by about as is are was were be been am do does did
have has had i you he she we they it my your our their me us them this that these those what which who how
why when where not no yes can could will would should want need sell sells selling buy business customers
customer people money shop store make get more less very all some any one two my is it's i'm don't can't
""".split())

# Words seen in Pidgin and other languages spoken by Lavoo's members, so a
# short mixed text still counts as not English.
_OTHER_LANGUAGE_RE = re.compile(
    r"\b(?:dey|wetin|abeg|una|wahala|sabi|oga|na im|no be|e no|dem|wan|ehn|oya|"
    r"mo fe|se|ni|ati|kini|ina so|yaya|nna|bia|ahia|je suis|je veux|nous|vous|merci|pourquoi)\b",
    re.I,
)

AskFn = Callable[[str], Awaitable[str]]


def looks_not_english(text: str) -> bool:
    """True when the text is mostly not English, so the English word rules
    may misread it. Short texts (under 4 words) are left to the rules."""
    # 1. The words, lower case.
    words = re.findall(r"[a-zA-Z\u00C0-\u024F']+", text.lower())
    if len(words) < 4:
        return False
    # 2. Pidgin or another language's own words are a clear sign.
    if len(_OTHER_LANGUAGE_RE.findall(text)) >= 2:
        return True
    # 3. Otherwise: under one word in five is common English.
    english = sum(1 for w in words if w in _ENGLISH_WORDS)
    return english / len(words) < 0.2


def needs_step1_ai(text: str, gate: dict) -> Optional[str]:
    """Why the AI should decide this prompt ("danger" or "not English"),
    or None when the rules' answer stands."""
    # 1. Danger: always the AI (never a ready-made line).
    if gate.get("missing") == "danger":
        return "danger"
    # 2. Not English and the rules would ask: their word lists are English.
    if not gate.get("enough") and looks_not_english(text):
        return "not English"
    return None


def step1_prompt(owner_text: str, asked_before: bool = False, tapped: Optional[dict] = None,
                 attached: str = "") -> str:
    """The Step 1 prompt with this person's words and notes filled in."""
    from decision_engine.checkup_v35 import VOICE_RULES, lavoo_facts_block
    # 1. The tap answers as one line, or None (the check-up page asks them later).
    tap_line = "; ".join(f"{k}: {v}" for k, v in (tapped or {}).items() if v) or "None"
    # 2. Fill each placeholder (the prompt holds JSON braces, so no str.format).
    filled = (STEP1_PROMPT
              .replace("[the owner's own words]", owner_text.strip()[:4000])
              .replace("[how long the business has been running; who does the work; where most customers are; or None]", tap_line)
              .replace("[a link, file names, or None]", attached or "None")
              .replace("[yes or no]", "yes" if asked_before else "no")
              .replace("[VOICE RULES]", VOICE_RULES)
              .replace("[LAVOO FACTS, if Lavoo is mentioned]", lavoo_facts_block(owner_text)))
    return filled


def parse_step1(answer: str) -> Optional[dict]:
    """{"enough": bool, "notEnough": str} from the AI's reply, or None if it
    is not that shape (then the rules' answer stands)."""
    # 1. The JSON object in the reply (it may come in ``` fences).
    match = re.search(r"\{.*\}", answer or "", re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return None
    # 2. Only a real yes or no counts (never a string like "false").
    if not isinstance(data.get("enough"), bool):
        return None
    line = str(data.get("notEnough") or "").strip()
    # 3. Asking needs Voo's line; without one the rules' answer stands.
    if not data["enough"] and not line:
        return None
    return {"enough": data["enough"], "notEnough": "" if data["enough"] else line}


async def step1_ai(ask: AskFn, owner_text: str, asked_before: bool = False) -> Optional[dict]:
    """The AI's Step 1 answer, or None when it could not be reached or read."""
    try:
        return parse_step1(await ask(step1_prompt(owner_text, asked_before)))
    except Exception as exc:  # the rules' answer stands
        logger.warning(f"[step1_ai] no answer ({exc!r}); keeping the rules' decision")
        return None
