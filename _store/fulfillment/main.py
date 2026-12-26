"""Data store backend: checkout and fulfillment for the static storefront at /data/.

One small HTTP function (Cloud Run functions, scales to zero). The storefront is a
static Quarto site, so this is the only compute it needs:

    GET  /catalog                        what is for sale right now (prices, seasons)
    POST /checkout  {items: [...]}       price a cart, open a Stripe Checkout Session
    POST /claim    {session_id}          after Stripe redirects back to /data/open.html;
                                         returns the buyer's library token. Works for
                                         CLAIM_HOURS after the payment, then only /recover does
    POST /recover  {email, receipt}      the same token from the email and the receipt
                                         number on the buyer's Stripe receipt
    POST /merge    {tokens: [...]}       one token for the libraries of several
    GET  /library                        files this buyer may download (JSON)
    POST /download {f: <path>}           {url}: a short-lived signed URL for one file
    GET  /healthz

/library and /download take the token as ``Authorization: Bearer <token>``. Tokens and
checkout references never travel in a URL, so they stay out of request logs.

How the pieces fit

  Files     gs://$BUCKET/files/<league>/<season>/<dataset>/<name>, written by the
            jobs repo (datastore/). A season is on sale when its folder has files.
  Prices    Stripe prices with lookup keys, one product per league and dataset:
              sdb_<league>_<dataset>_pass      the season in progress (daily updates);
                                               price metadata sdb_season names it
              sdb_<league>_<dataset>_season    any one completed season; price metadata
                                               sdb_completed names the newest one
              sdb_<league>_all_pass / _all_season   every dataset, one season
              sdb_<league>_archive             every dataset, every completed season
            Created by _store/stripe_sync.py from _store/pricing.toml.
  Cart      A cart item is {league, dataset, season}; dataset may be "all", season may
            be "archive". The price is always looked up here, never taken from the page.
  Grants    What a paid checkout unlocks is written on the Checkout Session itself as
            metadata (g0, g1, ...): comma-separated <league>/<season>/<dataset> folders,
            "*" allowed for the dataset. A file is downloadable when its folder matches
            a grant of one of the buyer's paid, unrefunded sessions. Nothing is stored
            here, so there is no database and nothing to back up.
  Tokens    A library token names one or more Stripe customers and when it was issued,
            signed with TOKEN_SECRET. Every checkout makes a new Stripe customer, so a
            second purchase is added to the first by proof, never by email alone: /claim
            and /recover add the libraries of a token sent along as Authorization, and
            /recover returns every purchase under the email its receipt was sent to.
            To cancel one buyer's links (a leaked link), set metadata
            ``sdb_tokens_after`` on their Stripe customer to a time (unix seconds or ISO,
            e.g. 2026-12-03T18:30:00Z): tokens issued before it stop working and the
            buyer gets a new one through /recover.

Cost guards (see deploy.sh): the bucket is private; files leave only through signed
URLs that expire in SIGNED_URL_MINUTES; downloads are throttled per buyer; checkout,
claim and recover are limited per caller address (and recover per email); the service
runs with a low --max-instances; BLOCKED_CUSTOMERS cuts off a shared library link.

Environment
    STRIPE_API_KEY        restricted key (Secret Manager): write on Checkout Sessions,
                          read on Prices, Products, Customers, Charges, PaymentIntents
    TOKEN_SECRET          random string that signs library tokens (Secret Manager)
    BUCKET                bucket holding files/ (default sdbs_datastore)
    SITE_URL              where Stripe sends the buyer back (default https://slamdunk.bet)
    ALLOWED_ORIGINS       comma-separated origins for CORS (default: SITE_URL's own;
                          add http://localhost:4321 only on a test deployment)
    CLAIM_HOURS           how long after payment /claim honors a checkout (default 24)
    AUTOMATIC_TAX         "1" turns on Stripe Tax at checkout (off by default)
    SIGNED_URL_MINUTES    default 5
    DOWNLOADS_PER_HOUR    per buyer per instance, default 40
    BLOCKED_CUSTOMERS     comma-separated Stripe customer ids
"""
from __future__ import annotations

