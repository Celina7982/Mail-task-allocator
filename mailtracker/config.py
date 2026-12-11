"""Loads config.yaml and staff.yaml."""
from __future__ import annotations

import os
import re
import secrets
import ipaddress
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import yaml

ROOT = Path(__file__).resolve().parent.parent

DEFAULTS = {
    "environment": "development",
    "company_domain": "",
    "mail_source": "imap",
    "imap": {"host": "", "port": 993, "username": "", "password_env": "CATCHALL_PASSWORD",
             "folder": "INBOX", "mark_seen": True},
    "graph": {"tenant_id": "", "client_id": "", "client_secret_env": "GRAPH_CLIENT_SECRET",
              "mailbox": "", "folder": "inbox", "folders": ["inbox", "sentitems"], "backfill_days": 1,
              "domains": [], "extra_mailboxes": [], "exclusive_mailboxes": [],
              "sync_out_of_office": True},
    "auth": {"microsoft": False, "password_login": True},
    "poll_seconds": 120,
    "routing": {"mode": "direct"},
    "ai": {"enabled": True, "model": "claude-opus-5-5", "effort": "low"},
    "scheduling": {
        "workday_hours": 7,
        "workdays": [0, 1, 2, 3, 4],
        "holidays": [],
        "default_turnaround_days": {"urgent": 1, "high": 2, "normal": 5, "low": 10},
        "default_estimated_hours": 2,
    },
    "dashboard": {"host": "127.0.0.1", "port": 5000, "secret_key_env": "TRACKER_SECRET", "public_url": "",
                  "behind_proxy": False, "session_lifetime_minutes": 480},
    "database": "data/tracker.db",
    "backup_directory": "data/backups",
    "backup_retention": 30,
    "logging": {"directory": "data/logs", "max_bytes": 5242880, "backup_count": 5},
    "health": {"stale_seconds": None, "token_env": "TRACKER_HEALTH_TOKEN"},
}


@dataclass
class Staff:
    name: str
    email: str
    role: str = "staff"
    title: str = ""
    department: str = ""
    job_description: str = ""
    functions: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    manager: str = ""
    active: bool = True

    def __post_init__(self):
        self.email = self.email.strip().lower()
        self.manager = (self.manager or "").strip().lower()
        self.aliases = [a.strip().lower() for a in (self.aliases or [])]
        self.functions = [f.strip().lower() for f in (self.functions or [])]
        if type(self.active) is not bool:
            raise ValueError(f"{self.email}: active must be a YAML boolean")
        if self.role not in ("staff", "manager", "admin"):
            raise ValueError(f"{self.email}: role must be staff, manager or admin")

    @property
    def addresses(self) -> set[str]:
        return {self.email, *self.aliases}


def _merge(base: dict, override: dict) -> dict:
    out = deepcopy(base)
    for k, v in (override or {}).items():
        out[k] = _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def load_config(path: str | os.PathLike | None = None) -> dict:
    path = Path(path or os.environ.get("TRACKER_CONFIG", ROOT / "config.yaml"))
    data = {}
    if path.exists():
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ConfigurationError("Configuration must be a YAML mapping")
    for section in ("dashboard", "auth", "graph"):
        if section in data and not isinstance(data[section], dict):
            raise ConfigurationError(f"Configuration section {section} must be a mapping")
    cfg = _merge(DEFAULTS, data)
    if cfg.get("mail_source") == "graph_delta":
        configured_graph_delta_mailboxes(cfg)
    if cfg["environment"] == "production":
        cfg["auth"] = {"microsoft": False, "password_login": False, **data.get("auth", {})}
    db = Path(cfg["database"])
    cfg["database"] = str(db if db.is_absolute() else ROOT / db)
    return cfg


class ConfigurationError(ValueError):
    """A safe diagnostic containing field names, never configuration values."""


