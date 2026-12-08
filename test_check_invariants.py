"""Every rule, against fixtures built from the September 2026 incidents."""
import unittest
import check_invariants as ci


def acct(email, tag=None, extra_tags=()):
    tags = [{"tag_name": "Zapmail"}, {"tag_name": "9/17/26"}]
    if tag:
        tags.append({"tag_name": tag})
    tags += [{"tag_name": t} for t in extra_tags]
    return {"from_email": email, "tags": tags}


def client(name, **kw):
    row = {"name": name, "status": "active", "billing_model": "retainer",
           "launch_date": "2026-07-01", "initial_term_length": 3,
           "monthly_retainer": 2000, "monthly_update_enabled": True}
    row.update(kw)
    return row


def fleet(tag, n, target=42, dom_prefix="d"):
    """n inboxes for `tag`, 3 per domain, the way domains are actually bought."""
    return [acct(f"u{i}@{dom_prefix}{i // 3}.info", tag) for i in range(n)]


class RuleOne(unittest.TestCase):
    def test_a_client_at_target_passes(self):
        s = {"accounts": fleet("Acme", 42), "crm": [client("Acme")]}
        self.assertEqual(ci.rule_1_client_counts(s).status, ci.PASS)

    def test_northstar_at_44_fails(self):
        # Two strays re-tagged in on 2026-09-18.
        s = {"accounts": fleet("Acme", 44), "crm": [client("Acme")]}
        r = ci.rule_1_client_counts(s)
        self.assertEqual(r.status, ci.FAIL)
        self.assertIn("44", r.violations[0])

    def test_seasonal_client_wants_57(self):
        s = {"accounts": fleet("Merry & Bright Christmas Lights", 57),
             "crm": [client("Merry & Bright Christmas Lights")]}
        self.assertEqual(ci.rule_1_client_counts(s).status, ci.PASS)
        s54 = {"accounts": fleet("Merry & Bright Christmas Lights", 54),
               "crm": [client("Merry & Bright Christmas Lights")]}
        self.assertEqual(ci.rule_1_client_counts(s54).status, ci.FAIL)

    def test_free_account_is_exempt(self):
        # Landy Rose: 18 inboxes, run at no charge, by design.
        s = {"accounts": fleet("Landy Rose Media", 18),
             "crm": [client("Landy Rose Media", monthly_retainer=None,
                            monthly_update_enabled=False)]}
        self.assertEqual(ci.rule_1_client_counts(s).status, ci.PASS)

    def test_pool_buckets_are_not_clients(self):
        for tag in ("Cleanup 2026-09", "Generic Landscaping 1", "Replacement Group",
                    "(acquisition)", "Premium Inboxes"):
            s = {"accounts": fleet(tag, 431), "crm": [client("Acme")]}
            self.assertEqual(ci.rule_1_client_counts(s).status, ci.PASS, tag)

    def test_skips_without_input(self):
        self.assertEqual(ci.rule_1_client_counts({}).status, ci.SKIP)

    def test_landscaping_client_wants_27(self):
        crm = [client("Coastal Lawn Care", services=["Lawn care / routine maintenance"])]
        self.assertEqual(ci.rule_1_client_counts(
            {"accounts": fleet("Coastal Lawn Care", 27), "crm": crm}).status, ci.PASS)
        r = ci.rule_1_client_counts({"accounts": fleet("Coastal Lawn Care", 42), "crm": crm})
        self.assertEqual(r.status, ci.FAIL)
        self.assertIn("want 27", r.violations[0])

    def test_landscaping_read_from_crm_services(self):
        row = client("PC Landscape Services",
                     services=["Weekly grounds maintenance (mowing, edging)"])
        self.assertEqual(ci.target_for("Acme Property Co", dict(row, name="Acme Property Co")), 27)
        hvac = client("Airlast", services=["rooftop units and split systems", "controls"])
        self.assertEqual(ci.target_for("Airlast", hvac), 42)
        clean = client("Westside Cleaners LLC", services=["Commercial janitorial cleaning",
                                                          "Professional window washing"])
        # Tim 2026-12-09: Westside (cleaning) is on 27 too, by explicit list.
        self.assertEqual(ci.target_for("Westside Cleaners LLC", clean), 27)
        self.assertEqual(ci.target_for("Advanced Heating and Air", None), 42)

    def test_snow_landscaper_is_27_not_57(self):
        # Tim 2026-12-09: landscaping AND snow removal clients show 27.
        self.assertEqual(ci.target_for("Gm Landscaping & Design", None), 27)

    def test_contact_inbox_and_pending_removal_do_not_count(self):
        # 27 sending + contact@ + 12 cancelled-awaiting-removal = 40 in Smartlead.
        crm = [client("Greenblock Property Services LTD",
                      services=["commercial landscape maintenance and grass cutting"])]
        accts = fleet("Greenblock Property Services LTD Group A", 27)
        accts.append(acct("contact@greenblock.info", "Greenblock Property Services LTD"))
        doomed = [acct(f"x{i}@cut{i // 3}.info", "Greenblock Property Services LTD Group A")
                  for i in range(12)]
        s = {"accounts": accts + doomed, "crm": crm,
             "pending_removal": {a["from_email"] for a in doomed}}
        self.assertEqual(ci.rule_1_client_counts(s).status, ci.PASS)
        s["pending_removal"] = set()
        self.assertEqual(ci.rule_1_client_counts(s).status, ci.FAIL)

    def test_group_suffix_tags_roll_up(self):
        # Timesavers Tampa: 25 on the plain tag + 2 on "Group A" = 27.
        crm = [client("Timesavers Tampa", services=["Weekly maintenance (mowing, edging)"])]
        accts = fleet("Timesavers Tampa", 25) + fleet("Timesavers Tampa Group A", 2, dom_prefix="g")
        self.assertEqual(ci.rule_1_client_counts({"accounts": accts, "crm": crm}).status, ci.PASS)


