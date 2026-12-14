"""Enrich Apple Pay transactions in Firefly III with a local Ollama model; review flags on Discord.

Firefly webhook (STORE_TRANSACTION) -> classify with Ollama -> PUT back to Firefly -> ping Discord if unsure.
Replying to a ping corrects the transaction. Transactions tagged `ask` (money received or sent) are pinged
as-is: the reply becomes the description and the model picks only the category; a party that nearly always gets
one name is booked with it, unpinged. Other money sent is booked with a guessed name, so a reply only fixes it.
An `ask` sent to or received from OWNER_NAME is half of an own transfer: the two halves are merged into one Firefly
transfer. A half left alone is pinged, and the reply names the account that replaces OWNER_NAME. See README.md.
"""
import asyncio
import difflib
import hashlib
import hmac
import json
import logging
import os
import re
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from string import Template

import aiohttp
import discord
from aiohttp import web

env = os.environ.get
FIREFLY_URL = env("FIREFLY_URL", "http://app:8080")
FIREFLY_PUBLIC_URL = env("FIREFLY_PUBLIC_URL", "http://localhost")
FIREFLY_TOKEN = env("FIREFLY_TOKEN", "")
WEBHOOK_SECRET = env("WEBHOOK_SECRET", "")
OLLAMA_URL = env("OLLAMA_URL", "http://host.docker.internal:11434")
OLLAMA_MODEL = env("OLLAMA_MODEL", "qwen3:8b")
CONFIDENCE_MIN = float(env("CONFIDENCE_MIN", "0.7"))
LOCALE = env("LOCALE", "")  # e.g. "Germany (currency EUR)": helps the model place local brands
DISCORD_TOKEN = env("DISCORD_TOKEN", "")
DISCORD_CHANNEL_ID = int(env("DISCORD_CHANNEL_ID") or 0)
DISCORD_USER_ID = int(env("DISCORD_USER_ID") or 0)
OWNER_NAME = env("OWNER_NAME", "")  # your name as banks print it: money sent to / received from it is an own transfer

TAG = "applepay"
PENDING = "Apple Pay pending"  # placeholder expense account the Shortcut books to
ASK = "ask"  # tag: ping on Discord, the reply is the description (e.g. eWallet money received, bank transfer sent)
REVIEWED = "reviewed"  # tag: the owner's reply corrected this tap; its label and merchant outrank model guesses
NO_BUDGET = "(none)"
CACHE_SECONDS = 3600
PAIR_WINDOW = timedelta(minutes=2)  # max gap between the sent and received notification of one own transfer
PAIR_WAIT = 150  # seconds a half waits for its other half before it is pinged: PAIR_WINDOW + slack for its webhook
DUP_GAP = timedelta(seconds=10)  # max gap between two copies of one notification: the phone ran its automation twice
USUAL_MIN = 3  # uses of one name before a party gets it without asking (or a merchant its label, unreviewed)
RAW_CUTOFF = 0.85  # tuning knob: how alike two raw strings (digits, punctuation dropped) must be to be one shop
MERCHANTS_SHOWN = 40  # merchants in the classify prompt: the ones most like the raw string
NUM_CTX = 8192  # Ollama context tokens; Ollama cuts a longer prompt silently, so ollama() warns near it
# what the model may take a payee for -> the label guessed for money sent to it (Meal: by the hour). On 24 past
# payments, payee history then this got 20 right; the 4 misses were one-offs (a gift, a movie ticket).
PAYEE_KINDS = {"a person": "Meal", "restaurant, food stall or food delivery": "Meal", "coffee, tea or juice shop": "Drinks",
               "petrol station": "Fuel", "car park": "Parking", "something else": "Meal"}
HISTORY = timedelta(days=365)  # how far back labels, merchants and raw strings are learned from
SWEEP_EVERY = 900  # seconds between sweeps for taps a webhook missed or failed on
ASK_EVERY = 96  # sweeps between pings again for unanswered `ask`s: daily
CLASSIFY, CORRECT, NAMED, GUESS = re.split(r"\n=== \w+ ===\n", Path(__file__).with_name("prompt.txt").read_text(encoding="utf-8"))
log = logging.getLogger("ai")


# ---------- pure logic (tested in test_bot.py) ----------

def verify_signature(secret, header, body):
    """Firefly signs `<t>.<body>` with HMAC-SHA3-256; header is `t=<t>,v1=<hex>`."""
    parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
    if not secret or "t" not in parts or "v1" not in parts:
        return False
    expected = hmac.new(secret.encode(), parts["t"].encode() + b"." + body, hashlib.sha3_256).hexdigest()
    return hmac.compare_digest(expected, parts["v1"])


def norm(s):
    return " ".join((s or "").replace("’", "'").casefold().split())


def match_name(name, names):
    """Existing spelling of `name` among `names`, ignoring case, spacing and curly apostrophes."""
    n = norm(name)
    return next((x for x in names if norm(x) == n), None) if n else None


def parse_raw(tx):
    m = re.search(r"raw:\s*(.*?)\s*\|\s*card:", tx.get("notes") or "")  # Shortcuts pads variables unevenly
    return m.group(1) if m else tx["description"]