import base64
import fnmatch
import hashlib
import hmac
import ipaddress
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone

import functions_framework
import google.auth
import stripe
from google.auth.transport import requests as google_requests
from google.cloud import storage

BUCKET = os.environ.get("BUCKET", "sdbs_datastore")
FILES_PREFIX = "files/"
SITE_URL = os.environ.get("SITE_URL", "https://slamdunk.bet").rstrip("/")
ALLOWED_ORIGINS = {
    o.strip() for o in os.environ.get(
        "ALLOWED_ORIGINS", "https://slamdunk.bet").split(",") if o.strip()
}
AUTOMATIC_TAX = os.environ.get("AUTOMATIC_TAX", "") == "1"
SIGNED_URL_MINUTES = int(os.environ.get("SIGNED_URL_MINUTES", "5"))
DOWNLOADS_PER_HOUR = int(os.environ.get("DOWNLOADS_PER_HOUR", "40"))
BLOCKED = {c.strip() for c in os.environ.get("BLOCKED_CUSTOMERS", "").split(",") if c.strip()}
CLAIM_HOURS = int(os.environ.get("CLAIM_HOURS", "24"))
TOKEN_DAYS = 400          # a season pass outlives the season; entitlement is rechecked anyway
MAX_TOKEN_CUSTOMERS = 20  # purchases one library token can hold
MAX_CART_ITEMS = 60
MAX_BODY_BYTES = 64 * 1024  # the largest real request is a full cart, a few KB
# Tries per hour, per instance. Generous for a person, useless for a guesser: a receipt
# number has 10^8 values and one email gets RECOVER_PER_EMAIL tries an hour.
CHECKOUT_PER_IP = 30
CLAIM_PER_IP = 30
RECOVER_PER_IP = 10
RECOVER_PER_EMAIL = 5
RECOVER_PER_INSTANCE = 300
SEGMENT = r"[a-z0-9]+(?:-[a-z0-9]+)*"
SEGMENT_RE = re.compile(rf"^{SEGMENT}$")
GRANT_RE = re.compile(rf"^{SEGMENT}/{SEGMENT}/(?:{SEGMENT}|\*)$")
SESSION_RE = re.compile(r"^cs_(test|live)_[A-Za-z0-9]{10,}$")
CUSTOMER_RE = re.compile(r"^cus_[A-Za-z0-9]{4,}$")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}$")
LOOKUP_RE = re.compile(rf"^sdb_({SEGMENT})_({SEGMENT})_(pass|season)$|^sdb_({SEGMENT})_(archive)$")

stripe.api_key = os.environ.get("STRIPE_API_KEY", "")
stripe.max_network_retries = 1

_storage = None
_cache: dict[str, tuple[float, object]] = {}
_downloads: dict[str, list[float]] = {}
_hits: dict[str, list[float]] = {}


class Refused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# ---------- small helpers ----------

def _cached(key: str, ttl: float, build):
    hit = _cache.get(key)
    now = time.time()
    if hit and now - hit[0] < ttl:
        return hit[1]
    value = build()
    _cache[key] = (now, value)
    if len(_cache) > 2000:                      # an instance never grows without bound
        for k in sorted(_cache, key=lambda k: _cache[k][0])[:1000]:
            _cache.pop(k, None)
    return value


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _secret() -> bytes:
    secret = os.environ.get("TOKEN_SECRET", "")
    if len(secret) < 24:
        raise Refused(503, "The store is not configured yet.")
    return secret.encode()