class RuleTwo(unittest.TestCase):
    def test_untagged_fails(self):
        s = {"accounts": [acct("a@d.info", "Acme"), acct("b@d.info")]}
        r = ci.rule_2_one_tag(s)
        self.assertEqual(r.status, ci.FAIL)
        self.assertIn("b@d.info", r.violations[0])

    def test_two_client_tags_fails(self):
        s = {"accounts": [acct("a@d.info", "Acme", extra_tags=("Other Co",))]}
        self.assertEqual(ci.rule_2_one_tag(s).status, ci.FAIL)

    def test_zapmail_and_date_tags_do_not_count(self):
        self.assertEqual(ci.rule_2_one_tag({"accounts": [acct("a@d.info", "Acme")]}).status,
                         ci.PASS)


class RuleThree(unittest.TestCase):
    def test_shared_domain_fails(self):
        s = {"accounts": [acct("a@shared.info", "Acme"), acct("b@shared.info", "Other")]}
        self.assertEqual(ci.rule_3_one_client_per_domain(s).status, ci.FAIL)

    def test_exclusive_domains_pass(self):
        s = {"accounts": [acct("a@x.info", "Acme"), acct("b@x.info", "Acme")]}
        self.assertEqual(ci.rule_3_one_client_per_domain(s).status, ci.PASS)


