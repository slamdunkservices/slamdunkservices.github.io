"""Offline tests for the parts of the fulfillment function that need no network.

    cd _store/fulfillment && TOKEN_SECRET=test-secret-test-secret-test python3 -m pytest -q

Stripe and GCS are stubbed at import time, so this runs with pytest alone.
"""
import io
import os
import sys
import types

os.environ.setdefault("TOKEN_SECRET", "test-secret-test-secret-test")


def _stub(name, **attrs):
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    sys.modules[name] = mod
    return mod


class _Err(Exception):
    pass


_stub("functions_framework", http=lambda fn: fn)
_stub("stripe", api_key="", max_network_retries=0,
      error=types.SimpleNamespace(StripeError=_Err, InvalidRequestError=_Err))
_stub("google")
_stub("google.auth", default=lambda: (None, None))
_stub("google.auth.transport")
_stub("google.auth.transport.requests", Request=object)
_stub("google.cloud")
_stub("google.cloud.storage", Client=object)

import pytest  # noqa: E402

import main  # noqa: E402


class _Req:
    def __init__(self, headers=None, remote_addr=""):
        self.headers = headers or {}
        self.remote_addr = remote_addr


@pytest.fixture(autouse=True)
def _clean():
    main._cache.clear()
    main._hits.clear()
    main._downloads.clear()


def _no_revocations(monkeypatch, cutoffs=None):
    cutoffs = cutoffs or {}
    monkeypatch.setattr(main, "revoked_before", lambda c: cutoffs.get(c, 0))


def test_token_round_trip():
    customers, issued = main.read_token(main.make_token("cus_abc123", now=1_900_000_000), now=1_900_000_100)
    assert customers == ["cus_abc123"] and issued == 1_900_000_000
    many, _ = main.read_token(main.make_token(["cus_aaaa", "cus_bbbb", "cus_aaaa"]))
    assert many == ["cus_aaaa", "cus_bbbb"]


def test_token_tamper_and_expiry():
    token = main.make_token("cus_abc123", now=0)          # expired in 1971
    with pytest.raises(main.Refused) as err:
        main.read_token(token)
    assert err.value.status == 401
    body, sig = main.make_token("cus_abc123").split(".")
    forged = main._b64(b"cus_other.1.9999999999") + "." + sig
    with pytest.raises(main.Refused):
        main.read_token(forged)
    for junk in ("garbage", "", "a.b.c"):
        with pytest.raises(main.Refused):
            main.read_token(junk)
    with pytest.raises(main.Refused):                     # only Stripe customer ids are ever signed
        main.make_token("not-a-customer")


def test_blocked_customer(monkeypatch):
    monkeypatch.setattr(main, "BLOCKED", {"cus_badd"})
    with pytest.raises(main.Refused) as err:
        main.read_token(main.make_token("cus_badd"))
    assert err.value.status == 403
    # a blocked purchase drops out of a merged library; the rest still opens
    assert main.read_token(main.make_token(["cus_badd", "cus_good"]))[0] == ["cus_good"]


def test_revoking_one_buyers_links(monkeypatch):
    _no_revocations(monkeypatch, {"cus_leak": 2_000})
    assert main.active_customers(["cus_leak"], 2_000) == ["cus_leak"]      # issued at or after the cutoff
    assert main.active_customers(["cus_leak", "cus_fine"], 1_999) == ["cus_fine"]
    with pytest.raises(main.Refused) as err:
        main.active_customers(["cus_leak"], 1_999)
    assert err.value.status == 401
    assert main._when("1900000000") == 1_900_000_000
    assert main._when("2026-12-03T18:30:00Z") == main._when("2026-12-03T18:30:00") == 1_796_322_600
    assert main._when("") == main._when(None) == 0
    for typo in ("soon", "2026-12-03 6:30 PM", "12/3/2026"):       # unreadable: every link refused
        assert main._when(typo) > 10**12