def make_token(customers, now: float | None = None) -> str:
    """Sign a library token for one Stripe customer id, or a list of them."""
    if isinstance(customers, str):
        customers = [customers]
    customers = list(dict.fromkeys(customers))[:MAX_TOKEN_CUSTOMERS]
    if not customers or not all(CUSTOMER_RE.match(c) for c in customers):
        raise Refused(409, "That purchase has no customer attached. Email us with your receipt.")
    issued = int(time.time() if now is None else now)
    body = f"{','.join(customers)}.{issued}.{issued + TOKEN_DAYS * 86400}".encode()
    sig = hmac.new(_secret(), body, hashlib.sha256).digest()
    return f"{_b64(body)}.{_b64(sig)}"


def read_token(token: str, now: float | None = None) -> tuple[list[str], int]:
    """(customers, issued) of a token with a good signature that has not expired."""
    try:
        body_b64, sig_b64 = token.split(".")
        body = _unb64(body_b64)
        good = hmac.new(_secret(), body, hashlib.sha256).digest()
        if not hmac.compare_digest(good, _unb64(sig_b64)):
            raise ValueError
        ids, issued, exp = body.decode().rsplit(".", 2)
        customers = ids.split(",")
        if not all(CUSTOMER_RE.match(c) for c in customers):
            raise ValueError
        if int(exp) < (time.time() if now is None else now):
            raise Refused(401, "This library link has expired. Recover it with your receipt.")
        issued = int(issued)
    except Refused:
        raise
    except Exception:
        raise Refused(401, "That library link is not valid.") from None
    customers = [c for c in customers if c not in BLOCKED]
    if not customers:
        raise Refused(403, "This library is on hold. Email us and we will sort it out.")
    return customers, issued


def _when(raw) -> int:
    """Unix seconds from ``sdb_tokens_after``: digits, or an ISO time (UTC unless it says otherwise).
    Anything else refuses every link: a typo must not leave a leaked link working."""
    raw = str(raw or "").strip()
    if not raw:
        return 0
    if raw.isdigit():
        return int(raw)
    try:
        when = datetime.fromisoformat(raw)
    except ValueError:
        print(f"sdb_tokens_after is not a time: {raw!r}; refusing every link of that buyer", file=sys.stderr)
        return sys.maxsize
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return int(when.timestamp())


def revoked_before(customer: str) -> float:
    """Tokens this buyer was issued before this time no longer work (0 = none revoked)."""
    def build():
        try:
            found = stripe.Customer.retrieve(customer)
        except stripe.error.InvalidRequestError:
            return float("inf")
        if found.get("deleted"):
            return float("inf")
        return _when((found.get("metadata") or {}).get("sdb_tokens_after"))
    return _cached(f"revoked:{customer}", 60, build)


def active_customers(customers: list[str], issued: int) -> list[str]:
    live = [c for c in customers if revoked_before(c) <= issued]
    if not live:
        raise Refused(401, "This library link was replaced. Recover your library with your receipt.")
    return live


def bearer(request) -> str:
    header = request.headers.get("Authorization", "")
    return header[7:].strip() if header[:7].lower() == "bearer " else ""


def library_of(request) -> list[str]:
    """The customers whose files this request may read."""
    return active_customers(*read_token(bearer(request)))


def held(tokens: list) -> list[str]:
    """Customers of every token in the list that still works; bad ones are skipped. The result
    goes into a new token, so revocation is read fresh from Stripe: with a cached answer a
    link revoked seconds ago could be traded for one issued after the cutoff."""
    customers: list[str] = []
    for token in tokens:
        if not isinstance(token, str) or not token:
            continue
        try:
            ids, issued = read_token(token)
            for customer in ids:
                _cache.pop(f"revoked:{customer}", None)
            customers.extend(active_customers(ids, issued))
        except Refused:
            continue
    return customers


# ---------- rate limits ----------

