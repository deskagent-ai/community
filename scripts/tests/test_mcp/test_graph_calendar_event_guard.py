# Copyright (C) 2026 realvirtual GmbH
# This file is part of DeskAgent.
# AGPL-3.0-or-later - see LICENSE for details.


"""
Tests for graph_create_calendar_event (plan-2697 P4, D12).

The Graph HTTP layer is replaced by an in-memory fake (``graph_request`` is
monkeypatched in the calendar module), so no network is touched. Only synthetic
data: addresses under ``example.invalid`` and invented subjects.

Covers:
- the invitation contract is honest (response says invitations are always sent
  and names the recipients; send_invites has no effect)
- duplicate guard: same normalized subject + start + attendee set -> no second POST,
  regardless of how the attendees are written (string, JSON list, other case)
- different start or attendees -> new POST
- calendarView failure -> fail closed (no POST, error names the reason)
"""

import json
import sys
from pathlib import Path

import pytest

MCP_DIR = Path(__file__).parent.parent.parent.parent / "mcp"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

from msgraph import base as graph_base  # noqa: E402
from msgraph import msgraph_calendar as cal  # noqa: E402


SUBJECT = "Synthetic Review Meeting"
START = "2031-03-04T10:00:00"
END = "2031-03-04T11:00:00"
ADDR_A = "alice@example.invalid"
ADDR_B = "bob@example.invalid"


class FakeGraph:
    """In-memory stand-in for msgraph.base.graph_request."""

    def __init__(self):
        self.events = []
        self.calls = []
        self.fail_calendar_view = None  # exception to raise on calendarView

    @property
    def posts(self):
        return [c for c in self.calls if c["method"] == "POST"]

    @property
    def views(self):
        return [c for c in self.calls if c["endpoint"].endswith("/calendarView")]

    def __call__(self, endpoint, method="GET", params=None, json_body=None):
        self.calls.append({"endpoint": endpoint, "method": method,
                           "params": params, "json_body": json_body})
        if method == "GET" and endpoint.endswith("/calendarView"):
            if self.fail_calendar_view is not None:
                raise self.fail_calendar_view
            return {"value": [dict(e) for e in self.events]}
        if method == "POST" and endpoint.endswith("/events"):
            event = {
                "id": f"evt-{len(self.events) + 1}",
                "subject": json_body["subject"],
                # Graph echoes local times with 7 fractional digits
                "start": {"dateTime": json_body["start"]["dateTime"] + ".0000000",
                          "timeZone": "Europe/Berlin"},
                "end": {"dateTime": json_body["end"]["dateTime"] + ".0000000",
                        "timeZone": "Europe/Berlin"},
                "attendees": [
                    {"emailAddress": {"address": a["emailAddress"]["address"]},
                     "type": "required"}
                    for a in json_body.get("attendees", [])
                ],
                "isOnlineMeeting": json_body.get("isOnlineMeeting", False),
                "onlineMeeting": ({"joinUrl": "https://example.invalid/join/1"}
                                  if json_body.get("isOnlineMeeting") else None),
                "isCancelled": False,
            }
            self.events.append(event)
            return event
        raise AssertionError(f"unexpected Graph call: {method} {endpoint}")


@pytest.fixture
def graph(monkeypatch):
    fake = FakeGraph()
    monkeypatch.setattr(cal, "graph_request", fake)
    monkeypatch.setattr(graph_base, "get_access_token", lambda: "synthetic-token")
    monkeypatch.setattr(cal, "register_link", lambda *a, **k: True)
    monkeypatch.setattr(cal, "mcp_log", lambda *a, **k: None)
    return fake


def _create(**overrides):
    kwargs = {"subject": SUBJECT, "start_datetime": START, "end_datetime": END,
              "attendees": ADDR_A}
    kwargs.update(overrides)
    return cal.graph_create_calendar_event(**kwargs)


def _json(text):
    assert not text.startswith("ERROR"), text
    return json.loads(text)