def raw_key(raw):
    """A raw string without digits, punctuation or extra spaces: "MCD MAIN ST. 0423" -> "mcd main st"."""
    return " ".join(re.sub(r"[\W\d_]+", " ", norm(raw)).split())


def known_merchant(raw, ctx):
    """The merchant history books `raw` to, else None: the same raw string, else the same without digits and
    punctuation (another branch or terminal), else the closest such one (>= RAW_CUTOFF)."""
    known = ctx["raw_merchant"]  # best first: reviewed, then newest
    if norm(raw) in known:
        return known[norm(raw)]
    keys = {}
    for r, m in known.items():
        keys.setdefault(raw_key(r), m)
    keys.pop("", None)  # all digits/punctuation: nothing to compare
    key = raw_key(raw)
    hit = ([key] if key in keys else difflib.get_close_matches(key, keys, n=1, cutoff=RAW_CUTOFF)) if key else []
    return keys[hit[0]] if hit else None


def foreign_paid(tx):
    """The tap's amount as Wallet showed it (`| amount:` in its notes) when its currency is not the account's,
    else None: the Shortcut keeps only the digits, so ¥1,200 is booked as 1200 of the account's currency."""
    m = re.search(r"\|\s*amount:\s*(.*\S)", tx.get("notes") or "")
    if not m:
        return None
    unit = re.sub(r"[\d.,'\s+-]", "", m.group(1)).casefold()  # "¥1,200" -> "¥", "MYR 12.50" -> "myr"
    home = {(tx.get(k) or "").casefold() for k in ("currency_symbol", "currency_code")}
    return m.group(1) if unit and unit not in home else None


def is_unprocessed(tx):
    """A tap nothing has labelled yet: still on PENDING, no category. A category alone is no marker: a label can
    map to none."""
    return TAG in (tx.get("tags") or []) and tx["destination_name"] == PENDING and not tx.get("category_name")


def party(tx):
    """Who the money went to or came from."""
    return tx["destination_name"] if tx["type"] == "withdrawal" else tx["source_name"]


def is_unanswered(tx):
    """An `ask` nobody named yet: the Shortcut books the party as its description."""
    return ASK in (tx.get("tags") or []) and not tx.get("category_name") and norm(tx["description"]) == norm(party(tx))


def when(tx, fmt="%a %H:%M"):
    # ponytail: uses the offset Firefly returns (its TZ), no tz conversion needed
    return datetime.fromisoformat(tx["date"]).strftime(fmt)


def money(tx):
    return f"{tx.get('currency_symbol') or ''}{abs(float(tx['amount'])):.2f}"


def meal_for(hour):
    # ponytail: fixed boundaries from this user's history; tune here if meal times shift
    return "Breakfast" if 5 <= hour < 11 else "Lunch" if 11 <= hour < 17 else "Dinner"


def kind(label):
    """Breakfast/Lunch/Dinner are one kind: the hour decides which."""
    return "Meal" if norm(label) in ("meal", "breakfast", "lunch", "dinner") else label


def dominant(votes, least=USUAL_MIN):
    """The most common key of Counter `votes` if it has >= 80% of them and >= `least` uses, else None."""
    top, n = (votes.most_common(1) or [(None, 0)])[0]
    return top if n >= least and n >= 0.8 * sum(votes.values()) else None


def build_context(merchants, categories, budgets, splits):
    """History -> label map (most common category/budget per description), each merchant's dominant
    label kind, counts, examples (newest first), raw string -> merchant."""
    tags = lambda t: t.get("tags") or []
    # a tap still on PENDING has no merchant to teach; `ask`: own flow
    done = [t for t in splits if t["destination_name"] != PENDING and ASK not in tags(t)]
    combos, by_merchant, reviewed = defaultdict(Counter), defaultdict(Counter), defaultdict(Counter)
    by_category = defaultdict(Counter)
    for t in done:
        combos[t["description"]][(t.get("category_name"), t.get("budget_name"))] += 1
        if t.get("category_name"):
            by_category[t["category_name"]][t.get("budget_name")] += 1
        by_merchant[t["destination_name"]][kind(t["description"])] += 1
        if REVIEWED in tags(t):
            reviewed[t["destination_name"]][kind(t["description"])] += 1
    # the owner's reviews alone decide, one is enough; else USUAL_MIN guesses must agree, so one can't lock a label
    merchant_kind = {m: k for m, c in by_merchant.items()
                     if (k := dominant(reviewed[m], 1) if reviewed[m] else dominant(c))}
    recent = sorted(done, key=lambda t: t["date"], reverse=True)
    raw_merchant = {}  # best first: a reviewed tap beats a guess whatever its date, then the newest wins
    for t in sorted(recent, key=lambda t: REVIEWED not in tags(t)):  # stable: newest first within each
        if TAG in tags(t):
            raw_merchant.setdefault(norm(parse_raw(t)), t["destination_name"])
    return {
        "merchants": [m for m in merchants if m != PENDING],
        "categories": categories,
        "budgets": budgets + [NO_BUDGET],
        "label_map": {label: c.most_common(1)[0][0] for label, c in combos.items()},
        "counts": {label: sum(c.values()) for label, c in combos.items()},
        "category_budget": {cat: c.most_common(1)[0][0] for cat, c in by_category.items()},  # for money sent
        "merchant_kind": merchant_kind,
        "seen": set(by_merchant),  # merchants with withdrawal history
        "examples": recent,
        "raw_merchant": raw_merchant,
    }