def client_key(request) -> str:
    """Caller address for rate limits. Cloud Run appends the address it saw as the last
    X-Forwarded-For entry (earlier entries are whatever the caller sent). IPv6 callers
    are grouped by /64, the block one subscriber is usually handed."""
    raw = request.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
    raw = raw or (getattr(request, "remote_addr", "") or "")
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return "unknown"
    if ip.version == 6:
        return str(ipaddress.ip_network(f"{ip}/64", strict=False).network_address)
    return str(ip)


def limit(bucket: str, key: str, per_hour: int) -> None:
    now = time.time()
    name = f"{bucket}:{key}"
    recent = [t for t in _hits.get(name, []) if now - t < 3600]
    if len(recent) >= per_hour:
        _hits[name] = recent
        raise Refused(429, "Too many tries from here. Wait an hour, or email us and we will sort it out.")
    recent.append(now)
    _hits[name] = recent
    if len(_hits) > 5000:                       # an instance never grows without bound
        for k in [k for k, v in _hits.items() if not v or now - v[-1] >= 3600]:
            _hits.pop(k, None)
        for k in sorted(_hits, key=lambda k: _hits[k][-1])[:max(0, len(_hits) - 2500)]:
            _hits.pop(k, None)


# ---------- grants ----------

def parse_grants(text: str | None) -> list[str]:
    grants = []
    for part in (text or "").split(","):
        part = part.strip().lower()
        if part and GRANT_RE.match(part):
            grants.append(part)
    return grants


def pack_grants(grants: list[str]) -> dict[str, str]:
    """Stripe metadata values stop at 500 characters; spread the list over g0, g1, ..."""
    out: dict[str, str] = {}
    chunk: list[str] = []
    for grant in sorted(set(grants)):
        if chunk and len(",".join(chunk + [grant])) > 480:
            out[f"g{len(out)}"] = ",".join(chunk)
            chunk = []
        chunk.append(grant)
    if chunk:
        out[f"g{len(out)}"] = ",".join(chunk)
    if len(out) > 40:
        raise Refused(400, "That cart is too large for one checkout. Split it in two.")
    return out


def unpack_grants(metadata: dict | None) -> list[str]:
    grants: list[str] = []
    for key, value in (metadata or {}).items():
        if re.fullmatch(r"g\d+", key):
            grants.extend(parse_grants(value))
    return grants


def folder_of(object_name: str) -> str | None:
    """``files/nba/2025-26/player-logs/x.csv`` -> ``nba/2025-26/player-logs``."""
    if not object_name.startswith(FILES_PREFIX):
        return None
    parts = object_name[len(FILES_PREFIX):].split("/")
    if len(parts) != 4 or not parts[3]:
        return None
    return "/".join(parts[:3])


def allowed(object_name: str, grants: list[str]) -> bool:
    folder = folder_of(object_name)
    return bool(folder) and any(fnmatch.fnmatchcase(folder, g) for g in grants)


# ---------- storage ----------

def _client() -> storage.Client:
    global _storage
    if _storage is None:
        _storage = storage.Client()
    return _storage


def all_files() -> list[dict]:
    def build():
        out = []
        for blob in _client().list_blobs(BUCKET, prefix=FILES_PREFIX):
            if folder_of(blob.name) is None:
                continue
            league, season, dataset, name = blob.name[len(FILES_PREFIX):].split("/")
            out.append({
                "path": blob.name[len(FILES_PREFIX):], "league": league, "season": season,
                "dataset": dataset, "name": name, "bytes": blob.size,
                "updated": blob.updated.isoformat() if blob.updated else None,
            })
        return out
    return _cached("files", 300, build)


def inventory(files: list[dict]) -> dict[str, dict[str, list[str]]]:
    """league -> dataset -> seasons that have at least one file, ascending."""
    out: dict[str, dict[str, set]] = {}
    for f in files:
        out.setdefault(f["league"], {}).setdefault(f["dataset"], set()).add(f["season"])
    return {lg: {ds: sorted(seasons) for ds, seasons in sets.items()} for lg, sets in out.items()}