def test_token_only_from_the_authorization_header(monkeypatch):
    _no_revocations(monkeypatch)
    token = main.make_token("cus_abc123")
    assert main.library_of(_Req({"Authorization": "Bearer " + token})) == ["cus_abc123"]
    for headers in ({}, {"Authorization": token}, {"Authorization": "Bearer "}):
        with pytest.raises(main.Refused) as err:
            main.library_of(_Req(headers))
        assert err.value.status == 401


def test_revoked_link_cannot_be_traded_while_the_check_is_cached(monkeypatch):
    metadata = {}
    monkeypatch.setattr(main.stripe, "Customer",
                        types.SimpleNamespace(retrieve=lambda c: {"metadata": dict(metadata)}), raising=False)
    leaked = main.make_token("cus_leak", now=main.time.time() - 1000)
    assert main.held([leaked]) == ["cus_leak"]                 # the "not revoked" answer is now cached
    metadata["sdb_tokens_after"] = str(int(main.time.time()))
    assert main.held([leaked]) == []


def test_held_skips_tokens_that_do_not_work(monkeypatch):
    _no_revocations(monkeypatch)
    good, other = main.make_token("cus_aaaa"), main.make_token(["cus_bbbb", "cus_cccc"])
    expired = main.make_token("cus_dddd", now=0)
    assert main.held([good, "junk", expired, None, other]) == ["cus_aaaa", "cus_bbbb", "cus_cccc"]
    assert main.held([]) == main.held([""]) == []


def _session(created, paid=True, customer="cus_buyer", charge_created=None):
    intent = {"latest_charge": {"created": charge_created, "refunded": False, "disputed": False}} \
        if charge_created else None
    return {"id": "cs_test_abcdefghij", "mode": "payment", "status": "complete",
            "payment_status": "paid" if paid else "unpaid", "created": created,
            "customer": customer, "payment_intent": intent, "metadata": {}}


def _stripe_session(monkeypatch, session):
    monkeypatch.setattr(main.stripe, "checkout", types.SimpleNamespace(
        Session=types.SimpleNamespace(retrieve=lambda *a, **k: session)), raising=False)


def test_claim_window(monkeypatch):
    hour = 3600
    _stripe_session(monkeypatch, _session(created=1_000_000))
    assert main.claim("cs_test_abcdefghij", now=1_000_000 + 23 * hour) == "cus_buyer"
    with pytest.raises(main.Refused) as err:
        main.claim("cs_test_abcdefghij", now=1_000_000 + 25 * hour)
    assert err.value.status == 410
    # a payment that cleared later (bank debit) is timed from the charge, not the checkout page
    _stripe_session(monkeypatch, _session(created=1_000_000, charge_created=1_000_000 + 72 * hour))
    assert main.claim("cs_test_abcdefghij", now=1_000_000 + 80 * hour) == "cus_buyer"
    _stripe_session(monkeypatch, _session(created=1_000_000, paid=False))
    with pytest.raises(main.Refused) as err:
        main.claim("cs_test_abcdefghij", now=1_000_000)
    assert err.value.status == 402
    for bad in ("", "cs_live_x", "../etc", None, 7):
        with pytest.raises(main.Refused) as err:
            main.claim(bad)
        assert err.value.status == 400


def _stripe_customers(monkeypatch, by_email, charges, searchable=True):
    """by_email: exact email -> [customer ids]; charges: customer id -> [receipt numbers]."""
    def listed(email, limit):
        return {"data": [{"id": c, "email": email} for c in by_email.get(email, [])]}

    def searched(query, limit):
        if not searchable:
            raise main.stripe.error.StripeError("search is off")
        wanted = query[len('email:"'):-1].lower()
        return {"data": [{"id": c, "email": e} for e, ids in by_email.items() if e.lower() == wanted for c in ids]}

    class _Charges(list):
        def auto_paging_iter(self):
            return iter(self)

    monkeypatch.setattr(main.stripe, "Customer", types.SimpleNamespace(list=listed, search=searched), raising=False)
    monkeypatch.setattr(main.stripe, "Charge", types.SimpleNamespace(
        list=lambda customer, limit: _Charges({"paid": True, "receipt_number": r} for r in charges.get(customer, []))),
        raising=False)


