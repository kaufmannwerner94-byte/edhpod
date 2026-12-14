#!/usr/bin/env python3
"""
Keep the queue full: write new posts with Claude when it runs low.

    python3 generate.py                  # top up to TARGET_DAYS if fewer than MIN_DAYS are queued
    python3 generate.py --days 2         # write 2 more posts regardless of the queue
    python3 generate.py --plan           # show what would be written, no API calls

Runs on GitHub Actions after every daily post (.github/workflows/generate-posts.yml)
and needs ANTHROPIC_API_KEY.

Every post goes through the same steps, and every fact in it comes from
Scryfall, never from a model's memory:

1. pick    Code offers the candidates (Commander staples, newest-set cards)
           and Claude chooses; for a combo Claude names the pieces and code
           looks each one up, checks legality and adds up the real price.
2. write   Claude writes editorial.json and the caption from the oracle text
           of every card the post names.
3. build   The normal build gates run (build_*.py, checks.py): cards exist,
           are Commander-legal, have current prices, captions carry the
           disclaimers. Slide text must fit the same lengths as past posts.
4. check   A separate call compares every claim with the oracle text. Any
           problem goes back to step 2; a post that still fails after two
           repairs is dropped and the run stops, so the queue never has a gap.
"""

import argparse
import datetime
import json
import os
import re
import shutil
import sys
from pathlib import Path

import build_card_post
import build_combo_post
import build_intro_post
import checks
import postkit
import queuekit
import scryfall

MODEL = "claude-opus-5-5"
MIN_DAYS = 7          # top up when fewer days than this are queued (today included)
TARGET_DAYS = 14      # ... until this many are
REPAIRS = 2           # write -> check rounds per pick
PICKS = 2             # different picks to try before giving up on a day
COMBO_BUDGET_USD = 20.0

SHARE = {"card-of-the-day": 0.5, "budget-combo": 0.25, "introduction": 0.25}
LABELS = {"card-of-the-day": "Card of the Day", "budget-combo": "Budget Combo",
          "introduction": "Introduction"}
BUILDERS = {"card-of-the-day": build_card_post.build, "budget-combo": build_combo_post.build,
            "introduction": build_intro_post.build}

# The longest text each slide field has held so far. Longer text overflows the
# templates, so these are hard limits, not style advice.
LIMITS = {
    "card-of-the-day": {"role": 24, "works_in": 42, "hook": 95, "reasons": 110,
                        "watch_out": 130, "question": 80},
    "budget-combo": {"combo_name": 24, "steps": 94, "role": 12, "swap": 125, "question": 80},
    "introduction": {"what_it_does": 155, "best_home": 110, "take": 122, "more_take": 115,
                     "question": 80},
}
CAPTION_BODY_MAX = 1500

FOOTER = ("Prices are daily estimates (Cardmarket via Scryfall) and move over time.\n"
          "Unofficial Fan Content. Not approved/endorsed by Wizards of the Coast.")
HASHTAGS = {
    "card-of-the-day": "#mtg #edh #commander #mtgcommander #magicthegathering #edhdeck #commanderdeck\n"
                       "#mtgdeckbuilding #budgetcommander #edhrec #mtgfinance #magicdeck\n"
                       "#mtgplayer #commanderformat",
    "budget-combo": "#mtg #edh #commander #mtgcommander #magicthegathering #mtgcombo #infinitecombo\n"
                    "#budgetcommander #budgetmagic #commanderdeck #mtgdeckbuilding #edhrec #magicdeck\n"
                    "#mtgplayer #commanderformat",
    "introduction": "#mtg #edh #commander #mtgcommander #magicthegathering %s\n"
                    "#newset #commanderdeck #mtgdeckbuilding #edhrec #magicdeck\n"
                    "#mtgplayer #commanderformat",
}


class GenerationError(Exception):
    """A post could not be produced; the message says why."""


# ---------------------------------------------------------------- Claude

def ask(client, system: str, prompt: str, schema: dict, effort: str = "high") -> dict:
    """One structured call. Returns the parsed JSON object."""
    response = client.beta.messages.create(
        model=MODEL,
        max_tokens=16000,
        # On a policy decline the API re-runs the request on a fallback model
        # inside the same call.
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        thinking={"type": "adaptive"},
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
        system=system,
        messages=[{"role": "user", "content": prompt}],
    )
    if response.stop_reason == "refusal":
        raise GenerationError("Claude declined the request")
    if response.stop_reason == "max_tokens":
        raise GenerationError("Claude ran out of output tokens")
    text = next((b.text for b in response.content if b.type == "text"), None)
    if text is None:
        raise GenerationError("Claude returned no text (stop_reason %s)" % response.stop_reason)
    return json.loads(text)


