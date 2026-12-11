"""Submit existing behaviour tests with real Flask-WTF session-bound tokens."""
from flask import session
from flask_wtf.csrf import generate_csrf


def csrf_token_for(client):
    with client.session_transaction() as saved:
        with client.application.test_request_context():
            session.update(saved)
            token = generate_csrf()
            saved.update(session)
    return token


def csrf_post(client, url, **kwargs):
    headers = dict(kwargs.pop("headers", {}))
    headers.setdefault("X-CSRFToken", csrf_token_for(client))
    return client.post(url, headers=headers, **kwargs)