def test_recover_finds_every_purchase_under_the_email(monkeypatch):
    _stripe_customers(monkeypatch, {"jim@example.com": ["cus_first", "cus_second"], "other@example.com": ["cus_other"]},
                      {"cus_first": ["1111-1111"], "cus_second": ["2222-2222"], "cus_other": ["3333-3333"]})
    assert main.recover(" jim@example.com ", "#2222-2222") == ["cus_second", "cus_first"]
    with pytest.raises(main.Refused) as err:
        main.recover("jim@example.com", "3333-3333")          # someone else's receipt
    assert err.value.status == 404
    for email, receipt in (("jim@example.com", "22222222"), ("not-an-email", "2222-2222"), (None, None), (5, [])):
        with pytest.raises(main.Refused) as err:
            main.recover(email, receipt)
        assert err.value.status == 400


@pytest.mark.parametrize("stored,typed,searchable", [
    ("jim@example.com", "Jim@Example.com", False),     # typed with capitals, stored lowercase
    ("Jim@Example.com", "jim@example.com", True),      # stored with capitals: only Search finds it
    ("Jim@Example.com", "Jim@Example.com", False),
])
def test_recover_ignores_email_capitalization(monkeypatch, stored, typed, searchable):
    _stripe_customers(monkeypatch, {stored: ["cus_buyer"]}, {"cus_buyer": ["1234-5678"]}, searchable)
    assert main.recover(typed, "1234-5678") == ["cus_buyer"]


def test_recover_is_rate_limited_per_email_and_per_caller(monkeypatch):
    _stripe_customers(monkeypatch, {}, {})
    for i in range(main.RECOVER_PER_EMAIL):
        with pytest.raises(main.Refused) as err:
            main.recover("victim@example.com", "0000-%04d" % i, caller="10.0.0.%d" % i)   # a different address each time
        assert err.value.status == 404
    with pytest.raises(main.Refused) as err:
        main.recover("Victim@Example.com", "0000-9999", caller="10.0.9.9")
    assert err.value.status == 429
    for i in range(main.RECOVER_PER_IP):
        with pytest.raises(main.Refused):
            main.recover("someone%d@example.com" % i, "0000-0000", caller="10.1.1.1")
    with pytest.raises(main.Refused) as err:
        main.recover("fresh@example.com", "0000-0000", caller="10.1.1.1")
    assert err.value.status == 429


def test_limit_forgets_after_an_hour(monkeypatch):
    clock = [1_000.0]
    monkeypatch.setattr(main.time, "time", lambda: clock[0])
    main.limit("checkout", "1.2.3.4", 2)
    main.limit("checkout", "1.2.3.4", 2)
    with pytest.raises(main.Refused) as err:
        main.limit("checkout", "1.2.3.4", 2)
    assert err.value.status == 429
    main.limit("checkout", "5.6.7.8", 2)                   # another caller is unaffected
    clock[0] += 3601
    main.limit("checkout", "1.2.3.4", 2)


def test_client_key():
    assert main.client_key(_Req({"X-Forwarded-For": "6.6.6.6, 203.0.113.9"})) == "203.0.113.9"   # last entry is Cloud Run's
    assert main.client_key(_Req({"X-Forwarded-For": "2001:db8:1:2:aaaa::1"})) == \
        main.client_key(_Req({"X-Forwarded-For": "2001:db8:1:2:bbbb::2"})) == "2001:db8:1:2::"
    assert main.client_key(_Req({}, remote_addr="198.51.100.7")) == "198.51.100.7"
    assert main.client_key(_Req({"X-Forwarded-For": "nonsense"})) == "unknown"


def test_localhost_is_not_an_allowed_origin_by_default():
    assert main.ALLOWED_ORIGINS == {"https://slamdunk.bet"}