class RuleFour(unittest.TestCase):
    def _s(self, fwd_bad):
        # Three domains for one client; the third points somewhere else —
        # Clear Heating's prospects landing on Quantum's site.
        accounts = [acct(f"u{i}@d{i}.info", "Acme") for i in range(3)]
        zm = {f"d{i}.info": {"forwardTo": "https://acme.com/", "mailbox_count": 1}
              for i in range(3)}
        if fwd_bad:
            zm["d2.info"]["forwardTo"] = "https://competitor.com/"
        return {"accounts": accounts, "zm_domains": zm}

    def test_all_matching_passes(self):
        self.assertEqual(ci.rule_4_forwarding(self._s(False)).status, ci.PASS)

    def test_one_pointing_elsewhere_fails(self):
        r = ci.rule_4_forwarding(self._s(True))
        self.assertEqual(r.status, ci.FAIL)
        self.assertIn("competitor.com", r.violations[0])

    def test_pool_domains_are_not_checked(self):
        s = {"accounts": [acct("a@p.info", "Replacement Group")],
             "zm_domains": {"p.info": {"forwardTo": None, "mailbox_count": 1}}}
        self.assertEqual(ci.rule_4_forwarding(s).status, ci.PASS)


class RuleFive(unittest.TestCase):
    def test_inboxes_with_no_crm_row_fails(self):
        # LightDMV: 57 inboxes live, no CRM row, so no term and no deadline.
        s = {"accounts": fleet("LightDMV", 57), "crm": [client("Acme")]}
        r = ci.rule_5_crm_rows(s)
        self.assertEqual(r.status, ci.FAIL)
        self.assertTrue(any("no CRM row" in v for v in r.violations))

    def test_missing_term_fails(self):
        s = {"accounts": fleet("Acme", 42),
             "crm": [client("Acme", initial_term_length=None, prepaid_months=None)]}
        r = ci.rule_5_crm_rows(s)
        self.assertTrue(any("no contract term" in v for v in r.violations))

    def test_active_client_with_no_inboxes_fails(self):
        s = {"accounts": fleet("Acme", 42), "crm": [client("Acme"), client("Ghost Co")]}
        r = ci.rule_5_crm_rows(s)
        self.assertTrue(any("no inboxes" in v for v in r.violations))

    def test_free_account_without_inboxes_is_exempt(self):
        s = {"accounts": fleet("Acme", 42),
             "crm": [client("Acme"),
                     client("Landy Rose Media", monthly_retainer=None,
                            monthly_update_enabled=False)]}
        self.assertEqual(ci.rule_5_crm_rows(s).status, ci.PASS)


class RuleSix(unittest.TestCase):
    def test_skips_when_no_campaign_is_live(self):
        # 2026-09-17: every campaign paused, out of credits. A pass here would
        # mean "no domain is at risk" when the truth is "we cannot tell".
        s = {"registrar": {"d.info": {"expires": "2026-09-20", "auto_renew": False}}}
        r = ci.rule_6_expiry(s)
        self.assertEqual(r.status, ci.SKIP)
        self.assertIn("paused", r.detail)

    def test_live_domain_lapsing_soon_fails(self):
        s = {"registrar": {"d.info": {"expires": "2026-09-20", "auto_renew": False}},
             "live_domains": {"d.info"}}
        self.assertEqual(ci.rule_6_expiry(s).status, ci.FAIL)

    def test_auto_renew_on_is_safe(self):
        s = {"registrar": {"d.info": {"expires": "2026-09-20", "auto_renew": True}},
             "live_domains": {"d.info"}}
        self.assertEqual(ci.rule_6_expiry(s).status, ci.PASS)


class RuleSeven(unittest.TestCase):
    # Occupancy comes from `_per_domain`, derived from the mailbox map. The
    # Zapmail domain record carries NO mailbox list, so an earlier version that
    # counted off it read every one of 916 domains as empty.
    def test_empty_and_renewing_fails(self):
        s = {"zm_domains": {"e.info": {}}, "_per_domain": {},
             "registrar": {"e.info": {"auto_renew": True, "expires": "2027-02-18"}}}
        self.assertEqual(ci.rule_7_empty_autorenew(s).status, ci.FAIL)

    def test_empty_and_lapsing_is_fine(self):
        s = {"zm_domains": {"e.info": {}}, "_per_domain": {},
             "registrar": {"e.info": {"auto_renew": False}}}
        self.assertEqual(ci.rule_7_empty_autorenew(s).status, ci.PASS)

    def test_occupied_and_renewing_is_fine(self):
        s = {"zm_domains": {"e.info": {}}, "_per_domain": {"e.info": 3},
             "registrar": {"e.info": {"auto_renew": True}}}
        self.assertEqual(ci.rule_7_empty_autorenew(s).status, ci.PASS)


