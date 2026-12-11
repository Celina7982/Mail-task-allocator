"""Import the company organogram (CSV or Excel) into staff.yaml.

One row per person. The "manager" column (email or full name of the person they
report to) defines teams and reporting lines. Recognised column headings (any case):

  name            name, full name, employee, employee name
  email           email, e-mail, work email, email address  (blank = listed but no tracker)
  title           title, job title, position, designation
  department      department, team, division, unit
  manager         manager, manager email, reports to, line manager, supervisor
  job_description job description, description, responsibilities, duties
  functions       functions, keywords, skills          (separate with ; or ,)
  aliases         aliases, other emails, shared mailboxes (separate with ; or ,)
  role            role, access                           (admin / manager / staff)
  active          active                                  (true / false)
"""
from __future__ import annotations

import csv
import io
import re
import shutil
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

import yaml

from .config import Staff, validate_staff

HEADINGS = {
    "name": ["name", "full name", "employee", "employee name", "staff name"],
    "email": ["email", "e-mail", "work email", "email address", "mail"],
    "title": ["title", "job title", "position", "designation"],
    "department": ["department", "team", "division", "unit"],
    "manager": ["manager", "manager email", "reports to", "line manager", "supervisor", "reporting to"],
    "job_description": ["job description", "description", "responsibilities", "duties", "job function"],
    "functions": ["functions", "keywords", "skills", "function keywords"],
    "aliases": ["aliases", "other emails", "shared mailboxes", "alias"],
    "role": ["role", "access", "access level"],
    "active": ["active", "enabled"],
}
TEMPLATE_COLUMNS = ["name", "email", "title", "department", "manager", "job_description", "functions",
                    "aliases", "role", "active"]


class OrgImportError(ValueError):
    pass


def _norm(h: str) -> str:
    return re.sub(r"[\s_]+", " ", str(h or "").strip().lower())


def read_rows(path: str | Path | None = None, *, data: bytes | None = None, filename: str = "") -> list[dict]:
    """Read a CSV or .xlsx organogram into dicts keyed by our field names."""
    name = (filename or str(path or "")).lower()
    if name.endswith((".xlsx", ".xlsm")):
        try:
            from openpyxl import load_workbook
        except ImportError as exc:
            raise OrgImportError("Excel import needs openpyxl: pip install openpyxl (or save as CSV)") from exc
        wb = load_workbook(io.BytesIO(data) if data is not None else path, read_only=True, data_only=True)
        raw = [["" if c is None else str(c) for c in row] for row in wb.active.iter_rows(values_only=True)]
    else:
        text = (data if data is not None else Path(path).read_bytes()).decode("utf-8-sig", "replace")
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t") if text.strip() else csv.excel
        raw = list(csv.reader(io.StringIO(text), dialect))
    raw = [r for r in raw if any(str(c).strip() for c in r)]
    if not raw:
        raise OrgImportError("the file is empty")

    header = [_norm(h) for h in raw[0]]
    index = {}
    for field, names in HEADINGS.items():
        for i, h in enumerate(header):
            if h in names or h.replace(" ", "_") == field:
                index.setdefault(field, i)
    missing = [f for f in ("name", "email") if f not in index]
    if missing:
        raise OrgImportError(f"missing column(s): {', '.join(missing)} (found: {', '.join(raw[0])})")
    rows = []
    for r in raw[1:]:
        rows.append({f: (str(r[i]).strip() if i < len(r) else "") for f, i in index.items()})
    return rows


def _split(value: str) -> list[str]:
    return [v.strip() for v in re.split(r"[;,\n]", value or "") if v.strip()]


