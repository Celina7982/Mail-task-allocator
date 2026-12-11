from csrf_helpers import csrf_post
"""Per-mailbox Graph reading, Sign in with Microsoft and the Team board (Microsoft calls are mocked)."""
import base64
import hashlib
import json
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from werkzeug.security import generate_password_hash

from mailtracker import db
from mailtracker.classifier import Directory, RuleClassifier
from mailtracker.config import load_config
from mailtracker.org import build_staff, read_rows
from mailtracker.pipeline import Pipeline
from mailtracker.sources import GraphMailboxesSource
from mailtracker.web import create_app

from test_tracker import make

ROOT = Path(__file__).resolve().parent.parent
TENANT = "11111111-2222-3333-4444-555555555555"
AUTHORITY = f"https://login.microsoftonline.com/{TENANT}"
ISSUER = f"{AUTHORITY}/v2.0"
JWKS_URL = f"{AUTHORITY}/discovery/v2.0/keys"
GCFG = {"tenant_id": TENANT, "client_id": "cid-456", "client_secret_env": "GRAPH_TEST_SECRET",
        "folders": ["inbox", "sentitems"], "backfill_days": 1, "domains": ["avemel.com"], "extra_mailboxes": []}


@pytest.fixture
def org(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPH_TEST_SECRET", "s3cret")
    staff, _ = build_staff(read_rows(ROOT / "organogram.example.csv"))
    for person in staff:
        person.active = True
    conn = db.connect(str(tmp_path / "org.db"))
    db.sync_staff(conn, staff)
    return staff, conn


def graph_mock(messages, calls):
    """messages: {(mailbox, folder): [(id, timestamp, raw_bytes), ...]}"""
    by_id = {m[0]: m for msgs in messages.values() for m in msgs}

    def handler(request: httpx.Request):
        calls.append((request.method, str(request.url)))
        url = str(request.url)
        if "oauth2/v2.0/token" in url:
            return httpx.Response(200, json={"access_token": "app-token"})
        if request.method != "GET":
            return httpx.Response(405)
        if url.endswith("/$value"):
            mid = url.split("/messages/")[1].split("/")[0]
            return httpx.Response(200, content=by_id[mid][2])
        path = request.url.path
        mailbox, folder = path.split("/users/")[1].split("/")[0], path.split("/mailFolders/")[1].split("/")[0]
        flt = request.url.params.get("$filter", "")
        since = flt.split(" ge ")[1]
        field = "receivedDateTime" if folder == "inbox" else "sentDateTime"
        value = [{"id": i, field: ts} for i, ts, _ in messages.get((mailbox, folder), []) if ts >= since]
        return httpx.Response(200, json={"value": value})
    return httpx.MockTransport(handler)


def test_reads_each_mailbox_read_only_and_remembers_progress(org):
    staff, conn = org
    m1 = make("c@client.com", "sipho@avemel.com", "Invoice", "Please send the invoice.", headers={"Message-ID": "<a@c>"})
    m2 = make("c@client.com", "priya@avemel.com", "Quote", "Please quote for us.", headers={"Message-ID": "<b@c>"})
    msgs = {("sipho@avemel.com", "inbox"): [("A", "2099-01-01T08:00:00Z", m1)],
            ("priya@avemel.com", "inbox"): [("B", "2099-01-01T09:00:00Z", m2)],
            ("outsider@other.com", "inbox"): [("C", "2099-01-01T09:00:00Z", m2)]}
    calls = []
    src = GraphMailboxesSource(GCFG, conn, ["sipho@avemel.com", "priya@avemel.com", "outsider@other.com"],
                               transport=graph_mock(msgs, calls))
    assert src.mailboxes == ["sipho@avemel.com", "priya@avemel.com"]        # other domains skipped
    got = []
    for raw, ack in src.fetch():
        got.append(raw)
        ack()
    assert got == [m1, m2]
    assert all(method in ("GET", "POST") for method, _ in calls)
    assert not [u for m, u in calls if m == "POST" and "graph.microsoft.com" in u]   # never writes to mailboxes
    # Second poll replays the boundary timestamp for durable ingestion deduplication.
    calls.clear()
    replayed = []
    for raw, ack in GraphMailboxesSource(GCFG, conn, ["sipho@avemel.com", "priya@avemel.com"],
                                         transport=graph_mock(msgs, calls)).fetch():
        replayed.append(raw)
        ack()
    assert replayed == [m1, m2]


def test_failed_message_is_retried_next_poll(org):
    staff, conn = org
    raw1, raw2 = (make("c@c.com", "sipho@avemel.com", s, "Please do it.", headers={"Message-ID": f"<{s}@c>"})
                  for s in ("one", "two"))
    msgs = {("sipho@avemel.com", "inbox"): [("1", "2099-01-01T08:00:00Z", raw1), ("2", "2099-01-01T09:00:00Z", raw2)]}
    src = GraphMailboxesSource({**GCFG, "folders": ["inbox"]}, conn, ["sipho@avemel.com"], transport=graph_mock(msgs, []))
    seen = [raw for raw, ack in src.fetch()]        # never acked: processing "failed"
    assert seen == [raw1]                            # stops at the failure instead of skipping past it
    again = [raw for raw, ack in GraphMailboxesSource({**GCFG, "folders": ["inbox"]}, conn, ["sipho@avemel.com"],
                                                      transport=graph_mock(msgs, [])).fetch()]
    assert again[0] == raw1


def test_same_email_in_two_mailboxes_makes_one_task(org):
    staff, conn = org
    cfg = load_config(ROOT / "config.example.yaml")
    cfg["environment"] = "development"
    d = Directory(staff)
    p = Pipeline(conn, cfg, d, RuleClassifier(d))
    raw = make("c@client.com", "sipho@avemel.com", "Statement", "Please send our statement.", cc="priya@avemel.com",
               headers={"Message-ID": "<dup@c>"})
    assert len(p.ingest_raw(raw)) == 1 and p.ingest_raw(raw) == []


# ---------------------------------------------------------------- Sign in with Microsoft

@pytest.fixture(scope="module")
def signing_key():
    # Ephemeral test-only key; no credentials or external services involved.
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def ms_app(org, tmp_path, signing_key):
    staff, conn = org
    cfg = load_config(ROOT / "config.example.yaml")
    cfg["environment"] = "development"
    cfg["database"] = str(tmp_path / "t.db")
    cfg["graph"].update(GCFG)
    cfg["auth"] = {"microsoft": True, "password_login": False}
    cfg["dashboard"]["public_url"] = "https://tracker.avemel.local"
    app = create_app(cfg, conn)
    app.testing = True
    state = {"calls": []}
    public_key = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key()))
    public_key.update(kid="test-key", use="sig", alg="RS256")

    def handler(request):
        url = str(request.url)
        state["calls"].append(url)
        if url == f"{AUTHORITY}/oauth2/v2.0/token":
            body = parse_qs(request.content.decode())
            assert body["grant_type"] == ["authorization_code"] and body["code_verifier"]
            challenge = base64.urlsafe_b64encode(
                hashlib.sha256(body["code_verifier"][0].encode()).digest()).rstrip(b"=").decode()
            assert challenge == state["challenge"]
            claims = {"aud": "cid-456", "tid": state.get("tid", TENANT), "nonce": state["nonce"],
                      "iss": ISSUER, "exp": int(time.time()) + 300, "nbf": int(time.time()) - 30,
                      "preferred_username": state["upn"]}
            claims.update(state.get("claims", {}))
            for name in state.get("missing", []):
                claims.pop(name)
            token = jwt.encode(claims, signing_key, algorithm="RS256", headers={"kid": "test-key"})
            if state.get("unsigned"):
                token = jwt.encode(claims, "", algorithm="none", headers={"kid": "test-key"})
            if state.get("tampered"):
                head, payload, signature = token.split(".")
                claims["email"] = "ceo@avemel.com"
                payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
                token = f"{head}.{payload}.{signature}"
            return httpx.Response(200, json={"access_token": "user-token", "id_token": token})
        if url == f"{AUTHORITY}/v2.0/.well-known/openid-configuration":
            return httpx.Response(200, json={"issuer": state.get("discovery_issuer", ISSUER),
                                            "jwks_uri": state.get("jwks_uri", JWKS_URL)})
        if url == JWKS_URL:
            return httpx.Response(200, json={"keys": [{**public_key, **state.get("key", {})}]})
        assert url == "https://graph.microsoft.com/v1.0/me?$select=mail,userPrincipalName,proxyAddresses"
        return httpx.Response(200, json={"mail": state.get("mail"), "userPrincipalName": state["upn"],
                                         "proxyAddresses": state.get("proxy", [])})
    app.config["HTTP_TRANSPORT"] = httpx.MockTransport(handler)
    return app.test_client(), state