def obj(properties: dict) -> dict:
    return {"type": "object", "properties": properties,
            "required": list(properties), "additionalProperties": False}


STR = {"type": "string"}
STRS = {"type": "array", "items": STR}

SYSTEM = """You write posts for @edhpod, an Instagram account about Magic: The Gathering's Commander (EDH) format. Three formats rotate: Card of the Day (one staple explained), Budget Combo (a cheap infinite or game-winning combo), Introduction (cards from the newest set).

The audience knows the rules well and notices every mistake. Accuracy beats everything:
- Every statement about what a card does must follow from the oracle text you are given. Never rely on memory for card text, mana costs, power/toughness or rulings.
- Name only cards whose data you were given. Do not mention any other card anywhere.
- Never state prices in prose; the slides show live prices.
- When a combo or interaction has a catch (summoning sickness, timing, one opponent at a time, a cost), say so.

Style: plain, confident, concrete. Short sentences. No hype words, no emojis, no exclamation marks in prose. Write like an experienced player explaining something to a friend at the table. American English."""


# ---------------------------------------------------------------- history

def history() -> list:
    posts = []
    for folder in queuekit.all_posts():
        fmt = queuekit.format_of(folder)
        if fmt == "welcome":
            continue
        posts.append({
            "date": queuekit.date_of(folder), "format": fmt, "folder": folder,
            "editorial": json.loads((folder / "editorial.json").read_text(encoding="utf-8")),
            "caption": (folder / "caption.txt").read_text(encoding="utf-8"),
        })
    return posts


def featured_names(posts: list) -> set:
    """Every card a past post was about, lower-cased."""
    names = set()
    for post in posts:
        e = post["editorial"]
        if post["format"] == "card-of-the-day":
            names.add(e["card"])
        elif post["format"] == "budget-combo":
            names.update(e["combo_cards"])
        elif post["format"] == "introduction":
            names.add(e["card"])
            names.update(m["card"] for m in e["more"])
    return {n.lower() for n in names}


def next_format(formats: list, intro_possible: bool) -> str:
    """Keep roughly half Card of the Day, a quarter each of the others, and
    never the same format two days running."""
    window = formats[-8:]

    def deficit(fmt):
        return SHARE[fmt] * (len(window) + 1) - window.count(fmt)

    order = sorted(SHARE, key=lambda f: (-deficit(f), list(SHARE).index(f)))
    for fmt in order:
        if formats and fmt == formats[-1]:
            continue
        if fmt == "introduction" and not intro_possible:
            continue
        return fmt
    return "card-of-the-day"


# ---------------------------------------------------------------- facts

def card_facts(name: str, set_code: str = None) -> dict:
    data = scryfall.card(name, set_code=set_code)
    facts = scryfall.summarise(data)
    facts["power_toughness"] = ("%s/%s" % (data["power"], data["toughness"])
                                if data.get("power") is not None else None)
    return {k: facts[k] for k in ("name", "mana_cost", "cmc", "type_line", "oracle_text",
                                  "power_toughness", "color_identity", "set_name")}


def facts_block(facts: list) -> str:
    return json.dumps(facts, indent=1, ensure_ascii=False)


def newest_set_info() -> dict:
    newest = scryfall.newest_set()
    code = newest["code"]
    candidates = scryfall.search("e:%s r>=rare not:reprint f:commander" % code, limit=175)
    ub = bool(scryfall.search("e:%s is:ub" % code, limit=1))
    return {"code": code, "name": newest["name"], "candidates": candidates, "ub": ub}


def staple_candidates(used: set) -> list:
    pool = scryfall.search("f:commander game:paper -t:land usd<=30 -is:ub", limit=175)
    return [c for c in pool if c["name"].lower() not in used][:45]


def short(card: dict) -> str:
    return "%s | %s | %s" % (card["name"], card.get("mana_cost") or "", card.get("type_line"))


# ---------------------------------------------------------------- pick