def signed_url(path: str) -> str:
    credentials, _ = google.auth.default()
    credentials.refresh(google_requests.Request())
    blob = _client().bucket(BUCKET).blob(FILES_PREFIX + path)
    return blob.generate_signed_url(
        version="v4", expiration=timedelta(minutes=SIGNED_URL_MINUTES), method="GET",
        service_account_email=credentials.service_account_email,
        access_token=credentials.token,
        response_disposition=f'attachment; filename="{path.rsplit("/", 1)[-1]}"')


def throttle(customer: str) -> None:
    now = time.time()
    recent = [t for t in _downloads.get(customer, []) if now - t < 3600]
    if len(recent) >= DOWNLOADS_PER_HOUR:
        raise Refused(429, "That is a lot of downloads. Try again in an hour.")
    recent.append(now)
    _downloads[customer] = recent


# ---------- prices ----------

def parse_lookup(key: str) -> tuple[str, str, str] | None:
    """``sdb_nba_player-logs_pass`` -> (nba, player-logs, pass); ``sdb_nba_archive`` -> (nba, all, archive)."""
    m = LOOKUP_RE.match(key or "")
    if not m:
        return None
    if m.group(5):
        return (m.group(4), "all", "archive")
    return (m.group(1), m.group(2), m.group(3))


def price_table() -> dict[tuple[str, str, str], dict]:
    """(league, dataset|all, pass|season|archive) -> {id, amount, currency, season}."""
    def build():
        table = {}
        prices = stripe.Price.list(active=True, type="one_time", limit=100)
        for price in prices.auto_paging_iter():
            parsed = parse_lookup(price.get("lookup_key"))
            if not parsed or price.get("unit_amount") is None:
                continue
            table[parsed] = {
                "id": price["id"], "amount": price["unit_amount"], "currency": price["currency"],
                "season": (price.get("metadata") or {}).get("sdb_season") or None,
                "completed": (price.get("metadata") or {}).get("sdb_completed") or None,
            }
        return table
    return _cached("prices", 300, build)


def pass_season(prices: dict, league: str) -> str | None:
    """The season in progress for a league: named on any of its pass prices."""
    for (lg, _dataset, kind), price in prices.items():
        if lg == league and kind == "pass" and price["season"]:
            return price["season"]
    return None


def finished(season: str, price: dict) -> bool:
    """Whether a season is over, going by the newest completed season named on the price. The
    files of a new season can land before its pass is on sale; until then it is not sold at
    the completed-season price or inside the archive. A price that names no season sells none."""
    return bool(price.get("completed")) and season <= price["completed"]


def price_cart(items: list, prices: dict, stock: dict) -> tuple[list[dict], list[str], list[str]]:
    """Validate a cart against what exists. Returns (line items, grants, labels)."""
    if not isinstance(items, list) or not items:
        raise Refused(400, "The cart is empty.")
    if len(items) > MAX_CART_ITEMS:
        raise Refused(400, "That cart is too large for one checkout. Split it in two.")
    quantity: dict[str, int] = {}
    grants: list[str] = []
    labels: list[str] = []
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            raise Refused(400, "That cart is not readable. Empty it and add the files again.")
        league = str(item.get("league", ""))
        dataset = str(item.get("dataset", ""))
        season = str(item.get("season", ""))
        if not all(SEGMENT_RE.match(v) for v in (league, dataset, season)):
            raise Refused(400, "That cart is not readable. Empty it and add the files again.")
        if (league, dataset, season) in seen:
            continue
        seen.add((league, dataset, season))
        have = stock.get(league) or {}
        current = pass_season(prices, league)
        every = sorted({s for seasons in have.values() for s in seasons})
        if season == "archive":
            if dataset != "all":
                raise Refused(400, "The archive is sold for the whole league.")
            price = prices.get((league, "all", "archive")) or {}
            kind, seasons = "archive", [s for s in every if s != current and finished(s, price)]
        else:
            in_stock = every if dataset == "all" else have.get(dataset, [])
            if season not in in_stock:
                raise Refused(409, f"{league.upper()} {season} {dataset} is not available right now.")
            kind, seasons = ("pass" if season == current else "season"), [season]
        price = prices.get((league, dataset, kind))
        if not price or not seasons:
            raise Refused(409, f"{league.upper()} {dataset} {season} is not for sale right now.")
        if kind == "season" and not finished(season, price):
            raise Refused(409, f"{league.upper()} {dataset} {season} is not for sale right now.")
        quantity[price["id"]] = quantity.get(price["id"], 0) + 1
        grants.extend(f"{league}/{s}/{'*' if dataset == 'all' else dataset}" for s in seasons)
        labels.append(f"{league.upper()} {dataset.replace('-', ' ')} {season}")
    lines = [{"price": pid, "quantity": qty} for pid, qty in sorted(quantity.items())]
    return lines, grants, labels