def test_parse_grants_drops_junk():
    assert main.parse_grants("nba/2025-26/player-logs, NBA/2024-25/* ,../etc, a/b, nba/*/x") == [
        "nba/2025-26/player-logs", "nba/2024-25/*"]
    assert main.parse_grants(None) == []


def test_grants_round_trip_through_metadata():
    grants = [f"nba/{y}-{str(y + 1)[2:]}/*" for y in range(1980, 2060)]
    packed = main.pack_grants(grants)
    assert len(packed) > 1 and all(len(v) <= 500 for v in packed.values())
    assert sorted(main.unpack_grants({**packed, "other": "nba/2025-26/*"})) == sorted(grants)


def test_allowed_matches_folder_only():
    grants = ["nba/2025-26/player-logs", "wnba/2026/*"]
    assert main.allowed("files/nba/2025-26/player-logs/nba_2025-26_player-logs.csv", grants)
    assert not main.allowed("files/nba/2024-25/player-logs/x.csv", grants)
    assert not main.allowed("files/nba/2025-26/play-by-play/x.csv", grants)
    assert main.allowed("files/wnba/2026/first-events/x.csv", grants)
    assert not main.allowed("files/wnba/2025/first-events/x.csv", grants)
    # nothing outside files/<league>/<season>/<dataset>/<name> is ever downloadable
    assert not main.allowed("samples/nba/x.csv", ["nba/2025-26/*"])
    assert not main.allowed("files/nba/2025-26/player-logs/deeper/x.csv", ["nba/2025-26/*"])
    assert not main.allowed("files/nba/2025-26/x.csv", ["nba/2025-26/*"])


def test_parse_lookup():
    assert main.parse_lookup("sdb_nba_player-logs_pass") == ("nba", "player-logs", "pass")
    assert main.parse_lookup("sdb_wnba_all_season") == ("wnba", "all", "season")
    assert main.parse_lookup("sdb_nfl_archive") == ("nfl", "all", "archive")
    assert main.parse_lookup("something_else") is None
    assert main.parse_lookup(None) is None


PRICES = {
    ("nba", "player-logs", "pass"): {"id": "p_pl_pass", "amount": 4900, "currency": "usd", "season": "2026-27"},
    ("nba", "player-logs", "season"): {"id": "p_pl_season", "amount": 1200, "currency": "usd", "season": None, "completed": "2025-26"},
    ("nba", "all", "pass"): {"id": "p_all_pass", "amount": 12900, "currency": "usd", "season": "2026-27"},
    ("nba", "all", "season"): {"id": "p_all_season", "amount": 3900, "currency": "usd", "season": None, "completed": "2025-26"},
    ("nba", "all", "archive"): {"id": "p_archive", "amount": 24900, "currency": "usd", "season": None, "completed": "2025-26"},
    ("wnba", "player-logs", "season"): {"id": "p_w_season", "amount": 1000, "currency": "usd", "season": None, "completed": "2026"},
}
STOCK = {
    "nba": {"player-logs": ["2024-25", "2025-26", "2026-27"], "play-by-play": ["2025-26", "2026-27"]},
    "wnba": {"player-logs": ["2025", "2026"]},
}


def cart(*items):
    return [dict(zip(("league", "dataset", "season"), i)) for i in items]


def test_price_cart_picks_pass_or_season_price():
    lines, grants, labels = main.price_cart(
        cart(("nba", "player-logs", "2026-27"), ("nba", "player-logs", "2025-26"),
             ("nba", "player-logs", "2024-25"), ("nba", "player-logs", "2024-25")),
        PRICES, STOCK)
    assert lines == [{"price": "p_pl_pass", "quantity": 1}, {"price": "p_pl_season", "quantity": 2}]
    assert sorted(grants) == ["nba/2024-25/player-logs", "nba/2025-26/player-logs", "nba/2026-27/player-logs"]
    assert len(labels) == 3


