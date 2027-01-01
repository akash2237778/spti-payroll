"""MCP server (Model Context Protocol, Streamable HTTP, JSON responses) at /mcp.

Lets Claude - for example from the phone by voice - read attendance and make the same changes as the website.
Every call acts as the app user the access key belongs to, so that user's role applies (viewer: read only, HR: attendance,
admin: also pay), non-admin punch fixes still wait for an admin's approval, finalized months stay locked, and every
change lands in the audit log and on the Changes page like a change made on the website.

Keys are made on Settings > Voice / Claude access; only a SHA-256 of each key is stored.
"""
import datetime as dt
import difflib
import hashlib
import json
import re
import traceback

from flask import Response, abort, g, request
from werkzeug.exceptions import HTTPException

from . import app as A
from . import changes as chg, engine, payroll

app = A.app
TS_FMT = A.TS_FMT
SERVER_INFO = {"name": "spti-payroll", "title": "SPTI Payroll", "version": "1.0"}
PROTOCOLS = ["2025-06-18", "2025-03-26", "2024-11-05"]
INSTRUCTIONS = (
    "SPTI Payroll: attendance and salaries of the factory staff. Requests often come by voice, so names may be misspelt: "
    "pass the name as heard; if a tool says the name is ambiguous or not found, ask the user which person they meant "
    "(read the candidates out). Dates are YYYY-MM-DD ('today'/'yesterday' also work), times HH:MM 24-hour, months YYYY-MM. "
    "Before any tool that changes data, say back in one short sentence exactly what will change (person, date, times) "
    "unless the user already said it that precisely. Fixes made by non-admin users wait for an admin's approval. "
    "Finalized months are locked: tell the user to reopen the month on the website.")


class ToolError(Exception):
    pass


# ------------------------------------------------------------------ helpers