def create_checkout(items: list, origin: str) -> str:
    prices = price_table()
    stock = inventory(all_files())
    lines, grants, labels = price_cart(items, prices, stock)
    site = origin if origin in ALLOWED_ORIGINS else SITE_URL
    summary = "You are buying: " + "; ".join(labels) + "."
    params = dict(
        mode="payment", line_items=lines, customer_creation="always",
        allow_promotion_codes=True, metadata=pack_grants(grants),
        success_url=f"{site}/data/open.html?session_id={{CHECKOUT_SESSION_ID}}",
        cancel_url=f"{site}/data/cart.html",
        custom_text={"submit": {"message": summary[:1150]}},
        payment_intent_data={"description": ("Slam Dunk data: " + "; ".join(labels))[:900]},
    )
    if AUTOMATIC_TAX:
        params["automatic_tax"] = {"enabled": True}
    session = stripe.checkout.Session.create(**params)
    return session["url"]


def catalog() -> dict:
    prices = price_table()
    stock = inventory(all_files())
    out = {}
    for (league, dataset, kind), price in sorted(prices.items()):
        row = out.setdefault(league, {"current": pass_season(prices, league), "datasets": {}, "prices": {}})
        row["prices"][f"{dataset}_{kind}"] = price["amount"]
    for league, datasets in stock.items():
        out.setdefault(league, {"current": None, "datasets": {}, "prices": {}})["datasets"] = datasets
    return out


# ---------- entitlement ----------

def _product_grants(product_id: str) -> list[str]:
    def build():
        product = stripe.Product.retrieve(product_id)
        return parse_grants((product.get("metadata") or {}).get("sdb_grants"))
    return _cached(f"product:{product_id}", 600, build)


def _session_paid(session) -> bool:
    if session.get("mode") != "payment" or session.get("status") != "complete":
        return False
    if session.get("payment_status") not in ("paid", "no_payment_required"):
        return False
    intent = session.get("payment_intent")
    charge = intent.get("latest_charge") if isinstance(intent, dict) else None
    if isinstance(charge, dict) and (charge.get("refunded") or charge.get("disputed")):
        return False
    return True


def _session_grants(session) -> list[str]:
    """Grants written at checkout; a session made elsewhere (a Payment Link, an invoice
    paid by hand) falls back to ``metadata.sdb_grants`` on the products it sold."""
    grants = unpack_grants(session.get("metadata"))
    if grants:
        return grants
    items = stripe.checkout.Session.list_line_items(session["id"], limit=100)
    for item in items.auto_paging_iter():
        product = (item.get("price") or {}).get("product")
        if product:
            grants.extend(_product_grants(product if isinstance(product, str) else product["id"]))
    return grants


def customer_grants(customer: str) -> list[str]:
    def build():
        grants: list[str] = []
        sessions = stripe.checkout.Session.list(
            customer=customer, status="complete", limit=100,
            expand=["data.payment_intent.latest_charge"])
        for session in sessions.auto_paging_iter():
            if _session_paid(session):
                grants.extend(_session_grants(session))
        return sorted(set(grants))
    return _cached(f"grants:{customer}", 60, build)