# --- first call / honest contract -------------------------------------------

def test_first_call_posts_once(graph):
    out = _json(_create())
    assert len(graph.posts) == 1
    assert out["status"] == "created"
    assert graph.posts[0]["json_body"]["attendees"] == [
        {"emailAddress": {"address": ADDR_A}, "type": "required"}]


def test_response_says_invitations_are_sent_and_names_recipients(graph):
    out = _json(_create(attendees=f"{ADDR_A}; {ADDR_B}"))
    assert "always sent as invitations" in out["message"]
    assert out["invitation_policy"] == "Events with attendees are always sent as invitations."
    assert out["invites_sent"] is True
    assert out["invitations_sent_to"] == [ADDR_A, ADDR_B]
    assert ADDR_A in out["message"] and ADDR_B in out["message"]


def test_send_invites_false_has_no_effect_and_says_so(graph):
    out = _json(_create(send_invites=False))
    assert len(graph.posts) == 1
    assert out["invites_sent"] is True
    assert "no effect" in out["warning"]


def test_docstring_states_invitation_policy():
    doc = cal.graph_create_calendar_event.__doc__
    assert "Events with attendees are always sent as invitations" in doc
    assert "NO EFFECT" in doc


def test_post_and_view_use_same_mailbox(graph):
    _create(mailbox="shared@example.invalid")
    assert graph.views[0]["endpoint"] == "/users/shared@example.invalid/calendarView"
    assert graph.posts[0]["endpoint"] == "/users/shared@example.invalid/events"


# --- duplicate guard (the "Beesten" case) ------------------------------------

def test_second_call_plain_string_is_not_posted_again(graph):
    _json(_create(attendees=ADDR_A))
    out = _json(_create(attendees=ADDR_A))
    assert len(graph.posts) == 1
    assert out["status"] == "already_exists"
    assert "already exists" in out["message"]
    assert out["invites_sent"] is False
    assert out["event"]["id"] == "evt-1"


def test_second_call_json_list_string_is_not_posted_again(graph):
    _json(_create(attendees=ADDR_A))
    out = _json(_create(attendees=json.dumps([ADDR_A])))
    assert len(graph.posts) == 1
    assert "already exists" in out["message"]


def test_second_call_different_case_is_not_posted_again(graph):
    _json(_create(attendees=ADDR_A))
    out = _json(_create(attendees=f'["{ADDR_A.upper()}"]',
                        subject="  synthetic   REVIEW meeting "))
    assert len(graph.posts) == 1
    assert "already exists" in out["message"]


def test_attendee_order_and_separator_do_not_matter(graph):
    _json(_create(attendees=f"{ADDR_A}, {ADDR_B}"))
    out = _json(_create(attendees=f"{ADDR_B};{ADDR_A}"))
    assert len(graph.posts) == 1
    assert out["status"] == "already_exists"


def test_start_without_seconds_matches(graph):
    _json(_create())
    out = _json(_create(start_datetime="2031-03-04T10:00"))
    assert len(graph.posts) == 1
    assert out["status"] == "already_exists"


# --- different event -> POST ---------------------------------------------------

def test_different_start_posts(graph):
    _json(_create())
    out = _json(_create(start_datetime="2031-03-04T14:00:00",
                        end_datetime="2031-03-04T15:00:00"))
    assert len(graph.posts) == 2
    assert out["status"] == "created"


def test_different_attendees_post(graph):
    _json(_create(attendees=ADDR_A))
    out = _json(_create(attendees=f"{ADDR_A}, {ADDR_B}"))
    assert len(graph.posts) == 2
    assert out["status"] == "created"


def test_different_subject_posts(graph):
    _json(_create())
    _json(_create(subject="Synthetic Follow-up Meeting"))
    assert len(graph.posts) == 2


def test_cancelled_existing_event_does_not_block(graph):
    _json(_create())
    graph.events[0]["isCancelled"] = True
    _json(_create())
    assert len(graph.posts) == 2