def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _user_from_token():
    auth = request.headers.get("Authorization", "")
    tok = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not tok:
        return None
    row = g.conn.execute("""SELECT t.id AS tid, u.* FROM api_tokens t JOIN app_users u ON u.id = t.user_id
                            WHERE t.token_hash = ? AND t.revoked = 0""", (hash_token(tok),)).fetchone()
    if row:
        g.conn.execute("UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (dt.datetime.now().strftime(TS_FMT), row["tid"]))
    return row


def _date(v, name="date"):
    v = (v or "today").strip().lower()
    today = dt.date.today()
    if v == "today":
        return today
    if v == "yesterday":
        return today - dt.timedelta(days=1)
    if v == "tomorrow":
        return today + dt.timedelta(days=1)
    try:
        return dt.date.fromisoformat(v[:10])
    except ValueError:
        raise ToolError(f"{name} must be YYYY-MM-DD (or today / yesterday), got '{v}'")


def _month(v):
    v = (v or "").strip()
    if not v:
        return dt.date.today().strftime("%Y-%m")
    try:
        return dt.datetime.strptime(v[:7], "%Y-%m").strftime("%Y-%m")
    except ValueError:
        raise ToolError(f"month must be YYYY-MM, got '{v}'")


def _time(v, name="time"):
    s = (v or "").strip().lower().replace(".", ":")
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", s)
    if not m:
        raise ToolError(f"{name} must be HH:MM (24-hour), got '{v}'")
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    if h > 23 or mi > 59:
        raise ToolError(f"{name} '{v}' is not a valid time")
    return dt.time(h, mi)


def _norm(s):
    return re.sub(r"[^a-z0-9 ]", "", (s or "").lower()).strip()


def find_employees(query, limit=8):
    """Best matches for a spoken name or an ID, active staff first."""
    q = _norm(query).lstrip("#")
    emps = [dict(r) for r in g.conn.execute("SELECT * FROM employees ORDER BY active DESC, name")]
    if not q:
        return []
    if q.isdigit():
        hit = [e for e in emps if str(e["device_user_id"]) == q]
        if hit:
            return hit
    exact = [e for e in emps if _norm(e["name"]) == q]
    if exact:
        return exact
    words = q.split()
    part = [e for e in emps if all(w in _norm(e["name"]) for w in words)]
    if part:
        return part[:limit]
    first = {}
    for e in emps:
        for w in [_norm(e["name"])] + _norm(e["name"]).split():
            first.setdefault(w, []).append(e)
    close = difflib.get_close_matches(q, list(first), n=limit, cutoff=0.6)
    out = []
    for w in close:
        for e in first[w]:
            if e not in out:
                out.append(e)
    return out[:limit]


def _emp_label(e):
    return f"{e['name']} (#{e['device_user_id']}{', ' + e['department'] if e.get('department') else ''}{'' if e['active'] else ', inactive'})"


def _one_employee(query):
    if query is None or str(query).strip() == "":
        raise ToolError("Say which employee (name or ID)")
    hits = find_employees(str(query))
    active = [e for e in hits if e["active"]]
    if len(active) == 1 and len(hits) > 1 and _norm(active[0]["name"]).startswith(_norm(str(query))):
        hits = active
    if not hits:
        raise ToolError(f"No employee matches '{query}'. Ask the user to spell the name or give the ID.")
    if len(hits) > 1:
        raise ToolError(f"'{query}' matches several employees: " + "; ".join(_emp_label(e) for e in hits)
                        + ". Ask the user which one, then call again with the ID.")
    return g.conn.execute("SELECT * FROM employees WHERE id = ?", (hits[0]["id"],)).fetchone()


def _hm(m):
    return engine.fmt_min(m) if m else "0:00"


def _day_text(r):
    st = r["status"]
    parts = [f"{r['date']:%a %d %b}: {st} ({engine.STATUS_LABELS.get(st, st)})"]
    if r.get("in"):
        parts.append(f"in {r['in']:%H:%M}")
    if r.get("out"):
        parts.append(f"out {r['out']:%H:%M}" + (" next day" if r["out"].date() > r["date"] else ""))
    if r.get("worked_min"):
        parts.append(f"worked {_hm(r['worked_min'])}")
    if r.get("late_min"):
        parts.append(f"late {r['late_min']} min")
    if r.get("early_min"):
        parts.append(f"left early {r['early_min']} min")
    if r.get("ot_min"):
        parts.append(f"OT {_hm(r['ot_min'])}")
    if r.get("holiday"):
        parts.append(f"holiday: {r['holiday']}")
    if r.get("leave_type"):
        parts.append(f"leave {r['leave_type']}")
    if r.get("override"):
        parts.append("status set by hand")
    if r.get("flags"):
        parts.append("flags: " + ", ".join(map(str, r["flags"])))
    if r.get("punches"):
        parts.append("punches " + ", ".join(t.strftime("%H:%M") for t in r["punches"]))
    if r.get("suggest"):
        s = r["suggest"]
        parts.append(f"suggested fix: {s['role']} at {s['ts']:%d %b %H:%M}")
    return " · ".join(parts)


def _day_record(emp, d):
    return engine.employee_days(g.conn, [dict(emp)], d, d, g.settings)[emp["id"]]["days"][0]


def _pending_note():
    return "" if A.is_admin() else " It waits for an admin's approval (it already counts in the calculation)."


# ------------------------------------------------------------------ tools

TOOLS = {}


def tool(name, description, props=None, required=(), write=False, needs="view"):
    def deco(fn):
        TOOLS[name] = {"fn": fn, "write": write, "needs": needs, "spec": {
            "name": name, "description": description,
            "inputSchema": {"type": "object", "properties": props or {}, "required": list(required)},
            "annotations": {"readOnlyHint": not write, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}}}
        return fn
    return deco


EMP = {"type": "string", "description": "Employee name as spoken, or their ID number"}
DATE = {"type": "string", "description": "YYYY-MM-DD, or today / yesterday"}
MONTH = {"type": "string", "description": "YYYY-MM (default: this month)"}
REASON = {"type": "string", "description": "Why (shown on the Changes page)"}


@tool("find_employee", "Look up employees by (possibly misheard) name, or by ID. Returns ID, department, shift and whether active.",
      {"query": EMP}, ["query"])
def t_find(query):
    hits = find_employees(query, 12)
    if not hits:
        return f"No employee matches '{query}'."
    shifts = {s["id"]: s["name"] for s in g.conn.execute("SELECT id, name FROM shifts")}
    return "\n".join(f"{_emp_label(e)} · shift {shifts.get(e['shift_id'], '-')}" for e in hits)


@tool("attendance_day", "Attendance of one day: for one employee (status, in/out, worked, late, OT, punches) or, without an employee, "
      "the whole factory (counts plus who is absent, late or has a missing punch).", {"date": DATE, "employee": EMP})
def t_day(date="today", employee=None):
    d = _date(date)
    if employee:
        emp = _one_employee(employee)
        return f"{_emp_label(dict(emp))}\n" + _day_text(_day_record(emp, d))
    emps = [dict(e) for e in g.conn.execute("SELECT * FROM employees WHERE active = 1")]
    data = engine.employee_days(g.conn, emps, d, d, g.settings)
    groups = {"present": [], "absent": [], "late": [], "missing punch": [], "off/leave/holiday": []}
    for e in emps:
        r = data[e["id"]]["days"][0]
        st = r["status"]
        if st in ("P", "HD", "WOP", "HP"):
            groups["present"].append(e["name"])
        if st == "MP" or "MP" in r.get("flags", []):
            groups["missing punch"].append(f"{e['name']}" + (f" (in {r['in']:%H:%M})" if r.get("in") else ""))
        elif st == "A":
            groups["absent"].append(e["name"])
        elif st in ("WO", "H", "L", "LWP"):
            groups["off/leave/holiday"].append(e["name"])
        if r.get("late_min"):
            groups["late"].append(f"{e['name']} {r['late_min']} min")
    out = [f"{d:%a %d %b %Y}: {len(emps)} active staff"]
    for k, v in groups.items():
        out.append(f"{k.capitalize()} ({len(v)})" + (": " + ", ".join(v) if v and k != "present" else ""))
    return "\n".join(out)


@tool("employee_month", "One employee's month: totals (present, absent, late, OT, payable days; net pay for admins) and every day "
      "that needs a look (absent, missing punch, late, overridden).", {"employee": EMP, "month": MONTH, "all_days": {
          "type": "boolean", "description": "List every day, not only the ones needing a look"}}, ["employee"])
def t_month(employee, month=None, all_days=False):
    emp = _one_employee(employee)
    month = _month(month)
    rows = payroll.compute_month(g.conn, month, employee_ids={emp["id"]})
    if not rows:
        return f"{emp['name']} was not employed in {month}."
    r = rows[0]
    s = r["summary"]
    c = lambda k: int(s.get("cnt_" + k, 0))
    out = [f"{_emp_label(dict(emp))} · {A.monthname_fmt(month)}"
           + (" (finalized)" if payroll.run_status(g.conn, month) == "final" else ""),
           f"Present {c('P')} · half days {c('HD')} · absent {c('A')} · missing punch {c('MP')} · weekly off {c('WO')} · worked on off day {c('WOP') + c('HP')}"
           f" · leave {c('L')} · LWP {c('LWP')} · holidays {c('H')}",
           f"Worked {_hm(s['worked_min'])} · OT {_hm(s['ot_min'])} · late {int(s.get('late_count', 0))} times ({int(s.get('late_min', 0))} min)"
           f" · payable days {s['payable_days']:g}"]
    if A.can_pay():
        p = r["pay"]
        out.append(f"Gross {p['gross']:,.2f} · deductions {p['total_deductions']:,.2f} · net {p['net']:,.2f}"
                   + (f" (bank {p.get('bank', 0):,.2f}, cash {p.get('cash', 0):,.2f})" if p.get("cash") else ""))
    checks = A.month_checks_map(month).get(emp["id"], {})
    if checks.get("attendance"):
        out.append(f"Attendance checked by {checks['attendance']['done_by']}")
    days = [d for d in r["days"] if all_days or d["status"] in ("A", "MP", "HD") or d.get("late_min") or d.get("override")
            or d.get("flags") or d.get("suggest")]
    if days:
        out.append("Days:" if all_days else "Days needing a look:")
        out += ["  " + _day_text(d) for d in days]
    return "\n".join(out)


@tool("exceptions", "Missing punches and suspiciously long duties to fix in a month, with the suggested fix for each.", {"month": MONTH})
def t_exceptions(month=None):
    month = _month(month)
    items = A._exception_items(A.sort_rows(payroll.compute_month(g.conn, month)))
    if not items:
        return f"No missing punches or long duties in {month}."
    out = [f"{len(items)} item(s) in {A.monthname_fmt(month)}:"]
    for i in items[:60]:
        e, d = i["emp"], i["d"]
        out.append(f"- {i['reason']}: {e['name']} (#{e['device_user_id']}) · " + _day_text(d))
    if len(items) > 60:
        out.append(f"... and {len(items) - 60} more (see the Exceptions page)")
    return "\n".join(out)


@tool("needs_attention", "What needs doing now: approvals, missing punches, last month's payroll status, devices not syncing, "
      "staff who stopped punching.")
def t_attention():
    items = A.attention()["items"]
    return "\n".join(f"- [{i['level']}] {i['text']}" + (f" ({i['detail']})" if i["detail"] else "") for i in items)


@tool("recent_changes", "Hand-made changes (punch fixes, statuses, leaves, gate passes, holidays) in a month, newest first, with the "
      "change_kind and change_id needed to undo or approve one. waiting_only lists only changes waiting for approval.",
      {"month": MONTH, "employee": EMP, "waiting_only": {"type": "boolean"}, "limit": {"type": "integer", "description": "default 20"}})
def t_changes(month=None, employee=None, waiting_only=False, limit=20):
    month = _month(month)
    emp = _one_employee(employee) if employee else None
    items = chg.collect(g.conn, *engine.month_range(month), emp["id"] if emp else None)
    if waiting_only:
        items = [c for c in items if c["pending"]]
    if not items:
        return "No such changes in " + month
    out = []
    for c in items[:int(limit or 20)]:
        who = c["emp"]["name"] if c["emp"] else "everyone"
        out.append(f"- {c['label']} · {who} · {c['date']:%d %b} · was: {c['machine'] or '-'} → now: {c['changed']}"
                   + (f" · reason: {c['reason']}" if c["reason"] else "") + f" · by {c['by'] or '-'} {c['at']}"
                   + (" · WAITING FOR APPROVAL" if c["pending"] else "")
                   + (f" · change_kind={c['undo']['kind']} change_id={c['undo']['id']}" if c.get("undo") else ""))
    return "\n".join(out)


@tool("payroll_summary", "Salary totals for a month (admin only): employees, gross, deductions, net, bank and cash, finalized or not; "
      "with an employee, that person's pay breakdown.", {"month": MONTH, "employee": EMP}, needs="pay")
def t_payroll(month=None, employee=None):
    month = _month(month)
    run, rows = A.payroll_rows(month)
    status = run["status"] if run else "not saved"
    if employee:
        emp = _one_employee(employee)
        rows = [r for r in rows if r["emp"]["id"] == emp["id"]]
        if not rows:
            return f"{emp['name']} has no pay row in {month}."
        p = rows[0]["pay"]
        keys = ["payable_days", "basic", "ot_hours", "ot_pay", "allowance", "bonus", "gross", "pf", "esi", "advance", "total_deductions", "net", "bank", "cash"]
        return f"{emp['name']} {A.monthname_fmt(month)} ({status}): " + ", ".join(f"{k} {p[k]:,.2f}" for k in keys if p.get(k) not in (None, ""))
    tot = lambda k: sum(float(r["pay"].get(k) or 0) for r in rows)
    return (f"{A.monthname_fmt(month)} payroll ({status}): {len(rows)} employees · gross {tot('gross'):,.2f} · deductions "
            f"{tot('total_deductions'):,.2f} · net {tot('net'):,.2f} · bank {tot('bank'):,.2f} · cash {tot('cash'):,.2f}")


# ---- changes

@tool("add_punch", "Add a missing punch (in or out) for an employee. The following days re-pair automatically.",
      {"employee": EMP, "date": DATE, "time": {"type": "string", "description": "HH:MM 24-hour"},
       "direction": {"type": "string", "enum": ["in", "out", "auto"], "description": "in, out, or auto (let the app decide)"},
       "next_day": {"type": "boolean", "description": "The time is after midnight (night shift out)"}, "reason": REASON},
      ["employee", "date", "time", "direction"], write=True, needs="edit")
def t_add_punch(employee, date, time, direction="auto", next_day=False, reason=""):
    emp = _one_employee(employee)
    d = _date(date)
    ts = dt.datetime.combine(d + dt.timedelta(days=1 if next_day else 0), _time(time))
    if ts > dt.datetime.now() + dt.timedelta(minutes=5):
        raise ToolError(f"{ts:%d %b %H:%M} is in the future")
    A.add_manual_punch(emp, ts, None if direction == "auto" else direction, reason or "added by voice")
    return (f"Added {direction if direction != 'auto' else ''} punch {ts:%d %b %H:%M} for {emp['name']}.{_pending_note()}\nNow: "
            + _day_text(_day_record(emp, d)))


@tool("fix_day_times", "Set an employee's real in and out time for a day (replaces wrong or missing punches of that shift; old punches "
      "outside the times are ignored, not deleted). If out is earlier than in, out is taken as the next day (night shift).",
      {"employee": EMP, "date": DATE, "in_time": {"type": "string", "description": "HH:MM"}, "out_time": {"type": "string", "description": "HH:MM"},
       "reason": REASON}, ["employee", "date", "in_time", "out_time"], write=True, needs="edit")
def t_fix_day(employee, date, in_time, out_time, reason=""):
    emp = _one_employee(employee)
    d = _date(date)
    tin = dt.datetime.combine(d, _time(in_time, "in_time"))
    tout = dt.datetime.combine(d, _time(out_time, "out_time"))
    if tout <= tin:
        tout += dt.timedelta(days=1)
    err = A.fix_shift(emp, d, tin, tout, reason or "fixed by voice")
    if err:
        raise ToolError(err)
    return f"{emp['name']} {d:%d %b}: in {tin:%H:%M}, out {tout:%H:%M}" + (" (next day)" if tout.date() > d else "") \
        + f".{_pending_note()}\nNow: " + _day_text(_day_record(emp, d))


@tool("set_day_status", "Force a day's status for an employee, or 'auto' to go back to calculating it from punches. "
      "P present, HD half day, A absent, WO weekly off, H holiday, L paid leave, LWP leave without pay.",
      {"employee": EMP, "date": DATE, "status": {"type": "string", "enum": engine.OVERRIDE_STATUSES + ["auto"]}, "reason": REASON},
      ["employee", "date", "status", "reason"], write=True, needs="edit")
def t_status(employee, date, status, reason=""):
    emp = _one_employee(employee)
    d = _date(date).isoformat()
    A.ensure_unlocked(d)
    if status == "auto":
        g.conn.execute("DELETE FROM day_overrides WHERE employee_id=? AND work_date=?", (emp["id"], d))
    elif status in engine.OVERRIDE_STATUSES:
        if not (reason or "").strip():
            raise ToolError("A reason is needed to force a status")
        g.conn.execute("""INSERT OR REPLACE INTO day_overrides(employee_id, work_date, status, in_time, out_time, reason, created_by, created_at,
                                                               approved_by, approved_at) VALUES (?,?,?,NULL,NULL,?,?,?,?,?)""",
                       (emp["id"], d, status, reason, g.user["username"], dt.datetime.now().strftime(TS_FMT), *A.approval_stamp()))
    else:
        raise ToolError(f"Unknown status {status}")
    A.audit("day_override", {"emp": emp["id"], "date": d, "status": None if status == "auto" else status, "reason": reason})
    return f"{emp['name']} {d}: status {'calculated from punches again' if status == 'auto' else status}." \
        + ("" if status == "auto" else _pending_note()) + "\nNow: " + _day_text(_day_record(emp, dt.date.fromisoformat(d)))


@tool("add_leave", "Record leave for an employee for one day or a range of days.",
      {"employee": EMP, "from_date": DATE, "to_date": {"type": "string", "description": "Last day (default: same as from_date)"},
       "leave_type": {"type": "string", "description": "CL, SL, EL or other short code (default CL)"},
       "paid": {"type": "boolean", "description": "Paid leave (default true); false = leave without pay"},
       "half_day": {"type": "boolean"}, "reason": REASON}, ["employee", "from_date"], write=True, needs="edit")
def t_leave(employee, from_date, to_date=None, leave_type="CL", paid=True, half_day=False, reason=""):
    emp = _one_employee(employee)
    a, b = _date(from_date, "from_date"), _date(to_date or from_date, "to_date")
    if b < a or (b - a).days > 62:
        raise ToolError("to_date must be on or after from_date, at most 2 months later")
    n, d = 0, a
    while d <= b:
        A.ensure_unlocked(d.isoformat())
        g.conn.execute("""INSERT OR REPLACE INTO leaves(employee_id, leave_date, leave_type, paid, half_day, reason, created_by, created_at)
                          VALUES (?,?,?,?,?,?,?,?)""", (emp["id"], d.isoformat(), (leave_type or "CL").upper()[:5], 1 if paid else 0,
                                                       1 if half_day else 0, reason, g.user["username"], dt.datetime.now().strftime(TS_FMT)))
        d += dt.timedelta(days=1)
        n += 1
    A.audit("leave_save", {"emp": emp["id"], "from": a.isoformat(), "to": b.isoformat(), "type": leave_type, "paid": paid, "half": half_day})
    return f"{n} {'paid' if paid else 'unpaid'} {leave_type} leave day(s) recorded for {emp['name']} ({a:%d %b} – {b:%d %b})" \
        + (" as half days" if half_day else "") + "."


@tool("add_gate_pass", "Record an employee going out during the shift. Personal time out is deducted; official is not.",
      {"employee": EMP, "date": DATE, "out_time": {"type": "string", "description": "HH:MM"},
       "in_time": {"type": "string", "description": "HH:MM they came back (leave out if they did not)"},
       "kind": {"type": "string", "enum": ["personal", "official"]}, "reason": REASON},
      ["employee", "date", "out_time"], write=True, needs="edit")
def t_gate(employee, date, out_time, in_time=None, kind="personal", reason=""):
    emp = _one_employee(employee)
    d = _date(date)
    f = {"work_date": d.isoformat(), "out_time": _time(out_time, "out_time").strftime("%H:%M"),
         "in_time": _time(in_time, "in_time").strftime("%H:%M") if in_time else "", "kind": kind, "reason": reason}
    err = A.save_gate_pass(emp["id"], f)
    if err:
        raise ToolError(err)
    return f"Gate pass for {emp['name']} {d:%d %b}: out {f['out_time']}" + (f", back {f['in_time']}" if f["in_time"] else ", did not return") \
        + f" ({kind})."


@tool("set_holiday", "Make a date a paid holiday, an unpaid holiday, or a presence day (anyone who punches in or out gets a full day); "
      "'none' makes it a normal working day again.", {"date": DATE, "kind": {"type": "string", "enum": ["paid", "unpaid", "presence", "none"]},
                                                     "name": {"type": "string", "description": "e.g. Holi"}},
      ["date", "kind"], write=True, needs="edit")
def t_holiday(date, kind, name=""):
    d = _date(date).isoformat()
    A.ensure_unlocked(d)
    if kind == "none":
        n = g.conn.execute("DELETE FROM holidays WHERE hdate=?", (d,)).rowcount + g.conn.execute("DELETE FROM presence_days WHERE pdate=?", (d,)).rowcount
        msg = f"{d} is a normal working day again." if n else f"{d} was already a normal working day."
    elif kind == "presence":
        if g.conn.execute("SELECT 1 FROM holidays WHERE hdate=?", (d,)).fetchone():
            raise ToolError(f"{d} is a holiday; set kind none first, then presence")
        g.conn.execute("INSERT OR REPLACE INTO presence_days(pdate, name, created_by, created_at) VALUES (?,?,?,?)",
                       (d, name or "Presence day", g.user["username"], dt.datetime.now().isoformat(timespec="seconds")))
        msg = f"{d} is a presence day: everyone with an in or out punch gets a full day."
    else:
        g.conn.execute("DELETE FROM presence_days WHERE pdate=?", (d,))
        g.conn.execute("INSERT OR REPLACE INTO holidays(hdate, name, paid) VALUES (?,?,?)", (d, name or "Holiday", 1 if kind == "paid" else 0))
        msg = f"{d} is now a{'' if kind == 'paid' else 'n'} {kind} holiday ({name or 'Holiday'}) for everyone."
    A.audit("holiday_save", {"hdate": d, "kind": kind, "name": name})
    return msg


@tool("mark_attendance_checked", "Mark (or unmark) an employee's attendance for a month as checked.",
      {"employee": EMP, "month": MONTH, "checked": {"type": "boolean", "description": "default true"}},
      ["employee"], write=True, needs="edit")
def t_checked(employee, month=None, checked=True):
    emp = _one_employee(employee)
    month = _month(month)
    if checked:
        g.conn.execute("INSERT OR REPLACE INTO month_checks(employee_id, month, kind, done_by, done_at) VALUES (?,?,'attendance',?,?)",
                       (emp["id"], month, g.user["username"], dt.datetime.now().strftime(TS_FMT)))
    else:
        g.conn.execute("DELETE FROM month_checks WHERE employee_id=? AND month=? AND kind='attendance'", (emp["id"], month))
    A.audit("month_check", {"emp": emp["id"], "month": month, "what": "attendance", "clear": not checked})
    return f"{emp['name']} {A.monthname_fmt(month)}: attendance {'checked' if checked else 'no longer marked checked'}."


@tool("undo_change", "Undo one hand-made change (get change_kind and change_id from recent_changes). The machine's data applies again.",
      {"change_kind": {"type": "string"}, "change_id": {"type": "integer"}}, ["change_kind", "change_id"], write=True, needs="edit")
def t_undo(change_kind, change_id):
    A.undo_change(change_kind, int(change_id))
    return f"Undone ({change_kind} {change_id}); attendance recalculated."


@tool("approve_changes", "Admin: approve fixes made by other users that wait for approval - all of a month (optionally one employee's), "
      "or a single one by change_kind + change_id.", {"month": MONTH, "employee": EMP, "change_kind": {"type": "string"},
                                                    "change_id": {"type": "integer"}}, write=True, needs="admin")
def t_approve(month=None, employee=None, change_kind=None, change_id=None):
    if change_kind and change_id:
        items = [{"undo": {"kind": change_kind, "id": int(change_id)}}]
    else:
        month = _month(month)
        emp = _one_employee(employee) if employee else None
        items = chg.pending_in(g.conn, *engine.month_range(month), emp["id"] if emp else None)
        if not items:
            return f"Nothing waits for approval in {month}."
    return f"Approved {A.approve_changes(items)} change(s)."


@tool("record_advance", "Admin: record a salary advance given to an employee.",
      {"employee": EMP, "amount": {"type": "number"}, "date": DATE,
       "installment": {"type": "number", "description": "Monthly recovery instalment (optional)"}, "note": {"type": "string"}},
      ["employee", "amount"], write=True, needs="pay")
def t_advance(employee, amount, date="today", installment=None, note=""):
    emp = _one_employee(employee)
    amount = float(amount)
    if amount <= 0 or (installment is not None and float(installment) <= 0):
        raise ToolError("Amount and instalment must be positive")
    d = _date(date)
    g.conn.execute("INSERT INTO advances(employee_id, given_date, amount, installment, note, created_by, created_at) VALUES (?,?,?,?,?,?,?)",
                   (emp["id"], d.isoformat(), amount, float(installment) if installment else None, note, g.user["username"],
                    dt.datetime.now().strftime(TS_FMT)))
    A.audit("advance_given", {"emp": emp["id"], "date": d.isoformat(), "amount": amount, "installment": installment})
    return f"Advance of {amount:,.2f} given {d:%d %b %Y} recorded for {emp['name']}" + (f", instalment {float(installment):,.2f}/month" if installment else "") + "."


@tool("set_advance_recovery", "Admin: how much advance to deduct from an employee's salary in a month: an amount, 'full' (whole balance) or "
      "'instalment'.", {"employee": EMP, "month": MONTH, "amount": {"type": "string", "description": "number, full, or instalment"}},
      ["employee", "amount"], write=True, needs="pay")
def t_recovery(employee, amount, month=None):
    emp = _one_employee(employee)
    month = _month(month)
    led = payroll.advance_ledger(g.conn, month, [emp["id"]]).get(emp["id"]) or {}
    a = str(amount).strip().lower()
    try:
        val = led.get("outstanding_before", 0) if a == "full" else led.get("suggest", 0) if a.startswith("instal") else float(a)
    except ValueError:
        raise ToolError("amount must be a number, full or instalment")
    err = A.set_advance_recovery(emp, month, round(val, 2), "set by voice")
    if err:
        raise ToolError(err)
    return f"{emp['name']} {A.monthname_fmt(month)}: advance recovery {val:,.2f} (outstanding before {led.get('outstanding_before', 0):,.2f})."


# ------------------------------------------------------------------ JSON-RPC over HTTP

def _allowed(needs):
    return {"view": True, "edit": A.can_edit(), "pay": A.can_pay(), "admin": A.is_admin()}[needs]


def _visible_tools():
    return [t["spec"] for t in TOOLS.values() if _allowed(t["needs"])]


def _call(name, args):
    t = TOOLS.get(name)
    if not t:
        raise ToolError(f"Unknown tool {name}")
    if not _allowed(t["needs"]):
        raise ToolError(f"User {g.user['username']} ({g.user['role']}) may not use {name}")
    if t["write"]:
        A.audit("mcp_call", {"tool": name, "args": args})
    return t["fn"](**(args or {}))


def _handle(msg):
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:            # notification (e.g. notifications/initialized): nothing to answer
        return None
    ok = lambda result: {"jsonrpc": "2.0", "id": mid, "result": result}
    if method == "initialize":
        want = params.get("protocolVersion")
        return ok({"protocolVersion": want if want in PROTOCOLS else PROTOCOLS[0], "serverInfo": SERVER_INFO,
                   "capabilities": {"tools": {"listChanged": False}}, "instructions": INSTRUCTIONS})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": _visible_tools()})
    if method == "tools/call":
        g.conn.execute("SAVEPOINT mcp_tool")
        try:
            text = _call(params.get("name"), params.get("arguments") or {})
            g.conn.execute("RELEASE mcp_tool")
            return ok({"content": [{"type": "text", "text": str(text)}], "isError": False})
        except (ToolError, HTTPException, TypeError, ValueError, KeyError) as e:
            g.conn.execute("ROLLBACK TO mcp_tool")
            g.conn.execute("RELEASE mcp_tool")
            txt = e.description if isinstance(e, HTTPException) else str(e)
            if isinstance(e, TypeError) and "argument" in txt:
                txt = "Wrong arguments: " + txt
            return ok({"content": [{"type": "text", "text": f"Not done: {txt}"}], "isError": True})
        except Exception:
            g.conn.execute("ROLLBACK TO mcp_tool")
            g.conn.execute("RELEASE mcp_tool")
            app.logger.error("MCP tool %s failed:\n%s", params.get("name"), traceback.format_exc())
            return ok({"content": [{"type": "text", "text": "Not done: internal error (details in the app log)"}], "isError": True})
    if method in ("resources/list", "prompts/list"):
        return ok({method.split("/")[0]: []})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}


@app.route("/mcp", methods=["GET", "POST", "DELETE"])
def mcp_endpoint():
    user = _user_from_token()
    if not user:
        return Response(json.dumps({"error": "Missing or wrong access key (Settings > Voice / Claude access)"}), 401,
                        {"WWW-Authenticate": 'Bearer realm="spti-payroll"', "Content-Type": "application/json"})
    g.user = user
    if request.method != "POST":
        return Response("", 405, {"Allow": "POST"})
    try:
        body = json.loads(request.get_data(as_text=True) or "null")
    except ValueError:
        return Response(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}), 400,
                        mimetype="application/json")
    msgs = body if isinstance(body, list) else [body]
    out = [r for r in (_handle(m) for m in msgs if isinstance(m, dict)) if r is not None]
    if not out:
        return Response("", 202)
    return Response(json.dumps(out if isinstance(body, list) else out[0]), 200, mimetype="application/json")