def ms_sign_in(c, state, upn, **extra):
    state.update(upn=upn, **extra)
    r = c.get("/login/microsoft")
    q = parse_qs(urlparse(r.headers["Location"]).query)
    assert q["redirect_uri"] == ["https://tracker.avemel.local/auth/callback"] and q["code_challenge_method"] == ["S256"]
    state["nonce"] = q["nonce"][0]
    state["challenge"] = q["code_challenge"][0]
    state["oauth_state"] = q["state"][0]
    return c.get(f"/auth/callback?code=abc&state={q['state'][0]}")


def test_microsoft_sign_in_matches_staff_by_alias(ms_app):
    c, state = ms_app
    # Signs in with the onmicrosoft UPN; the shared alias accounts@ maps to Sipho.
    r = ms_sign_in(c, state, "sipho@avemellogistics1.onmicrosoft.com", proxy=["SMTP:accounts@avemel.com"])
    assert r.status_code == 302 and r.headers["Location"].endswith("/")
    assert b"Accounts Example" in c.get("/", follow_redirects=True).data


def test_microsoft_sign_in_rejects_unknown_people_and_bad_state(ms_app):
    c, state = ms_app
    r = ms_sign_in(c, state, "stranger@avemel.com")
    assert b"isn&#39;t on the organogram" in c.get(r.headers["Location"]).data
    c.get("/login/microsoft")
    r = c.get("/auth/callback?code=abc&state=forged")
    assert b"Sign-in expired" in c.get(r.headers["Location"]).data
    assert csrf_post(c, "/login", data={"email": "ceo@avemel.com", "password": "x"}).status_code == 403