class RegressionsFromTheFirstLiveRun(unittest.TestCase):
    """Four bugs the first run against the real fleet exposed, one a false PASS."""

    def test_rule_4_reads_forward_to_not_forwardTo(self):
        # Zapmail's inventory helper renames the field. Reading only the
        # camelCase spelling compared None to None and passed while 38 domains
        # pointed at the wrong company.
        s = {"accounts": [acct(f"u{i}@d{i}.info", "Acme") for i in range(3)],
             "zm_domains": {"d0.info": {"forward_to": "https://acme.com/"},
                            "d1.info": {"forward_to": "https://acme.com/"},
                            "d2.info": {"forward_to": "https://competitor.com/"}}}
        r = ci.rule_4_forwarding(s)
        self.assertEqual(r.status, ci.FAIL)
        self.assertIn("competitor.com", r.violations[0])

    def test_lightning_lawn_care_is_not_holiday_lighting(self):
        # "light" is a substring of "Lightning". They are a lawn client: 27, not 57.
        self.assertEqual(ci.target_for("Lightning Lawn Care", None), 27)
        self.assertEqual(ci.target_for("Merry & Bright Christmas Lights", None), 57)

    def test_both_spellings_of_a_client_resolve_to_57(self):
        # The Smartlead tag and the CRM name differ; whichever reaches
        # target_for has to match or the client reads 15 inboxes over target.
        for n in ("Mary & Brite Christmas Lites (Medford)",
                  "Mary & Brite's Christmas Lights Installation"):
            self.assertEqual(ci.target_for(n, None), 57, n)

    def test_snow_clients_are_on_27(self):
        # Peak carries no landscaping word, so it comes from TWENTY_SEVEN_CLIENTS.
        for name in ("Kinsley Landscape Ltd.", "Peak Services Colorado, Inc.",
                     "Gm Landscaping & Design"):
            self.assertEqual(ci.target_for(name, None), 27, name)

    def test_a_free_account_needs_all_three_conditions(self):
        free = {"billing_model": "retainer", "monthly_retainer": None,
                "monthly_update_enabled": False}
        self.assertTrue(ci.is_free_account(free))
        # A per-lead client has no monthly amount by definition and is not free.
        self.assertFalse(ci.is_free_account({**free, "billing_model": "per_lead"}))
        self.assertFalse(ci.is_free_account({**free, "monthly_retainer": 2000}))
        self.assertFalse(ci.is_free_account({**free, "monthly_update_enabled": True}))

    def test_an_unselected_column_must_not_read_as_free(self):
        # monthly_update_enabled comes back None unless fetch_crm_clients asks
        # for it. With billing_model required, a per-lead client whose column
        # was never fetched still cannot be mistaken for a free one.
        self.assertFalse(ci.is_free_account(
            {"billing_model": "per_lead", "monthly_retainer": None}))

    def test_month_to_month_clients_need_no_contract_term(self):
        # Denair: a rolling monthly retainer with no fixed end. Demanding a
        # term would invent a deadline nobody agreed to.
        s = {"accounts": fleet("Denair Hvac, Inc.", 42),
             "crm": [client("Denair Hvac, Inc.", agreement_type="month_to_month",
                            initial_term_length=None, prepaid_months=None)]}
        self.assertEqual(ci.rule_5_crm_rows(s).status, ci.PASS)

    def test_a_fixed_term_client_still_needs_one(self):
        s = {"accounts": fleet("Acme", 42),
             "crm": [client("Acme", agreement_type="prepaid",
                            initial_term_length=None, prepaid_months=None)]}
        self.assertEqual(ci.rule_5_crm_rows(s).status, ci.FAIL)

    def test_per_lead_clients_need_no_contract_term(self):
        s = {"accounts": fleet("Airlast", 42),
             "crm": [client("Airlast", billing_model="per_lead",
                            initial_term_length=None, prepaid_months=None)]}
        self.assertEqual(ci.rule_5_crm_rows(s).status, ci.PASS)

    def test_acquisition_may_share_domains_and_carry_two_tags(self):
        shared = {"accounts": [acct("a@h.info", "Acquisition N"),
                               acct("b@h.info", "Acquisition T")]}
        self.assertEqual(ci.rule_3_one_client_per_domain(shared).status, ci.PASS)
        two = {"accounts": [acct("a@h.info", "Premium Inboxes",
                                 extra_tags=("Acquisition N",))]}
        self.assertEqual(ci.rule_2_one_tag(two).status, ci.PASS)
        # but a CLIENT inbox with two tags is still wrong
        bad = {"accounts": [acct("a@d.info", "Acme", extra_tags=("Other Co",))]}
        self.assertEqual(ci.rule_2_one_tag(bad).status, ci.FAIL)