def grants_of(customers: list[str]) -> list[str]:
    return sorted({g for c in customers for g in customer_grants(c)})


def claim(session_id: str, now: float | None = None) -> str:
    if not isinstance(session_id, str) or not SESSION_RE.match(session_id):
        raise Refused(400, "That checkout reference does not look right.")
    try:
        session = stripe.checkout.Session.retrieve(
            session_id, expand=["payment_intent.latest_charge"])
    except stripe.error.InvalidRequestError:
        raise Refused(404, "We could not find that checkout.") from None
    if not _session_paid(session):
        raise Refused(402, "That checkout has not been paid.")
    # A checkout reference sits in the buyer's address bar and history; it stops being
    # a key to the library a day after the payment. The receipt keeps working.
    intent = session.get("payment_intent")
    charge = intent.get("latest_charge") if isinstance(intent, dict) else None
    paid_at = (charge.get("created") if isinstance(charge, dict) else None) or session.get("created") or 0
    if (time.time() if now is None else now) - int(paid_at) > CLAIM_HOURS * 3600:
        raise Refused(410, "This checkout link has expired. Recover your library with the "
                           "email you paid with and the receipt number on your Stripe receipt.")
    customer = session.get("customer")
    if not customer:
        raise Refused(409, "That checkout has no customer attached. Email us with your receipt.")
    customer = customer if isinstance(customer, str) else customer["id"]
    _cache.pop(f"grants:{customer}", None)
    return customer


def customers_by_email(email: str) -> list[dict]:
    """Stripe customers with this email, whatever its capitalization. The list filter is
    exact and case-sensitive, so try the email as typed and lowercased, then Search, which
    ignores case but can trail a new purchase by a minute."""
    found: dict[str, dict] = {}
    for variant in dict.fromkeys([email, email.lower()]):
        for cust in stripe.Customer.list(email=variant, limit=MAX_TOKEN_CUSTOMERS)["data"]:
            found.setdefault(cust["id"], cust)
    if len(found) < MAX_TOKEN_CUSTOMERS:
        quoted = email.replace("\\", "\\\\").replace('"', '\\"')
        try:
            for cust in stripe.Customer.search(query=f'email:"{quoted}"', limit=MAX_TOKEN_CUSTOMERS)["data"]:
                if (cust.get("email") or "").lower() == email.lower():
                    found.setdefault(cust["id"], cust)
        except stripe.error.StripeError:
            pass                                  # Search is a bonus; the list results stand
    return list(found.values())[:MAX_TOKEN_CUSTOMERS]


def recover(email: str, receipt: str, caller: str = "unknown") -> list[str]:
    """The receipt number on a Stripe receipt, plus the email it was sent to. The number
    only ever goes to that inbox, so a match unlocks every purchase under the email."""
    email = email.strip() if isinstance(email, str) else ""
    receipt = receipt.strip().lstrip("#") if isinstance(receipt, str) else ""
    if not EMAIL_RE.match(email) or not re.fullmatch(r"[0-9]{4}-[0-9]{4}", receipt):
        raise Refused(400, "Enter the email you paid with and the receipt number (1234-5678).")
    limit("recover-ip", caller, RECOVER_PER_IP)
    limit("recover-email", hashlib.sha256(email.lower().encode()).hexdigest()[:16], RECOVER_PER_EMAIL)
    limit("recover-all", "all", RECOVER_PER_INSTANCE)
    customers = [c["id"] for c in customers_by_email(email)]
    for customer in customers:
        for charge in stripe.Charge.list(customer=customer, limit=100).auto_paging_iter():
            if charge.get("paid") and charge.get("receipt_number") == receipt:
                return [customer] + [c for c in customers if c != customer]
    raise Refused(404, "No purchase matches that email and receipt number.")