def pick_card(client, posts, used, avoid) -> dict:
    candidates = [c for c in staple_candidates(used) if c["name"] not in avoid]
    if not candidates:
        raise GenerationError("no unused staples left to feature")
    recent = [{"card": p["editorial"]["card"], "role": p["editorial"]["role"]}
              for p in posts if p["format"] == "card-of-the-day"][-8:]
    prompt = (
        "Pick the card for the next Card of the Day post.\n\n"
        "Recent Card of the Day posts (vary the role and the color against these):\n%s\n\n"
        "Candidates, most-played first (name | mana cost | type):\n%s\n\n"
        "Choose one candidate exactly as written. Prefer a card most Commander players "
        "would want explained, with something real to say about how to use it well."
        % (json.dumps(recent, indent=1), "\n".join(short(c) for c in candidates)))
    choice = ask(client, SYSTEM, prompt, obj({"card": STR, "reason": STR}), effort="medium")
    if choice["card"] not in {c["name"] for c in candidates}:
        raise GenerationError("picked %r, which is not one of the candidates" % choice["card"])
    return {"card": choice["card"]}


def pick_intro(client, posts, used, avoid, newest) -> dict:
    candidates = [c for c in newest["candidates"]
                  if c["name"].lower() not in used and c["name"] not in avoid]
    names = {c["name"] for c in candidates}
    recent = [{"lead": p["editorial"]["card"], "more": [m["card"] for m in p["editorial"]["more"]]}
              for p in posts if p["format"] == "introduction"][-4:]
    listing = "\n\n".join("%s\n%s" % (short(c), json.dumps(scryfall.summarise(c)["oracle_text"]))
                          for c in candidates[:60])
    prompt = (
        "Pick the cards for the next Introduction post about %s, the newest set.\n\n"
        "Earlier Introduction posts about this set (do not repeat a theme):\n%s\n\n"
        "Unused rares and mythics, most-played first, with oracle text:\n\n%s\n\n"
        "Choose a lead card that a Commander player would build around or slot into many "
        "decks, and three more cards from this list that share its theme or color, so the "
        "post tells one story. Use names exactly as written."
        % (newest["name"], json.dumps(recent, indent=1), listing))
    choice = ask(client, SYSTEM, prompt, obj({"lead": STR, "more": STRS, "theme": STR}), effort="medium")
    picked = [choice["lead"]] + choice["more"]
    if len(choice["more"]) != 3 or len(set(picked)) != 4 or not set(picked) <= names:
        raise GenerationError("intro pick %r is not four distinct candidates" % picked)
    return {"card": choice["lead"], "more": choice["more"]}


def pick_combo(client, posts, avoid) -> dict:
    done = [{"combo": p["editorial"]["combo_name"], "cards": p["editorial"]["combo_cards"]}
            for p in posts if p["format"] == "budget-combo"]
    feedback = ""
    for _ in range(3):
        prompt = (
            "Propose the next Budget Combo post.\n\n"
            "Combos already posted (choose something clearly different, not a variant):\n%s\n%s\n\n"
            "Rules: a well-known, deterministic combo that works in Commander. Two core "
            "pieces (shown on the first slide) plus one to three support cards (a sacrifice "
            "outlet, the win condition, or a backup piece) so the list actually wins. "
            "Whole list under $%.0f. No cards on the Commander banned list. Roles are one or "
            "two words, at most 12 characters, e.g. Combo, Wins, Backup, Sac outlet, Starter. "
            "Use exact English card names."
            % (json.dumps(done, indent=1), feedback, COMBO_BUDGET_USD))
        choice = ask(client, SYSTEM, prompt, obj({
            "combo_cards": STRS,
            "support": {"type": "array", "items": obj({"card": STR, "role": STR})},
            "how_it_works": STR,
        }))
        try:
            return check_combo_pick(choice, avoid)
        except GenerationError as error:
            feedback = "\nYour previous proposal was rejected: %s. Propose a different combo." % error
    raise GenerationError("no usable combo after three proposals")