def named_labels(splits, tx_type):
    """Past named `ask` transactions of one type -> {name: most common category}. Sent and received
    money keep separate histories."""
    combos = defaultdict(Counter)
    for t in splits:
        if t["type"] == tx_type:
            combos[t["description"]][t.get("category_name")] += 1
    return {name: c.most_common(1)[0][0] for name, c in combos.items()}


def usual_name(tx, splits):
    """The name tx's party nearly always gets among past named `ask` splits (>= USUAL_MIN uses, >= 80%), else None."""
    return dominant(Counter(t["description"] for t in splits
                            if t["type"] == tx["type"] and norm(party(t)) == norm(party(tx))))


def payee_kind(tx, splits):
    """The label kind tx's party most often got among past named `ask` splits, else None."""
    kinds = Counter(kind(t["description"]) for t in splits if t["type"] == tx["type"] and norm(party(t)) == norm(party(tx)))
    return kinds.most_common(1)[0][0] if kinds else None


def by_clock(label, tx):
    return meal_for(datetime.fromisoformat(tx["date"]).hour) if kind(label) == "Meal" else label


def is_own(tx):
    """An `ask` half of a transfer between your own accounts: sent to you, or received from you."""
    return bool(OWNER_NAME) and ASK in (tx.get("tags") or []) and norm(party(tx)) == norm(OWNER_NAME)


def own_partner(tx, candidates):
    """The other half of own transfer `tx` among {group_id: split}: opposite type, same amount, within
    PAIR_WINDOW, closest in time. -> (group_id, split) or None."""
    at = datetime.fromisoformat(tx["date"])
    gap = lambda c: abs(datetime.fromisoformat(c["date"]) - at)
    hits = [(gid, c) for gid, c in candidates.items()
            if c["type"] != tx["type"] and is_own(c) and abs(float(c["amount"]) - float(tx["amount"])) < 0.005
            and gap(c) <= PAIR_WINDOW]
    return min(hits, key=lambda h: gap(h[1]), default=None)


def own_twin(group_id, tx, live, booked):
    """Is own-transfer half `tx` a second copy of one notification? Yes when an earlier half among {group_id: split}
    `live`, or one already merged (`booked`), has its type, accounts, amount and text, DUP_GAP apart at most."""
    at = datetime.fromisoformat(tx["date"])
    ends = lambda t: (str(t.get("source_id")), str(t.get("destination_id")))
    same = lambda c: (c["type"] == tx["type"] and ends(c) == ends(tx) and parse_raw(c) == parse_raw(tx)
                      and abs(float(c["amount"]) - float(tx["amount"])) < 0.005
                      and abs(datetime.fromisoformat(c["date"]) - at) <= DUP_GAP)
    return any(gid < group_id and same(c) for gid, c in live.items()) or any(map(same, booked))


def own_ends(tx, account):
    """Lone own-transfer half + the (id, name) asset account replacing OWNER_NAME -> (source, destination)."""
    if tx["type"] == "withdrawal":
        return (tx["source_id"], tx["source_name"]), account
    return account, (tx["destination_id"], tx["destination_name"])


def split_reply(reply):
    """`name / category` -> (name, category); a plain `name` -> (name, None). Splits on the last slash."""
    name, sep, category = reply.rpartition("/")
    return (name.strip(), category.strip()) if sep and name.strip() and category.strip() else (reply.strip(), None)


def fields(description, merchant, category, budget):
    return {"description": description, "destination_name": merchant, "category_name": category,
            "budget_name": None if budget in (None, NO_BUDGET) else budget}


def confidence(result):
    """0..1; some models answer 62 for 0.62."""
    return result["confidence"] / 100 if result["confidence"] > 1 else result["confidence"]


def finalize(result, ctx, hour):
    """Model output -> (Firefly fields, flag reasons).
    History beats the model: a known merchant keeps its usual label, meals are named by the hour,
    and known labels take category/budget from history."""
    if not result["description"].strip() or not result["merchant"].strip():
        raise ValueError(f"empty description or merchant: {result}")
    reasons = []
    merchant = match_name(result["merchant"], ctx["merchants"]) or result["merchant"].strip()
    if merchant not in ctx["seen"]:  # also an existing expense account with no history: nothing to check against
        reasons.append("new merchant")
    desc = kind(ctx["merchant_kind"].get(merchant) or result["description"].strip())
    if desc == "Meal":
        desc = meal_for(hour)
    label = match_name(desc, ctx["label_map"])
    if label:
        category, budget = ctx["label_map"][label]
    else:
        label, category, budget = desc, result["category"], result["budget"]
        reasons.append("new label")
    if category is not None and category not in ctx["categories"]:
        category = None
        reasons.append("unknown category")
    if confidence(result) < CONFIDENCE_MIN:
        reasons.append("low confidence")
    return fields(label, merchant, category, budget), reasons


