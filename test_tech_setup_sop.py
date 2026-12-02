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


def test_logs_only_live_unlogged_orders_once():
    orders = [_order(1), _order(2, status="provisioning"), _order(3, sop_logged_at="x"),
              _order(4, purpose=cci.PURPOSE + "_local")]
    calls = []
    res = cci.log_live_to_sop(orders, password_for=lambda mid: "pw-" + mid,
                              append=lambda e, p: calls.append((e, p)) or {"ok": True},
                              save=lambda o: None)
    assert calls == [("contact@c1.info", "pw-z1"), ("contact@c4.info", "pw-z4")]
    assert orders[0]["sop_logged_at"] and orders[3]["sop_logged_at"]
    assert "sop_logged_at" not in orders[1]
    again = cci.log_live_to_sop(orders, password_for=lambda m: "x",
                                append=lambda e, p: calls.append(e) or {"ok": True},
                                save=lambda o: None)
    assert again["pending"] == 0 and len(calls) == 2


def test_failure_is_recorded_and_retried():
    orders = [_order(1)]
    res = cci.log_live_to_sop(orders, password_for=lambda m: None,
                              append=lambda e, p: {"ok": True}, save=lambda o: None)
    assert res["errors"] and "sop_logged_at" not in orders[0] and orders[0]["sop_error"]
    cci.log_live_to_sop(orders, password_for=lambda m: "pw",
                        append=lambda e, p: {"ok": True}, save=lambda o: None)
    assert orders[0]["sop_logged_at"] and "sop_error" not in orders[0]