def check_combo_pick(choice: dict, avoid: set) -> dict:
    if len(choice["combo_cards"]) != 2:
        raise GenerationError("needs exactly two core pieces")
    support = choice["support"]
    if not 1 <= len(support) <= 3:
        raise GenerationError("needs one to three support cards")
    names = choice["combo_cards"] + [s["card"] for s in support]
    if len({n.lower() for n in names}) != len(names):
        raise GenerationError("a card is listed twice")
    if frozenset(n.lower() for n in choice["combo_cards"]) in avoid:
        raise GenerationError("that combo was already posted")
    total = 0.0
    for name in names:
        try:
            printing, _ = postkit.buyable(name)
        except (SystemExit, LookupError) as error:
            raise GenerationError("%s: %s" % (name, error))
        usd = (printing.get("prices") or {}).get("usd")
        if not usd:
            raise GenerationError("%s has no USD price" % name)
        total += float(usd)
    if total > COMBO_BUDGET_USD:
        raise GenerationError("the list costs $%.2f, over the $%.0f budget" % (total, COMBO_BUDGET_USD))
    for s in support:
        if len(s["role"]) > LIMITS["budget-combo"]["role"]:
            raise GenerationError("role %r is longer than 12 characters" % s["role"])
    return {"combo_cards": choice["combo_cards"],
            "decklist": [{"card": n, "role": "Combo"} for n in choice["combo_cards"]] + support}


# ---------------------------------------------------------------- write

def editorial_schema(fmt: str) -> dict:
    if fmt == "card-of-the-day":
        return obj({"role": STR, "works_in": STR, "hook": STR, "reasons": STRS,
                    "plays_well_with": STRS, "watch_out": STR, "question": STR})
    if fmt == "budget-combo":
        return obj({"combo_name": STR, "steps": STRS, "swap": STR, "question": STR})
    return obj({"what_it_does": STR, "best_home": STR, "take": STR,
                "more": {"type": "array", "items": obj({"card": STR, "take": STR})},
                "question": STR})


FORMAT_NOTES = {
    "card-of-the-day": (
        "Fields: role (what job the card does, at most {role} chars), works_in (which decks, "
        "at most {works_in}), hook (slide 1 headline, at most {hook}), reasons (exactly three, "
        "each at most {reasons}), plays_well_with (exactly three other real cards that pair "
        "well with it; give their exact names), watch_out (the honest downside, at most "
        "{watch_out}), question (asked to readers at the end, at most {question})."),
    "budget-combo": (
        "Fields: combo_name (ALL CAPS, at most {combo_name} chars, like INFINITE ELF TOKENS), "
        "steps (exactly three, each at most {steps} chars, together they must fully explain the "
        "loop), swap (one sentence on a cheaper or alternative piece among the list, at most "
        "{swap}), question (at most {question})."),
    "introduction": (
        "Fields: what_it_does (slide 1: mana value and what the lead card does, at most "
        "{what_it_does} chars), best_home (which decks want it, at most {best_home}), take (your "
        "verdict, at most {take}), more (the three other cards in the given order, each with a "
        "take of at most {more_take} chars that starts with its mana value), question (at most "
        "{question})."),
}


def write_post(client, fmt, posts, pick, facts, ub_line, set_tags, previous=None, problems=None):
    examples = [p for p in posts if p["format"] == fmt][-2:]
    shown = "\n\n".join(
        "EXAMPLE editorial.json:\n%s\nEXAMPLE caption.txt:\n%s"
        % (json.dumps(e["editorial"], indent=1, ensure_ascii=False), e["caption"])
        for e in examples)
    prompt = (
        "Write the next %s post.\n\n%s\n\n"
        "The post is about: %s\n\n"
        "Card data from Scryfall (the only source of truth):\n%s\n\n"
        "%s\n\n"
        "caption_body is the Instagram caption up to and including the closing question, "
        "which must be the same text as the question field. Three to six short paragraphs, "
        "at most %d characters. Do not add the price note, the disclaimer or hashtags; they "
        "are appended automatically.%s\n\n"
        "Earlier posts in this format, for tone and length:\n\n%s"
        % (LABELS[fmt], SYSTEM_RULE_NAMES, json.dumps(pick, ensure_ascii=False), facts_block(facts),
           FORMAT_NOTES[fmt].format(**LIMITS[fmt]), CAPTION_BODY_MAX,
           "" if not set_tags else "\n\nhashtags: one to three set-specific hashtags for this set, "
           "e.g. #startrek #mtgstartrek, written with the # sign, lowercase, no spaces.",
           shown))
    if previous:
        prompt += ("\n\nYour previous draft:\n%s\n\nIt was rejected for these reasons. Fix every "
                   "one and keep what was right:\n- %s"
                   % (json.dumps(previous, indent=1, ensure_ascii=False), "\n- ".join(problems)))
    schema = obj({"editorial": editorial_schema(fmt), "caption_body": STR,
                  **({"hashtags": STRS} if set_tags else {})})
    return ask(client, SYSTEM, prompt, schema)