def remembered(raw, ctx, hour):
    """Firefly fields for a raw string history already settles, else None: the model is needed."""
    merchant = known_merchant(raw, ctx)
    label = ctx["merchant_kind"].get(merchant)
    if not label:
        return None
    f, reasons = finalize({"description": label, "merchant": merchant, "category": None, "budget": None, "confidence": 1}, ctx, hour)
    return None if reasons else f


def apply_correction(tx, patch, ctx):
    """Merge a reply-derived patch into the transaction's current values -> Firefly fields."""
    current = {"description": tx["description"], "merchant": tx["destination_name"],
               "category": tx.get("category_name"), "budget": tx.get("budget_name") or NO_BUDGET}
    # the model often echoes unchanged values; drop them so they don't block the label map
    patch = {k: v for k, v in patch.items() if k in current and v and norm(v) != norm(current[k])}
    desc = patch.get("description", current["description"])
    label = match_name(desc, ctx["label_map"]) or desc.strip()
    merchant = patch.get("merchant", current["merchant"])
    merchant = match_name(merchant, ctx["merchants"]) or merchant.strip()
    category, budget = current["category"], current["budget"]
    if "description" in patch and label in ctx["label_map"]:
        category, budget = ctx["label_map"][label]
    category = patch.get("category", category)
    budget = patch.get("budget", budget)
    return fields(label, merchant, category, budget)


def direct_patch(reply, ctx):
    """A reply that is just one known label, merchant, category or budget (first match wins) -> its patch, else
    None: the model is needed."""
    for key, names in (("description", ctx["label_map"]), ("merchant", ctx["merchants"]),
                       ("category", ctx["categories"]), ("budget", ctx["budgets"])):
        hit = match_name(reply, names)
        if hit:
            return {key: hit}
    return None


def summary(group_id, tx, f, raw):
    lines = [f"{money(tx)} · {when(tx)} · {tx['source_name']}"]
    if f:
        lines.append(f"{f['description']} @ {f['destination_name']} ({f['category_name'] or '-'} / {f['budget_name'] or '-'})")
    lines += [f'raw: "{raw}"', f"{FIREFLY_PUBLIC_URL}/transactions/show/{group_id}"]
    return "\n".join(lines)


def txn_id(text):
    m = re.search(r"/transactions/show/(\d+)", text or "")
    return int(m.group(1)) if m else None


def labels_text(ctx):
    top = sorted(ctx["counts"], key=ctx["counts"].get, reverse=True)[:40]
    return "\n".join(f"- {l} -> {ctx['label_map'][l][0] or '-'} / {ctx['label_map'][l][1] or NO_BUDGET} "
                     f"({ctx['counts'][l]}x)" for l in top) or "(none yet)"


def example(t):
    return (f"{when(t)} {money(t)} -> {t['description']} @ {t['destination_name']}"
            + (f' (raw "{parse_raw(t)}")' if TAG in (t.get("tags") or []) else ""))


def classify_prompt(tx, raw, ctx):
    """Only the history like this raw string: MERCHANTS_SHOWN merchants, 10 similar examples + the newest, 30 lines.
    finalize still matches the model's merchant against them all."""
    key = raw_key(raw)
    sim = lambda s: difflib.SequenceMatcher(None, key, raw_key(s)).ratio() if key else 0
    # ponytail: O(history) ratios per tap, fine for a year of taps; index raw keys by word if it gets slow
    merchants = ctx["merchants"]
    if len(merchants) > MERCHANTS_SHOWN:
        booked = defaultdict(list)
        for r, m in ctx["raw_merchant"].items():
            booked[m].append(r)
        merchants = sorted(merchants, key=lambda m: max(map(sim, [m, *booked[m]])), reverse=True)[:MERCHANTS_SHOWN]
    taps = [t for t in ctx["examples"] if TAG in (t.get("tags") or [])]
    similar = [t for t in sorted(taps, key=lambda t: sim(parse_raw(t)), reverse=True)[:10] if sim(parse_raw(t)) > 0]
    shown = similar + [t for t in ctx["examples"] if t not in similar][:30 - len(similar)]
    return Template(CLASSIFY).safe_substitute(
        locale=f" in {LOCALE}" if LOCALE else "",
        raw=raw, amount=money(tx), when=when(tx, "%A %H:%M"), account=tx["source_name"],
        labels=labels_text(ctx), merchants=", ".join(sorted(merchants)),
        examples="\n".join(map(example, shown)) or "(none yet)")


def correct_prompt(tx, raw, reply, ctx):
    return Template(CORRECT).safe_substitute(
        description=tx["description"], merchant=tx["destination_name"], category=tx.get("category_name") or "-",
        budget=tx.get("budget_name") or NO_BUDGET, raw=raw, reply=reply,
        labels=labels_text(ctx), merchants=", ".join(sorted(ctx["merchants"])))


