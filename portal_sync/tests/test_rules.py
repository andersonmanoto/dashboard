from portal_sync import rules


def _co(**kw):
    base = {
        "id": kw.pop("id"),
        "product_id": "p1",
        "network_id": "n1",
        "ticket": "high",
        "funnel_number": 1,
        "funnel_stage": "Purchase",
        "status": "active",
        "allow_aff_link": True,
    }
    base.update(kw)
    return base


def test_product_active_and_destination():
    assert rules.product_active(False, False) is False
    assert rules.product_active(True, False) is True
    assert rules.product_active(False, True) is True
    assert rules.product_active(None, None) is False
    assert rules.product_destination(True) == "affiliate"
    assert rules.product_destination(False) == "all"


def test_parse_email_list():
    assert rules.parse_email_list(None) == ([], 0)
    assert rules.parse_email_list(["A@x.com ", "a@x.com", "", "semarroba"]) == (
        ["a@x.com"],
        2,
    )
    assert rules.parse_email_list('["b@y.com"]') == (["b@y.com"], 0)
    assert rules.parse_email_list("c@z.com, d@z.com") == (["c@z.com", "d@z.com"], 0)
    assert rules.parse_email_list({"x": 1}) == ([], 1)


def test_eligibility():
    assert rules.front_url_eligible({"type": "VSL", "url": "https://a"})
    assert not rules.front_url_eligible({"type": "vsl", "url": "  "})
    assert not rules.front_url_eligible({"type": "upsell", "url": "https://a"})
    assert rules.asset_eligible({"destination": "All"})
    assert rules.asset_eligible({"destination": "affiliate"})
    assert not rules.asset_eligible({"destination": "internal"})


def test_checkout_candidate_filters():
    ok = _co(id=1)
    assert rules.checkout_is_candidate(ok)
    assert not rules.checkout_is_candidate({**ok, "funnel_stage": "Upsell"})
    assert not rules.checkout_is_candidate({**ok, "allow_aff_link": False})
    assert not rules.checkout_is_candidate({**ok, "status": "inactive"})
    assert not rules.checkout_is_candidate({**ok, "product_id": None})
    assert not rules.checkout_is_candidate({**ok, "ticket": "mid"})
    assert not rules.checkout_is_candidate({**ok, "funnel_number": 0})


def test_winner_is_per_ticket_and_keeps_whole_funnel():
    rows = [
        _co(id="h2a", ticket="high", funnel_number=2, quantity=2),
        _co(id="h2b", ticket="High", funnel_number=2, quantity=6),
        _co(id="h1", ticket="high", funnel_number=1),
        _co(id="l9", ticket="low", funnel_number=9),
        _co(id="l3", ticket="low", funnel_number=3),
        _co(id="h5off", ticket="high", funnel_number=5, status="inactive"),
        _co(id="other", network_id="n2", funnel_number=1),
    ]
    ids = {r["id"] for r in rules.pick_checkout_winners(rows)}
    assert ids == {"h2a", "h2b", "l9", "other"}


def test_resolver_match_and_conflict():
    r = rules.AffiliateResolver(
        [("b", ["Dup@x.com"]), ("a", ["dup@x.com", "solo@x.com"]), ("c", None)]
    )
    assert r.resolve("solo@x.com") == "a"
    assert r.resolve("none@x.com") is None
    assert r.resolve("*") is None
    assert r.resolve("dup@x.com") == "a"
    assert r.resolve("dup@x.com") == "a"
    assert r.conflicts == 1


def test_resolver_emails_as_text():
    # portal.affiliates.emails é text (um e-mail), não text[].
    r = rules.AffiliateResolver([("a", " Solo@X.com "), ("b", "")])
    assert r.resolve("solo@x.com") == "a"
    assert r.resolve("s") is None