SYSTEM_RULE_NAMES = ("Name no card in the caption or on the slides except the cards in the "
                     "card data below. For Card of the Day, the three plays_well_with cards "
                     "are added to the card data after you choose them, so describe them only "
                     "in general terms you are certain of, or not at all.")


def assemble(fmt, pick, draft, newest, ub_line) -> tuple:
    """editorial.json and caption.txt as they go into the queue."""
    e = draft["editorial"]
    editorial = {"number": "1 / 3"}
    if fmt == "card-of-the-day":
        editorial.update({"card": pick["card"], **e})
    elif fmt == "budget-combo":
        editorial.update({"combo_name": e["combo_name"], "combo_cards": pick["combo_cards"],
                          "steps": e["steps"], "decklist": pick["decklist"], "swap": e["swap"],
                          "question": e["question"]})
    else:
        editorial.update({"set_code": newest["code"], "card": pick["card"],
                          "what_it_does": e["what_it_does"], "best_home": e["best_home"],
                          "take": e["take"], "more": e["more"], "question": e["question"]})
    footer = FOOTER + ("\n" + ub_line if ub_line else "")
    tags = HASHTAGS[fmt]
    if fmt == "introduction":
        set_tags = [t for t in draft.get("hashtags", []) if re.fullmatch(r"#[a-z0-9]{2,30}", t)][:3]
        tags = tags % " ".join(set_tags + (["#universesbeyond"] if ub_line else []))
        tags = re.sub(r" +", " ", tags).replace(" \n", "\n")
    caption = "%s\n\n%s\n\n%s\n" % (draft["caption_body"].strip(), footer, tags)
    return editorial, caption


def shape_problems(fmt, pick, editorial, caption) -> list:
    """What the slides and the queue need, checked before anything is built."""
    problems = []
    limits = LIMITS[fmt]

    def limit(field, text, key=None):
        key = key or field
        if len(text) > limits[key]:
            problems.append("%s is %d characters, limit %d: %r" % (field, len(text), limits[key], text))

    if fmt == "card-of-the-day":
        for field in ("role", "works_in", "hook", "watch_out"):
            limit(field, editorial[field])
        if len(editorial["reasons"]) != 3:
            problems.append("reasons must have exactly three entries")
        for r in editorial["reasons"]:
            limit("reasons", r)
        partners = editorial["plays_well_with"]
        if len(partners) != 3 or len({p.lower() for p in partners}) != 3:
            problems.append("plays_well_with must name three different cards")
        if pick["card"].lower() in {p.lower() for p in partners}:
            problems.append("plays_well_with must not include the featured card itself")
    elif fmt == "budget-combo":
        limit("combo_name", editorial["combo_name"])
        if editorial["combo_name"] != editorial["combo_name"].upper():
            problems.append("combo_name must be ALL CAPS")
        if len(editorial["steps"]) != 3:
            problems.append("steps must have exactly three entries")
        for s in editorial["steps"]:
            limit("steps", s)
        limit("swap", editorial["swap"])
    else:
        for field in ("what_it_does", "best_home", "take"):
            limit(field, editorial[field])
        if [m["card"] for m in editorial["more"]] != pick["more"]:
            problems.append("more must be exactly these cards in this order: %s" % pick["more"])
        for m in editorial["more"]:
            limit("more take", m["take"], "more_take")
    limit("question", editorial["question"])
    body = caption.split(FOOTER)[0].strip()
    if len(body) > CAPTION_BODY_MAX:
        problems.append("caption_body is %d characters, limit %d" % (len(body), CAPTION_BODY_MAX))
    if not body.endswith(editorial["question"].strip()):
        problems.append("caption_body must end with the question, word for word")
    return problems


# ---------------------------------------------------------------- check

CHECK_SCHEMA = obj({"problems": STRS})