# ---------- HTTP ----------

def _respond(request, payload: dict, status: int = 200, cache: str = "no-store"):
    origin = request.headers.get("Origin", "")
    headers = {"Content-Type": "application/json", "Cache-Control": cache,
               "Vary": "Origin", "X-Robots-Tag": "noindex"}
    if origin in ALLOWED_ORIGINS:
        headers["Access-Control-Allow-Origin"] = origin
        headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        headers["Access-Control-Max-Age"] = "3600"
    return (json.dumps(payload), status, headers)


def refuse_large_body(request) -> None:
    """Turn away a body over MAX_BODY_BYTES, or one sent without a length, without holding it in
    memory. It is read off in pieces first because functions_framework reads whatever is left of
    a request after the answer, all at once."""
    length = request.content_length
    if length is None:
        if "chunked" not in request.headers.get("Transfer-Encoding", "").lower():
            return                                # no body
    elif length <= MAX_BODY_BYTES:
        return
    while request.stream.read(MAX_BODY_BYTES):
        pass
    raise Refused(413, "That request is too large.")


@functions_framework.http
def store(request):
    route = request.path.rstrip("/").rsplit("/", 1)[-1]
    try:
        refuse_large_body(request)
        if request.method == "OPTIONS":
            return _respond(request, {}, 204)
        if route == "healthz":
            return _respond(request, {"ok": True})
        if not stripe.api_key:
            raise Refused(503, "The store is not configured yet.")

        if route == "catalog" and request.method == "GET":
            return _respond(request, catalog(), cache="public, max-age=300")

        body = (request.get_json(silent=True) or {}) if request.method == "POST" else {}
        if not isinstance(body, dict):
            body = {}
        caller = client_key(request)

        if route == "checkout" and request.method == "POST":
            limit("checkout", caller, CHECKOUT_PER_IP)
            url = create_checkout(body.get("items"), request.headers.get("Origin", ""))
            return _respond(request, {"url": url})

        if route == "claim" and request.method == "POST":
            limit("claim", caller, CLAIM_PER_IP)
            customer = claim(body.get("session_id", ""))
            return _respond(request, {"token": make_token([customer] + held([bearer(request)]))})

        if route == "recover" and request.method == "POST":
            customers = recover(body.get("email", ""), body.get("receipt", ""), caller)
            return _respond(request, {"token": make_token(customers + held([bearer(request)]))})

        if route == "merge" and request.method == "POST":
            limit("claim", caller, CLAIM_PER_IP)
            tokens = body.get("tokens")
            customers = held(tokens[:5] if isinstance(tokens, list) else [])
            if not customers:
                raise Refused(401, "That library link is not valid.")
            return _respond(request, {"token": make_token(customers)})

        if route == "library" and request.method == "GET":
            grants = grants_of(library_of(request))
            files = [f for f in all_files() if allowed(FILES_PREFIX + f["path"], grants)]
            files.sort(key=lambda f: (f["league"], f["season"], f["dataset"], f["name"]))
            return _respond(request, {"grants": grants, "files": files})

        if route == "download" and request.method == "POST":
            customers = library_of(request)
            path = body.get("f", "")
            known = {f["path"] for f in all_files()}
            if path not in known or not allowed(FILES_PREFIX + path, grants_of(customers)):
                raise Refused(404, "That file is not in your library.")
            throttle(min(customers))
            return _respond(request, {"url": signed_url(path)})

        raise Refused(404, "Not found.")
    except Refused as err:
        return _respond(request, {"error": err.message}, err.status)
    except stripe.error.StripeError:
        return _respond(request, {"error": "The payment system did not answer. Try again in a minute."}, 502)
    except Exception:                             # answer in JSON with CORS headers, log the cause
        traceback.print_exc(file=sys.stderr)
        return _respond(request, {"error": "Something went wrong on our side. Try again in a minute."}, 500)
