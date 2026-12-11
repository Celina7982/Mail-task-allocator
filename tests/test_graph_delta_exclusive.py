from __future__ import annotations

import json

import httpx
import pytest

from mailtracker import db, sources
from mailtracker.__main__ import poll_once
from mailtracker.config import ConfigurationError, Staff, load_staff
from mailtracker.sources import GraphMailboxesSource, build_source
from test_graph_delta_ingestion import DELTA_URL, MAILBOX, RAW_A, graph_env
from test_tracker import ROOT, make

CRM = "crm@avemel.com"


def _set_crm_mode(cfg):
    cfg["mail_source"] = "graph_delta"
    cfg["graph"]["exclusive_mailboxes"] = [CRM]
    cfg["graph"]["extra_mailboxes"] = []


def test_polling_uses_only_explicit_crm_even_with_active_staff(graph_env, monkeypatch):
    cfg, conn, pipeline = graph_env
    _set_crm_mode(cfg)
    staff = load_staff(ROOT / "staff.example.yaml")
    staff.append(Staff("New active employee", "new.employee@avemel.com",
                       job_description="Processes synthetic work.", active=True))
    db.sync_staff(conn, staff)
    seen = []

    def empty_delta(self):
        seen.append((self.mailboxes, self.exclusive))
        return iter(())

    monkeypatch.setattr(GraphMailboxesSource, "fetch_delta_pages", empty_delta)
    assert poll_once(cfg, pipeline) == 0
    assert seen == [([CRM], True)]


@pytest.mark.parametrize("graph,match", [
    ({"extra_mailboxes": [], "domains": []}, "exclusive_mailboxes"),
    ({"exclusive_mailboxes": [], "extra_mailboxes": [], "domains": []}, "non-empty"),
    ({"exclusive_mailboxes": ["not-an-address"], "extra_mailboxes": [], "domains": []}, "invalid email"),
    ({"exclusive_mailboxes": [CRM, CRM], "extra_mailboxes": [], "domains": []}, "duplicates"),
    ({"exclusive_mailboxes": [CRM], "extra_mailboxes": ["other@avemel.com"], "domains": []}, "extra_mailboxes"),
    ({"exclusive_mailboxes": [CRM], "extra_mailboxes": [], "domains": ["example.test"]}, "graph.domains"),
])
def test_graph_delta_configuration_fails_closed(graph_env, graph, match):
    _, conn, _ = graph_env
    with pytest.raises(ConfigurationError, match=match):
        build_source({"mail_source": "graph_delta", "graph": graph}, conn)


def test_load_config_rejects_missing_exclusive_scope(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text("mail_source: graph_delta\ngraph: {}\n", encoding="utf-8")
    from mailtracker.config import load_config
    with pytest.raises(ConfigurationError, match="exclusive_mailboxes"):
        load_config(path)


def test_graph_delta_poll_preserves_direction_headers_and_only_gets_mail(graph_env, monkeypatch):
    cfg, conn, pipeline = graph_env
    _set_crm_mode(cfg)
    inbound = make(
        "Customer <customer@example.test>", "sipho@avemel.com", "Inbound request",
        "Please prepare the requested quote.", cc="thandi@avemel.com",
        headers={"Message-ID": "<inbound@example.test>", "Delivered-To": CRM},
    )
    outbound = make(
        "Accounts Example <sipho@avemel.com>", "customer@example.test", "Outbound commitment",
        "I will send the revised quote.", cc="thandi@avemel.com",
        headers={"Message-ID": "<outbound@example.test>", "Delivered-To": CRM},
    )
    mime = {"in": inbound, "out": outbound}
    requests = []
    real_client = httpx.Client

    def handler(request):
        requests.append(request)
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json={"access_token": "synthetic"})
        if request.url.path.endswith("/$value"):
            item_id = request.url.path.split("/messages/")[-1].split("/")[0]
            return httpx.Response(200, content=mime[item_id])
        return httpx.Response(200, json={
            "value": [
                {"id": "in", "internetMessageId": "<inbound@example.test>",
                 "receivedDateTime": "2099-01-01T08:00:00Z"},
                {"id": "out", "internetMessageId": "<outbound@example.test>",
                 "receivedDateTime": "2099-01-01T08:00:01Z"},
            ],
            "@odata.deltaLink": DELTA_URL.replace("sipho@avemel.com", CRM),
        })

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(sources.httpx, "Client",
                        lambda *args, **kwargs: real_client(*args, **{**kwargs, "transport": transport}))
    assert poll_once(cfg, pipeline) >= 0

    graph_requests = [request for request in requests if request.url.host == "graph.microsoft.com"]
    assert graph_requests
    assert all(request.method == "GET" for request in graph_requests)
    assert all(f"/users/{CRM}/" in request.url.path for request in graph_requests)
    assert all("mailboxSettings" not in request.url.path for request in requests)
    rows = conn.execute("SELECT sender,subject,to_json,cc_json FROM emails ORDER BY subject").fetchall()
    assert len(rows) == 2
    by_subject = {row["subject"]: row for row in rows}
    assert by_subject["Inbound request"]["sender"] == "customer@example.test"
    assert json.loads(by_subject["Inbound request"]["to_json"]) == ["sipho@avemel.com"]
    assert json.loads(by_subject["Inbound request"]["cc_json"]) == ["thandi@avemel.com"]
    assert by_subject["Outbound commitment"]["sender"] == "sipho@avemel.com"
    assert json.loads(by_subject["Outbound commitment"]["to_json"]) == ["customer@example.test"]
    assert json.loads(by_subject["Outbound commitment"]["cc_json"]) == ["thandi@avemel.com"]


def test_conflicting_internet_message_id_does_not_drop_distinct_graph_message(graph_env, monkeypatch):
    cfg, conn, pipeline = graph_env
    distinct = make("client@example.test", MAILBOX, "Invoice", "A different invoice request.",
                    headers={"Message-ID": "<same@example.test>"})
    mime = {"A": RAW_A, "B": distinct, "C": distinct}

    def handler(request):
        if request.url.path.endswith("/oauth2/v2.0/token"):
            return httpx.Response(200, json={"access_token": "synthetic"})
        if request.url.path.endswith("/$value"):
            item_id = request.url.path.split("/messages/")[-1].split("/")[0]
            return httpx.Response(200, content=mime[item_id])
        return httpx.Response(200, json={
            "value": [
                {"id": "A", "internetMessageId": "<same@example.test>",
                 "receivedDateTime": "2099-01-01T08:00:00Z"},
                {"id": "B", "internetMessageId": "<same@example.test>",
                 "receivedDateTime": "2099-01-01T08:00:01Z"},
                {"id": "C", "internetMessageId": "<same@example.test>",
                 "receivedDateTime": "2099-01-01T08:00:02Z"},
            ],
            "@odata.deltaLink": DELTA_URL,
        })

    source = GraphMailboxesSource(cfg["graph"], conn, [MAILBOX], httpx.MockTransport(handler))
    monkeypatch.setattr("mailtracker.__main__.build_source", lambda *args: source)
    assert poll_once(cfg, pipeline) >= 0
    rows = conn.execute(
        "SELECT emails.id,emails.message_id,emails.body FROM emails "
        "JOIN source_messages ON source_messages.email_id=emails.id "
        "WHERE source_messages.internet_message_id='<same@example.test>'"
    ).fetchall()
    assert len(rows) == 3
    assert len({row["id"] for row in rows}) == 2
    assert len({row["message_id"] for row in rows}) == 2