def fact_check(client, fmt, editorial, caption, facts) -> list:
    prompt = (
        "Fact-check this %s post before it is published without human review.\n\n"
        "Card data from Scryfall:\n%s\n\neditorial.json (slide text):\n%s\n\ncaption:\n%s\n\n"
        "List every problem, each as one sentence saying what is wrong and what is right:\n"
        "- a statement about a card that its oracle text, mana cost, type or power/toughness "
        "contradicts or does not support;\n"
        "- a rules interaction or combo step that does not work as described, or a missing "
        "catch a careful player would point out (summoning sickness, timing, targets);\n"
        "- a combo whose steps do not actually loop or do not win with the listed cards;\n"
        "- any card named in the caption or on the slides that is not in the card data;\n"
        "- a price stated in the caption;\n"
        "- the closing question differing between the slide and the caption.\n"
        "Opinions and deckbuilding advice are fine if they are reasonable. Return an empty "
        "list if there is nothing to fix."
        % (LABELS[fmt], facts_block(facts), json.dumps(editorial, indent=1, ensure_ascii=False),
           caption))
    return ask(client, SYSTEM, prompt, CHECK_SCHEMA)["problems"]


# ---------------------------------------------------------------- one post

def gather_facts(fmt, pick, editorial, newest) -> list:
    if fmt == "card-of-the-day":
        return [card_facts(pick["card"])] + [card_facts(n) for n in editorial.get("plays_well_with", [])]
    if fmt == "budget-combo":
        return [card_facts(d["card"]) for d in pick["decklist"]]
    return [card_facts(n, newest["code"]) for n in [pick["card"]] + pick["more"]]