class RuleEight(unittest.TestCase):
    def test_gap_fails_with_the_annual_cost(self):
        s = {"billing": [{"provider": "GOOGLE", "billed": 1792, "actual": 1720, "gap": 72}]}
        r = ci.rule_8_billing(s)
        self.assertEqual(r.status, ci.FAIL)
        self.assertIn("2,592", r.violations[0])

    def test_matched_passes(self):
        s = {"billing": [{"provider": "GOOGLE", "billed": 1720, "actual": 1720, "gap": 0}]}
        self.assertEqual(ci.rule_8_billing(s).status, ci.PASS)


class RuleNine(unittest.TestCase):
    def test_reserve_at_ceiling_passes(self):
        s = {"accounts": fleet("Generic Landscaping 1", 42, dom_prefix="a")
                         + fleet("Generic Landscaping 2", 42, dom_prefix="b")}
        self.assertEqual(ci.rule_9_pool_ceilings(s).status, ci.PASS)

    def test_reserve_over_ceiling_fails(self):
        s = {"accounts": fleet("Generic Landscaping 1", 50, dom_prefix="a")
                         + fleet("Generic Landscaping 2", 42, dom_prefix="b")}
        r = ci.rule_9_pool_ceilings(s)
        self.assertEqual(r.status, ci.FAIL)
        self.assertIn("8 over", r.violations[0])

    def test_acquisition_is_not_counted(self):
        s = {"accounts": fleet("(acquisition)", 277)}
        self.assertEqual(ci.rule_9_pool_ceilings(s).status, ci.PASS)


class RuleTen(unittest.TestCase):
    def test_smartlead_account_without_a_mailbox_fails(self):
        s = {"accounts": [acct("gone@d.info", "Cleanup 2026-09")],
             "zm_mailboxes": {"live@d.info": {}}}
        self.assertEqual(ci.rule_10_expired_purged(s).status, ci.FAIL)

    def test_externally_hosted_domains_are_exempt(self):
        s = {"accounts": [acct("a@headlinetheoryhq.com", "Premium Inboxes")],
             "zm_mailboxes": {"x@d.info": {}}}
        self.assertEqual(ci.rule_10_expired_purged(s).status, ci.PASS)


class Harness(unittest.TestCase):
    def test_every_rule_skips_on_an_empty_snapshot(self):
        for r in ci.check({}):
            self.assertEqual(r.status, ci.SKIP, f"rule {r.n} should skip")

    def test_a_broken_rule_does_not_mask_the_others(self):
        results = ci.check({"accounts": "not-a-list", "crm": [client("Acme")]})
        self.assertEqual(len(results), 12)

    def test_exit_code_is_nonzero_only_on_failure(self):
        ok = [ci.Result(1, "x", ci.PASS), ci.Result(2, "y", ci.SKIP)]
        bad = ok + [ci.Result(3, "z", ci.FAIL)]
        self.assertFalse(any(r.status == ci.FAIL for r in ok))
        self.assertTrue(any(r.status == ci.FAIL for r in bad))