def test_microsoft_sign_in_rejects_other_tenant(ms_app):
    c, state = ms_app
    r = ms_sign_in(c, state, "sipho@avemel.com", tid="evil-tenant")
    assert b"Microsoft sign-in failed. Please try again." in c.get(r.headers["Location"]).data


@pytest.mark.parametrize("extra", [
    {"unsigned": True},
    {"tampered": True},
    {"claims": {"exp": 1}},
    {"claims": {"nbf": 4102444800}},
    {"claims": {"iss": "https://untrusted.example/v2.0"}},
    {"claims": {"aud": "another-app"}},
    {"claims": {"nonce": "wrong-nonce"}},
    *[{"missing": [name]} for name in ("iss", "aud", "exp", "nbf", "nonce", "tid")],
    {"key": {"kid": "unknown-key"}},
    {"key": {"alg": "RS512"}},
    {"discovery_issuer": "https://untrusted.example/v2.0"},
    {"jwks_uri": "https://untrusted.example/keys"},
])
def test_microsoft_sign_in_rejects_invalid_tokens_and_metadata(ms_app, extra):
    c, state = ms_app
    r = ms_sign_in(c, state, "sipho@avemel.com", **extra)
    assert r.headers["Location"].endswith("/login")
    with c.session_transaction() as session:
        assert "user" not in session
    assert not any("graph.microsoft.com" in url for url in state["calls"])


@pytest.mark.parametrize("tenant", ["common", "organizations", "consumers", "example.com", "", "tid-123"])
def test_microsoft_sign_in_requires_tenant_guid(org, tenant):
    _, conn = org
    cfg = load_config(ROOT / "config.example.yaml")
    cfg["environment"] = "development"
    cfg["auth"] = {"microsoft": True, "password_login": False}
    cfg["graph"].update({**GCFG, "tenant_id": tenant})
    with pytest.raises(ValueError, match="specific tenant GUID"):
        create_app(cfg, conn)


def test_microsoft_oauth_cookie_and_state_replay(ms_app):
    c, state = ms_app
    r = ms_sign_in(c, state, "sipho@avemel.com")
    assert r.headers["Location"].endswith("/")
    assert c.application.config["SESSION_COOKIE_SAMESITE"] == "Lax"
    cookie = r.headers["Set-Cookie"]
    assert "SameSite=Lax" in cookie and "Secure" in cookie and "HttpOnly" in cookie
    calls_before = len(state["calls"])
    r = c.get(f"/auth/callback?code=abc&state={state['oauth_state']}")
    assert b"Sign-in expired" in c.get(r.headers["Location"]).data
    assert len(state["calls"]) == calls_before


# ---------------------------------------------------------------- Team board

def test_team_board_shows_each_persons_tasks_to_managers_only(org, tmp_path):
    staff, conn = org
    cfg = load_config(ROOT / "config.example.yaml")
    cfg["environment"] = "development"
    cfg["database"] = str(tmp_path / "t.db")
    cfg["auth"] = {"microsoft": False, "password_login": True}
    d = Directory(staff)
    p = Pipeline(conn, cfg, d, RuleClassifier(d))
    p.ingest_raw(make("c@client.com", "lindiwe@avemel.com", "Order tiles", "Please order the tiles for site."))
    with conn:
        for s in staff:
            conn.execute("INSERT INTO users VALUES (?,?)", (s.email, generate_password_hash("pw123456")))
    c = create_app(cfg, conn).test_client()
    csrf_post(c, "/login", data={"email": "thandi@avemel.com", "password": "pw123456"})
    page = c.get("/team").data
    assert b"Lindiwe Example" in page and b"Order tiles" in page and b"Accounts Example" not in page
    csrf_post(c, "/logout")
    csrf_post(c, "/login", data={"email": "lindiwe@avemel.com", "password": "pw123456"})
    assert c.get("/team").status_code == 403