def build(fmt, date, editorial, caption) -> Path:
    """Write the post into the queue and run its build gates. Removes it again on failure."""
    folder = queuekit.QUEUE / ("%s-%s" % (date, fmt))
    if folder.exists():
        raise GenerationError("%s already exists" % folder.name)
    folder.mkdir(parents=True)
    try:
        (folder / "editorial.json").write_text(
            json.dumps(editorial, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        (folder / "caption.txt").write_text(caption, encoding="utf-8")
        BUILDERS[fmt](folder / "editorial.json")
        facts = json.loads((folder / "facts.json").read_text(encoding="utf-8"))
        problems = checks.caption_problems(caption) + checks.ub_problems(caption, facts)
        if problems:
            raise GenerationError("; ".join(problems))
    except BaseException as error:
        shutil.rmtree(folder, ignore_errors=True)
        if isinstance(error, (SystemExit, LookupError)):
            raise GenerationError(str(error))
        raise
    return folder


def make_post(client, fmt, date, posts, newest) -> Path:
    used = featured_names(posts)
    done_combos = {frozenset(n.lower() for n in p["editorial"]["combo_cards"])
                   for p in posts if p["format"] == "budget-combo"}
    ub_line = None
    if fmt == "introduction" and newest["ub"]:
        ub_line = UB_LINES.get(newest["name"].split(":")[0])
        if not ub_line:
            raise GenerationError("%s is Universes Beyond and has no acknowledgement line in "
                                  "UB_LINES yet" % newest["name"])
    avoid, last_error = set(), None
    for attempt in range(1, PICKS + 1):
        if fmt == "card-of-the-day":
            pick = pick_card(client, posts, used, avoid)
        elif fmt == "budget-combo":
            pick = pick_combo(client, posts, done_combos | {frozenset(avoid)})
        else:
            pick = pick_intro(client, posts, used, avoid, newest)
        print("  pick %d   %s" % (attempt, json.dumps(pick, ensure_ascii=False)))
        draft, problems = None, []
        for round_ in range(REPAIRS + 1):
            # On a repair round the writer also sees the cards its last draft
            # paired the featured card with, so it can fix claims about them.
            try:
                base_facts = gather_facts(fmt, pick, (draft or {}).get("editorial", {}), newest)
            except LookupError:
                base_facts = gather_facts(fmt, pick, {}, newest)
            draft = write_post(client, fmt, posts, pick, base_facts, ub_line,
                               fmt == "introduction", draft, problems)
            editorial, caption = assemble(fmt, pick, draft, newest, ub_line)
            problems = shape_problems(fmt, pick, editorial, caption)
            if not problems:
                try:
                    facts = gather_facts(fmt, pick, editorial, newest)
                except LookupError as error:
                    problems = ["a card name is not on Scryfall: %s" % error]
            if not problems:
                problems = fact_check(client, fmt, editorial, caption, facts)
            if not problems:
                try:
                    return build(fmt, date, editorial, caption)
                except GenerationError as error:
                    problems = ["the build failed: %s" % error]
            print("  round %d  %d problem(s): %s" % (round_ + 1, len(problems), " | ".join(problems)[:600]))
        last_error = problems
        avoid.add(pick.get("card") or "")
        if fmt == "budget-combo":
            avoid = set(n.lower() for n in pick["combo_cards"])
    raise GenerationError("%s for %s still has problems after %d picks: %s"
                          % (LABELS[fmt], date, PICKS, " | ".join(last_error or [])))


# Universes Beyond sets need a rights acknowledgement in the caption (see
# COMPLIANCE.md). Add a line here before an Introduction covers a new UB set;
# the generator refuses to write one without it.
UB_LINES = {
    "Star Trek": "Star Trek and related marks are the property of CBS Studios. Fan commentary "
                 "only, not affiliated with CBS or Paramount.",
}


# ---------------------------------------------------------------- main

def output(**values) -> None:
    target = os.environ.get("GITHUB_OUTPUT")
    for key, value in values.items():
        print("  output %s=%s" % (key, value))
        if target:
            with open(target, "a", encoding="utf-8") as handle:
                handle.write("%s=%s\n" % (key, value))


def covered_days(today: str) -> int:
    """Consecutive days from today that already have a post, published or not.
    Only a rejected post leaves its day open."""
    by_date = {queuekit.date_of(f): f for f in queuekit.all_posts()}
    day, count = datetime.date.fromisoformat(today), 0
    while by_date.get(day.isoformat()) and queuekit.status(by_date[day.isoformat()]) != "rejected":
        count += 1
        day += datetime.timedelta(days=1)
    return count


def plan(days: int, force: bool) -> tuple:
    today = queuekit.today_utc()
    runway = covered_days(today)
    if force:
        count = days
    elif runway >= MIN_DAYS:
        return runway, []
    else:
        count = TARGET_DAYS - runway
    first = datetime.date.fromisoformat(today) + datetime.timedelta(days=runway)
    return runway, [(first + datetime.timedelta(days=i)).isoformat() for i in range(count)]


def main() -> int:
    parser = argparse.ArgumentParser(description="Write new EDHPod posts with Claude")
    parser.add_argument("--days", type=int, default=0, help="write this many posts regardless of the queue")
    parser.add_argument("--plan", action="store_true", help="show the plan, call nothing")
    args = parser.parse_args()

    runway, dates = plan(args.days, args.days > 0)
    print("runway    %d day(s) queued from today" % runway)
    output(runway=runway)
    if not dates:
        print("enough posts queued (minimum %d), nothing to do" % MIN_DAYS)
        output(created=0, summary="")
        return 0

    posts = history()
    newest = newest_set_info()
    formats = [p["format"] for p in posts]
    used = featured_names(posts)
    print("newest    %s (%s)%s" % (newest["name"], newest["code"], ", Universes Beyond" if newest["ub"] else ""))

    if args.plan:
        for date in dates:
            intro_ok = sum(c["name"].lower() not in used for c in newest["candidates"]) >= 4
            fmt = next_format(formats, intro_ok)
            formats.append(fmt)
            print("  %s  %s" % (date, LABELS[fmt]))
        return 0

    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("::warning::ANTHROPIC_API_KEY is not set, so no posts can be written")
        output(created=0, summary="", error="ANTHROPIC_API_KEY is not set")
        return 0

    import anthropic  # only needed when actually writing
    client = anthropic.Anthropic()

    created = []
    for date in dates:
        used = featured_names(posts)
        intro_ok = sum(c["name"].lower() not in used for c in newest["candidates"]) >= 4
        fmt = next_format([p["format"] for p in posts], intro_ok)
        print("\n%s  %s" % (date, LABELS[fmt]))
        try:
            folder = make_post(client, fmt, date, posts, newest)
        except (GenerationError, anthropic.APIError, ValueError) as error:
            print("::error::%s: %s" % (date, error))
            output(created=len(created), summary=" · ".join(created),
                   error=("%s: %s" % (date, error)).replace("\n", " ")[:500])
            return 1
        editorial = json.loads((folder / "editorial.json").read_text(encoding="utf-8"))
        title = editorial.get("card") or editorial.get("combo_name")
        print("  queued   %s (%s)" % (folder.name, title))
        created.append("%s %s: %s" % (date[5:], LABELS[fmt], title))
        posts = history()

    output(created=len(created), summary=" · ".join(created))
    return 0


if __name__ == "__main__":
    sys.exit(main())