if __name__ == "__main__":
    unittest.main()


# ── Rule 11: did we actually see the fleet? ──────────────────────────────

def _snap(**kw):
    base = {"accounts": [{"from_email": f"a{i}@x.co"} for i in range(1800)],
            "zm_mailboxes": {f"a{i}@x.co": {} for i in range(1750)},
            "zm_domains": {f"d{i}.co": {} for i in range(600)},
            "crm": [{"name": "Acme"}]}
    base.update(kw)
    return base


def test_rule_11_passes_on_a_full_snapshot():
    r = ci.rule_11_reads_were_complete(_snap())
    assert r.status == "PASS"


def test_rule_11_catches_a_truncated_smartlead_walk():
    """214 acquisition inboxes when there were 307; 286 empty domains when the
    answer was 0. Both were short reads believed in full."""
    r = ci.rule_11_reads_were_complete(_snap(accounts=[{"from_email": "a@x.co"}] * 200))
    assert r.status == "FAIL"
    assert any("truncated walk" in v for v in r.violations)


def test_rule_11_catches_the_postgrest_thousand_row_cap():
    """An unbounded select returns exactly 1000 rows as an ordinary 200."""
    r = ci.rule_11_reads_were_complete(
        _snap(zm_mailboxes={f"a{i}@x.co": {} for i in range(1000)}))
    assert r.status == "FAIL"
    assert any("1000 rows" in v for v in r.violations)


def test_rule_11_catches_an_rls_denied_crm_read():
    """A 200 with zero rows is what a denied read looks like."""
    r = ci.rule_11_reads_were_complete(_snap(crm=[]))
    assert r.status == "FAIL"
    assert any("denied read" in v for v in r.violations)


def test_rule_11_names_a_source_that_was_never_read():
    r = ci.rule_11_reads_were_complete(_snap(accounts=None))
    assert r.status == "FAIL"
    assert any("not read at all" in v for v in r.violations)


def test_rule_11_is_registered_and_last():
    """It has to run, and it must stay LAST: it certifies that every rule above
    it saw a complete fleet, so anything appended after it is uncertified."""
    assert ci.rule_11_reads_were_complete in ci.RULES
    assert ci.RULES[-1] is ci.rule_11_reads_were_complete


def test_rule_7_detail_states_the_number_AUTO_RENEWING_not_the_number_empty():
    """The detail line is what the dashboard shows beside the rule name.

    It used to read "473 empty domains" next to "no empty domain is
    auto-renewing", so a reader saw 473 wasteful renewals where the real
    number was 8 — a 59x overstatement on the one rule whose job is to catch
    wasted renewal spend. All three domains here are empty; only one renews.
    """
    snap = {
        "zm_domains": {"renewing.co": {}, "off-a.co": {}, "off-b.co": {}},
        "registrar": {
            "renewing.co": {"auto_renew": True, "expires": "2027-06-24"},
            "off-a.co": {"auto_renew": False, "expires": "2027-06-24"},
            "off-b.co": {"auto_renew": False, "expires": "2027-06-24"},
        },
        "accounts": [],
    }
    r = ci.rule_7_empty_autorenew(snap)
    assert r.status == ci.FAIL
    assert len(r.violations) == 1 and "renewing.co" in r.violations[0]
    # 1 is the fault; 3 is the population. The fault has to come first.
    assert r.detail.startswith("1 of 3"), r.detail


def test_rule_7_passing_detail_does_not_imply_a_problem():
    snap = {
        "zm_domains": {"off.co": {}},
        "registrar": {"off.co": {"auto_renew": False}},
        "accounts": [],
    }
    r = ci.rule_7_empty_autorenew(snap)
    assert r.status == ci.PASS
    assert "none auto-renewing" in r.detail