def build_staff(rows: list[dict], existing: list[Staff] | None = None) -> tuple[list[Staff], list[str]]:
    """Turn organogram rows into Staff, keeping details from the current staff.yaml that the
    organogram leaves blank. Returns (staff, notes)."""
    notes: list[str] = []
    old = {s.email: s for s in existing or []}
    rows = [r for r in rows if r.get("email") or r.get("name")]

    # People without a work email (e.g. yard or general staff) stay in the organogram file
    # but get no tracker: skip them and hand their reports to the next manager up.
    key = lambda v: (v or "").strip().lower()  # noqa: E731
    parent = {key(r.get("email")) or key(r.get("name")): key(r.get("manager")) for r in rows}
    name_to_key = {key(r.get("name")): key(r.get("email")) or key(r.get("name")) for r in rows if r.get("name")}
    skipped = {key(r.get("name")) for r in rows if not key(r.get("email"))}
    if skipped:
        notes.append(f"{len(skipped)} person(s) without a work email were left out (no tracker): "
                     + ", ".join(sorted(r["name"] for r in rows if not key(r.get("email")))))

    def lift(mgr: str, seen=()) -> str:
        k = name_to_key.get(mgr, mgr)
        if k in skipped and k not in seen:
            return lift(parent.get(k, ""), (*seen, k))
        return mgr

    kept = []
    for r in rows:
        if not key(r.get("email")):
            continue
        r = dict(r)
        lifted = lift(key(r.get("manager")))
        if lifted != key(r.get("manager")):
            notes.append(f"{r['name']} reports to {r.get('manager')} (no email) - attached to "
                         f"{lifted or 'the top of the company'} instead")
            r["manager"] = lifted
        kept.append(r)
    rows = kept
    by_name = {r["name"].strip().lower(): r["email"].strip().lower() for r in rows if r.get("name")}

    entries = []
    for n, r in enumerate(rows, start=2):
        email = r.get("email", "").strip().lower()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            raise OrgImportError(f"row {n}: '{r.get('name', '')}' has no valid email")
        mgr = r.get("manager", "").strip()
        if mgr and "@" not in mgr:
            if mgr.lower() not in by_name:
                raise OrgImportError(f"row {n}: manager '{mgr}' for {email} is not in the organogram")
            mgr = by_name[mgr.lower()]
        prev = old.get(email)
        active_value = r.get("active")
        if active_value in (None, ""):
            active = prev.active if prev else False
        elif isinstance(active_value, bool):
            active = active_value
        elif str(active_value).strip().lower() in ("true", "false"):
            active = str(active_value).strip().lower() == "true"
        else:
            raise OrgImportError(f"row {n}: active must be true or false")
        role_value = (r.get("role") or "").strip().lower()
        if not role_value and not prev:
            role_value = "manager" if email in {row.get("manager", "").strip().lower() for row in rows} else "staff"
        entries.append(dict(
            name=r.get("name") or (prev.name if prev else email),
            email=email,
            title=r.get("title") or (prev.title if prev else ""),
            department=r.get("department") or (prev.department if prev else ""),
            manager=mgr.lower(),
            job_description=r.get("job_description") or (prev.job_description if prev else ""),
            functions=_split(r.get("functions", "")) or (prev.functions if prev else []),
            aliases=_split(r.get("aliases", "")) or (prev.aliases if prev else []),
            role=role_value or (prev.role if prev else "staff"),
            active=active,
        ))

    emails = [e["email"] for e in entries]
    dupes = {e for e in emails if emails.count(e) > 1}
    if dupes:
        raise OrgImportError(f"duplicate email(s): {', '.join(sorted(dupes))}")
    has_reports = {e["manager"] for e in entries if e["manager"]}
    for e in entries:
        if e["manager"] == e["email"]:
            e["manager"] = ""
        if e["role"] not in ("admin", "manager", "staff", ""):
            notes.append(f"{e['email']}: unknown role '{e['role']}' treated as blank")
            e["role"] = ""
        if e["role"] != "admin" and e["email"] in has_reports:
            if e["role"] == "staff":
                notes.append(f"{e['email']} has direct reports, so is set to manager")
            e["role"] = "manager"
        e["role"] = e["role"] or "staff"
    staff = [Staff(**e) for e in entries]
    try:
        validate_staff(staff)
    except ValueError as exc:
        raise OrgImportError(str(exc)) from exc
    gone = sorted(set(old) - set(emails))
    if gone:
        notes.append(f"{len(gone)} person(s) not in the organogram will be deactivated: {', '.join(gone)}")
    return staff, notes


def write_staff_yaml(staff: list[Staff], path: str | Path, *, validate_destination=None) -> Path | None:
    """Write staff.yaml, keeping a timestamped backup of the previous file."""
    path = Path(path)
    if validate_destination is not None:
        validate_destination(path, allow_existing=True)
    backup = None
    if path.exists():
        backup = path.with_name(f"{path.name}.bak-{datetime.now():%Y%m%d-%H%M%S}")
        if validate_destination is not None:
            validate_destination(backup, allow_existing=False)
        shutil.copy2(path, backup)
    out = []
    for s in staff:
        d = {k: v for k, v in asdict(s).items() if v not in ("", [], None)}
        out.append(d)
    header = (f"# Generated from the organogram on {datetime.now():%Y-%m-%d %H:%M}.\n"
              "# You can edit it by hand or re-import an updated organogram.\n")
    if validate_destination is not None:
        validate_destination(path, allow_existing=True)
    path.write_text(header + yaml.safe_dump({"staff": out}, sort_keys=False, allow_unicode=True, width=110),
                    encoding="utf-8")
    return backup


def template_csv() -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(TEMPLATE_COLUMNS)
    w.writerow(["Ave Naidu", "ceo@avemel.com", "Chief Executive Officer", "Executive", "",
                "Company leadership and approvals", "strategy; approval", "", "admin", "true"])
    w.writerow(["Thandi Mokoena", "thandi@avemel.com", "Operations Manager", "Operations", "ceo@avemel.com",
                "Runs project delivery and site teams", "operations; project; site", "", "", "true"])
    w.writerow(["Sipho Dlamini", "sipho@avemel.com", "Accountant", "Finance", "Thandi Mokoena",
                "Invoicing, payments and payroll", "invoice; payment; payroll", "accounts@avemel.com", "", "true"])
    return buf.getvalue()


def demo_template_csv() -> str:
    """Return an organogram template containing fictional reserved .test identities."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(TEMPLATE_COLUMNS)
    w.writerow(["Alex Example", "alex@northstar.demo.test", "Chief Executive Officer", "Executive", "",
                "Sets fictional company goals and reviews management decisions.", "strategy; approval", "", "admin", "true"])
    w.writerow(["Blair Example", "blair@northstar.demo.test", "Operations Manager", "Operations",
                "alex@northstar.demo.test", "Coordinates fictional operations and delivery planning.",
                "operations; schedule", "", "manager", "true"])
    return buf.getvalue()


def build_tree(rows) -> list[dict]:
    """Nest staff rows (dict-like with email/manager) into a forest for display."""
    nodes = {r["email"]: {"person": r, "children": []} for r in rows}
    roots = []
    for r in rows:
        parent = nodes.get(r["manager"] or "")
        (parent["children"] if parent else roots).append(nodes[r["email"]])
    return roots


def subordinates(rows, email: str) -> list[str]:
    """Everyone below `email` in the reporting line (not including them)."""
    children: dict[str, list[str]] = {}
    for r in rows:
        children.setdefault(r["manager"] or "", []).append(r["email"])
    out, stack = [], list(children.get(email, []))
    while stack:
        e = stack.pop()
        if e not in out and e != email:
            out.append(e)
            stack.extend(children.get(e, []))
    return out