def named_prompt(tx, name, labels):
    sent = tx["type"] == "withdrawal"
    return Template(NAMED).safe_substitute(
        locale=f" in {LOCALE}" if LOCALE else "", name=name, direction="sent" if sent else "received",
        party=f"to: {tx['destination_name']}" if sent else f"from: {tx['source_name']}", amount=money(tx),
        raw=parse_raw(tx), labels="\n".join(f"- {n} -> {c}" for n, c in labels.items()) or "(none yet)")


def guess_prompt(tx):
    return Template(GUESS).safe_substitute(payee=party(tx), amount=money(tx), raw=parse_raw(tx), kinds="; ".join(PAYEE_KINDS))


def schema(ctx, correction=False):
    props = {"description": {"type": "string"}, "merchant": {"type": "string"},
             "category": {"type": "string", "enum": ctx["categories"]},
             "budget": {"type": "string", "enum": ctx["budgets"]}}
    if correction:
        return {"type": "object", "properties": props}
    # `shop` first: naming what the business sells before labelling stops "every tap at 19:00 is Dinner"
    props = {"shop": {"type": "string"}, "merchant": props["merchant"], "description": props["description"],
             "category": props["category"], "budget": props["budget"], "confidence": {"type": "number"}}
    return {"type": "object", "properties": props, "required": list(props)}


# ---------- I/O ----------