def configured_graph_delta_mailboxes(cfg: dict) -> list[str]:
    """Return the explicit mailbox scope for read-only Graph delta mode."""
    graph = cfg.get("graph")
    if not isinstance(graph, dict):
        raise ConfigurationError("graph must be a mapping")
    raw = graph.get("exclusive_mailboxes")
    if not isinstance(raw, list) or not raw:
        raise ConfigurationError("mail_source graph_delta requires a non-empty graph.exclusive_mailboxes list")
    mailboxes = []
    for value in raw:
        if (not isinstance(value, str) or value != value.strip()
                or not re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", value)):
            raise ConfigurationError("graph.exclusive_mailboxes contains an invalid email address")
        mailbox = value.lower()
        if mailbox in mailboxes:
            raise ConfigurationError("graph.exclusive_mailboxes must not contain duplicates")
        mailboxes.append(mailbox)
    extras = graph.get("extra_mailboxes", [])
    if extras not in (None, []):
        raise ConfigurationError("graph.extra_mailboxes cannot be combined with graph_delta exclusive mailboxes")
    domains = graph.get("domains", [])
    if not isinstance(domains, list) or any(not isinstance(domain, str) or not domain.strip() for domain in domains):
        raise ConfigurationError("graph.domains must be a list of domain names")
    allowed = {domain.strip().lower() for domain in domains}
    if allowed and any(mailbox.rsplit("@", 1)[1] not in allowed for mailbox in mailboxes):
        raise ConfigurationError("graph.exclusive_mailboxes must fall within graph.domains")
    return mailboxes


def _placeholder(value):
    lower = value.lower()
    return any(word in lower for word in ("changeme", "change-me", "change_me", "replace", "your-",
                                          "your_", "example", "default", "development", "demo", "...",
                                          "insecure", "password", "secret", "change-this", "change_this"))


def validate_web_config(cfg: dict, *, production: bool | None = None, bind_host: str | None = None) -> dict:
    """Validate web configuration before startup; return resolved session settings."""
    mode = cfg.get("environment", "development")
    if mode not in ("production", "development", "demo"):
        raise ConfigurationError("environment must be production, development or demo")
    production = mode == "production" if production is None else production
    if production and mode != "production":
        raise ConfigurationError("Production serve requires environment: production; use --development only for local use")
    dashboard = cfg.get("dashboard", {})
    auth = cfg.get("auth", {})
    graph = cfg.get("graph", {})
    if not all(isinstance(section, dict) for section in (dashboard, auth, graph)):
        raise ConfigurationError("dashboard, auth and graph configuration must be mappings")
    bind = bind_host if bind_host is not None else dashboard.get("host", "127.0.0.1")
    if bind == "localhost":
        bind = "127.0.0.1"
    try:
        loopback = ipaddress.ip_address(bind).is_loopback
    except (TypeError, ValueError):
        loopback = False
    if not production and not loopback:
        raise ConfigurationError("Development requires loopback dashboard.host")
    behind_proxy = dashboard.get("behind_proxy", False)
    if type(behind_proxy) is not bool:
        raise ConfigurationError("dashboard.behind_proxy must be a YAML boolean")
    microsoft = auth.get("microsoft", False)
    password = auth.get("password_login", False)
    if type(microsoft) is not bool or type(password) is not bool:
        raise ConfigurationError("auth.microsoft and auth.password_login must be YAML booleans")
    if not (microsoft or password):
        raise ConfigurationError("Enable auth.microsoft or explicitly enable auth.password_login")

    if microsoft:
        tenant = graph.get("tenant_id", "")
        try:
            identifier = UUID(str(tenant))
            if not identifier.int or str(identifier) != str(tenant).lower():
                raise ValueError
        except ValueError:
            raise ConfigurationError("Microsoft sign-in requires a specific tenant GUID") from None
        if not isinstance(graph.get("client_id"), str) or not graph["client_id"].strip():
            raise ConfigurationError("Microsoft sign-in requires graph.client_id; password fallback is disabled")
        if production:
            try:
                if not UUID(graph["client_id"]).int:
                    raise ValueError
            except ValueError:
                raise ConfigurationError("Production Microsoft sign-in requires a valid graph.client_id GUID") from None
            name = graph.get("client_secret_env")
            credential = os.environ.get(name, "") if isinstance(name, str) and name else ""
            if not credential.strip() or _placeholder(credential):
                raise ConfigurationError("Production Microsoft sign-in requires the graph.client_secret_env credential")

    lifetime = dashboard.get("session_lifetime_minutes", 480)
    if type(lifetime) is not int or not 1 <= lifetime <= 1440:
        raise ConfigurationError("dashboard.session_lifetime_minutes must be an integer from 1 to 1440")
    name = dashboard.get("secret_key_env")
    key = os.environ.get(name, "") if isinstance(name, str) and name else ""
    if production:
        repeated = any(key == key[:size] * (len(key) // size) for size in range(1, len(key) // 2 + 1)
                       if len(key) % size == 0)
        if (len(key) < 32 or len(set(key)) < 12 or any(c.isspace() for c in key)
                or _placeholder(key) or repeated or key.lower() in ("secret", "password")):
            raise ConfigurationError("Production requires a strong persistent SECRET_KEY via dashboard.secret_key_env; "
                                     "use at least 32 random characters (recommended: secrets.token_hex(32))")
        url = dashboard.get("public_url", "")
        try:
            if not isinstance(url, str):
                raise ValueError
            parsed = urlsplit(url)
            if (any(c.isspace() for c in url) or parsed.scheme != "https"
                    or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
                    or parsed.path not in ("", "/") or parsed.port == 0):
                raise ValueError
        except (TypeError, ValueError):
            raise ConfigurationError("Production requires an HTTPS dashboard.public_url origin") from None
        if not behind_proxy and not loopback:
            raise ConfigurationError("Production requires dashboard.behind_proxy: true unless dashboard.host is loopback")
        elif behind_proxy:
            proxy = dashboard.get("trusted_proxy")
            try:
                proxy_ip = ipaddress.ip_address(proxy)
                if proxy_ip.is_unspecified or proxy_ip.is_multicast:
                    raise ValueError
            except (TypeError, ValueError):
                raise ConfigurationError("Production dashboard.trusted_proxy must be a specific IP address") from None
        # Import at validation time: observability also uses ConfigurationError.
        from .observability import monitoring_digest
        monitoring_digest(cfg, required=True)
    session_environment = "production" if production else ("demo" if mode == "demo" else "development")
    return {"secret_key": key or secrets.token_hex(32), "session_environment": session_environment,
            "session_lifetime_minutes": lifetime,
            "secure_cookie": production or str(dashboard.get("public_url", "")).startswith("https://")}


def load_staff(path: str | os.PathLike | None = None) -> list[Staff]:
    path = staff_path(path)
    if not path.exists():
        raise FileNotFoundError(f"{path} not found - copy staff.example.yaml to staff.yaml "
                                f"or run: python -m mailtracker import-org organogram.csv")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    staff = [Staff(**entry) for entry in data.get("staff", [])]
    validate_staff(staff)
    return staff


def staff_path(path: str | os.PathLike | None = None) -> Path:
    return Path(path or os.environ.get("TRACKER_STAFF", ROOT / "staff.yaml"))


def validate_staff(staff: list[Staff]) -> None:
    """Unique addresses, managers that exist, no reporting loops."""
    seen: dict[str, str] = {}
    for s in staff:
        for addr in s.addresses:
            if addr in seen:
                raise ValueError(f"address {addr} is listed for both {seen[addr]} and {s.email}")
            seen[addr] = s.email
    by_email = {s.email: s for s in staff}
    for s in staff:
        if s.manager and s.manager not in by_email:
            raise ValueError(f"{s.email}: manager {s.manager} is not in the staff list")
        chain, cur = {s.email}, s
        while cur.manager:
            if cur.manager in chain:
                raise ValueError(f"reporting loop involving {s.email}")
            chain.add(cur.manager)
            cur = by_email[cur.manager]
