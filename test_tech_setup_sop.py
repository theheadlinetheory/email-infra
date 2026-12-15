"""New contact@ logins land at the bottom of the Client SDR Tech Setup SOP once."""
import cold_call_inbox as cci
import tech_setup_sop as sop


def _cell(i, text):
    return {"content": [{"startIndex": i, "paragraph": {"elements": [{"textRun": {"content": text + "\n"}}]}}]}


class FakeDocs:
    """Just enough of the Docs API: one tab, some text, then a 2-column table."""

    def __init__(self, rows):
        self.rows = [list(r) for r in rows]
        self.requests = []

    def documents(self):
        return self

    def _doc(self):
        rows, i = [], 101
        for email, pw in self.rows:
            rows.append({"tableCells": [_cell(i, email), _cell(i + 50, pw)]})
            i += 100
        content = [{"startIndex": 1, "endIndex": 100,
                    "paragraph": {"elements": [{"textRun": {"content": "Gmail Logins\n"}}]}},
                   {"startIndex": 100, "endIndex": i,
                    "table": {"rows": len(rows), "columns": 2, "tableRows": rows}},
                   {"startIndex": i, "endIndex": i + 1, "paragraph": {"elements": []}}]
        return {"tabs": [{"tabProperties": {"tabId": "t.0"},
                          "documentTab": {"body": {"content": content}}}]}

    def get(self, documentId, includeTabsContent):
        assert documentId == sop.DOC_ID
        doc = self._doc()
        return type("X", (), {"execute": lambda s: doc})()

    def batchUpdate(self, documentId, body):
        for r in body["requests"]:
            self.requests.append(r)
            if "insertTableRow" in r:
                self.rows.append(["", ""])
            elif "insertText" in r:
                idx = r["insertText"]["location"]["index"]
                row = (idx - 101) // 100
                self.rows[row][0 if (idx - 101) % 100 == 0 else 1] = r["insertText"]["text"]
        return type("X", (), {"execute": lambda s: {}})()


def test_appends_row_at_bottom():
    d = FakeDocs([("contact@woodyslandcare.info", "pw1")])
    res = sop.append_login("Contact@NewClient.info", "s3cret", docs=d)
    assert res == {"ok": True, "existed": False, "email": "contact@newclient.info", "as": "row"}
    assert d.rows[-1] == ["contact@newclient.info", "s3cret"]
    assert d.requests[0]["insertTableRow"]["insertBelow"] is True


def test_existing_address_untouched():
    d = FakeDocs([("contact@woodyslandcare.info", "pw1")])
    res = sop.append_login("contact@woodyslandcare.info", "other", docs=d)
    assert res["existed"] and d.requests == [] and d.rows == [["contact@woodyslandcare.info", "pw1"]]


def _order(oid, status="live", purpose=cci.PURPOSE, **extra):
    d = f"c{oid}.info"
    return {"id": oid, "status": status, "purpose": purpose, "domains": [d],
            "journal": {"domains": {d: {"mailboxes": [{"id": f"z{oid}", "email": f"contact@{d}"}]}}},
            **extra}


def _active(mid):
    return {"status": "ACTIVE", "password": "pw-" + mid}


def test_logs_each_active_mailbox_once_even_when_the_order_is_stuck():
    # 2 is High Southern: mailbox works, order held up at SmartLead tagging.
    orders = [_order(1), _order(2, status="provisioning"), _order(3, sop_logged_at="x"),
              _order(4, purpose=cci.PURPOSE + "_local"), _order(5, purpose="campaign")]
    calls = []
    append = lambda e, p: calls.append((e, p)) or {"ok": True}
    cci.log_active_to_sop(orders, login_for=_active, append=append, save=lambda o: None)
    assert calls == [("contact@c1.info", "pw-z1"), ("contact@c2.info", "pw-z2"),
                     ("contact@c4.info", "pw-z4")]
    assert all(orders[i]["sop_logged_at"] for i in (0, 1, 3))
    again = cci.log_active_to_sop(orders, login_for=_active, append=append, save=lambda o: None)
    assert again["pending"] == 0 and len(calls) == 3


def test_waits_quietly_while_zapmail_is_still_making_the_mailbox():
    unmade = _order(2, status="provisioning")
    unmade["journal"]["domains"]["c2.info"]["mailboxes"] = []
    orders = [_order(1, status="provisioning"), unmade]
    calls, saves = [], []
    res = cci.log_active_to_sop(
        orders, login_for=lambda m: {"status": "IN_PROGRESS", "password": "early"},
        append=lambda e, p: calls.append(e) or {"ok": True}, save=saves.append)
    assert res["waiting"] == [1, 2] and not res["errors"]
    assert calls == [] and saves == []
    assert not any("sop_logged_at" in o or "sop_error" in o for o in orders)


def test_failure_is_recorded_and_retried():
    orders = [_order(1)]
    ok = lambda e, p: {"ok": True}
    res = cci.log_active_to_sop(orders, login_for=lambda m: {"status": "ACTIVE", "password": None},
                                append=ok, save=lambda o: None)
    assert res["errors"] and "sop_logged_at" not in orders[0] and orders[0]["sop_error"]
    cci.log_active_to_sop(orders, login_for=_active, append=ok, save=lambda o: None)
    assert orders[0]["sop_logged_at"] and "sop_error" not in orders[0]


def test_tag_reads_survive_a_dead_graphql_host(monkeypatch):
    import setup as S
    asked = []

    def post(url, **kw):
        asked.append(url)
        dead = "fe-gql" in url

        def body():
            if dead:
                raise ValueError("Expecting value: line 1 column 1 (char 0)")
            return {"data": {"tags": [{"id": 1, "name": "Zapmail"}]}}
        return type("R", (), {"json": staticmethod(body)})()

    monkeypatch.setattr(S, "SMARTLEAD_GQL", "https://fe-gql.smartlead.ai/v1/graphql")
    monkeypatch.setattr(S, "sl_internal_headers", lambda: {})
    monkeypatch.setattr(S.requests, "post", post)
    assert "Zapmail" in S.sl_get_all_tags()
    assert len(asked) == 2 and "//gql." in asked[1]