class Bot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self.ctx, self.ctx_at, self.tasks = None, 0.0, set()
        self.pairing, self.merged = asyncio.Lock(), set()  # own transfers: one pairing at a time, merged group ids
        # ponytail: merged halves kept in memory (2 per own transfer) to spot a late copy; a restart forgets them
        self.booked = []

    def spawn(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def setup_hook(self):
        self.web = aiohttp.ClientSession()  # not self.http: discord.Client owns that name
        app = web.Application()
        app.router.add_post("/hook", self.hook)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", 8000).start()
        self.spawn(self.sweep_loop())

    # --- Firefly ---

    async def ff(self, method, path, **kw):
        headers = {"Authorization": f"Bearer {FIREFLY_TOKEN}", "Accept": "application/json"}
        async with self.web.request(method, f"{FIREFLY_URL}/api/v1{path}", headers=headers,
                                    timeout=aiohttp.ClientTimeout(total=30), **kw) as r:
            text = await r.text()
            if r.status >= 400:
                raise RuntimeError(f"Firefly {r.status}: {text[:300]}")
            return json.loads(text) if text else None  # DELETE answers 204, no body

    async def ff_all(self, path, params):
        out, page = [], 1
        while True:
            d = await self.ff("GET", path, params={**params, "limit": 100, "page": page})
            out += d["data"]
            if page >= d["meta"]["pagination"]["total_pages"]:
                return out
            page += 1

    async def context(self):
        if self.ctx and time.monotonic() - self.ctx_at < CACHE_SECONDS:
            return self.ctx
        names = lambda items: [i["attributes"]["name"] for i in items]
        merchants = names(await self.ff_all("/accounts", {"type": "expense"}))
        categories = names(await self.ff_all("/categories", {}))
        budgets = names([b for b in await self.ff_all("/budgets", {}) if b["attributes"].get("active", True)])
        # ponytail: refetched after every update; a merchant unused for HISTORY counts as new. Patch ctx in place if slow
        splits = [t for g in await self.withdrawals() for t in g["attributes"]["transactions"]]
        self.ctx, self.ctx_at = build_context(merchants, categories, budgets, splits), time.monotonic()
        return self.ctx

    async def withdrawals(self):
        """Withdrawal groups of the last HISTORY."""
        today = date.today()
        return await self.ff_all("/transactions", {"type": "withdrawal", "start": (today - HISTORY).isoformat(),
                                                   "end": (today + timedelta(days=1)).isoformat()})

    async def update(self, group_id, journal_id, f):
        await self.ff("PUT", f"/transactions/{group_id}", json={
            "apply_rules": False, "fire_webhooks": False,  # no rules on top, no webhook loop
            "transactions": [{"transaction_journal_id": journal_id, **f}]})
        self.ctx = None  # new merchant/label/example is now part of history

    # --- Ollama ---

    async def ollama(self, prompt, fmt):
        body = {"model": OLLAMA_MODEL, "messages": [{"role": "user", "content": prompt}], "stream": False,
                "think": False, "format": fmt, "keep_alive": "30m", "options": {"temperature": 0, "num_ctx": NUM_CTX, "num_predict": 300}}
        for retry in (True, False):
            try:
                async with self.web.post(f"{OLLAMA_URL}/api/chat", json=body, timeout=aiohttp.ClientTimeout(total=60)) as r:
                    if r.status >= 400:
                        raise RuntimeError(f"Ollama {r.status}: {(await r.text())[:300]}")
                    d = await r.json()
                break
            except (asyncio.TimeoutError, aiohttp.ClientError) as e:
                # a cold model can outlast the timeout; Ollama keeps loading it, so the retry meets it warm
                # ponytail: one retry, so a load + answer over 2 min still fails; add backoff if that shows up in logs
                if not retry:
                    raise
                log.warning("Ollama %s, retrying once", type(e).__name__)
        if (d.get("prompt_eval_count") or 0) >= 0.9 * NUM_CTX:
            log.warning("prompt took %s of %d context tokens: it is or soon will be cut off, raise NUM_CTX",
                        d["prompt_eval_count"], NUM_CTX)
        return json.loads(d["message"]["content"])

    # --- Discord ---

    async def post(self, text):
        try:
            await asyncio.wait_for(self.wait_until_ready(), 60)
            await self.get_channel(DISCORD_CHANNEL_ID).send(text[:2000])
        except Exception:
            log.exception("discord post failed:\n%s", text)

    # --- flows ---

    async def hook(self, request):
        body = await request.read()
        if not verify_signature(WEBHOOK_SECRET, request.headers.get("Signature", ""), body):
            log.warning("rejected webhook: bad signature")
            return web.Response(status=401)
        group = json.loads(body)["content"]
        txs = group["transactions"]
        # single split only: a PUT with one split would drop the others
        tags = (txs[0].get("tags") or []) if len(txs) == 1 else []
        if TAG in tags:
            self.spawn(self.enrich(group["id"], txs[0]))
        elif ASK in tags:
            self.route(int(group["id"]), txs[0])
        else:
            log.info("#%s ignored: tags=%s splits=%d", group["id"], tags, len(txs))
        return web.Response(text="ok")  # answer now; Firefly gives up after 10s

    def route(self, group_id, tx):
        self.spawn(self.pair(group_id, tx) if is_own(tx) else self.ask(group_id, tx))

    async def ask_history(self):
        groups = await self.ff_all("/search/transactions", {"query": f"tag_is:{ASK} has_any_category:true"})
        return [t for g in groups for t in g["attributes"]["transactions"]]

    async def ask(self, group_id, tx):
        """Book a party's usual name unpinged (a reply still corrects it). Else money sent is booked with a guess
        and pinged to fix, money received is asked for a name."""
        raw = parse_raw(tx)
        try:
            splits = await self.ask_history()
            name = usual_name(tx, splits)
            if name:
                f = await self.named(tx, name)
                await self.update(group_id, tx["transaction_journal_id"], f)
                log.info("#%s named from history -> %s", group_id, f)
                return await self.post(f"🤖 {name} ({f['category_name']}), reply to fix\n" + summary(group_id, tx, None, raw))
            if tx["type"] == "withdrawal":
                f = await self.named(tx, await self.guess(tx, splits))
                await self.update(group_id, tx["transaction_journal_id"], f)
                log.info("#%s guessed -> %s", group_id, f)
                return await self.post(f"<@{DISCORD_USER_ID}> 🤔 guessed {f['description']} ({f['category_name'] or '-'}), "
                                       "reply to fix\n" + summary(group_id, tx, None, raw))
        except Exception:
            log.exception("naming #%s failed, asking instead", group_id)
        log.info("#%s pinged for a name", group_id)
        await self.post(f"<@{DISCORD_USER_ID}> ✏️ reply with a name, or name / category\n" + summary(group_id, tx, None, raw))

    async def guess(self, tx, splits):
        """Money sent: what its payee usually got, else what the model takes the payee for; a meal by the hour."""
        label = payee_kind(tx, splits)
        if not label:
            result = await self.ollama(guess_prompt(tx), {"type": "object", "properties": {
                "payee": {"type": "string", "enum": list(PAYEE_KINDS)}}, "required": ["payee"]})
            label = PAYEE_KINDS[result["payee"]]
        return by_clock(label, tx)

    async def pair(self, group_id, tx):
        """Own transfer: the sent half (a withdrawal to you) and the received half (a deposit from you) become
        one Firefly transfer. The first half waits; a half still alone after PAIR_WAIT asks for the account
        behind OWNER_NAME."""
        try:
            async with self.pairing:  # both webhooks arrive together: don't let each merge the other
                if group_id in self.merged:  # its other half merged it while this task waited for the lock
                    return
                d = datetime.fromisoformat(tx["date"]).date()
                groups = await self.ff_all("/transactions", {  # all types: the other half, or a copy of this one
                    "start": (d - timedelta(days=1)).isoformat(), "end": (d + timedelta(days=1)).isoformat()})
                live = {int(g["id"]): g["attributes"]["transactions"][0]
                        for g in groups if len(g["attributes"]["transactions"]) == 1}
                # act on what Firefly holds now, not the webhook's copy: a replay after a restart may name a deleted half
                tx = live.get(group_id)
                if tx is None or not is_own(tx):
                    return log.info("#%s skipped: no live own-transfer half", group_id)
                if own_twin(group_id, tx, live, self.booked):  # one notification booked twice: drop this copy
                    await self.ff("DELETE", f"/transactions/{group_id}")
                    self.merged.add(group_id)
                    log.info("#%s deleted: second copy of one notification", group_id)
                    return await self.post(f"🗑️ deleted a duplicate: the phone booked \"{parse_raw(tx)}\" twice")
                hit = own_partner(tx, live)
                if hit:
                    return await self.merge(group_id, tx, *hit)
            # ponytail: in-memory wait; a restart inside it is caught by the startup sweep
            await asyncio.sleep(PAIR_WAIT)
            if group_id not in self.merged:
                side = "destination" if tx["type"] == "withdrawal" else "source"
                await self.post(f"<@{DISCORD_USER_ID}> 🔁 own transfer, other half never came: reply with the {side} "
                                "account\n" + summary(group_id, tx, None, parse_raw(tx)))
        except Exception as e:
            log.exception("pairing #%s failed", group_id)
            await self.post(f"<@{DISCORD_USER_ID}> ❌ couldn't pair own transfer ({str(e)[:200]})\n"
                            + summary(group_id, tx, None, parse_raw(tx)))

    async def merge(self, group_id, tx, other_id, other):
        w, d = (tx, other) if tx["type"] == "withdrawal" else (other, tx)
        await self.transfer((group_id, other_id), w, (w["source_id"], w["source_name"]),
                            (d["destination_id"], d["destination_name"]), f"sent: {parse_raw(w)}\nreceived: {parse_raw(d)}")
        self.booked += [tx, other]

    async def relink(self, group_id, tx, reply):
        """Reply to a lone own-transfer half: the named asset account replaces OWNER_NAME. -> (source, destination)"""
        accounts = {a["attributes"]["name"]: a["id"] for a in await self.ff_all("/accounts", {"type": "asset"})}
        name = match_name(reply, accounts)
        if not name:
            raise ValueError(f"no asset account {reply!r}, reply with one of: {', '.join(accounts)}")
        source, destination = own_ends(tx, (accounts[name], name))
        await self.transfer((group_id,), tx, source, destination,
                            f"{'sent' if tx['type'] == 'withdrawal' else 'received'}: {parse_raw(tx)}")
        return source[1], destination[1]

    async def transfer(self, group_ids, tx, source, destination, notes):
        """Book one transfer between (id, name) asset accounts at tx's date and amount, then delete the halves."""
        await self.ff("POST", "/transactions", json={"apply_rules": False, "fire_webhooks": False, "transactions": [{
            "type": "transfer", "date": tx["date"], "amount": tx["amount"], "description": f"{source[1]} to {destination[1]}",
            "source_id": source[0], "destination_id": destination[0], "notes": notes}]})
        for gid in group_ids:  # transfer first: a failed delete leaves a duplicate, never a gap
            await self.ff("DELETE", f"/transactions/{gid}")
        self.merged |= set(group_ids)
        log.info("%s -> transfer %s to %s", " + ".join(f"#{g}" for g in group_ids), source[1], destination[1])

    async def label(self, tx, raw, ctx):
        """One tap -> (Firefly fields, flag reasons, confidence, model called). enrich and eval.py share it."""
        hour = datetime.fromisoformat(tx["date"]).hour
        f = remembered(raw, ctx, hour)
        if f:
            return f, [], 1, False
        result = await self.ollama(classify_prompt(tx, raw, ctx), schema(ctx))
        result["merchant"] = known_merchant(raw, ctx) or result["merchant"]  # history beats the model
        f, reasons = finalize(result, ctx, hour)
        return f, reasons, confidence(result), True

    async def enrich(self, group_id, tx, loud=True):
        """Label one tap. loud=False (a sweep retrying it): a failure is only logged, the next sweep tries again."""
        raw = parse_raw(tx)
        try:
            f, reasons, conf, _ = await self.label(tx, raw, await self.context())
        except Exception as e:
            log.exception("classify #%s failed", group_id)
            if loud:
                await self.post(f"<@{DISCORD_USER_ID}> ❌ couldn't classify ({str(e)[:200]}), reply to fix\n"
                                + summary(group_id, tx, None, raw))
            return
        try:
            await self.update(group_id, tx["transaction_journal_id"], f)
        except Exception as e:
            log.exception("update #%s failed", group_id)
            if loud:
                await self.post(f"<@{DISCORD_USER_ID}> ❌ failed to update #{group_id}: {str(e)[:300]}\n"
                                + summary(group_id, tx, f, raw))
            return
        paid = foreign_paid(tx)
        if paid:
            reasons.append(f"paid {paid}, booked {money(tx)}: fix the amount")
        log.info("#%s %r -> %s %s", group_id, raw, f, reasons)
        if reasons:
            await self.post(f"<@{DISCORD_USER_ID}> ⚠️ {', '.join(reasons)} · {conf:.0%}\n" + summary(group_id, tx, f, raw))

    async def sweep_loop(self):
        """Sweep at startup, then every SWEEP_EVERY. Only the startup sweep pings for a tap that fails again;
        unanswered `ask`s are pinged at startup and every ASK_EVERY sweeps after."""
        n = 0
        while True:
            try:
                await self.sweep(asks=n % ASK_EVERY == 0, loud=n == 0)
            except Exception as e:  # after a reboot Firefly may still be migrating
                log.warning("sweep: Firefly not ready (%s), retrying in 60s", e)
                await asyncio.sleep(60)
                continue
            n += 1
            await asyncio.sleep(SWEEP_EVERY)

    async def sweep(self, asks=True, loud=True):
        """Label taps of the last 7 days that a webhook missed or failed on (this service, Firefly or Ollama was
        down). With `asks`, ping again for every `ask` still unanswered, even one pinged before."""
        since = (date.today() - timedelta(days=7)).isoformat()
        search = lambda tag: self.ff_all("/search/transactions",
                                         {"query": f"tag_is:{tag} has_no_category:true date_after:{since}"})
        # both searches before acting: a sweep retried after a failed search pings nothing twice
        groups, ask_groups = await search(TAG), (await search(ASK) if asks else [])
        singles = lambda gs: [(int(g["id"]), g["attributes"]["transactions"][0]) for g in gs
                               if len(g["attributes"]["transactions"]) == 1]
        settled = datetime.now(timezone.utc) - timedelta(minutes=5)  # a younger tap may still be with its webhook
        taps = [(gid, t) for gid, t in singles(groups)
                if is_unprocessed(t) and datetime.fromisoformat(t["date"]) < settled]
        unanswered = [(gid, t) for gid, t in singles(ask_groups) if is_unanswered(t)]
        if taps or unanswered:
            log.info("sweep: %d unprocessed, %d unanswered", len(taps), len(unanswered))
        for gid, t in unanswered:
            self.route(gid, t)
        for gid, t in taps:
            await self.enrich(gid, t, loud)

    async def named(self, tx, reply):
        """`ask` reply -> description; category as typed (`name / category`), else from a past use of the
        same name, else the model. Money sent also gets the budget its category usually has on taps."""
        name, category = split_reply(reply)
        labels = named_labels(await self.ask_history(), tx["type"])
        known = match_name(name, labels)
        ctx = await self.context()
        if category:  # the owner's word beats history; a new name becomes a new Firefly category
            category = match_name(category, ctx["categories"]) or category
            f = {"description": known or name, "category_name": None if norm(category) == NO_BUDGET else category}
        elif known:  # history beats the model
            f = {"description": known, "category_name": labels[known]}
        else:
            categories = ctx["categories"] + [NO_BUDGET]  # "(none)": better blank than wrong
            result = await self.ollama(named_prompt(tx, name, labels), {
                "type": "object", "properties": {"category": {"type": "string", "enum": categories}}, "required": ["category"]})
            f = {"description": name, "category_name": None if result["category"] == NO_BUDGET else result["category"]}
        if tx["type"] == "withdrawal":  # Firefly budgets only spending
            f["budget_name"] = ctx["category_budget"].get(f["category_name"])
        return f

    async def on_message(self, msg):
        ref = msg.reference
        if msg.author.id != DISCORD_USER_ID or msg.channel.id != DISCORD_CHANNEL_ID or not ref or not ref.message_id:
            return
        target = ref.resolved if isinstance(ref.resolved, discord.Message) else await msg.channel.fetch_message(ref.message_id)
        group_id = txn_id(target.content)
        if target.author.id != self.user.id or not group_id:
            return
        try:
            tx = (await self.ff("GET", f"/transactions/{group_id}"))["data"]["attributes"]["transactions"][0]
            if is_own(tx):  # pinged lone half; it is deleted now, so the edit drops its link
                source, destination = await self.relink(group_id, tx, msg.content.strip())
                await target.edit(content=f"✅ transfer {source} to {destination} · {money(tx)} · {when(tx)}")
                await msg.add_reaction("✅")
                return log.info("#%s relinked by reply %r -> %s to %s", group_id, msg.content, source, destination)
            if ASK in (tx.get("tags") or []):
                f = await self.named(tx, msg.content.strip())
                await self.update(group_id, tx["transaction_journal_id"], f)
                await target.edit(content=f"✅ {f['description']} ({f['category_name'] or '-'})\n"
                                          + summary(group_id, tx, None, parse_raw(tx)))
                await msg.add_reaction("✅")
                return log.info("#%s named by reply %r -> %s", group_id, msg.content, f)
            raw, ctx = parse_raw(tx), await self.context()
            if is_unprocessed(tx):  # classify or its update failed: correct the labelling it should have had,
                tx = {**tx, **(await self.label(tx, raw, ctx))[0]}  # not the raw description on PENDING
            patch = direct_patch(msg.content, ctx) or await self.ollama(
                correct_prompt(tx, raw, msg.content, ctx), schema(ctx, correction=True))
            f = apply_correction(tx, patch, ctx)
            # PUT replaces the tag list: keep the tap's tags, mark it reviewed so history trusts it over guesses
            tags = list(dict.fromkeys([*(tx.get("tags") or []), REVIEWED]))
            await self.update(group_id, tx["transaction_journal_id"], {**f, "tags": tags})
            await target.edit(content="✅ fixed\n" + summary(group_id, tx, f, raw))
            await msg.add_reaction("✅")
            log.info("#%s corrected by reply %r -> %s", group_id, msg.content, f)
        except Exception as e:
            log.exception("correction #%s failed", group_id)
            await msg.reply(f"❌ {str(e)[:300]}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    Bot().run(DISCORD_TOKEN, log_handler=None)