def test_price_cart_bundles_and_archive():
    lines, grants, _ = main.price_cart(
        cart(("nba", "all", "2026-27"), ("nba", "all", "archive")), PRICES, STOCK)
    assert lines == [{"price": "p_all_pass", "quantity": 1}, {"price": "p_archive", "quantity": 1}]
    # the archive is every completed season, never the one in progress
    assert sorted(grants) == ["nba/2024-25/*", "nba/2025-26/*", "nba/2026-27/*"]
    _, only_archive, _ = main.price_cart(cart(("nba", "all", "archive")), PRICES, STOCK)
    assert sorted(only_archive) == ["nba/2024-25/*", "nba/2025-26/*"]


def test_price_cart_never_sells_an_unfinished_season_as_completed():
    prices = {k: v for k, v in PRICES.items() if k[2] != "pass"}     # between seasons: no pass on sale
    with pytest.raises(main.Refused) as err:                         # 2026-27 files are already up
        main.price_cart(cart(("nba", "player-logs", "2026-27")), prices, STOCK)
    assert err.value.status == 409
    _, grants, _ = main.price_cart(cart(("nba", "all", "archive")), prices, STOCK)
    assert grants and not any("2026-27" in g for g in grants)
    unnamed = {k: {**v, "completed": None} for k, v in prices.items()}
    for item in (("nba", "player-logs", "2025-26"), ("nba", "all", "archive")):
        with pytest.raises(main.Refused):
            main.price_cart(cart(item), unnamed, STOCK)


def test_price_cart_off_season_league_has_no_pass():
    lines, grants, _ = main.price_cart(cart(("wnba", "player-logs", "2026")), PRICES, STOCK)
    assert lines == [{"price": "p_w_season", "quantity": 1}] and grants == ["wnba/2026/player-logs"]


@pytest.mark.parametrize("items,status", [
    ([], 400),
    ("nope", 400),
    (cart(("nba", "player-logs", "2019-20")), 409),          # season not in the bucket
    (cart(("nba", "play-by-play", "2025-26")), 409),         # in the bucket, no price
    (cart(("mlb", "player-logs", "2026")), 409),             # league not on sale
    (cart(("nba", "player-logs", "archive")), 400),          # archive is league-wide
    (cart(("nba", "../x", "2025-26")), 400),
    ([{"league": "nba"}], 400),
])
def test_price_cart_refuses(items, status):
    with pytest.raises(main.Refused) as err:
        main.price_cart(items, PRICES, STOCK)
    assert err.value.status == status


def test_inventory():
    files = [{"league": "nba", "dataset": "player-logs", "season": s} for s in ("2025-26", "2024-25", "2025-26")]
    assert main.inventory(files) == {"nba": {"player-logs": ["2024-25", "2025-26"]}}


def test_throttle(monkeypatch):
    monkeypatch.setattr(main, "DOWNLOADS_PER_HOUR", 2)
    main.throttle("cus_a")
    main.throttle("cus_a")
    with pytest.raises(main.Refused) as err:
        main.throttle("cus_a")
    assert err.value.status == 429
    main.throttle("cus_b")


class _Http(_Req):
    def __init__(self, method, path, body=None, headers=None, args=None):
        super().__init__({"Origin": "https://slamdunk.bet", **(headers or {})}, "203.0.113.9")
        self.content_length = len(main.json.dumps(body)) if body is not None else None
        self.stream = io.BytesIO(main.json.dumps(body).encode())
        self.method, self.path, self._body, self.args = method, path, body, args or {}

    def get_json(self, silent=False):
        return self._body


def _call(*args, **kwargs):
    text, status, headers = main.store(_Http(*args, **kwargs))
    return status, main.json.loads(text), headers