# --- calendarView failure -> fail closed ---------------------------------------

def test_calendar_view_error_fails_closed(graph):
    graph.fail_calendar_view = RuntimeError("synthetic 503 from calendarView")
    out = _create()
    assert out.startswith("ERROR")
    assert "calendarView" in out and "synthetic 503" in out
    assert "NOT created" in out
    assert graph.posts == []


def test_calendar_view_error_payload_fails_closed(graph, monkeypatch):
    def view_error(endpoint, method="GET", params=None, json_body=None):
        graph.calls.append({"endpoint": endpoint, "method": method,
                            "params": params, "json_body": json_body})
        if method == "GET":
            return {"error": {"message": "synthetic access denied"}}
        raise AssertionError("POST must not happen")
    monkeypatch.setattr(cal, "graph_request", view_error)
    out = _create()
    assert out.startswith("ERROR") and "synthetic access denied" in out
    assert graph.posts == []


def test_incomplete_calendar_view_page_fails_closed(graph, monkeypatch):
    def paged(endpoint, method="GET", params=None, json_body=None):
        graph.calls.append({"endpoint": endpoint, "method": method,
                            "params": params, "json_body": json_body})
        if method == "GET":
            return {"value": [], "@odata.nextLink": "https://example.invalid/next"}
        raise AssertionError("POST must not happen")
    monkeypatch.setattr(cal, "graph_request", paged)
    out = _create()
    assert out.startswith("ERROR") and "incomplete" in out
    assert graph.posts == []


# --- attendee parsing ------------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    ("", []),
    (None, []),
    (ADDR_A, [ADDR_A]),
    (f" {ADDR_A} , {ADDR_B} ", [ADDR_A, ADDR_B]),
    (f"{ADDR_A};{ADDR_B};", [ADDR_A, ADDR_B]),
    (json.dumps([ADDR_A, ADDR_B]), [ADDR_A, ADDR_B]),
    (f"[{ADDR_A}, {ADDR_B}]", [ADDR_A, ADDR_B]),
    (f"Alice Example <{ADDR_A}>", [ADDR_A]),
    (f"{ADDR_A}, {ADDR_A.upper()}", [ADDR_A]),
    ([{"emailAddress": {"address": ADDR_B}}], [ADDR_B]),
])
def test_parse_attendees(raw, expected):
    assert cal._parse_attendees(raw) == expected


# --- transport level: the Prefer time-zone header -----------------------------
# The start comparison relies on calendarView returning local (Europe/Berlin)
# times, which graph_request requests via the Prefer header. This test patches
# one level below graph_request (requests.request) to prove the header is sent.

class _FakeHttpResponse:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200
        self.text = json.dumps(payload)

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def test_calendar_view_request_sends_berlin_timezone_preference(monkeypatch):
    sent = []

    def fake_request(method, url, headers=None, params=None, json=None, timeout=None):
        sent.append({"method": method, "url": url, "headers": headers or {}})
        if method == "GET":
            return _FakeHttpResponse({"value": []})
        return _FakeHttpResponse({
            "id": "evt-1", "subject": json["subject"],
            "start": {"dateTime": json["start"]["dateTime"] + ".0000000"},
            "end": {"dateTime": json["end"]["dateTime"] + ".0000000"},
            "attendees": json.get("attendees", []),
        })

    monkeypatch.setattr(graph_base, "get_access_token", lambda: "synthetic-token")
    monkeypatch.setattr(graph_base.requests, "request", fake_request)
    monkeypatch.setattr(cal, "register_link", lambda *a, **k: True)
    monkeypatch.setattr(cal, "mcp_log", lambda *a, **k: None)

    out = _json(_create())

    views = [s for s in sent if s["url"].endswith("/calendarView")]
    assert len(views) == 1
    assert views[0]["headers"].get("Prefer") == 'outlook.timezone="Europe/Berlin"'
    assert out["status"] == "created"