def test_routes_end_to_end(monkeypatch):
    _no_revocations(monkeypatch)
    monkeypatch.setattr(main.stripe, "api_key", "rk_test_x")
    files = [{"path": "nba/2025-26/player-logs/a.csv", "league": "nba", "season": "2025-26",
              "dataset": "player-logs", "name": "a.csv", "bytes": 1, "updated": None},
             {"path": "nba/2025-26/play-by-play/b.csv", "league": "nba", "season": "2025-26",
              "dataset": "play-by-play", "name": "b.csv", "bytes": 1, "updated": None}]
    monkeypatch.setattr(main, "all_files", lambda: files)
    monkeypatch.setattr(main, "customer_grants", lambda c: {
        "cus_first": ["nba/2025-26/player-logs"], "cus_second": ["nba/2025-26/play-by-play"]}.get(c, []))
    monkeypatch.setattr(main, "signed_url", lambda path: "https://signed.example/" + path)
    first, second = main.make_token("cus_first"), main.make_token("cus_second")
    auth = {"Authorization": "Bearer " + first}

    status, body, headers = _call("GET", "/library", headers=auth)
    assert status == 200 and [f["name"] for f in body["files"]] == ["a.csv"]
    assert "Authorization" in headers["Access-Control-Allow-Headers"]
    # a token in the query string is not a token
    assert _call("GET", "/library", args={"t": first})[0] == 401
    assert _call("GET", "/download", headers=auth, args={"f": files[0]["path"]})[0] == 404

    status, body, _ = _call("POST", "/download", {"f": files[0]["path"]}, auth)
    assert status == 200 and body["url"].endswith("player-logs/a.csv")
    assert _call("POST", "/download", {"f": files[1]["path"]}, auth)[0] == 404     # not bought
    assert _call("POST", "/download", {"f": "../../secrets"}, auth)[0] == 404
    assert _call("POST", "/download", ["nope"], auth)[0] == 404

    # a second purchase joins the first when the browser shows the token it already holds
    _stripe_session(monkeypatch, _session(created=int(main.time.time()), customer="cus_second"))
    status, body, _ = _call("POST", "/claim", {"session_id": "cs_test_abcdefghij"}, auth)
    assert status == 200 and main.read_token(body["token"])[0] == ["cus_second", "cus_first"]
    status, both, _ = _call("GET", "/library", headers={"Authorization": "Bearer " + body["token"]})
    assert sorted(f["name"] for f in both["files"]) == ["a.csv", "b.csv"]
    # without it, the new token holds the new purchase only
    status, body, _ = _call("POST", "/claim", {"session_id": "cs_test_abcdefghij"})
    assert main.read_token(body["token"])[0] == ["cus_second"]

    status, body, _ = _call("POST", "/merge", {"tokens": [first, "junk", second]})
    assert status == 200 and main.read_token(body["token"])[0] == ["cus_first", "cus_second"]
    assert _call("POST", "/merge", {"tokens": ["junk"]})[0] == 401
    assert _call("POST", "/merge", {})[0] == 401


def test_unexpected_errors_answer_in_json(monkeypatch, capsys):
    monkeypatch.setattr(main.stripe, "api_key", "rk_test_x")
    monkeypatch.setattr(main, "catalog", lambda: 1 / 0)
    status, body, headers = _call("GET", "/catalog")
    assert status == 500 and "error" in body and headers["Access-Control-Allow-Origin"] == "https://slamdunk.bet"
    assert "ZeroDivisionError" in capsys.readouterr().err


def test_large_requests_are_refused(monkeypatch):
    monkeypatch.setattr(main.stripe, "api_key", "rk_test_x")
    assert _call("POST", "/claim", {"session_id": "a" * main.MAX_BODY_BYTES})[0] == 413
    request = _Http("POST", "/claim", {"session_id": "nope"}, {"Transfer-Encoding": "chunked"})
    request.content_length = None                             # a body that does not say how long it is
    assert main.store(request)[1] == 413
    assert request.stream.read() == b""                       # nothing left for the framework to load


def test_claims_are_rate_limited_per_caller(monkeypatch):
    monkeypatch.setattr(main.stripe, "api_key", "rk_test_x")
    monkeypatch.setattr(main, "CLAIM_PER_IP", 3)
    for _ in range(3):
        assert _call("POST", "/claim", {"session_id": "nope"})[0] == 400
    assert _call("POST", "/claim", {"session_id": "nope"})[0] == 429
