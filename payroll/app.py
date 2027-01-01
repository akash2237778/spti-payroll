"""Flask web application for SPTI Payroll."""
import csv
from collections import defaultdict
import datetime as dt
import functools
import io
import math
import os
import re
import secrets

from flask import (Flask, Response, abort, flash, g, redirect, render_template, request, send_file, session,
                   url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from . import changes as chg, db, device, engine, payroll, reports

app = Flask(__name__)


def _secret_key():
    path = os.path.join(os.path.dirname(db.DB_PATH), "secret.key")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(secrets.token_hex(32))
    with open(path) as f:
        return f.read().strip()


app.config["SECRET_KEY"] = os.environ.get("PAYROLL_SECRET") or _secret_key()
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 60 * 60 * 24 * 365   # static files carry ?v=<mtime>, so they can be cached long


@app.url_defaults
def _static_version(endpoint, values):
    """Cache-busting: /static/style.css?v=<file mtime> - browsers keep it until the file changes."""
    if endpoint == "static" and "filename" in values and "v" not in values:
        try:
            values["v"] = int(os.path.getmtime(os.path.join(app.static_folder, values["filename"])))
        except OSError:
            pass


@app.after_request
def _compress(resp):
    """gzip text responses (pages are 100-500 KB of table HTML; ~10x smaller compressed - matters on phones)."""
    import gzip
    if (resp.direct_passthrough or resp.status_code < 200 or resp.status_code >= 300 or "Content-Encoding" in resp.headers
            or "gzip" not in request.headers.get("Accept-Encoding", "")
            or not (resp.mimetype or "").startswith(("text/", "application/json", "application/javascript"))):
        return resp
    data = resp.get_data()
    if len(data) < 1500:
        return resp
    resp.set_data(gzip.compress(data, 5))
    resp.headers["Content-Encoding"] = "gzip"
    resp.headers["Content-Length"] = str(len(resp.get_data()))
    resp.vary.add("Accept-Encoding")
    return resp
app.jinja_env.globals.update(fmt_min=engine.fmt_min, PAY_MODES=payroll.PAY_MODES, day_credit=reports.day_credit, shift_times=engine.shift_bounds, std_minutes=engine.paid_day_minutes, std_shift_len=engine.standard_minutes, month_range=engine.month_range,STATUS_LABELS=engine.STATUS_LABELS,
                             OVERRIDE_STATUSES=engine.OVERRIDE_STATUSES, WEEKDAYS=["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"])


@app.template_filter("money")
def money(v):
    try:
        return f"{float(v):,.2f}"
    except (TypeError, ValueError):
        return v


@app.template_filter("mins")
def mins_filter(m):
    """Late / early-out minutes: 16 -> '16m', 269 -> '4h 29m', 720 -> '12h'."""
    m = int(m or 0)
    if m < 60:
        return f"{m}m"
    return f"{m // 60}h {m % 60:02d}m" if m % 60 else f"{m // 60}h"


@app.template_filter("dayname")
def dayname(v):
    try:
        return dt.date.fromisoformat(str(v)[:10]).strftime("%a")
    except ValueError:
        return ""


@app.template_filter("amt")
def amt_fmt(v):
    """Amount for an input box: 4500, 4537.5, 12345.75 (no thousands separator, no lost paise)."""
    return f"{float(v or 0):.2f}".rstrip("0").rstrip(".")


@app.template_filter("mon")
def mon_fmt(v):
    """'2026-09' -> 'Sep' (with the year when it is not this year: 'Dec 2025')."""
    try:
        d = dt.datetime.strptime(str(v)[:7], "%Y-%m")
    except ValueError:
        return v
    return d.strftime("%b") if d.year == dt.date.today().year else d.strftime("%b %Y")


@app.template_filter("monthname")
def monthname_fmt(v):
    """'2026-11' -> 'November 2026'."""
    try:
        return dt.datetime.strptime(str(v)[:7], "%Y-%m").strftime("%B %Y")
    except ValueError:
        return v


@app.template_filter("ago")
def ago_fmt(ts):
    """'2027-01-01 09:28:32' -> 'today 09:28' / 'yesterday 20:00' / '3 days ago' / '12 Nov 2026'."""
    try:
        t = dt.datetime.strptime(str(ts)[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ts or ""
    days = (dt.date.today() - t.date()).days
    if days == 0:
        return f"today {t:%H:%M}"
    if days == 1:
        return f"yesterday {t:%H:%M}"
    if days < 7:
        return f"{days} days ago"
    return t.strftime("%d %b %Y")


@app.template_filter("stale")
def stale_fmt(ts, days=7):
    """True when the timestamp is older than `days` (or missing)."""
    try:
        return (dt.date.today() - dt.date.fromisoformat(str(ts)[:10])).days > days
    except ValueError:
        return True


@app.template_filter("days")
def days_fmt(v):
    v = float(v or 0)
    return f"{v:g}"


# ------------------------------------------------------------------ request plumbing / auth

@app.before_request
def before():
    g.conn = db.connect()
    g.settings = db.get_settings(g.conn)
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    # shopfloor_sync is called by ToolTrack, not a browser form: it is checked by its Bearer token instead
    if request.method == "POST" and request.endpoint not in ("static", "shopfloor_sync", "mcp_endpoint"):
        if request.form.get("csrf") != session.get("csrf"):
            abort(400, "Invalid form token, please reload the page")
    g.user = None
    if session.get("uid"):
        g.user = g.conn.execute("SELECT * FROM app_users WHERE id = ?", (session["uid"],)).fetchone()
    open_endpoints = ("login", "setup", "static", "healthz", "shopfloor_people", "shopfloor_sync", "mcp_endpoint")   # mcp: checks its own key   # shopfloor: token-checked itself
    if request.endpoint in open_endpoints:
        return
    if not g.conn.execute("SELECT 1 FROM app_users").fetchone():
        return redirect(url_for("setup"))
    if not g.user:
        return redirect(url_for("login", next=request.path))


@app.route("/api/emp-index")
def emp_index():
    """Small list of employees for the search box (Ctrl+K): id, device ID, name, department, active."""
    rows = g.conn.execute("SELECT id, device_user_id, name, department, active FROM employees ORDER BY active DESC, name").fetchall()
    resp = app.response_class(__import__("json").dumps([[r["id"], r["device_user_id"], r["name"], r["department"] or "", r["active"]]
                                                        for r in rows]), mimetype="application/json")
    resp.headers["Cache-Control"] = "private, max-age=60"
    return resp


@app.teardown_request
def teardown(exc):
    conn = g.pop("conn", None)
    if conn is not None:
        if exc is None:
            conn.commit()
        conn.close()


@app.context_processor
def inject():
    return {"user": g.get("user"), "settings": g.get("settings", {}), "csrf": session.get("csrf"),
            "cur": g.get("settings", {}).get("currency", "₹"),
            "can_pay": can_pay(), "can_edit": can_edit(), "is_admin": is_admin(), "ROLES": ROLES,
            "emp_sort": emp_sort() if g.get("user") else "id", "url_with": url_with,
            "printed_at": dt.datetime.now().strftime("%d %b %Y %H:%M"), "today_iso": dt.date.today().isoformat(),
            "pending_approvals": _pending_approvals()}


def _pending_approvals():
    """Punch fixes / forced statuses waiting for an admin, {'YYYY-MM': n} (shown to admins on the Changes menu item)."""
    if not (g.get("user") and g.get("conn") and is_admin()):
        return {}
    try:
        return chg.pending_months(g.conn)
    except Exception:
        return {}


# ------------------------------------------------------------------ employee sort order (ID or name)

def emp_sort():
    """Current sort for employee lists. ?sort=id|name on any page changes it and is remembered for the session."""
    want = request.args.get("sort")
    if want in ("id", "name"):
        session["emp_sort"] = want
    return session.get("emp_sort", "id")


def emp_order_sql(alias=""):
    a = f"{alias}." if alias else ""
    by_id = f"CAST({a}device_user_id AS INTEGER)"
    return f"LOWER({a}name), {by_id}" if emp_sort() == "name" else by_id


def sort_rows(rows):
    """Sort computed rows ({'emp': ...}) the same way as the SQL lists."""
    def key(r):
        e = r["emp"]
        try:
            num = int(e["device_user_id"])
        except (TypeError, ValueError):
            num = 10 ** 9
        return ((e["name"] or "").lower(), num) if emp_sort() == "name" else (num, (e["name"] or "").lower())
    return sorted(rows, key=key)


def url_with(**kw):
    """The current page's URL with some query arguments replaced (used by the sort switch)."""
    args = {**(request.view_args or {}), **request.args.to_dict(), **kw}
    return url_for(request.endpoint, **args)


# ------------------------------------------------------------------ roles
# admin  : everything, including salaries, payroll, settings and users
# hr     : all attendance work (punch fixes, leaves, holidays, shifts, employees) but no money anywhere
# viewer : read-only attendance, no money
ROLES = {"admin": "Admin - everything", "hr": "HR - attendance, no salaries", "viewer": "Viewer - read only, no salaries"}
PAY_ROLES = {"admin"}
EDIT_ROLES = {"admin", "hr"}
# Employee fields only someone who may see pay can read or change.
PAY_FIELDS = ["category", "salary_type", "salary_rate", "ot_enabled", "ot_multiplier", "pf_enabled", "esi_enabled", "disabled_person",
              "bank_name", "bank_account", "ifsc", "uan", "esi_no", "notes", "pay_mode", "bank_value",
              "comp_hra", "comp_conveyance", "comp_other"]


def _role():
    return g.user["role"] if g.get("user") else None


def is_admin():
    return _role() == "admin"


def can_pay():
    return _role() in PAY_ROLES


def can_edit():
    return _role() in EDIT_ROLES


def require_admin():
    if not is_admin():
        abort(403, "Admin access required")


def require_pay():
    if not can_pay():
        abort(403, "Salary information is restricted to admin users")


def require_edit():
    if not can_edit():
        abort(403, "Your account is read-only")


def _guard(check):
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            check()
            return fn(*a, **kw)
        return wrapper
    return deco


admin_required = _guard(require_admin)
pay_required = _guard(require_pay)
edit_required = _guard(require_edit)


def audit(action, detail=""):
    db.audit(g.conn, g.user["username"] if g.user else "-", action, detail)


def cur_month():
    m = request.args.get("month") or dt.date.today().strftime("%Y-%m")
    try:
        dt.datetime.strptime(m, "%Y-%m")
    except ValueError:
        abort(400, "Bad month")
    return m


def month_nav(month):
    d = dt.datetime.strptime(month, "%Y-%m").date()
    prev = (d - dt.timedelta(days=1)).strftime("%Y-%m")
    nxt = (d + dt.timedelta(days=32)).strftime("%Y-%m")
    return prev, nxt


def ensure_unlocked(date_or_month):
    if payroll.is_locked(g.conn, date_or_month):
        abort(409, f"Payroll for {date_or_month[:7]} is finalized; reopen it before changing attendance.")


@app.route("/healthz")
def healthz():
    """Container health check: the database answers."""
    g.conn.execute("SELECT 1").fetchone()
    return {"ok": True}


def _shopfloor_token_ok():
    token = (g.settings.get("shopfloor_token") or "").strip()
    given = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    return bool(token) and secrets.compare_digest(given, token)


@app.route("/api/shopfloor/people")
def shopfloor_people():
    """Read-only list of active employees with the day's attendance, for ToolTrack (shop-floor tracking).
    Needs 'Authorization: Bearer <token>' with the token made on the Settings page. No pay data is sent."""
    if not _shopfloor_token_ok():
        return {"error": "Not allowed"}, 403
    try:
        day = dt.date.fromisoformat(request.args.get("date") or dt.date.today().isoformat())
    except ValueError:
        return {"error": "Bad date"}, 400
    return _shopfloor_list(day)


SHOPFLOOR_SYNC_GAP = 60     # seconds: ToolTrack can't make payroll read the attendance machines more often than this


@app.route("/api/shopfloor/sync", methods=["POST"])
def shopfloor_sync():
    """ToolTrack's 'Fetch latest': read the attendance machines now (same sync as Devices > Sync), then return
    today's list. Same token as /api/shopfloor/people; at most once a minute."""
    if not _shopfloor_token_ok():
        return {"error": "Not allowed"}, 403
    last = g.conn.execute("SELECT MAX(last_sync) FROM devices WHERE active = 1").fetchone()[0]
    recent = False
    if last:
        try:
            recent = (dt.datetime.now() - dt.datetime.strptime(last, "%Y-%m-%d %H:%M:%S")).total_seconds() < SHOPFLOOR_SYNC_GAP
        except ValueError:
            pass
    g.conn.commit()  # release locks before the sync opens its own connection
    if recent:
        results = [{"ok": True, "message": f"Machines were read at {last[11:16]}, less than a minute ago"}]
    else:
        try:
            results = device.sync_all("toolTrack")
        except Exception as e:
            results = [{"ok": False, "error": f"Sync failed: {e}"}]
        if not results:
            results = [{"ok": False, "error": "No attendance machine is set up in payroll"}]
    out = _shopfloor_list(dt.date.today())
    out["machines"] = [{"ok": bool(r.get("ok")), "message": r.get("message") or r.get("error") or ""} for r in results]
    return out


def _shopfloor_list(day):
    # everyone still working here, plus anyone who worked last month or this month (even if marked inactive since),
    # so ToolTrack can still plan and look back on their work
    since = (day.replace(day=1) - dt.timedelta(days=1)).replace(day=1).isoformat()
    emps = [dict(e) for e in g.conn.execute(
        "SELECT * FROM employees WHERE active = 1 OR exit_date >= ? OR device_user_id IN "
        "(SELECT DISTINCT device_user_id FROM punches WHERE ts >= ? AND deleted = 0) ORDER BY " + emp_order_sql(),
        (since, since))]
    today = dt.date.today()
    data = engine.employee_days(g.conn, emps, day - dt.timedelta(days=1), day, g.settings, today=today)
    now = dt.datetime.now()
    out = []
    for e in emps:
        prev, r = data[e["id"]]["days"]
        group = presence_group(r)[1]
        punches = r.get("punches") or []
        # today only: an odd number of punches = inside now; an even number = punched out (gone out / left for the day).
        # A night shift that started yesterday and isn't punched out yet still counts as inside.
        in_now = None
        if day == today:
            pp = prev.get("punches") or []
            in_now = (len(punches) % 2 == 1) if punches else bool(
                len(pp) % 2 == 1 and (now - pp[-1]).total_seconds() < 16 * 3600)
        out.append({
            "id": e["id"], "code": e["emp_code"] or e["device_user_id"], "name": e["name"],
            "department": e["department"] or "", "designation": e["designation"] or "", "category": e["category"] or "",
            "active": bool(e["active"]), "exit_date": e["exit_date"] or None,
            "shift": r["shift"].get("name", ""), "status": r["status"] or "", "presence": group,
            "present": group in ("Present", "Missing punch"),
            "in": r["in"].strftime("%H:%M") if r.get("in") else None,
            "out": r["out"].strftime("%H:%M") if r.get("out") else None,
            "in_now": in_now,
            "last_punch": punches[-1].strftime("%H:%M") if punches else None,
        })
    return {"date": day.isoformat(), "since": since, "people": out}


@app.route("/setup", methods=["GET", "POST"])
def setup():
    if g.conn.execute("SELECT 1 FROM app_users").fetchone():
        return redirect(url_for("login"))
    if request.method == "POST":
        u, p = request.form["username"].strip(), request.form["password"]
        if len(u) < 3 or len(p) < 6:
            flash("Username min 3 chars, password min 6 chars", "error")
        else:
            g.conn.execute("INSERT INTO app_users(username, password_hash, role) VALUES (?,?, 'admin')",
                           (u, generate_password_hash(p)))
            flash("Admin account created. Please sign in.", "ok")
            return redirect(url_for("login"))
    return render_template("login.html", setup=True)


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        u = g.conn.execute("SELECT * FROM app_users WHERE username = ?", (request.form["username"].strip(),)).fetchone()
        if u and check_password_hash(u["password_hash"], request.form["password"]):
            session.clear()
            session["uid"] = u["id"]
            session["csrf"] = secrets.token_hex(16)
            db.audit(g.conn, u["username"], "login")
            nxt = request.args.get("next") or ""
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("dashboard"))
        flash("Invalid username or password", "error")
    return render_template("login.html", setup=False)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ------------------------------------------------------------------ dashboard

PRESENCE_GROUPS = [(0, "Present"), (1, "Missing punch"), (2, "Absent / not in yet"), (3, "Off / holiday / leave")]


def presence_group(r):
    """(order, label) for the Today screen's 'Present first' sort."""
    if r["status"] == "MP":
        return PRESENCE_GROUPS[1]
    if r["punches"] or r["status"] in ("P", "HD", "WOP", "HP"):
        return PRESENCE_GROUPS[0]
    if r["status"] in ("WO", "H", "L", "LWP"):
        return PRESENCE_GROUPS[3]
    return PRESENCE_GROUPS[2]


@app.route("/")
def dashboard():
    today = dt.date.today()
    day = request.args.get("date")
    day = dt.date.fromisoformat(day) if day else today
    emps = [dict(e) for e in g.conn.execute("SELECT * FROM employees WHERE active = 1 ORDER BY " + emp_order_sql())]
    data = engine.employee_days(g.conn, emps, day, day, g.settings)
    rows = []
    stats = {"total": len(emps), "present": 0, "absent": 0, "late": 0, "missing": 0, "off": 0}
    for e in emps:
        r = data[e["id"]]["days"][0]
        rows.append((e, r))
        if r["punches"] or r["status"] in ("P", "HD"):
            stats["present"] += 1
        elif r["status"] in ("WO", "H", "L"):
            stats["off"] += 1
        else:
            stats["absent"] += 1
        if r["late_min"] or (r["in"] and len(r["punches"]) == 1 and
                             (r["in"] - engine.shift_bounds(day, r["shift"])[0]).total_seconds() / 60
                             > int(r["shift"]["grace_in_min"] or 0)):
            stats["late"] += 1
        if r["status"] == "MP":
            stats["missing"] += 1
    # "Present first": group by attendance, keeping the ID / name order inside each group
    want = request.args.get("order")
    if want in ("status", "list"):
        session["today_order"] = want
    today_order = session.get("today_order", "list")
    groups = [presence_group(r) for _, r in rows]
    if today_order == "status":
        order = sorted(range(len(rows)), key=lambda i: groups[i][0])
        rows, groups = [rows[i] for i in order], [groups[i] for i in order]
    group_counts = {}
    for gk in groups:
        group_counts[gk] = group_counts.get(gk, 0) + 1
    devices = g.conn.execute("SELECT * FROM devices").fetchall()
    last_punch = g.conn.execute("SELECT MAX(ts) FROM punches").fetchone()[0]
    total_punches = g.conn.execute("SELECT COUNT(*) FROM punches").fetchone()[0]
    holiday = g.conn.execute("SELECT * FROM holidays WHERE hdate = ?", (day.isoformat(),)).fetchone()
    presence = g.conn.execute("SELECT * FROM presence_days WHERE pdate = ?", (day.isoformat(),)).fetchone()
    return render_template("dashboard.html", rows=rows, stats=stats, day=day, today=today, devices=devices, holiday=holiday,
                           presence=presence,
                           today_order=today_order, groups=groups, group_counts=group_counts,
                           edited=edited_set(day, day),
                           last_punch=last_punch, total_punches=total_punches,
                           prev=(day - dt.timedelta(days=1)).isoformat(), nxt=(day + dt.timedelta(days=1)).isoformat())


# ------------------------------------------------------------------ devices

@app.route("/devices", methods=["GET", "POST"])
def devices():
    if request.method == "POST":
        require_admin()
        f = request.form
        if f.get("id"):
            g.conn.execute("UPDATE devices SET name=?, ip=?, port=?, password=?, active=? WHERE id=?",
                           (f["name"], f["ip"].strip(), int(f["port"] or 4370), int(f["password"] or 0),
                            1 if f.get("active") else 0, int(f["id"])))
        else:
            g.conn.execute("INSERT INTO devices(name, ip, port, password) VALUES (?,?,?,?)",
                           (f["name"], f["ip"].strip(), int(f["port"] or 4370), int(f["password"] or 0)))
        audit("device_save", dict(f))
        flash("Device saved", "ok")
        return redirect(url_for("devices"))
    return render_template("devices.html", devices=g.conn.execute("SELECT * FROM devices").fetchall())


@app.route("/devices/<int:did>/<action>", methods=["POST"])
@edit_required
def device_action(did, action):
    dev = g.conn.execute("SELECT * FROM devices WHERE id = ?", (did,)).fetchone() or abort(404)
    g.conn.commit()  # release locks before the long sync opens its own connection
    try:
        if action in ("settime", "delete"):
            require_admin()
        if action == "test":
            info = device.test_connection(dev)
            flash(f"Connected: serial {info['serial']}, firmware {info['firmware']}, {info['users']} users, device time {info['device_time']}", "ok")
        elif action == "sync":
            res = device.sync_device(did, g.user["username"])
            flash(res.get("message") or res.get("error"), "ok" if res["ok"] else "error")
        elif action == "settime":
            device.set_device_time(dev)
            audit("device_set_time", dev["ip"])
            flash("Device clock set to this computer's time", "ok")
        elif action == "delete":
            g.conn.execute("DELETE FROM devices WHERE id = ?", (did,))
            flash("Device removed (its punches are kept)", "ok")
        else:
            abort(404)
    except Exception as e:
        flash(f"Device error: {e}", "error")
    return redirect(request.form.get("back") or url_for("devices"))


# ------------------------------------------------------------------ employees

EMP_FIELDS = ["device_user_id", "emp_code", "name", "department", "designation", "phone", "join_date", "exit_date",
              "shift_id", "category", "salary_type", "salary_rate", "ot_multiplier", "bank_name", "bank_account", "ifsc", "uan",
              "esi_no", "notes", "pay_mode", "bank_value", "comp_hra", "comp_conveyance", "comp_other"]
EMP_FLAGS = ["active", "ot_enabled", "pf_enabled", "esi_enabled", "paid_break", "disabled_person", "multi_punch"]


@app.route("/employees")
def employees():
    show = request.args.get("show", "active")
    q = "SELECT e.*, s.name AS shift_name FROM employees e LEFT JOIN shifts s ON s.id = e.shift_id"
    if show == "active":
        q += " WHERE e.active = 1"
    elif show == "inactive":
        q += " WHERE e.active = 0"
    rows = g.conn.execute(q + " ORDER BY " + emp_order_sql("e")).fetchall()
    last = {r["device_user_id"]: r["m"] for r in g.conn.execute("SELECT device_user_id, MAX(ts) m FROM punches GROUP BY device_user_id")}
    return render_template("employees.html", rows=rows, show=show, last=last, shifts=g.conn.execute("SELECT * FROM shifts").fetchall())


@app.route("/employees/<int:eid>/quick", methods=["POST"])
@edit_required
def employee_quick(eid):
    """Inline edit from the employees list: the handful of fields people change often."""
    emp = g.conn.execute("SELECT * FROM employees WHERE id = ?", (eid,)).fetchone() or abort(404)
    f = request.form
    name = f.get("name", "").strip() or emp["name"]
    if can_pay():
        stype = f.get("salary_type") if f.get("salary_type") in ("monthly", "daily", "hourly") else emp["salary_type"]
        try:
            rate = float(f.get("salary_rate") or 0)
            mult = float(f.get("ot_multiplier") or 1)
        except ValueError:
            flash("Rate and OT multiplier must be numbers", "error")
            return redirect(request.referrer or url_for("employees"))
        ot_on = 1 if f.get("ot_enabled") else 0
        category = f.get("category") if f.get("category") in ("worker", "staff") else (emp["category"] or "worker")
    else:  # HR / viewer: pay fields are neither shown nor changeable
        stype, rate, mult, ot_on = emp["salary_type"], emp["salary_rate"], emp["ot_multiplier"], emp["ot_enabled"]
        category = emp["category"] or "worker"
    vals = (name, f.get("department", "").strip(), f.get("designation", "").strip(), int(f.get("shift_id") or 0) or None,
            stype, rate, ot_on, mult, 1 if f.get("active") else 0, 1 if f.get("paid_break") else 0, category,
            1 if f.get("multi_punch") else 0, eid)
    g.conn.execute("""UPDATE employees SET name=?, department=?, designation=?, shift_id=?, salary_type=?, salary_rate=?,
                      ot_enabled=?, ot_multiplier=?, active=?, paid_break=?, category=?, multi_punch=? WHERE id=?""", vals)
    detail = {"id": eid, "name": name, "dept": vals[1], "shift": vals[3], "active": vals[8], "paid_break": vals[9],
              "multi_punch": vals[11]}
    if can_pay():
        detail.update(type=stype, rate=rate, ot=ot_on, mult=mult, category=category)
    audit("employee_quick_edit", detail)
    flash(f"Saved {name}", "ok")
    back = f.get("back", "")
    return redirect((back if back.startswith("/") and not back.startswith("//") else url_for("employees")) + f"#emp-{eid}")


@app.route("/employees/<int:eid>", methods=["GET", "POST"])
@app.route("/employees/new", methods=["GET", "POST"], defaults={"eid": None})
def employee_edit(eid):
    emp = None
    if eid:
        emp = g.conn.execute("SELECT * FROM employees WHERE id = ?", (eid,)).fetchone() or abort(404)
    if request.method == "POST":
        require_edit()
        f = request.form
        vals = {k: (f.get(k, "").strip() or None) for k in EMP_FIELDS}
        if not vals["name"] or not vals["device_user_id"]:
            flash("Name and Device User ID are required", "error")
            return redirect(request.url)
        vals["salary_rate"] = float(vals["salary_rate"] or 0)
        vals["ot_multiplier"] = float(vals["ot_multiplier"] or 1)
        vals["salary_type"] = vals["salary_type"] if vals["salary_type"] in ("monthly", "daily", "hourly") else "monthly"
        vals["category"] = vals["category"] if vals["category"] in ("worker", "staff") else "worker"
        vals["pay_mode"] = vals["pay_mode"] if vals["pay_mode"] in payroll.PAY_MODES else "bank"
        vals["bank_value"] = max(0.0, float(vals["bank_value"] or 0))
        for k in ("comp_hra", "comp_conveyance", "comp_other"):
            vals[k] = max(0.0, float(vals[k] or 0))
        if can_pay() and vals["comp_hra"] + vals["comp_conveyance"] + vals["comp_other"] > vals["salary_rate"] + 0.005:
            flash("HRA + conveyance + other allowance cannot be more than the salary rate", "error")
            return redirect(request.url)
        vals["shift_id"] = int(vals["shift_id"]) if vals["shift_id"] else None
        for k in EMP_FLAGS:
            vals[k] = 1 if f.get(k) else 0
        vals["weekly_off"] = ",".join(f.getlist("weekly_off"))
        wh = (f.get("work_hours") or "").strip()
        if wh:
            try:
                hrs = float(wh)
            except ValueError:
                hrs = -1
            if not 1 <= hrs <= 16:
                flash("Working hours a day must be between 1 and 16 (blank = the shift's hours)", "error")
                return redirect(request.url)
            vals["work_min"] = int(round(hrs * 60))
        else:
            vals["work_min"] = None
        for k in ("department", "designation", "phone", "bank_name", "bank_account", "ifsc", "uan", "esi_no", "notes"):
            vals[k] = vals[k] or ""
        if not can_pay():
            for k in PAY_FIELDS:  # HR cannot see or change pay; existing values stay, new hires get defaults
                vals.pop(k, None)
        cols = list(vals)
        try:
            if eid:
                g.conn.execute(f"UPDATE employees SET {', '.join(c + '=?' for c in cols)} WHERE id = ?", [vals[c] for c in cols] + [eid])
            else:
                cur = g.conn.execute(f"INSERT INTO employees({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", [vals[c] for c in cols])
                eid = cur.lastrowid
        except Exception as e:
            flash(f"Could not save: {e}", "error")
            return redirect(request.url)
        detail = {"id": eid, "name": vals["name"]}
        if can_pay():
            detail.update(rate=vals["salary_rate"], type=vals["salary_type"])
        audit("employee_save", detail)
        flash("Employee saved", "ok")
        return redirect(url_for("employees"))
    shifts = g.conn.execute("SELECT * FROM shifts").fetchall()
    month = request.args.get("month") or dt.date.today().strftime("%Y-%m")
    return render_template("employee_edit.html", emp=emp, shifts=shifts, month=month,
                           history=shift_history(eid, month) if eid else [])


def shift_history(eid, month=None):
    """Shift changes of an employee; with a month, only those touching that month, effective dates clipped to it."""
    rows = [dict(r) for r in g.conn.execute("""SELECT a.*, s.name AS shift_name, s.start_time, s.end_time FROM employee_shifts a
                             JOIN shifts s ON s.id = a.shift_id WHERE a.employee_id = ? ORDER BY a.from_date DESC, a.id DESC""",
                          (eid,))]
    rows = shift_effective(rows)
    if not month:
        return rows
    m0, m1 = (x.isoformat() for x in engine.month_range(month))
    out = []
    for r in rows:
        if r["from_date"] > m1 or (r["to_date"] and r["to_date"] < m0):
            continue
        r["in_effect"] = [(max(a, m0), min(b or m1, m1)) for a, b in r["in_effect"] if a <= m1 and (b is None or b >= m0)]
        out.append(r)
    return out


def shift_effective(rows):
    """Where dates overlap the newest entry wins: work out, for each entry, the date ranges where it still applies.
    Adds row['in_effect'] = [(from, to|None), ...] and row['replaced_by'] = newer entries that hide part of it."""
    def d(s):
        return dt.date.fromisoformat(s)
    newest_first = sorted(rows, key=lambda r: r["id"], reverse=True)
    for r in rows:
        a = d(r["from_date"])
        b = d(r["to_date"]) if r["to_date"] else None
        newer = [n for n in newest_first if n["id"] > r["id"]]
        pieces, hidden_by = [(a, b)], []
        for n in newer:
            na, nb = d(n["from_date"]), (d(n["to_date"]) if n["to_date"] else None)
            out = []
            for pa, pb in pieces:
                if (nb is not None and nb < pa) or (pb is not None and na > pb):
                    out.append((pa, pb)); continue           # no overlap
                if n not in hidden_by:
                    hidden_by.append(n)
                if na > pa:
                    out.append((pa, na - dt.timedelta(days=1)))
                if nb is not None and (pb is None or nb < pb):
                    out.append((nb + dt.timedelta(days=1), pb))
            pieces = out
        r["in_effect"] = [(pa.isoformat(), pb.isoformat() if pb else None) for pa, pb in sorted(pieces)]
        r["replaced_by"] = hidden_by
    return rows


def _ensure_range_unlocked(from_date, to_date):
    a = dt.date.fromisoformat(from_date)
    b = dt.date.fromisoformat(to_date) if to_date else dt.date.today()
    for r in g.conn.execute("SELECT month FROM payroll_runs WHERE status = 'final'"):
        if a.strftime("%Y-%m") <= r["month"] <= b.strftime("%Y-%m"):
            abort(409, f"Payroll for {r['month']} is finalized; reopen it before changing that month.")


def shift_codes(shifts):
    """Short code per shift for the roster grid: G, N ... (two letters when first letters clash)."""
    codes, used = {}, set()
    for s in shifts:
        c = (s["name"] or "?")[:1].upper()
        if c in used or c == "W":
            c = (s["name"] or "??")[:2].upper()
        used.add(c)
        codes[s["id"]] = c
    return codes


@app.route("/roster", methods=["GET", "POST"])
def roster():
    """Month grid: plan each employee's shift and weekly off day by day (wins over shift changes and fixed weekly offs)."""
    month = cur_month()
    m_start, m_end = engine.month_range(month)
    shifts = [dict(r) for r in g.conn.execute("SELECT * FROM shifts ORDER BY id")]
    shift_ids = {s["id"] for s in shifts}
    if request.method == "POST":
        require_edit()
        ensure_unlocked(month)
        f = request.form
        now, user = dt.datetime.now().strftime(TS_FMT), g.user["username"]

        def put(eid, day, val):
            ds = day.isoformat()
            if val == "def":
                return g.conn.execute("DELETE FROM roster WHERE employee_id=? AND work_date=?", (eid, ds)).rowcount
            if val == "WO":
                sid, off = None, 1
            elif val.startswith("s") and val[1:].isdigit() and int(val[1:]) in shift_ids:
                sid, off = int(val[1:]), 0
            else:
                return 0
            g.conn.execute("""INSERT INTO roster(employee_id, work_date, shift_id, off, created_by, created_at) VALUES (?,?,?,?,?,?)
                              ON CONFLICT(employee_id, work_date) DO UPDATE SET shift_id=excluded.shift_id, off=excluded.off,
                              created_by=excluded.created_by, created_at=excluded.created_at""", (eid, ds, sid, off, user, now))
            return 1

        n = 0
        if f.get("action") == "bulk":
            ids = [int(x) for x in f.getlist("sel")]
            val = f.get("value", "")
            wds = {int(x) for x in f.getlist("wd")}
            try:
                a = dt.date.fromisoformat(f.get("from") or m_start.isoformat())
                b = dt.date.fromisoformat(f.get("to") or m_end.isoformat())
            except ValueError:
                abort(400)
            a, b = max(a, m_start), min(b, m_end)
            if not ids:
                flash("Tick the employees first", "error")
                return redirect(url_for("roster", month=month))
            for eid in ids:
                d = a
                while d <= b:
                    if not wds or d.weekday() in wds:
                        n += put(eid, d, val)
                    d += dt.timedelta(days=1)
            audit("roster_bulk", {"month": month, "emps": ids, "value": val, "from": a.isoformat(), "to": b.isoformat(),
                                  "weekdays": sorted(wds)})
        else:
            for k, val in f.items():
                parts = k.split("_")
                if len(parts) == 3 and parts[0] == "c" and parts[1].isdigit() and parts[2].isdigit():
                    day = int(parts[2])
                    if 1 <= day <= m_end.day:
                        n += put(int(parts[1]), m_start.replace(day=day), val)
            audit("roster_cells", {"month": month, "cells": n})
        flash(f"Roster saved ({n} day(s) changed). Attendance re-calculated with the new plan.", "ok")
        return redirect(url_for("roster", month=month, **({"sort": request.args["sort"]} if request.args.get("sort") else {})))
    emps = [dict(r) for r in g.conn.execute("SELECT * FROM employees WHERE active = 1 ORDER BY " + emp_order_sql())]
    codes = shift_codes(shifts)
    by_id = {s["id"]: s for s in shifts}
    ctx = engine.load_context(g.conn, m_start, m_end)
    days = [m_start + dt.timedelta(days=i) for i in range((m_end - m_start).days + 1)]
    grid = []
    for e in emps:
        base = by_id.get(e["shift_id"]) or shifts[0]
        plain = engine.make_shift_on(ctx["assignments"].get(e["id"], []), base, by_id)   # without the roster
        offs_on = engine.make_offs_on(ctx["wo_changes"].get(e["id"], []), e["weekly_off"])
        ro = ctx["roster"].get(e["id"], {})
        cells = []
        for d in days:
            dflt = "WO" if d.weekday() in offs_on(d) else codes[plain(d)["id"]]
            r = ro.get(d.isoformat())
            if r is None:
                cur = "def"
            elif r["off"] == 1:
                cur = "WO"
            elif r["shift_id"]:
                cur = f"s{r['shift_id']}"
            else:
                cur = "def"
            cells.append({"day": d.day, "default": dflt, "cur": cur})
        grid.append({"emp": e, "cells": cells, "n_set": len(ro)})
    prev, nxt = month_nav(month)
    return render_template("roster.html", month=month, days=days, grid=grid, shifts=shifts, codes=codes, prev=prev, nxt=nxt,
                           locked=payroll.run_status(g.conn, month) == "final", holidays=ctx["holidays"])


def wo_text(code):
    days = sorted(engine.parse_offs(code))
    return ", ".join(app.jinja_env.globals["WEEKDAYS"][d] for d in days) if days else "no weekly off"


def wo_history(eid, month):
    """Weekly-off changes touching the month, with the dates each one still applies on (newest wins), clipped to it."""
    try:
        rows = [dict(r) for r in g.conn.execute("SELECT * FROM weekly_off_changes WHERE employee_id = ? ORDER BY from_date DESC, id DESC", (eid,))]
    except Exception:   # older database without the table
        return []
    rows = shift_effective(rows)
    m0, m1 = (x.isoformat() for x in engine.month_range(month))
    out = []
    for r in rows:
        if r["from_date"] > m1 or (r["to_date"] and r["to_date"] < m0):
            continue
        r["in_effect"] = [(max(a, m0), min(b or m1, m1)) for a, b in r["in_effect"] if a <= m1 and (b is None or b >= m0)]
        r["days_text"] = wo_text(r["weekly_off"])
        out.append(r)
    return out


def _back(eid, month):
    back = request.form.get("back", "")
    return back if back.startswith("/") and not back.startswith("//") else url_for("att_employee", eid=eid, month=month)


@app.route("/employees/<int:eid>/weekly_off", methods=["POST"])
@edit_required
def employee_weekly_off(eid):
    """Weekly off days from a date (optionally to a date) - for a roster that changes part-way.
    The employee profile's weekly off applies wherever no change covers the date; the newest change wins on overlap."""
    emp = g.conn.execute("SELECT * FROM employees WHERE id = ?", (eid,)).fetchone() or abort(404)
    f = request.form
    month = f.get("month") or cur_month()
    if f.get("delete"):
        row = g.conn.execute("SELECT * FROM weekly_off_changes WHERE id=? AND employee_id=?", (int(f["delete"]), eid)).fetchone() or abort(404)
        _ensure_range_unlocked(row["from_date"], row["to_date"])
        g.conn.execute("DELETE FROM weekly_off_changes WHERE id = ?", (row["id"],))
        audit("weekly_off_delete", {"emp": eid, "from": row["from_date"], "to": row["to_date"], "weekly_off": row["weekly_off"]})
        flash("Weekly off change removed; attendance recalculated", "ok")
        return redirect(_back(eid, month))
    try:
        frm = dt.date.fromisoformat(f["from_date"]).isoformat()
        to = dt.date.fromisoformat(f["to_date"]).isoformat() if (f.get("to_date") or "").strip() else None
    except (KeyError, ValueError):
        flash("Not saved: pick a valid From date", "error")
        return redirect(_back(eid, month))
    if to and to < frm:
        flash("Not saved: To date is before From date", "error")
        return redirect(_back(eid, month))
    days = sorted({int(x) for x in f.getlist("wd") if x.isdigit() and 0 <= int(x) <= 6})
    code = ",".join(str(d) for d in days)
    _ensure_range_unlocked(frm, to)
    g.conn.execute("""INSERT INTO weekly_off_changes(employee_id, from_date, to_date, weekly_off, reason, created_by, created_at)
                      VALUES (?,?,?,?,?,?,?)""", (eid, frm, to, code, (f.get("reason") or "").strip(), g.user["username"],
                                                   dt.datetime.now().strftime(TS_FMT)))
    audit("weekly_off_change", {"emp": eid, "from": frm, "to": to, "weekly_off": code})
    flash(f"Weekly off for {emp['name']}: {wo_text(code)} from {frm}" + (f" to {to}" if to else " onwards")
          + ". Attendance recalculated.", "ok")
    return redirect(_back(eid, month))


@app.route("/attendance/employee/<int:eid>/day_type", methods=["POST"])
@edit_required
def day_type(eid):
    """One day as weekly off or as a working day (a roster entry, so the Roster page shows it too)."""
    emp = g.conn.execute("SELECT * FROM employees WHERE id = ?", (eid,)).fetchone() or abort(404)
    f = request.form
    try:
        day = dt.date.fromisoformat(f["date"])
    except (KeyError, ValueError):
        abort(400)
    ds = day.isoformat()
    ensure_unlocked(ds)
    val = f.get("value")
    if val not in ("off", "work", "default"):
        abort(400)
    row = g.conn.execute("SELECT * FROM roster WHERE employee_id=? AND work_date=?", (eid, ds)).fetchone()
    if val == "default":
        if row and row["shift_id"]:
            g.conn.execute("UPDATE roster SET off = NULL WHERE id = ?", (row["id"],))
        elif row:
            g.conn.execute("DELETE FROM roster WHERE id = ?", (row["id"],))
        msg = "back to the planned weekly off"
    else:
        off = 1 if val == "off" else 0
        g.conn.execute("""INSERT INTO roster(employee_id, work_date, shift_id, off, created_by, created_at) VALUES (?,?,?,?,?,?)
                          ON CONFLICT(employee_id, work_date) DO UPDATE SET off=excluded.off,
                          created_by=excluded.created_by, created_at=excluded.created_at""",
                       (eid, ds, row["shift_id"] if row else None, off, g.user["username"], dt.datetime.now().strftime(TS_FMT)))
        msg = "weekly off" if off else "working day"
    audit("day_type", {"emp": eid, "date": ds, "value": val})
    flash(f"{emp['name']} {day.strftime('%d %b')}: {msg}", "ok")
    return redirect(_back(eid, ds[:7]))


@app.route("/employees/<int:eid>/shifts", methods=["POST"])
@edit_required
def employee_shifts(eid):
    """Dated shift roster. Several changes per month are allowed; on overlap the newest entry wins."""
    emp = g.conn.execute("SELECT * FROM employees WHERE id = ?", (eid,)).fetchone() or abort(404)
    f = request.form
    if f.get("delete"):
        row = g.conn.execute("SELECT * FROM employee_shifts WHERE id=? AND employee_id=?", (int(f["delete"]), eid)).fetchone() or abort(404)
        _ensure_range_unlocked(row["from_date"], row["to_date"])
        g.conn.execute("DELETE FROM employee_shifts WHERE id = ?", (row["id"],))
        audit("shift_assign_delete", {"emp": eid, "from": row["from_date"], "to": row["to_date"], "shift": row["shift_id"]})
        flash("Shift change removed; attendance recalculated", "ok")
    else:
        frm, to = f["from_date"], f.get("to_date") or None
        old = None
        if f.get("update"):
            old = g.conn.execute("SELECT * FROM employee_shifts WHERE id=? AND employee_id=?", (int(f["update"]), eid)).fetchone() or abort(404)
            _ensure_range_unlocked(old["from_date"], old["to_date"])
        try:
            m_start, m_end = engine.month_range(frm[:7])
        except ValueError:
            abort(400)
        if to and to < frm:
            flash("'To' date must be on or after 'From' date", "error")
            return redirect(f.get("back") or url_for("att_employee", eid=eid))
        # Shift changes are kept month by month: an open or longer range stops at the end of the From month.
        clipped = not to or to > m_end.isoformat()
        to = min(to, m_end.isoformat()) if to else m_end.isoformat()
        _ensure_range_unlocked(frm, to)
        shift = g.conn.execute("SELECT * FROM shifts WHERE id = ?", (int(f["shift_id"]),)).fetchone() or abort(400)
        if old:   # edit in place: keeps the entry's id, so its place in the "newest wins" order is unchanged
            g.conn.execute("""UPDATE employee_shifts SET shift_id=?, from_date=?, to_date=?, reason=?, created_by=?, created_at=?
                              WHERE id=?""", (shift["id"], frm, to, f.get("reason", ""), g.user["username"],
                                               dt.datetime.now().strftime(TS_FMT), old["id"]))
            audit("shift_assign_edit", {"emp": eid, "name": emp["name"], "id": old["id"],
                                        "before": {"shift": old["shift_id"], "from": old["from_date"], "to": old["to_date"]},
                                        "after": {"shift": shift["id"], "from": frm, "to": to}, "reason": f.get("reason")})
            flash(f"{emp['name']}: shift entry changed to {shift['name']} {frm} to {to}. Punches re-paired."
                  + (" (To date cut to the end of the From month.)" if clipped else ""), "ok")
            return redirect(f.get("back") or url_for("att_employee", eid=eid))
        g.conn.execute("INSERT INTO employee_shifts(employee_id, shift_id, from_date, to_date, reason, created_by, created_at) VALUES (?,?,?,?,?,?,?)",
                       (eid, shift["id"], frm, to, f.get("reason", ""), g.user["username"], dt.datetime.now().strftime(TS_FMT)))
        audit("shift_assign", {"emp": eid, "name": emp["name"], "shift": shift["name"], "from": frm, "to": to, "reason": f.get("reason")})
        flash(f"{emp['name']}: {shift['name']} shift {frm} to {to}. Punches re-paired."
              + (" (Shift changes are kept month by month - set next month on its own page.)" if clipped else ""), "ok")
    return redirect(f.get("back") or url_for("att_employee", eid=eid))


@app.route("/employees/<int:eid>/salary", methods=["POST"])
@pay_required
def employee_salary(eid):
    """Edit an employee's salary settings from the attendance page (applies to every month not yet finalized)."""
    emp = g.conn.execute("SELECT * FROM employees WHERE id = ?", (eid,)).fetchone() or abort(404)
    f = request.form
    try:
        rate = float(f.get("salary_rate") or 0)
        mult = float(f.get("ot_multiplier") or 1)
        if rate < 0 or mult < 0:
            raise ValueError
    except ValueError:
        flash("Rate and OT multiplier must be positive numbers", "error")
        return redirect(f.get("back") or url_for("att_employee", eid=eid))
    vals = {"category": f.get("category") if f.get("category") in ("worker", "staff") else "worker",
            "salary_type": f.get("salary_type") if f.get("salary_type") in ("monthly", "daily", "hourly") else "monthly",
            "salary_rate": rate, "ot_enabled": 1 if f.get("ot_enabled") else 0, "ot_multiplier": mult,
            "pf_enabled": 1 if f.get("pf_enabled") else 0, "esi_enabled": 1 if f.get("esi_enabled") else 0,
            "pay_mode": f.get("pay_mode") if f.get("pay_mode") in payroll.PAY_MODES else (emp["pay_mode"] or "bank"),
            "bank_value": max(0.0, float(f.get("bank_value") or 0))}
    if g.settings.get("salary_components") == "1":
        for k in ("comp_hra", "comp_conveyance", "comp_other"):
            vals[k] = max(0.0, float(f.get(k) or 0))
        if vals["comp_hra"] + vals["comp_conveyance"] + vals["comp_other"] > rate + 0.005:
            flash("HRA + conveyance + other allowance cannot be more than the salary rate", "error")
            return redirect(f.get("back") or url_for("att_employee", eid=eid))
    before = {k: emp[k] for k in vals}
    g.conn.execute(f"UPDATE employees SET {', '.join(k + '=?' for k in vals)} WHERE id=?", list(vals.values()) + [eid])
    audit("employee_salary_edit", {"id": eid, "name": emp["name"], "from": before, "to": vals})
    flash(f"Salary settings for {emp['name']} saved; unfinalized months recalculated", "ok")
    back = f.get("back", "")
    return redirect(back if back.startswith("/") and not back.startswith("//") else url_for("att_employee", eid=eid))


@app.route("/employees/<int:eid>/split", methods=["POST"])
@pay_required
def pay_split(eid):
    """Bank amount for one month (rest of net pay in cash); reset = back to the employee default."""
    emp = g.conn.execute("SELECT * FROM employees WHERE id = ?", (eid,)).fetchone() or abort(404)
    f = request.form
    month = f["month"]
    dt.datetime.strptime(month, "%Y-%m")
    ensure_unlocked(month)
    back = f.get("back", "")
    back = back if back.startswith("/") and not back.startswith("//") else url_for("att_employee", eid=eid, month=month)
    if f.get("action") == "reset" or not f.get("bank_amount", "").strip():
        g.conn.execute("DELETE FROM pay_splits WHERE employee_id=? AND month=?", (eid, month))
        flash(f"{emp['name']}: bank / cash back to the default ({payroll.PAY_MODES.get(emp['pay_mode'] or 'bank')})", "ok")
    else:
        try:
            amount = float(f["bank_amount"])
            assert amount >= 0
        except (ValueError, AssertionError):
            flash("Bank amount must be a positive number", "error")
            return redirect(back)
        g.conn.execute("""INSERT INTO pay_splits(employee_id, month, bank_amount, note, created_by, created_at) VALUES (?,?,?,?,?,?)
                          ON CONFLICT(employee_id, month) DO UPDATE SET bank_amount=excluded.bank_amount, note=excluded.note,
                          created_by=excluded.created_by, created_at=excluded.created_at""",
                       (eid, month, amount, f.get("note", ""), g.user["username"], dt.datetime.now().strftime(TS_FMT)))
        flash(f"{emp['name']} {month}: {g.settings.get('currency', '₹')}{amount:,.0f} by bank, the rest in cash", "ok")
    audit("pay_split", {"emp": eid, "month": month, "bank": f.get("bank_amount"), "action": f.get("action")})
    return redirect(back)


def set_advance_recovery(emp, month, amount, note=""):
    """Replace this month's advance recovery for an employee. Returns an error message or None."""
    ensure_unlocked(month)
    led = payroll.advance_ledger(g.conn, month, [emp["id"]]).get(emp["id"])
    if not led or led["outstanding_before"] <= 0:
        return "No advance outstanding for this employee"
    if amount < 0 or amount > led["outstanding_before"] + 0.005:
        return f"Recovery must be between 0 and the outstanding {led['outstanding_before']:,.2f}"
    rows = payroll.compute_month(g.conn, month, employee_ids={emp["id"]})
    if rows:
        pay = rows[0]["pay"]
        # exact pay before any advance recovery, rounded DOWN so net pay can never end up below zero
        net_without = math.floor(pay["gross"] - (pay["total_deductions"] - pay["advance"]) + 1e-9)
        if amount > net_without + 1e-9:
            return f"Recovery {amount:,.2f} is more than this month's pay before recovery ({net_without:,.2f})"
    g.conn.execute("DELETE FROM adjustments WHERE employee_id=? AND month=? AND kind='advance'", (emp["id"], month))
    if amount > 0:
        g.conn.execute("INSERT INTO adjustments(employee_id, month, kind, amount, note) VALUES (?,?, 'advance', ?, ?)",
                       (emp["id"], month, amount, note or "advance recovery"))
    audit("advance_recovery", {"emp": emp["id"], "month": month, "amount": amount, "outstanding_before": led["outstanding_before"]})
    return None


@app.route("/advances", methods=["POST"])
@pay_required
def advances_action():
    f = request.form
    month = f.get("month") or cur_month()
    back = f.get("back", "")
    back = back if back.startswith("/") and not back.startswith("//") else url_for("adjustments", month=month)
    act = f.get("action")
    if act == "give":
        emp = g.conn.execute("SELECT * FROM employees WHERE id=?", (int(f["employee_id"]),)).fetchone() or abort(404)
        try:
            amount = float(f["amount"])
            inst = float(f["installment"]) if f.get("installment", "").strip() else None
            assert amount > 0 and (inst is None or inst > 0)
        except (ValueError, AssertionError):
            flash("Advance and instalment must be positive amounts", "error")
            return redirect(back)
        g.conn.execute("INSERT INTO advances(employee_id, given_date, amount, installment, note, created_by, created_at) VALUES (?,?,?,?,?,?,?)",
                       (emp["id"], f["given_date"], amount, inst, f.get("note", ""), g.user["username"], dt.datetime.now().strftime(TS_FMT)))
        audit("advance_given", {"emp": emp["id"], "date": f["given_date"], "amount": amount, "installment": inst})
        flash(f"Advance of {amount:,.0f} recorded for {emp['name']}", "ok")
    elif act == "delete_advance":
        a = g.conn.execute("SELECT * FROM advances WHERE id=?", (int(f["id"]),)).fetchone() or abort(404)
        g.conn.execute("DELETE FROM advances WHERE id=?", (a["id"],))
        audit("advance_delete", dict(a))
        flash("Advance entry removed", "ok")
    elif act in ("recover", "recover_full", "recover_installment"):
        emp = g.conn.execute("SELECT * FROM employees WHERE id=?", (int(f["employee_id"]),)).fetchone() or abort(404)
        led = payroll.advance_ledger(g.conn, month, [emp["id"]]).get(emp["id"]) or {}
        try:
            amount = (led.get("outstanding_before", 0) if act == "recover_full" else
                      led.get("suggest", 0) if act == "recover_installment" else float(f.get("amount") or 0))
        except ValueError:
            flash("Recovery must be an amount", "error")
            return redirect(back)
        err = set_advance_recovery(emp, month, round(amount, 2), f.get("note", ""))
        flash(err or f"{emp['name']} {month}: advance recovery set to {amount:,.2f}", "error" if err else "ok")
    return redirect(back)


@app.route("/employees/bulk", methods=["GET", "POST"])
@pay_required
def employees_bulk():
    """Quick grid to set salary type/rate/OT/PF/ESI for many employees at once."""
    if request.method == "POST":
        f = request.form
        n = 0
        for eid in f.getlist("id"):
            g.conn.execute("""UPDATE employees SET department=?, salary_type=?, salary_rate=?, ot_enabled=?, ot_multiplier=?,
                              pf_enabled=?, esi_enabled=?, shift_id=?, paid_break=?, category=?, pay_mode=?, bank_value=?,
                              comp_hra=COALESCE(?, comp_hra), comp_conveyance=COALESCE(?, comp_conveyance),
                              comp_other=COALESCE(?, comp_other) WHERE id=?""",
                           (f.get(f"department_{eid}", ""), f.get(f"salary_type_{eid}", "monthly"),
                            float(f.get(f"salary_rate_{eid}") or 0), 1 if f.get(f"ot_enabled_{eid}") else 0,
                            float(f.get(f"ot_multiplier_{eid}") or 1), 1 if f.get(f"pf_enabled_{eid}") else 0,
                            1 if f.get(f"esi_enabled_{eid}") else 0, int(f.get(f"shift_id_{eid}") or 0) or None,
                            1 if f.get(f"paid_break_{eid}") else 0,
                            f.get(f"category_{eid}") if f.get(f"category_{eid}") in ("worker", "staff") else "worker",
                            f.get(f"pay_mode_{eid}") if f.get(f"pay_mode_{eid}") in payroll.PAY_MODES else "bank",
                            max(0.0, float(f.get(f"bank_value_{eid}") or 0)),
                            *[(max(0.0, float(f.get(f"{k}_{eid}") or 0)) if f"{k}_{eid}" in f else None)
                              for k in ("comp_hra", "comp_conveyance", "comp_other")], int(eid)))
            n += 1
        audit("employee_bulk_save", f"{n} employees")
        flash(f"Updated {n} employees", "ok")
        return redirect(url_for("employees_bulk"))
    rows = g.conn.execute("SELECT * FROM employees WHERE active = 1 ORDER BY " + emp_order_sql()).fetchall()
    return render_template("employees_bulk.html", rows=rows, shifts=g.conn.execute("SELECT * FROM shifts").fetchall())


@app.route("/employees/import", methods=["POST"])
@admin_required
def employees_import():
    """CSV import: device_user_id,name,department,designation,salary_type,salary_rate,... (any EMP_FIELDS headers)."""
    file = request.files.get("file")
    if not file:
        abort(400)
    reader = csv.DictReader(io.StringIO(file.read().decode("utf-8-sig")))
    n = 0
    for row in reader:
        uid = (row.get("device_user_id") or "").strip()
        if not uid:
            continue
        vals = {k: row[k].strip() for k in EMP_FIELDS + EMP_FLAGS + ["weekly_off"] if k in row and row[k] is not None and row[k].strip() != ""}
        vals.setdefault("name", f"User {uid}")
        vals["device_user_id"] = uid
        exists = g.conn.execute("SELECT id FROM employees WHERE device_user_id = ?", (uid,)).fetchone()
        if exists:
            sets = [k for k in vals if k != "device_user_id"]
            if sets:
                g.conn.execute(f"UPDATE employees SET {', '.join(k + '=?' for k in sets)} WHERE id=?", [vals[k] for k in sets] + [exists["id"]])
        else:
            g.conn.execute(f"INSERT INTO employees({', '.join(vals)}) VALUES ({', '.join('?' * len(vals))})", list(vals.values()))
        n += 1
    audit("employee_import", f"{n} rows")
    flash(f"Imported/updated {n} employees", "ok")
    return redirect(url_for("employees"))


@app.route("/employees/export.csv")
def employees_export():
    rows = g.conn.execute("SELECT * FROM employees ORDER BY " + emp_order_sql()).fetchall()
    cols = [c for c in EMP_FIELDS + EMP_FLAGS + ["weekly_off"] if can_pay() or c not in PAY_FIELDS]
    return csv_response("employees.csv", cols, [[r[c] for c in cols] for r in rows])


# ------------------------------------------------------------------ shifts / holidays

@app.route("/shifts", methods=["GET", "POST"])
def shifts():
    if request.method == "POST" and request.form.get("action") == "enable_std_hours":
        if not is_admin():
            abort(403)
        db.enable_std_hours(g.conn)
        audit("enable_std_hours", {"night_min": 480})
        flash("Standard paid hours switched on: Night duty = 8 h a day, the rest is overtime", "ok")
        return redirect(url_for("shifts"))
    if request.method == "POST":
        require_edit()
        f = request.form
        ints = ["break_min", "break_after_min", "grace_in_min", "grace_out_min", "ot_after_min", "ot_round_min", "ot_grace_min",
                "day_start_hour"]
        vals = [f["name"], f["start_time"], f["end_time"]] + [int(f.get(k) or 0) for k in ints] + \
               [int(float(f.get("full_day_hrs") or 8) * 60), int(float(f.get("half_day_hrs") or 4) * 60),
                int(float(f["std_hrs"]) * 60) if (f.get("std_hrs") or "").strip() else None]
        cols = ["name", "start_time", "end_time"] + ints + ["full_day_min", "half_day_min", "std_min", "break_start"]
        if not db.has_column(g.conn, "shifts", "std_min"):   # not switched on in this database: leave the schema alone
            i = cols.index("std_min"); del cols[i]; del vals[i]
        vals.append(f.get("break_start") or None)
        if f.get("id"):
            g.conn.execute(f"UPDATE shifts SET {', '.join(c + '=?' for c in cols)} WHERE id=?", vals + [int(f["id"])])
        else:
            g.conn.execute(f"INSERT INTO shifts({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", vals)
        audit("shift_save", dict(f))
        flash("Shift saved", "ok")
        return redirect(url_for("shifts"))
    rows = g.conn.execute("SELECT s.*, (SELECT COUNT(*) FROM employees e WHERE e.shift_id = s.id) AS n FROM shifts s").fetchall()
    return render_template("shifts.html", rows=rows, has_std=db.has_column(g.conn, "shifts", "std_min"))


NATIONAL_HOLIDAYS = [("01-26", "Republic Day"), ("08-15", "Independence Day"), ("10-02", "Gandhi Jayanti")]


@app.route("/holidays", methods=["GET", "POST"])
def holidays():
    year = request.args.get("year") or str(dt.date.today().year)
    if request.method == "POST":
        require_edit()
        f = request.form
        if f.get("delete"):
            h = g.conn.execute("SELECT * FROM holidays WHERE id = ?", (int(f["delete"]),)).fetchone() or abort(404)
            ensure_unlocked(h["hdate"])
            g.conn.execute("DELETE FROM holidays WHERE id = ?", (h["id"],))
            flash(f"Removed holiday {h['hdate']} {h['name']}", "ok")
        elif f.get("action") == "presence" or f.get("kind") == "presence":
            pdate = f.get("pdate") or f.get("hdate", "")
            try:
                dt.date.fromisoformat(pdate)
            except ValueError:
                abort(400, "Pick a date")
            ensure_unlocked(pdate)
            if g.conn.execute("SELECT 1 FROM holidays WHERE hdate = ?", (pdate,)).fetchone():
                flash(f"{pdate} is already a holiday - remove the holiday first to make it a presence day.", "error")
            else:
                name = (f.get("name") or "").strip() or "Presence day"
                g.conn.execute("INSERT OR REPLACE INTO presence_days(pdate, name, created_by, created_at) VALUES (?,?,?,?)",
                               (pdate, name, g.user["username"], dt.datetime.now().isoformat(timespec="seconds")))
                flash(f"{pdate} is a presence day ({name}): everyone with an in or out punch gets a full day. "
                      "Attendance recalculated.", "ok")
        elif f.get("delete_presence"):
            pdate = f["delete_presence"]
            ensure_unlocked(pdate)
            g.conn.execute("DELETE FROM presence_days WHERE pdate = ?", (pdate,))
            flash(f"{pdate} is a normal working day again", "ok")
        elif f.get("action") == "national":
            n = 0
            for md, name in NATIONAL_HOLIDAYS:
                d = f"{year}-{md}"
                if not payroll.is_locked(g.conn, d):
                    n += g.conn.execute("INSERT OR IGNORE INTO holidays(hdate, name, paid) VALUES (?,?,1)", (d, name)).rowcount
            flash(f"Added {n} national holiday(s) for {year} as paid holidays", "ok")
        else:
            ensure_unlocked(f["hdate"])
            paid = f.get("kind", "paid" if f.get("paid") else "unpaid") == "paid"
            if g.conn.execute("SELECT 1 FROM presence_days WHERE pdate = ?", (f["hdate"],)).fetchone():
                g.conn.execute("DELETE FROM presence_days WHERE pdate = ?", (f["hdate"],))   # a holiday replaces it
            g.conn.execute("INSERT OR REPLACE INTO holidays(hdate, name, paid) VALUES (?,?,?)",
                           (f["hdate"], f["name"].strip() or "Holiday", 1 if paid else 0))
            flash(f"{f['hdate']} marked as {'paid' if paid else 'unpaid'} holiday: {f['name']}. Everyone's attendance recalculated.", "ok")
        audit("holiday_save", {k: v for k, v in f.items() if k != "csrf"})
        back = f.get("back", "")
        return redirect(back if back.startswith("/") and not back.startswith("//") else url_for("holidays", year=year))
    rows = g.conn.execute("SELECT * FROM holidays WHERE hdate LIKE ? ORDER BY hdate", (year + "%",)).fetchall()
    days = [dict(h, date=h["hdate"], kind="holiday") for h in rows] + [
        dict(p, date=p["pdate"], kind="presence") for p in
        g.conn.execute("SELECT * FROM presence_days WHERE pdate LIKE ? ORDER BY pdate", (year + "%",))]
    return render_template("holidays.html", days=sorted(days, key=lambda x: x["date"]), year=year, national=NATIONAL_HOLIDAYS)


# ------------------------------------------------------------------ attendance

@app.route("/attendance/daily")
def att_daily():
    day = dt.date.fromisoformat(request.args.get("date") or dt.date.today().isoformat())
    return redirect(url_for("dashboard", date=day.isoformat()))


@app.route("/attendance/pdf")
def attendance_pdf_view():
    """Pick employees + month; download their attendance (no salary) as a PDF."""
    from . import attendance_pdf
    month = cur_month()
    ids = sorted({int(x) for x in request.args.getlist("eid") if x.isdigit()})
    layout = request.args.get("layout", "employee")
    if request.args.get("download"):
        if not ids:
            flash("Tick at least one employee", "error")
            return redirect(url_for("attendance_pdf_view", month=month, layout=layout))
        rows = sort_rows(payroll.compute_month(g.conn, month, employee_ids=set(ids)))
        hol = engine.load_context(g.conn, *engine.month_range(month))["holidays"]
        data = attendance_pdf.build(rows, month, g.settings.get("company_name", ""), "muster" if layout == "muster" else "employee", hol)
        audit("attendance_pdf", {"month": month, "layout": layout, "emps": ids})
        name = f"attendance_{month}" + (f"_{rows[0]['emp']['name'].replace(' ', '_')}" if len(rows) == 1 else f"_{len(rows)}_employees") + ".pdf"
        return send_file(io.BytesIO(data), mimetype="application/pdf", as_attachment=bool(request.args.get("save")), download_name=name)
    emps = g.conn.execute("SELECT id, name, device_user_id, department, active FROM employees ORDER BY active DESC, "
                          + emp_order_sql()).fetchall()
    depts = sorted({e["department"] for e in emps if e["department"]})
    groups = employee_groups()
    gid = request.args.get("group", type=int)
    if gid and not ids:
        ids = next((grp["members"] for grp in groups if grp["id"] == gid), [])
    prev, nxt = month_nav(month)
    return render_template("attendance_pdf.html", emps=emps, depts=depts, month=month, prev=prev, nxt=nxt, ids=set(ids), layout=layout,
                           groups=groups, gid=gid)


def employee_groups():
    groups = [dict(r) for r in g.conn.execute("SELECT * FROM employee_groups ORDER BY name COLLATE NOCASE")]
    members = defaultdict(list)
    for r in g.conn.execute("SELECT group_id, employee_id FROM employee_group_members"):
        members[r["group_id"]].append(r["employee_id"])
    for grp in groups:
        grp["members"] = sorted(members[grp["id"]])
    return groups


@app.route("/attendance/groups", methods=["POST"])
@edit_required
def employee_group_save():
    """Create / update / rename / delete a saved employee group (used to pick employees on the Attendance PDF page)."""
    f = request.form
    month = f.get("month") or dt.date.today().strftime("%Y-%m")
    layout = f.get("layout", "employee")
    action = f.get("action")
    ids = sorted({int(x) for x in f.getlist("eid") if x.isdigit()})
    gid = int(f["group_id"]) if (f.get("group_id") or "").isdigit() else None
    name = (f.get("group_name") or "").strip()
    now, user = dt.datetime.now().strftime(TS_FMT), g.user["username"]
    if action == "delete" and gid:
        row = g.conn.execute("SELECT name FROM employee_groups WHERE id=?", (gid,)).fetchone() or abort(404)
        g.conn.execute("DELETE FROM employee_group_members WHERE group_id=?", (gid,))
        g.conn.execute("DELETE FROM employee_groups WHERE id=?", (gid,))
        audit("group_delete", {"group": row["name"]})
        flash(f"Group '{row['name']}' deleted", "ok")
        return redirect(url_for("attendance_pdf_view", month=month, layout=layout))
    if not ids:
        flash("Tick the employees for the group first", "error")
        return redirect(url_for("attendance_pdf_view", month=month, layout=layout, group=gid))
    if action == "update" and gid:
        row = g.conn.execute("SELECT * FROM employee_groups WHERE id=?", (gid,)).fetchone() or abort(404)
        if name and name.lower() != row["name"].lower():
            if g.conn.execute("SELECT 1 FROM employee_groups WHERE name=? COLLATE NOCASE AND id != ?", (name, gid)).fetchone():
                flash(f"A group called '{name}' already exists", "error")
                return redirect(url_for("attendance_pdf_view", month=month, layout=layout, group=gid))
            g.conn.execute("UPDATE employee_groups SET name=? WHERE id=?", (name, gid))
        label = name or row["name"]
    else:
        if not name:
            flash("Give the new group a name", "error")
            return redirect(url_for("attendance_pdf_view", month=month, layout=layout, eid=ids))
        if g.conn.execute("SELECT 1 FROM employee_groups WHERE name=? COLLATE NOCASE", (name,)).fetchone():
            flash(f"A group called '{name}' already exists - pick it and press 'Update group' to change it", "error")
            return redirect(url_for("attendance_pdf_view", month=month, layout=layout, eid=ids))
        gid = g.conn.execute("INSERT INTO employee_groups(name, created_by, created_at) VALUES (?,?,?)", (name, user, now)).lastrowid
        label = name
    g.conn.execute("DELETE FROM employee_group_members WHERE group_id=?", (gid,))
    g.conn.executemany("INSERT INTO employee_group_members(group_id, employee_id) VALUES (?,?)", [(gid, i) for i in ids])
    audit("group_save", {"group": label, "emps": ids})
    flash(f"Group '{label}' saved with {len(ids)} employee(s)", "ok")
    return redirect(url_for("attendance_pdf_view", month=month, layout=layout, group=gid))


@app.route("/attendance/monthly")
def att_monthly():
    month = cur_month()
    rows = sort_rows(payroll.compute_month(g.conn, month))
    start, end = engine.month_range(month)
    dates = [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]
    prev, nxt = month_nav(month)
    hol = {r["hdate"]: r for r in g.conn.execute("SELECT * FROM holidays WHERE hdate LIKE ?", (month + "%",))}
    return render_template("muster.html", rows=rows, dates=dates, month=month, prev=prev, nxt=nxt, hol=hol,
                           edited=edited_set(start, end))


@app.route("/attendance/employee/<int:eid>")
def att_employee(eid):
    month = cur_month()
    emp = g.conn.execute("SELECT * FROM employees WHERE id = ?", (eid,)).fetchone() or abort(404)
    rows = payroll.compute_month(g.conn, month, employee_ids={eid})
    if not rows:
        start, end = engine.month_range(month)
        d = engine.employee_days(g.conn, [dict(emp)], start, end, g.settings)[eid]
        summ = engine.summarize(d["days"], d["shift"], g.settings, emp["salary_type"], d.get("before", ()), d.get("after", ()))
        payroll.apply_month_override(summ, payroll.month_overrides(g.conn, month).get(eid))
        row = {"emp": dict(emp), "days": d["days"], "summary": summ, "shift": d["shift"],
               "pay": payroll.calculate(dict(emp), summ, month, g.settings)}
    else:
        row = rows[0]
    prev, nxt = month_nav(month)
    locked = payroll.run_status(g.conn, month) == "final"
    others = g.conn.execute("SELECT id, name, device_user_id FROM employees WHERE active = 1 ORDER BY " + emp_order_sql()).fetchall()
    m_start, m_end = engine.month_range(month)
    adv = payroll.advance_ledger(g.conn, month, [eid]).get(eid) if can_pay() else None
    if can_pay():
        attach_cash_paid([row], month)
        attach_bank_paid([row], month)
    shift_graces = sorted({engine.ot_grace(dict(sh)) for sh in g.conn.execute("SELECT * FROM shifts").fetchall()
                           if any((d["shift"].get("id") == sh["id"]) for d in row["days"])}) or [engine.ot_grace(dict(row["shift"]))]
    waiting = chg.pending_in(g.conn, m_start, m_end, eid)
    return render_template("employee_month.html", wo_hist=wo_history(eid, month), wo_profile=wo_text(emp["weekly_off"]),
                           att_checked=month_checks_map(month).get(eid, {}).get("attendance"),
                           waiting=waiting, waiting_days={c["date"] for c in waiting},
                           ot_grace_set=ot_grace_month(eid, month), shift_graces=shift_graces, adv=adv,PAY_MODES=payroll.PAY_MODES, row=row, emp=emp, month=month, prev=prev, nxt=nxt, locked=locked, others=others,
                           edited=edited_set(m_start, m_end, eid),
                           history=shift_history(eid, month), shifts=g.conn.execute("SELECT * FROM shifts").fetchall(),
                           adjs=g.conn.execute("""SELECT * FROM adjustments WHERE employee_id=? AND month=? AND kind != 'advance'
                                                  ORDER BY id""", (eid, month)).fetchall() if can_pay() else [])


TS_FMT = "%Y-%m-%d %H:%M:%S"


def _punch_work_date(emp, ts):
    shift = g.conn.execute("SELECT * FROM shifts WHERE id = ?", (emp["shift_id"],)).fetchone() \
        or g.conn.execute("SELECT * FROM shifts ORDER BY id LIMIT 1").fetchone()
    return engine.work_date_of(ts, shift).isoformat()


def approval_stamp():
    """(approved_by, approved_at) for a punch fix / forced status: an admin's own change is approved at once,
    anyone else's waits for an admin (the change counts in the calculation meanwhile)."""
    if is_admin():
        return g.user["username"], dt.datetime.now().strftime(TS_FMT)
    return None, None


def add_manual_punch(emp, ts, role, reason):
    """Insert (or re-role) a punch. Pairing is recomputed from the whole stream on every read,
    so all following days re-pair automatically."""
    ensure_unlocked(_punch_work_date(emp, ts))
    s = ts.strftime(TS_FMT)
    note = f"by {g.user['username']}: {reason}"
    now = dt.datetime.now().strftime(TS_FMT)
    ab, at = approval_stamp()
    cur = g.conn.execute("""INSERT OR IGNORE INTO punches(device_user_id, ts, source, note, role, changed_by, changed_at, approved_by, approved_at)
                            VALUES (?,?, 'manual', ?, ?, ?, ?, ?, ?)""", (emp["device_user_id"], s, note, role, g.user["username"], now, ab, at))
    if not cur.rowcount:
        g.conn.execute("UPDATE punches SET role=?, deleted=0, changed_by=?, changed_at=?, approved_by=?, approved_at=?, "
                       "note=CASE WHEN source='device' THEN ? ELSE note END "
                       "WHERE device_user_id=? AND ts=?", (role, g.user["username"], now, ab, at, note, emp["device_user_id"], s))
    audit("punch_add", {"emp": emp["id"], "ts": s, "role": role, "reason": reason})


def set_punch_role(emp, punch_id, role, reason=None):
    p = g.conn.execute("SELECT * FROM punches WHERE id=? AND device_user_id=?", (punch_id, emp["device_user_id"])).fetchone() or abort(404)
    ensure_unlocked(_punch_work_date(emp, dt.datetime.strptime(p["ts"], TS_FMT)))
    ab, at = approval_stamp() if role else (None, None)
    g.conn.execute("UPDATE punches SET role=?, changed_by=?, changed_at=?, approved_by=?, approved_at=? WHERE id=?",
                   (role or None, g.user["username"] if role else None, dt.datetime.now().strftime(TS_FMT) if role else None,
                    ab, at, punch_id))
    if reason is not None and p["source"] == "device":
        g.conn.execute("UPDATE punches SET note=? WHERE id=?", (f"by {g.user['username']}: {reason}" if role else "", punch_id))
    audit("punch_role", {"emp": emp["id"], "ts": p["ts"], "role": role or "auto"})


def fix_shift(emp, work_date, tin, tout, reason):
    """Replace a day's shift with confirmed IN/OUT punches. The day's old punches that fall outside the new
    times are marked 'ignore' (still visible, restorable) so they don't linger as unpaired punches."""
    if tout <= tin or (tout - tin).total_seconds() > float(g.settings.get("max_duty_hours") or 26) * 3600:
        return "Out must be after In and within the maximum duty length"
    rec = engine.employee_days(g.conn, [dict(emp)], work_date, work_date, g.settings)[emp["id"]]["days"][0]
    for sess in rec["sessions"]:
        for pid, ts in zip(sess["ids"], sess["punches"]):
            if pid and (ts < tin or ts > tout):
                set_punch_role(emp, pid, "ignore", f"replaced by corrected shift {tin:%H:%M}-{tout:%H:%M}" + (f" ({reason})" if reason else ""))
    g.conn.execute("UPDATE punches SET role=NULL WHERE device_user_id=? AND ts > ? AND ts < ? AND role IN ('in','out')",
                   (emp["device_user_id"], tin.strftime(TS_FMT), tout.strftime(TS_FMT)))
    add_manual_punch(emp, tin, "in", reason)
    add_manual_punch(emp, tout, "out", reason)
    return None


def _dtl(v):
    """Parse an <input type=datetime-local> value."""
    return dt.datetime.strptime(v.replace("T", " ")[:16], "%Y-%m-%d %H:%M")


def ot_grace_month(eid, month):
    """This employee's OT rounding grace for the month, or None when each shift's own grace applies."""
    try:
        r = g.conn.execute("SELECT minutes FROM ot_grace_month WHERE employee_id=? AND month=?", (eid, month)).fetchone()
    except Exception:   # older database without the table
        return None
    return r["minutes"] if r else None


@app.route("/attendance/employee/<int:eid>/ot_grace", methods=["POST"])
@edit_required
def ot_grace_set(eid):
    """OT rounding grace for one employee in one month (blank = the shift's grace)."""
    emp = g.conn.execute("SELECT * FROM employees WHERE id = ?", (eid,)).fetchone() or abort(404)
    f = request.form
    month = f["month"]
    dt.datetime.strptime(month, "%Y-%m")
    ensure_unlocked(month)
    back = f.get("back", "")
    back = back if back.startswith("/") and not back.startswith("//") else url_for("att_employee", eid=eid, month=month)
    raw = (f.get("minutes") or "").strip()
    if f.get("action") == "clear" or raw == "":
        n = g.conn.execute("DELETE FROM ot_grace_month WHERE employee_id=? AND month=?", (eid, month)).rowcount
        if n:
            audit("ot_grace_clear", {"emp": eid, "month": month})
        flash(f"OT grace for {emp['name']} {month}: back to the shift's grace", "ok")
        return redirect(back)
    try:
        minutes = int(raw)
        if not 0 <= minutes <= 120:
            raise ValueError
    except ValueError:
        flash("Not saved: OT grace must be whole minutes from 0 to 120", "error")
        return redirect(back)
    g.conn.execute("""INSERT INTO ot_grace_month(employee_id, month, minutes, created_by, created_at) VALUES (?,?,?,?,?)
                      ON CONFLICT(employee_id, month) DO UPDATE SET minutes=excluded.minutes,
                      created_by=excluded.created_by, created_at=excluded.created_at""",
                   (eid, month, minutes, g.user["username"], dt.datetime.now().strftime(TS_FMT)))
    audit("ot_grace_set", {"emp": eid, "month": month, "minutes": minutes})
    flash(f"OT grace for {emp['name']} {month} set to {minutes} min", "ok")
    return redirect(back)


@app.route("/attendance/employee/<int:eid>/penalty", methods=["POST"])
@edit_required
def late_penalty(eid):
    """Late-comer penalty, chosen day by day on the employee's sheet: OT minutes removed for that day."""
    emp = g.conn.execute("SELECT * FROM employees WHERE id = ?", (eid,)).fetchone() or abort(404)
    f = request.form
    month = f.get("month") or cur_month()
    ensure_unlocked(f.get("date") or month)
    if f.get("action") in ("all", "clear_all"):
        start, end = engine.month_range(month)
        days = engine.employee_days(g.conn, [dict(emp)], start, end, g.settings)[eid]["days"]
        n = 0
        for d in days:
            ds = d["date"].isoformat()
            if f["action"] == "clear_all":
                n += g.conn.execute("DELETE FROM late_penalties WHERE employee_id=? AND work_date=?", (eid, ds)).rowcount
            elif d["late_min"] and not d["late_penalty_set"] and d["late_penalty_suggest"] > 0:
                g.conn.execute("INSERT INTO late_penalties(employee_id, work_date, minutes, note, created_by, created_at) VALUES (?,?,?,?,?,?)",
                               (eid, ds, d["late_penalty_suggest"], f"late {d['late_min']}m", g.user["username"],
                                dt.datetime.now().strftime(TS_FMT)))
                n += 1
        audit("late_penalty_" + f["action"], {"emp": eid, "month": month, "days": n})
        flash(f"{'Removed' if f['action'] == 'clear_all' else 'Applied'} late penalty on {n} day(s)", "ok")
    else:
        ds = f["date"]
        try:
            minutes = int(float(f.get("minutes") or 0))
        except ValueError:
            minutes = 0
        if minutes > 0:
            g.conn.execute("""INSERT INTO late_penalties(employee_id, work_date, minutes, note, created_by, created_at) VALUES (?,?,?,?,?,?)
                              ON CONFLICT(employee_id, work_date) DO UPDATE SET minutes=excluded.minutes, created_by=excluded.created_by,
                              created_at=excluded.created_at""",
                           (eid, ds, minutes, f.get("note", ""), g.user["username"], dt.datetime.now().strftime(TS_FMT)))
        else:
            g.conn.execute("DELETE FROM late_penalties WHERE employee_id=? AND work_date=?", (eid, ds))
        audit("late_penalty", {"emp": eid, "date": ds, "minutes": minutes})
    back = f.get("back", "")
    return redirect(back if back.startswith("/") and not back.startswith("//") else url_for("att_employee", eid=eid, month=month))


def parse_hours(text):
    """'95:30', '95.5' or '95' -> minutes; '' -> None."""
    text = (text or "").strip()
    if not text:
        return None
    if ":" in text:
        h, m = text.split(":", 1)
        mins = int(h or 0) * 60 + int(m or 0)
    else:
        mins = round(float(text) * 60)
    if mins < 0:
        raise ValueError("negative")
    return mins


@app.route("/attendance/employee/<int:eid>/totals", methods=["POST"])
@edit_required
def month_totals(eid):
    """Manually set the month's final payable days and/or overtime (calculated values are kept for comparison)."""
    emp = g.conn.execute("SELECT * FROM employees WHERE id = ?", (eid,)).fetchone() or abort(404)
    f = request.form
    month = f["month"]
    dt.datetime.strptime(month, "%Y-%m")
    ensure_unlocked(month)
    back = f.get("back", "")
    back = back if back.startswith("/") and not back.startswith("//") else url_for("att_employee", eid=eid, month=month)
    if f.get("action") == "reset":
        g.conn.execute("DELETE FROM month_overrides WHERE employee_id=? AND month=?", (eid, month))
        audit("month_totals_reset", {"emp": eid, "month": month})
        flash("Final totals back to the calculated values", "ok")
        return redirect(back)
    try:
        days = float(f["payable_days"]) if f.get("payable_days", "").strip() else None
        ot = parse_hours(f.get("ot_hours"))
    except ValueError:
        flash("Payable days must be a number; overtime like 95:30 or 95.5", "error")
        return redirect(back)
    start, end = engine.month_range(month)
    if days is not None and not (0 <= days <= (end - start).days + 1):
        flash(f"Payable days must be between 0 and {(end - start).days + 1}", "error")
        return redirect(back)
    rows = payroll.compute_month(g.conn, month, employee_ids={eid})
    calc_days = rows[0]["summary"]["calc_payable_days"] if rows else None
    calc_ot = rows[0]["summary"]["calc_ot_min"] if rows else None
    if days is not None and calc_days is not None and abs(days - calc_days) < 1e-9:
        days = None   # same as calculated: nothing to override
    if ot is not None and calc_ot is not None and ot == int(calc_ot):
        ot = None
    if days is None and ot is None:
        g.conn.execute("DELETE FROM month_overrides WHERE employee_id=? AND month=?", (eid, month))
        flash("Same as calculated - no edit saved", "ok")
        return redirect(back)
    reason = f.get("reason", "").strip() or "manual edit"
    g.conn.execute("""INSERT INTO month_overrides(employee_id, month, payable_days, ot_min, calc_payable_days, calc_ot_min,
                                                  reason, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)
                      ON CONFLICT(employee_id, month) DO UPDATE SET payable_days=excluded.payable_days, ot_min=excluded.ot_min,
                      calc_payable_days=excluded.calc_payable_days, calc_ot_min=excluded.calc_ot_min, reason=excluded.reason,
                      created_by=excluded.created_by, created_at=excluded.created_at""",
                   (eid, month, days, ot, calc_days, calc_ot, reason, g.user["username"],
                    dt.datetime.now().strftime(TS_FMT)))
    audit("month_totals_edit", {"emp": eid, "month": month, "payable_days": [calc_days, days], "ot_min": [calc_ot, ot],
                                "reason": reason})
    flash(f"Final totals for {emp['name']} {month} edited", "ok")
    return redirect(back)


@app.route("/attendance/day/<int:eid>/<date>", methods=["GET", "POST"])
def att_day(eid, date):
    emp = g.conn.execute("SELECT * FROM employees WHERE id = ?", (eid,)).fetchone() or abort(404)
    d = dt.date.fromisoformat(date)
    if request.method == "POST":
        require_edit()
        f = request.form
        act = f.get("action")
        if act in ("override", "clear_override", "leave", "clear_leave"):
            ensure_unlocked(date)
        if act == "override":
            status = f.get("status") or None
            if not status:
                g.conn.execute("DELETE FROM day_overrides WHERE employee_id=? AND work_date=?", (eid, date))
            else:
                g.conn.execute("""INSERT OR REPLACE INTO day_overrides(employee_id, work_date, status, in_time, out_time, reason, created_by, created_at,
                                                                   approved_by, approved_at)
                                  VALUES (?,?,?,NULL,NULL,?,?,?,?,?)""", (eid, date, status, f.get("reason", ""), g.user["username"],
                                                                     dt.datetime.now().strftime(TS_FMT), *approval_stamp()))
            audit("day_override", {"emp": eid, "date": date, "status": status, "reason": f.get("reason")})
        elif act == "clear_override":
            g.conn.execute("DELETE FROM day_overrides WHERE employee_id=? AND work_date=?", (eid, date))
            audit("day_override_clear", {"emp": eid, "date": date})
        elif act == "leave":
            g.conn.execute("""INSERT OR REPLACE INTO leaves(employee_id, leave_date, leave_type, paid, half_day, reason, created_by, created_at)
                              VALUES (?,?,?,?,?,?,?,?)""", (eid, date, f.get("leave_type", "CL"), 1 if f.get("paid") else 0,
                                                           1 if f.get("half_day") else 0, f.get("reason", ""), g.user["username"],
                                                           dt.datetime.now().strftime(TS_FMT)))
            audit("leave_add", {"emp": eid, "date": date, "type": f.get("leave_type")})
        elif act == "clear_leave":
            g.conn.execute("DELETE FROM leaves WHERE employee_id=? AND leave_date=?", (eid, date))
            audit("leave_clear", {"emp": eid, "date": date})
        elif act == "fix_session":
            err = fix_shift(emp, d, _dtl(f["in_dt"]), _dtl(f["out_dt"]), f.get("reason", ""))
            if err:
                flash(err, "error")
                return redirect(request.url)
        elif act == "quick":
            # One-row fix from the month view: optional status + optional corrected in/out.
            status = f.get("status") or None
            if status != (f.get("orig_status") or None):
                ensure_unlocked(date)
                if status:
                    g.conn.execute("""INSERT OR REPLACE INTO day_overrides(employee_id, work_date, status, in_time, out_time, reason, created_by, created_at,
                                                                       approved_by, approved_at)
                                      VALUES (?,?,?,NULL,NULL,?,?,?,?,?)""", (eid, date, status, f.get("reason", ""), g.user["username"],
                                                                         dt.datetime.now().strftime(TS_FMT), *approval_stamp()))
                else:
                    g.conn.execute("DELETE FROM day_overrides WHERE employee_id=? AND work_date=?", (eid, date))
                audit("day_override", {"emp": eid, "date": date, "status": status, "reason": f.get("reason"), "via": "quick"})
            tin, tout = f.get("in_dt"), f.get("out_dt")
            if tin and tout and (tin != f.get("orig_in") or tout != f.get("orig_out")):
                err = fix_shift(emp, d, _dtl(tin), _dtl(tout), f.get("reason", "") or "quick fix")
                if err:
                    flash(err, "error")
                    return redirect(f.get("back") or request.url)
        elif act == "gate_add":
            err = save_gate_pass(eid, dict(f, work_date=date))
            if err:
                flash(err, "error")
                return redirect(f.get("back") or request.url)
        elif act == "gate_delete":
            delete_gate_pass(int(f["gate_id"]))
        elif act == "apply_suggest":
            add_manual_punch(emp, dt.datetime.strptime(f["ts"], TS_FMT), f["role"], "suggested fix accepted")
            if f.get("orphan_id") and f["orphan_id"] != "None":
                set_punch_role(emp, int(f["orphan_id"]), f["orphan_role"])
        elif act == "add_punch":
            add_manual_punch(emp, _dtl(f["ts"]), f.get("role") or None, f.get("reason", ""))
        elif act == "set_role":
            set_punch_role(emp, int(f["punch_id"]), f.get("role"))
        elif act in ("delete_punch", "restore_punch"):
            set_punch_role(emp, int(f["punch_id"]), "ignore" if act == "delete_punch" else None)
        flash("Saved - following days were re-paired automatically", "ok")
        return redirect(f.get("back") or request.url)
    data = engine.employee_days(g.conn, [dict(emp)], d, d, g.settings)[eid]
    rec = data["days"][0]
    lo = dt.datetime.combine(d - dt.timedelta(days=1), dt.time(12))
    hi = dt.datetime.combine(d + dt.timedelta(days=2), dt.time(12))
    raw = g.conn.execute("SELECT * FROM punches WHERE device_user_id=? AND ts BETWEEN ? AND ? ORDER BY ts",
                         (emp["device_user_id"], lo.strftime(TS_FMT), hi.strftime(TS_FMT))).fetchall()
    mine = {t.strftime(TS_FMT) for s in rec["sessions"] for t in s["punches"]}
    ov = g.conn.execute("SELECT * FROM day_overrides WHERE employee_id=? AND work_date=?", (eid, date)).fetchone()
    lv = g.conn.execute("SELECT * FROM leaves WHERE employee_id=? AND leave_date=?", (eid, date)).fetchone()
    gates = g.conn.execute("SELECT * FROM gate_passes WHERE employee_id=? AND work_date=? ORDER BY out_time", (eid, date)).fetchall()
    first = rec["sessions"][0] if rec["sessions"] else None
    sug = rec["suggest"]
    day_shift = rec["shift"]
    default_in = first["start"] if first else dt.datetime.combine(d, engine.parse_hm(day_shift["start_time"]))
    if first and first["end"]:
        default_out = first["end"]
    elif sug and sug["role"] == "out":
        default_out = sug["ts"]
    else:
        default_out = engine.shift_bounds(d, day_shift)[1]
    if sug and sug["role"] == "in":
        default_in, default_out = sug["ts"], sug["of"]
    return render_template("day_edit.html", emp=emp, d=d, rec=rec, raw=raw, mine=mine, ov=ov, lv=lv, shift=day_shift, gates=gates,
                           shifts=g.conn.execute("SELECT * FROM shifts").fetchall(), history=shift_history(eid, date[:7]),
                           default_in=default_in, default_out=default_out, typical=data["typical"],
                           locked=payroll.is_locked(g.conn, date), back=request.args.get("back", ""))


def _exception_items(rows):
    long_h = float(g.settings.get("long_duty_flag_hours") or 16)
    items = []
    for r in rows:
        for d in r["days"]:
            if d["override"]:
                continue
            kind = reason = None
            if d.get("mp_on_off"):
                kind, reason = "mp", "Missing punch on weekly off / holiday (paid as off day; add the other punch for overtime)"
            elif d["status"] == "MP":
                kind, reason = "mp", "Missing punch"
            elif "unpaired punch" in d["flags"]:
                kind, reason = "mp", "Extra unpaired punch"
            elif "odd in/out punches" in d["flags"]:
                kind, reason = "mp", "Odd number of in/out punches (one missing?)"
            elif "long duty" in d["flags"]:
                h = max((s["end"] - s["start"]).total_seconds() / 3600 for s in d["sessions"] if not s["orphan"])
                kind, reason = "long", f"Long duty {h:.1f} h"
            elif "too short" in d["flags"]:
                kind, reason = "short", f"Too short ({engine.fmt_min(d['worked_min'])} worked)"
            if kind:
                long_s = next((s for s in d["sessions"] if not s["orphan"] and
                               (s["end"] - s["start"]).total_seconds() / 3600 >= long_h), None) if kind == "long" else None
                orphan = next((s for s in d["sessions"] if s["orphan"]), None)
                items.append({"emp": r["emp"], "d": d, "kind": kind, "reason": reason, "long": long_s, "orphan": orphan})
    return items


@app.route("/exceptions", methods=["GET", "POST"])
def exceptions():
    month = cur_month()
    if request.method == "POST":
        require_edit()
        f = request.form
        emps = {}

        def emp_of(eid):
            if eid not in emps:
                emps[eid] = g.conn.execute("SELECT * FROM employees WHERE id=?", (eid,)).fetchone() or abort(404)
            return emps[eid]
        if f.get("action") == "apply_suggestions":
            # value: "<emp id>|<suggested ts>|<in|out>|<orphan punch id>|<orphan role>"
            n = 0
            for v in f.getlist("pick"):
                eid, ts, role, pid, orole = v.split("|")
                emp = emp_of(int(eid))
                add_manual_punch(emp, dt.datetime.strptime(ts, TS_FMT), role, "suggested fix accepted")
                if pid and pid != "None":
                    set_punch_role(emp, int(pid), orole)
                n += 1
            flash(f"Applied {n} suggested punch(es); attendance re-paired", "ok")
        elif f.get("action") == "confirm_long":
            emp = emp_of(int(f["eid"]))
            set_punch_role(emp, int(f["start_id"]), "in")
            set_punch_role(emp, int(f["end_id"]), "out")
            flash("Long duty confirmed", "ok")
        elif f.get("action") == "confirm_long_all":
            n = 0
            for v in f.getlist("pick_long"):
                eid, sid, eid2 = v.split("|")
                emp = emp_of(int(eid))
                set_punch_role(emp, int(sid), "in")
                set_punch_role(emp, int(eid2), "out")
                n += 1
            flash(f"Confirmed {n} long duties", "ok")
        elif f.get("action") == "split_long":
            emp = emp_of(int(f["eid"]))
            set_punch_role(emp, int(f["end_id"]), "in")  # that 'out' was really the next arrival
            flash("Split: the later punch is now an arrival; the earlier one shows as a missing punch with a suggestion", "ok")
        return redirect(url_for("exceptions", month=month, kind=request.args.get("kind", "")))
    rows = sort_rows(payroll.compute_month(g.conn, month))
    items = _exception_items(rows)
    kind = request.args.get("kind", "")
    counts = {k: sum(1 for i in items if i["kind"] == k) for k in ("mp", "long", "short")}
    if kind:
        items = [i for i in items if i["kind"] == kind]
    prev, nxt = month_nav(month)
    return render_template("exceptions.html", items=items, month=month, prev=prev, nxt=nxt, counts=counts, kind=kind)


@app.route("/api/attention")
def attention():
    """What needs doing, for the Today page (loaded after the page so Today stays fast)."""
    today = dt.date.today()
    this_m = today.strftime("%Y-%m")
    prev_m = (today.replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
    items = []

    def add(level, text, href, detail=""):
        items.append({"level": level, "text": text, "href": href, "detail": detail})

    waiting = chg.pending_months(g.conn)
    if waiting and is_admin():
        n = sum(waiting.values())
        add("warn", f"{n} attendance fix{'es' if n != 1 else ''} waiting for your approval",
            url_for("changes_view", month=next(iter(waiting)), pending=1), ", ".join(f"{mon_fmt(m)}: {c}" for m, c in waiting.items()))
    for m in (prev_m, this_m):
        if payroll.run_status(g.conn, m) == "final":
            continue
        ex = _exception_items(payroll.compute_month(g.conn, m))
        mp = sum(1 for i in ex if i["kind"] == "mp")
        long_ = sum(1 for i in ex if i["kind"] == "long")
        if mp or long_:
            add("warn" if m == prev_m else "info", f"{mon_fmt(m)}: {mp} missing punch{'es' if mp != 1 else ''}, {long_} long dut{'ies' if long_ != 1 else 'y'} to review",
                url_for("exceptions", month=m), "Fix these before finalizing" if m == prev_m else "")
    # last month's payroll: status and progress
    run = payroll.run_status(g.conn, prev_m)
    checks = month_checks_map(prev_m)
    n_emp = g.conn.execute("SELECT COUNT(*) FROM employees WHERE active = 1").fetchone()[0]
    n_att = sum(1 for v in checks.values() if v.get("attendance"))
    if n_att < n_emp and run != "final":
        add("info", f"{mon_fmt(prev_m)}: attendance checked for {n_att} of {n_emp} employees", url_for("payroll_view", month=prev_m) if can_pay() else url_for("att_monthly", month=prev_m))
    if can_pay():
        if run != "final":
            add("warn", f"{mon_fmt(prev_m)} payroll is {'a draft' if run == 'draft' else 'not saved yet'} - finalize it when attendance is checked",
                url_for("payroll_view", month=prev_m))
        else:
            n_bank = g.conn.execute("SELECT COUNT(*) FROM bank_payments WHERE month=? AND status='paid'", (prev_m,)).fetchone()[0]
            n_cash = g.conn.execute("SELECT COUNT(*) FROM cash_payments WHERE month=?", (prev_m,)).fetchone()[0]
            failed = g.conn.execute("SELECT COUNT(*) FROM bank_payments WHERE month=? AND status!='paid'", (prev_m,)).fetchone()[0]
            add("ok" if not failed else "bad", f"{mon_fmt(prev_m)} payroll finalized · bank paid {n_bank} · cash paid {n_cash}"
                + (f" · {failed} transfer(s) failed" if failed else ""), url_for("payroll_view", month=prev_m))
        unpriced = g.conn.execute("SELECT COUNT(*) FROM employees WHERE active=1 AND (salary_rate IS NULL OR salary_rate = 0)").fetchone()[0]
        if unpriced:
            add("bad", f"{unpriced} active employee{'s have' if unpriced != 1 else ' has'} no salary rate (paid 0)", url_for("employees_bulk"))
    # devices not syncing
    for d in g.conn.execute("SELECT * FROM devices WHERE active = 1"):
        try:
            age = (dt.datetime.now() - dt.datetime.strptime(d["last_sync"][:19], TS_FMT)).total_seconds() / 60
        except (TypeError, ValueError):
            age = None
        limit = max(90, 3 * int(g.settings.get("auto_sync_minutes") or 30))
        if age is None or age > limit or not (d["last_status"] or "").startswith("OK"):
            add("bad", f"Device {d['name']} has not synced {'yet' if age is None else f'for {int(age // 60)} h {int(age % 60)} min'}",
                url_for("devices"), d["last_status"] or "")
    # active employees who stopped punching (left? card lost?)
    quiet = g.conn.execute("""SELECT e.id, e.name, MAX(p.ts) AS last FROM employees e LEFT JOIN punches p ON p.device_user_id = e.device_user_id
                              WHERE e.active = 1 GROUP BY e.id HAVING last IS NULL OR last < ? ORDER BY last""",
                           ((today - dt.timedelta(days=7)).isoformat(),)).fetchall()
    if quiet:
        add("info", f"{len(quiet)} active employee{'s' if len(quiet) != 1 else ''} with no punch for 7+ days", url_for("employees"),
            ", ".join(f"{r['name']} ({(r['last'] or 'never')[:10]})" for r in quiet[:6]) + (" …" if len(quiet) > 6 else ""))
    if not items:
        add("ok", "All clear - nothing needs attention", "")
    order = {"bad": 0, "warn": 1, "info": 2, "ok": 3}
    items.sort(key=lambda i: order[i["level"]])
    return {"items": items}


def save_gate_pass(emp_id, f):
    """Add a gate pass from a form. Returns an error message or None."""
    work_date = f.get("work_date", "")
    try:
        dt.date.fromisoformat(work_date)
        engine.parse_hm(f["out_time"])
        if f.get("in_time"):
            engine.parse_hm(f["in_time"])
    except (ValueError, KeyError):
        return "Enter a date and an out time (and the return time if they came back)"
    ensure_unlocked(work_date)
    kind = f.get("kind") if f.get("kind") in ("personal", "official") else "personal"
    g.conn.execute("""INSERT INTO gate_passes(employee_id, work_date, out_time, in_time, kind, reason, approved_by, created_by, created_at)
                      VALUES (?,?,?,?,?,?,?,?,?)""",
                   (emp_id, work_date, f["out_time"], f.get("in_time") or None, kind, f.get("reason", "").strip(),
                    f.get("approved_by", "").strip(), g.user["username"], dt.datetime.now().strftime(TS_FMT)))
    audit("gate_pass_add", {"emp": emp_id, "date": work_date, "out": f["out_time"], "in": f.get("in_time"), "kind": kind})
    return None


def delete_gate_pass(gid):
    gp = g.conn.execute("SELECT * FROM gate_passes WHERE id = ?", (gid,)).fetchone() or abort(404)
    ensure_unlocked(gp["work_date"])
    g.conn.execute("DELETE FROM gate_passes WHERE id = ?", (gid,))
    audit("gate_pass_delete", {k: gp[k] for k in gp.keys()})


@app.route("/gatepass", methods=["GET", "POST"])
def gate_passes():
    """Gate passes: employees going out of the premises during the shift (personal time is deducted)."""
    month = cur_month()
    if request.method == "POST":
        require_edit()
        f = request.form
        if f.get("delete"):
            delete_gate_pass(int(f["delete"]))
            flash("Gate pass removed; attendance recalculated", "ok")
        else:
            err = save_gate_pass(int(f["employee_id"]), f)
            flash(err or "Gate pass added; attendance recalculated", "error" if err else "ok")
        back = f.get("back", "")
        return redirect(back if back.startswith("/") and not back.startswith("//") else url_for("gate_passes", month=month))
    start, end = engine.month_range(month)
    rows = g.conn.execute("""SELECT gp.*, e.name, e.device_user_id FROM gate_passes gp JOIN employees e ON e.id = gp.employee_id
                             WHERE gp.work_date BETWEEN ? AND ? ORDER BY gp.work_date DESC, gp.out_time""",
                          (start.isoformat(), end.isoformat())).fetchall()
    # minutes each pass actually changed (from the attendance engine)
    ids = {r["employee_id"] for r in rows}
    effect = {}
    if ids:
        emps = [dict(e) for e in g.conn.execute(f"SELECT * FROM employees WHERE id IN ({','.join('?' * len(ids))})", list(ids))]
        for eid, d in engine.employee_days(g.conn, emps, start, end, g.settings).items():
            for day in d["days"]:
                if day.get("gate_personal_min") or day.get("gate_official_min"):
                    effect[(eid, day["date"].isoformat())] = (day.get("gate_personal_min", 0), day.get("gate_official_min", 0), day)
    emps_all = g.conn.execute("SELECT id, name, device_user_id FROM employees WHERE active=1 ORDER BY " + emp_order_sql()).fetchall()
    prev, nxt = month_nav(month)
    return render_template("gatepass.html", rows=rows, effect=effect, emps=emps_all, month=month, prev=prev, nxt=nxt,
                           today=dt.date.today().isoformat(), locked=payroll.run_status(g.conn, month) == "final")


@app.route("/leaves", methods=["GET", "POST"])
def leaves():
    month = cur_month()
    if request.method == "POST":
        require_edit()
        f = request.form
        if f.get("delete"):
            g.conn.execute("DELETE FROM leaves WHERE id = ?", (int(f["delete"]),))
        else:
            a, b = dt.date.fromisoformat(f["from"]), dt.date.fromisoformat(f.get("to") or f["from"])
            n = 0
            while a <= b:
                ensure_unlocked(a.isoformat())
                g.conn.execute("""INSERT OR REPLACE INTO leaves(employee_id, leave_date, leave_type, paid, half_day, reason, created_by, created_at)
                                  VALUES (?,?,?,?,?,?,?,?)""", (int(f["employee_id"]), a.isoformat(), f["leave_type"],
                                                               1 if f.get("paid") else 0, 1 if f.get("half_day") else 0, f.get("reason", ""),
                                                               g.user["username"], dt.datetime.now().strftime(TS_FMT)))
                a += dt.timedelta(days=1)
                n += 1
            flash(f"{n} leave day(s) recorded", "ok")
        audit("leave_save", dict(f))
        return redirect(url_for("leaves", month=month))
    rows = g.conn.execute("""SELECT l.*, e.name, e.device_user_id FROM leaves l JOIN employees e ON e.id = l.employee_id
                             WHERE l.leave_date LIKE ? ORDER BY l.leave_date, e.name""", (month + "%",)).fetchall()
    emps = g.conn.execute("SELECT id, name, device_user_id FROM employees WHERE active=1 ORDER BY name").fetchall()
    year = month[:4]
    balance = g.conn.execute("""SELECT e.name, l.leave_type, SUM(CASE WHEN l.half_day THEN 0.5 ELSE 1 END) AS n
                                FROM leaves l JOIN employees e ON e.id=l.employee_id WHERE l.leave_date LIKE ?
                                GROUP BY e.name, l.leave_type ORDER BY e.name""", (year + "%",)).fetchall()
    prev, nxt = month_nav(month)
    return render_template("leaves.html", rows=rows, emps=emps, month=month, prev=prev, nxt=nxt, balance=balance, year=year)


ADJ_LABELS = {"deduction": "Deduction", "tds": "TDS", "allowance": "Allowance", "bonus": "Bonus"}


@app.route("/adjustments", methods=["GET", "POST"])
@pay_required
def adjustments():
    month = cur_month()
    if request.method == "POST":
        require_pay()
        ensure_unlocked(month)
        f = request.form
        back = f.get("back", "")
        back = back if back.startswith("/") and not back.startswith("//") else url_for("adjustments", month=month)
        if f.get("delete"):
            g.conn.execute("DELETE FROM adjustments WHERE id = ? AND kind != 'advance'", (int(f["delete"]),))
            flash("Entry removed", "ok")
        else:
            if f["kind"] not in ("allowance", "bonus", "deduction", "tds"):
                abort(400, "Advance recoveries are set in the Advances section")
            try:
                amount = round(float(re.sub(r"[₹,\s]|/-$|^rs\.?", "", (f.get("amount") or "").lower())), 2)
            except ValueError:
                flash(f"Not saved: '{f.get('amount')}' is not an amount", "error")
                return redirect(back)
            if amount <= 0:
                flash("Not saved: the amount must be more than 0", "error")
                return redirect(back)
            g.conn.execute("INSERT INTO adjustments(employee_id, month, kind, amount, note) VALUES (?,?,?,?,?)",
                           (int(f["employee_id"]), month, f["kind"], amount, f.get("note", "").strip()))
            flash(f"{ADJ_LABELS.get(f['kind'], f['kind'])} of {amount:g} saved", "ok")
        audit("adjustment_save", {k: v for k, v in f.items() if k not in ("csrf", "back")})
        return redirect(back)
    rows = g.conn.execute("""SELECT a.*, e.name, e.device_user_id FROM adjustments a JOIN employees e ON e.id=a.employee_id
                             WHERE a.month = ? ORDER BY e.name""", (month,)).fetchall()
    emps = g.conn.execute("SELECT id, name, device_user_id FROM employees WHERE active=1 ORDER BY name").fetchall()
    ledger = payroll.advance_ledger(g.conn, month)
    names = {e["id"]: e for e in g.conn.execute("SELECT id, name, device_user_id FROM employees")}
    open_adv = sorted(((names[k], v) for k, v in ledger.items() if k in names and (v["outstanding_before"] > 0 or v["this_month"])),
                      key=lambda kv: kv[0]["name"].lower())
    given = g.conn.execute("""SELECT a.*, e.name, e.device_user_id FROM advances a JOIN employees e ON e.id=a.employee_id
                              ORDER BY a.given_date DESC, a.id DESC LIMIT 200""").fetchall()
    prev, nxt = month_nav(month)
    return render_template("adjustments.html", rows=rows, emps=emps, month=month, prev=prev, nxt=nxt, open_adv=open_adv,
                           given=given, locked=payroll.run_status(g.conn, month) == "final", today=dt.date.today().isoformat())


# ------------------------------------------------------------------ changes made on top of machine data

def edited_set(start, end, emp_id=None):
    """(employee_id, date) pairs a person changed - used to highlight cells. Holidays apply to all, so skipped."""
    return {(c["emp"]["id"], c["date"]) for c in chg.collect(g.conn, start, end, emp_id) if c["emp"] and c["kind"] != "month_total"}


@app.route("/changes")
def changes_view():
    month = cur_month()
    start, end = engine.month_range(month)
    emp_id = request.args.get("eid", type=int)
    kind, by = request.args.get("kind", ""), request.args.get("by", "")
    only_pending = request.args.get("pending") == "1"
    allc = chg.collect(g.conn, start, end, emp_id)
    n_pending = sum(1 for c in allc if c["pending"])
    counts = {k: sum(1 for c in allc if c["kind"] == k) for k in chg.KINDS}
    users = sorted({c["by"] for c in allc if c["by"]})
    items = [c for c in allc if (not kind or c["kind"] == kind) and (not by or c["by"] == by) and (not only_pending or c["pending"])]
    cmp = chg.compare(g.conn, items, start, end, g.settings)
    # group by employee-day so the machine vs current view is shown once per day
    groups = {}
    for c in items:
        key = (c["emp"]["id"] if c["emp"] else 0, c["date"])
        grp = groups.setdefault(key, {"emp": c["emp"], "date": c["date"], "items": [], "cmp": cmp.get(key)})
        grp["items"].append(c)
    for key, val in cmp.items():  # days changed only indirectly (shift roster)
        if key not in groups and kind in ("", "roster") and not by and not only_pending:
            emp = next((c["emp"] for c in items if c["emp"] and c["emp"]["id"] == key[0]), None)
            if emp:
                groups[key] = {"emp": emp, "date": key[1], "items": [], "cmp": val}
    order = sorted(groups.values(), key=lambda gr: (gr["date"], (gr["emp"] or {}).get("name", "")), reverse=True)
    emps = g.conn.execute("SELECT id, name, device_user_id FROM employees WHERE active=1 ORDER BY name").fetchall()
    prev, nxt = month_nav(month)
    locked = payroll.run_status(g.conn, month) == "final"
    return render_template("changes.html", groups=order, counts=counts, total=len(allc), month=month, prev=prev, nxt=nxt,
                           emps=emps, users=users, kind=kind, by=by, emp_id=emp_id, KINDS=chg.KINDS, locked=locked,
                           only_pending=only_pending, n_pending=n_pending)


@app.route("/changes/approve", methods=["POST"])
def changes_approve():
    """Admin approves punch fixes / forced statuses made by others (one, or every waiting one of the month)."""
    require_admin()
    f = request.form
    if f.get("all"):
        items = chg.pending_in(g.conn, *engine.month_range(f["month"]), f.get("eid", type=int))
    else:
        items = [{"undo": {"kind": f["kind"], "id": int(f["id"])}}]
    n = approve_changes(items)
    flash(f"Approved {n} change(s)", "ok")
    back = f.get("back", "")
    return redirect(back if back.startswith("/") and not back.startswith("//") else url_for("changes_view"))


def approve_changes(items):
    """Mark waiting changes (items from changes.collect) approved by the current admin. Returns how many."""
    require_admin()
    stamp = (g.user["username"], dt.datetime.now().strftime(TS_FMT))
    n = 0
    for c in items:
        kind, rid = c["undo"]["kind"], c["undo"]["id"]
        table = {"punch_added": "punches", "punch_role": "punches", "status": "day_overrides"}.get(kind) or abort(400)
        n += g.conn.execute(f"UPDATE {table} SET approved_by=?, approved_at=? WHERE id=? AND approved_by IS NULL",
                            (*stamp, rid)).rowcount
    audit("changes_approve", {"n": n, "items": [[c["undo"]["kind"], c["undo"]["id"]] for c in items]})
    return n


@app.route("/changes/undo", methods=["POST"])
@edit_required
def changes_undo():
    """Revert one manual change so the machine's data applies again."""
    f = request.form
    undo_change(f["kind"], int(f["id"]))
    flash("Change undone - the machine's data applies again for that day (attendance recalculated)", "ok")
    back = f.get("back", "")
    return redirect(back if back.startswith("/") and not back.startswith("//") else url_for("changes_view"))


def undo_change(kind, rid):
    require_edit()
    table = {"punch_added": "punches", "punch_role": "punches", "status": "day_overrides", "leave": "leaves",
             "penalty": "late_penalties", "roster": "employee_shifts", "holiday": "holidays",
             "month_total": "month_overrides", "gate_pass": "gate_passes"}.get(kind) or abort(400)
    row = g.conn.execute(f"SELECT * FROM {table} WHERE id = ?", (rid,)).fetchone() or abort(404)
    date = (row["ts"][:10] if table == "punches" else row["month"] + "-01" if table == "month_overrides"
            else row["work_date"] if "work_date" in row.keys()
            else row["leave_date"] if table == "leaves" else row["hdate"] if table == "holidays" else row["from_date"])
    if table == "employee_shifts":
        _ensure_range_unlocked(row["from_date"], row["to_date"])
    else:
        ensure_unlocked(date)
    if kind == "punch_added":
        if row["source"] != "manual":
            abort(400, "Only manually added punches can be removed; machine punches can only be ignored")
        g.conn.execute("DELETE FROM punches WHERE id = ?", (rid,))
    elif kind == "punch_role":
        g.conn.execute("UPDATE punches SET role=NULL, deleted=0, changed_by=NULL, changed_at=NULL, approved_by=NULL, approved_at=NULL "
                       "WHERE id = ?", (rid,))
    else:
        g.conn.execute(f"DELETE FROM {table} WHERE id = ?", (rid,))
    audit("change_undo", {"kind": kind, "id": rid, "date": date, "row": {k: row[k] for k in row.keys() if k != "note"}})


# ------------------------------------------------------------------ payroll

def payroll_rows(month):
    """Finalized months come from the saved snapshot; others are computed live."""
    run, saved = payroll.load_saved(g.conn, month)
    if run and run["status"] == "final":
        return run, sort_rows([{"emp": dict(it["emp"], id=it["employee_id"]), "summary": it["summary"], "pay": it["pay"]} for it in saved])
    return run, sort_rows(payroll.compute_month(g.conn, month))


@app.route("/payroll", methods=["GET", "POST"])
@pay_required
def payroll_view():
    month = cur_month()
    if request.method == "POST":
        require_pay()
        act = request.form.get("action")
        try:
            if act == "finalize":
                waiting = chg.pending_in(g.conn, *engine.month_range(month))
                if waiting:
                    raise ValueError(f"{len(waiting)} attendance fix(es) in {month} still wait for an admin's approval - "
                                     "approve or reject them on the Changes page before finalizing.")
            if act in ("save", "finalize"):
                _, n = payroll.save_run(g.conn, month, g.user["username"], finalize=(act == "finalize"))
                flash(f"Payroll {month} {'finalized and locked' if act == 'finalize' else 'saved as draft'} ({n} employees)", "ok")
            elif act == "reopen":
                g.conn.execute("UPDATE payroll_runs SET status='draft' WHERE month=?", (month,))
                audit("payroll_reopen", month)
                flash(f"Payroll {month} reopened", "ok")
        except ValueError as e:
            flash(str(e), "error")
        return redirect(url_for("payroll_view", month=month))
    run, rows = payroll_rows(month)
    totals = {k: sum(r["pay"][k] for r in rows) for k in ("basic", "ot_pay", "allowance", "bonus", "gross", "pf", "esi",
                                                          "advance", "tds", "other_deduction", "total_deductions", "net")}
    attach_cash_paid(rows, month)
    attach_bank_paid(rows, month)
    totals["esi_employer"] = sum(r["pay"].get("esi_employer", 0) for r in rows)
    totals["bank"] = sum(r["pay"].get("bank", r["pay"]["net"]) for r in rows)
    totals["cash"] = sum(r["pay"].get("cash", 0) for r in rows)
    unpriced = [r for r in rows if not r["pay"]["rate"]]
    checks = month_checks_map(month)
    for r in rows:
        r["att_checked"] = checks.get(r["emp"]["id"], {}).get("attendance")
        bank_due, cash_due = r["pay"].get("bank", r["pay"]["net"]) > 0, r["pay"].get("cash", 0) > 0
        r["bank_done"] = bool(r["bank_paid"] and r["bank_paid"]["status"] == "paid")
        r["all_done"] = bool(r["att_checked"] and (r["bank_done"] or not bank_due) and (r["cash_paid"] or not cash_due))
    progress = {"att": sum(1 for r in rows if r["att_checked"]),
                "bank": sum(1 for r in rows if r["bank_done"]), "bank_due": sum(1 for r in rows if r["pay"].get("bank", r["pay"]["net"]) > 0),
                "cash": sum(1 for r in rows if r["cash_paid"]), "cash_due": sum(1 for r in rows if r["pay"].get("cash", 0) > 0),
                "done": sum(1 for r in rows if r["all_done"]), "waiting": len(chg.pending_in(g.conn, *engine.month_range(month)))}
    prev, nxt = month_nav(month)
    return render_template("payroll.html", rows=rows, run=run, month=month, totals=totals, prev=prev, nxt=nxt, unpriced=unpriced,
                           progress=progress)


@app.route("/payslip/<int:eid>")
@pay_required
def payslip(eid):
    month = cur_month()
    _, rows = payroll_rows(month)
    rows = [r for r in rows if r["emp"]["id"] == eid]
    if not rows:
        abort(404, "No payroll data for this employee in this month")
    return render_template("payslips.html", rows=rows, month=month)


@app.route("/payslips")
@pay_required
def payslips():
    month = cur_month()
    _, rows = payroll_rows(month)
    return render_template("payslips.html", rows=[r for r in rows if r["pay"]["net"] or r["summary"]["payable_days"]], month=month)


# ------------------------------------------------------------------ exports

def csv_response(name, header, rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={name}"})


PAY_COLS = [("Emp ID", lambda r: r["emp"]["device_user_id"]), ("Name", lambda r: r["emp"]["name"]),
            ("Department", lambda r: r["emp"].get("department", "")), ("Salary Type", lambda r: r["pay"]["salary_type"]),
            ("Rate", lambda r: r["pay"]["rate"]), ("Present", lambda r: r["summary"].get("cnt_P", 0)),
            ("Half Days", lambda r: r["summary"].get("cnt_HD", 0)), ("Absent", lambda r: r["summary"].get("cnt_A", 0)),
            ("Weekly Off", lambda r: r["summary"].get("cnt_WO", 0)), ("Worked on Off", lambda r: r["summary"].get("cnt_WOP", 0) + r["summary"].get("cnt_HP", 0)),
            ("Leaves", lambda r: r["summary"].get("leave_credit", 0)), ("Missing Punch", lambda r: r["summary"].get("cnt_MP", 0)),
            ("Late Marks", lambda r: r["summary"].get("late_count", 0)), ("Payable Days", lambda r: r["summary"]["payable_days"]),
            ("Worked Hrs", lambda r: round(r["summary"]["worked_min"] / 60, 2)), ("OT Hrs", lambda r: r["pay"]["ot_hours"]),
            ("Basic Earned", lambda r: r["pay"]["basic"]), ("OT Pay", lambda r: r["pay"]["ot_pay"]),
            ("Allowance", lambda r: r["pay"]["allowance"]), ("Bonus", lambda r: r["pay"]["bonus"]), ("Gross", lambda r: r["pay"]["gross"]),
            ("PF", lambda r: r["pay"]["pf"]), ("ESI", lambda r: r["pay"]["esi"]), ("Advance", lambda r: r["pay"]["advance"]),
            ("TDS", lambda r: r["pay"]["tds"]), ("Other Ded.", lambda r: r["pay"]["other_deduction"]),
            ("Total Ded.", lambda r: r["pay"]["total_deductions"]), ("Net Pay", lambda r: r["pay"]["net"]),
            ("Bank", lambda r: r["emp"].get("bank_name", "")), ("Account", lambda r: r["emp"].get("bank_account", "")),
            ("IFSC", lambda r: r["emp"].get("ifsc", ""))]


def xlsx_response(name, sheets):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    wb = Workbook()
    wb.remove(wb.active)
    for title, header, rows in sheets:
        ws = wb.create_sheet(title[:31])
        ws.append(header)
        for c in ws[1]:
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor="1F4E79")
        for r in rows:
            ws.append(list(r))
        ws.freeze_panes = "C2"
        for col in ws.columns:
            width = max(len(str(c.value or "")) for c in col)
            ws.column_dimensions[col[0].column_letter].width = min(max(width + 2, 5), 30)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=name,
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/export/payroll.<fmt>")
@pay_required
def export_payroll(fmt):
    month = cur_month()
    _, rows = payroll_rows(month)
    header = [c[0] for c in PAY_COLS]
    data = [[f(r) for _, f in PAY_COLS] for r in rows]
    if fmt == "csv":
        return csv_response(f"payroll_{month}.csv", header, data)
    return xlsx_response(f"payroll_{month}.xlsx", [(f"Payroll {month}", header, data)])


def report_rows(month, eid=None):
    """Live day tables; for a finalized month the frozen summary/pay snapshot is used for the money."""
    rows = sort_rows(payroll.compute_month(g.conn, month, employee_ids={eid} if eid else None))
    run, saved = payroll.load_saved(g.conn, month)
    if run and run["status"] == "final":
        snap = {it["employee_id"]: it for it in saved}
        for r in rows:
            if r["emp"]["id"] in snap:
                r["summary"], r["pay"] = snap[r["emp"]["id"]]["summary"], snap[r["emp"]["id"]]["pay"]
    return run, rows


@app.route("/reports/attendance")
def attendance_report():
    """Printable attendance statement per employee, with the salary calculation written out."""
    month = cur_month()
    eid = request.args.get("eid", type=int)
    run, rows = report_rows(month, eid)
    if not eid:
        rows = [r for r in rows if r["summary"]["worked_min"] or r["summary"]["payable_days"]]
    for r in rows:
        r["calc"] = reports.calc_lines(r, g.settings, g.settings.get("currency", "₹")) if can_pay() else []
        r["credit"] = [reports.day_credit(d, r["summary"].get("wo_paid", 1)) for d in r["days"]]
    return render_template("attendance_report.html", rows=rows, month=month, run=run)


@app.route("/export/payroll_formulas.xlsx")
@pay_required
def export_formula_xlsx():
    month = cur_month()
    eid = request.args.get("eid", type=int)
    _, rows = report_rows(month, eid)
    buf = reports.build_workbook(rows, month, g.settings, g.settings.get("company_name", ""))
    name = f"payroll_formulas_{month}" + (f"_{rows[0]['emp']['device_user_id']}" if eid and rows else "") + ".xlsx"
    return send_file(buf, as_attachment=True, download_name=name,
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/export/bank.csv")
@pay_required
def export_bank():
    month = cur_month()
    _, rows = payroll_rows(month)
    rows = attach_bank_paid(rows, month)
    bp = lambda r, k: (r["bank_paid"] or {}).get(k, "")
    return csv_response(f"bank_transfer_{month}.csv", ["Emp ID", "Name", "Bank", "Account No", "IFSC", "Amount",
                                                       "Status", "Paid on", "UTR / reference", "Amount paid"],
                        [[r["emp"]["device_user_id"], r["emp"]["name"], r["emp"].get("bank_name", ""), r["emp"].get("bank_account", ""),
                          r["emp"].get("ifsc", ""), r["pay"].get("bank", r["pay"]["net"]),
                          BANK_STATUS.get(bp(r, "status"), "Not paid yet"), bp(r, "paid_on"), bp(r, "reference"), bp(r, "amount")]
                         for r in rows if r["pay"].get("bank", r["pay"]["net"]) > 0 or r["bank_paid"]])


@app.route("/export/cash.csv")
@pay_required
def export_cash():
    month = cur_month()
    _, rows = payroll_rows(month)
    rows = attach_cash_paid(rows, month)
    return csv_response(f"cash_payments_{month}.csv",
                        ["Emp ID", "Name", "Department", "Net pay", "By bank", "Cash (calculated)", "Cash paid", "Difference", "Note", "Signature"],
                        [[r["emp"]["device_user_id"], r["emp"]["name"], r["emp"].get("department", ""), r["pay"]["net"],
                          r["pay"].get("bank", r["pay"]["net"]), r["pay"].get("cash", 0),
                          r["cash_paid"]["paid_amount"] if r["cash_paid"] else "", r["cash_diff"] if r["cash_paid"] else "",
                          r["cash_paid"]["note"] if r["cash_paid"] else "", ""]
                         for r in rows if r["pay"].get("cash", 0) > 0 or r["cash_paid"]])


BANK_STATUS = {"paid": "Paid", "failed": "Failed / returned"}


def bank_paid_map(month, employee_ids=None):
    """{employee_id: row} of bank transfers recorded for the month."""
    q, args = "SELECT * FROM bank_payments WHERE month = ?", [month]
    if employee_ids:
        q += f" AND employee_id IN ({','.join('?' * len(employee_ids))})"
        args += list(employee_ids)
    return {r["employee_id"]: dict(r) for r in g.conn.execute(q, args)}


def attach_bank_paid(rows, month):
    paid = bank_paid_map(month)
    for r in rows:
        bp = paid.get(r["emp"]["id"])
        r["bank_paid"] = bp
        r["bank_diff"] = round(bp["amount"] - r["pay"].get("bank", r["pay"]["net"]), 2) if bp and bp["status"] == "paid" else None
    return rows


def parse_amount(text):
    clean = re.sub(r"[₹,\s]|/-$|^rs\.?", "", (text or "").strip().lower())
    try:
        return round(float(clean), 2)
    except ValueError:
        raise ValueError(f"'{text}' is not an amount") from None


def save_bank_paid(eid, month, amount, paid_on, reference="", status="paid", note=""):
    """Record that the month's bank transfer went through (or failed). Allowed after finalizing: it does not change pay."""
    if status not in BANK_STATUS:
        raise ValueError("unknown status")
    if amount < 0:
        raise ValueError("negative amount")
    dt.date.fromisoformat(paid_on)
    g.conn.execute("""INSERT INTO bank_payments(employee_id, month, amount, paid_on, reference, status, note, created_by, created_at)
                      VALUES (?,?,?,?,?,?,?,?,?)
                      ON CONFLICT(employee_id, month) DO UPDATE SET amount=excluded.amount, paid_on=excluded.paid_on,
                      reference=excluded.reference, status=excluded.status, note=excluded.note,
                      created_by=excluded.created_by, created_at=excluded.created_at""",
                   (eid, month, amount, paid_on, (reference or "").strip(), status, (note or "").strip(), g.user["username"],
                    dt.datetime.now().strftime(TS_FMT)))
    audit("bank_paid", {"emp": eid, "month": month, "amount": amount, "paid_on": paid_on, "ref": reference, "status": status})


@app.route("/payroll/bank", methods=["GET", "POST"])
@pay_required
def bank_sheet():
    """Bank transfers of the month: mark employees paid (date + UTR) once the bank confirms, or failed."""
    month = cur_month()
    _, rows = payroll_rows(month)
    if request.method == "POST":
        f = request.form
        calc = {r["emp"]["id"]: r["pay"].get("bank", r["pay"]["net"]) for r in rows}
        ids = [int(x) for x in f.getlist("sel")]
        if not ids:
            flash("Tick the employees first", "error")
            return redirect(url_for("bank_sheet", month=month))
        action = f.get("action", "paid")
        if action == "clear":
            n = sum(g.conn.execute("DELETE FROM bank_payments WHERE employee_id=? AND month=?", (i, month)).rowcount for i in ids)
            audit("bank_paid_clear", {"month": month, "emps": ids})
            flash(f"Bank payment record removed for {n} employee(s)", "ok")
            return redirect(url_for("bank_sheet", month=month))
        paid_on = f.get("paid_on") or dt.date.today().isoformat()
        n, errors = 0, []
        for i in ids:
            try:
                amt = parse_amount(f.get(f"amt_{i}")) if (f.get(f"amt_{i}") or "").strip() else round(calc.get(i, 0), 2)
                save_bank_paid(i, month, amt, paid_on, f.get(f"ref_{i}") or f.get("reference", ""), action, f.get("note", ""))
                n += 1
            except ValueError as e:
                errors.append(f"#{i}: {e}")
        flash(f"{n} employee(s) marked {BANK_STATUS.get(action, action).lower()} on {paid_on}"
              + (f"; not saved: {', '.join(errors)}" if errors else ""), "error" if errors else "ok")
        return redirect(url_for("bank_sheet", month=month))
    paid = bank_paid_map(month)
    rows = attach_bank_paid([r for r in rows if r["pay"].get("bank", r["pay"]["net"]) > 0 or r["emp"]["id"] in paid], month)
    done = [r for r in rows if r["bank_paid"] and r["bank_paid"]["status"] == "paid"]
    return render_template("bank_sheet.html", rows=rows, month=month,
                           calc_total=sum(r["pay"].get("bank", r["pay"]["net"]) for r in rows),
                           paid_total=sum(r["bank_paid"]["amount"] for r in done), n_paid=len(done),
                           n_failed=sum(1 for r in rows if r["bank_paid"] and r["bank_paid"]["status"] == "failed"),
                           today=dt.date.today().isoformat(), BANK_STATUS=BANK_STATUS)


@app.route("/employees/<int:eid>/esi_edit", methods=["POST"])
@pay_required
def esi_edit(eid):
    """Employee ESI deduction for a month entered by hand (the calculated amount is kept for comparison)."""
    emp = g.conn.execute("SELECT * FROM employees WHERE id = ?", (eid,)).fetchone() or abort(404)
    f = request.form
    month = f["month"]
    dt.datetime.strptime(month, "%Y-%m")
    ensure_unlocked(month)
    back = f.get("back", "")
    back = back if back.startswith("/") and not back.startswith("//") else url_for("att_employee", eid=eid, month=month)
    if f.get("action") == "clear" or not (f.get("amount") or "").strip():
        n = g.conn.execute("DELETE FROM esi_overrides WHERE employee_id=? AND month=?", (eid, month)).rowcount
        if n:
            audit("esi_edit_clear", {"emp": eid, "month": month})
        flash(f"ESI for {emp['name']} {month} back to the calculated amount" if n else "Enter the ESI amount to deduct",
              "ok" if n else "error")
        return redirect(back)
    try:
        amount = parse_amount(f["amount"])
    except ValueError as e:
        flash(f"Not saved: {e}", "error")
        return redirect(back)
    if amount < 0:
        flash("Not saved: ESI cannot be negative", "error")
        return redirect(back)
    reason = (f.get("reason") or "").strip() or "manual edit"
    rows = [r for r in payroll.compute_month(g.conn, month, employee_ids={eid})]
    calc = rows[0]["pay"].get("esi_calc", rows[0]["pay"]["esi"]) if rows else None
    g.conn.execute("""INSERT INTO esi_overrides(employee_id, month, amount, reason, created_by, created_at) VALUES (?,?,?,?,?,?)
                      ON CONFLICT(employee_id, month) DO UPDATE SET amount=excluded.amount, reason=excluded.reason,
                      created_by=excluded.created_by, created_at=excluded.created_at""",
                   (eid, month, amount, reason, g.user["username"], dt.datetime.now().strftime(TS_FMT)))
    audit("esi_edit", {"emp": eid, "month": month, "calculated": calc, "edited": amount, "reason": reason})
    flash(f"ESI deduction for {emp['name']} {month} saved: {amount:g} deducted"
          + (f" (calculated {calc:g})" if calc is not None and abs(amount - calc) >= 0.005 else ""), "ok")
    return redirect(back)


@app.route("/employees/<int:eid>/esi_apply", methods=["POST"])
@pay_required
def esi_apply(eid):
    """From the ESI calculator: pay by bank this month = ESI wages - employee share; ESI deduction = employee share."""
    emp = g.conn.execute("SELECT * FROM employees WHERE id = ?", (eid,)).fetchone() or abort(404)
    f = request.form
    month = f["month"]
    dt.datetime.strptime(month, "%Y-%m")
    ensure_unlocked(month)
    back = f.get("back", "")
    back = back if back.startswith("/") and not back.startswith("//") else url_for("att_employee", eid=eid, month=month)
    try:
        bank, esi = parse_amount(f.get("bank_amount")), parse_amount(f.get("esi_amount"))
    except ValueError as e:
        flash(f"Not saved: {e}", "error")
        return redirect(back)
    if bank < 0 or esi < 0:
        flash("Not saved: amounts cannot be negative", "error")
        return redirect(back)
    now, user = dt.datetime.now().strftime(TS_FMT), g.user["username"]
    g.conn.execute("""INSERT INTO pay_splits(employee_id, month, bank_amount, note, created_by, created_at) VALUES (?,?,?,?,?,?)
                      ON CONFLICT(employee_id, month) DO UPDATE SET bank_amount=excluded.bank_amount, note=excluded.note,
                      created_by=excluded.created_by, created_at=excluded.created_at""",
                   (eid, month, bank, "from ESI calculator", user, now))
    g.conn.execute("""INSERT INTO esi_overrides(employee_id, month, amount, reason, created_by, created_at) VALUES (?,?,?,?,?,?)
                      ON CONFLICT(employee_id, month) DO UPDATE SET amount=excluded.amount, reason=excluded.reason,
                      created_by=excluded.created_by, created_at=excluded.created_at""",
                   (eid, month, esi, "from ESI calculator", user, now))
    audit("esi_apply", {"emp": eid, "month": month, "bank": bank, "esi": esi})
    cur = g.settings.get("currency", "₹")
    flash(f"{emp['name']} {month}: {cur}{bank:,.2f} by bank, ESI deduction {cur}{esi:,.2f}; the rest of the net pay in cash", "ok")
    return redirect(back)


@app.route("/employees/<int:eid>/bank_paid", methods=["POST"])
@pay_required
def bank_paid(eid):
    emp = g.conn.execute("SELECT * FROM employees WHERE id = ?", (eid,)).fetchone() or abort(404)
    f = request.form
    month = f["month"]
    dt.datetime.strptime(month, "%Y-%m")
    back = f.get("back", "")
    back = back if back.startswith("/") and not back.startswith("//") else url_for("att_employee", eid=eid, month=month)
    if f.get("action") == "clear":
        g.conn.execute("DELETE FROM bank_payments WHERE employee_id=? AND month=?", (eid, month))
        audit("bank_paid_clear", {"month": month, "emps": [eid]})
        flash(f"Bank payment record for {emp['name']} {month} removed", "ok")
        return redirect(back)
    try:
        if (f.get("amount") or "").strip():
            amount = parse_amount(f["amount"])
        else:
            rows = [r for r in payroll_rows(month)[1] if r["emp"]["id"] == eid]
            amount = round(rows[0]["pay"].get("bank", rows[0]["pay"]["net"]), 2) if rows else 0
        status = f.get("action") if f.get("action") in BANK_STATUS else "paid"
        save_bank_paid(eid, month, amount, f.get("paid_on") or dt.date.today().isoformat(), f.get("reference", ""), status,
                       f.get("note", ""))
        flash(f"Bank payment of {amount:g} to {emp['name']} for {month} marked {BANK_STATUS[status].lower()}", "ok")
    except ValueError as e:
        flash(f"Not saved: {e}", "error")
    return redirect(back)


def month_checks_map(month):
    """{employee_id: {kind: row}} of the month's one-click marks (attendance checked)."""
    res = defaultdict(dict)
    for r in g.conn.execute("SELECT * FROM month_checks WHERE month = ?", (month,)):
        res[r["employee_id"]][r["kind"]] = dict(r)
    return res


@app.route("/employees/<int:eid>/month_check", methods=["POST"])
def month_check(eid):
    """One-click marks for an employee's month: attendance checked, cash paid, bank amount paid. action=clear undoes.
    Cash / bank record the calculated amount with today's date (the Cash and Bank sheets take other amounts)."""
    emp = g.conn.execute("SELECT * FROM employees WHERE id = ?", (eid,)).fetchone() or abort(404)
    f = request.form
    month, what, clear = f["month"], f.get("what"), f.get("action") == "clear"
    dt.datetime.strptime(month, "%Y-%m")
    back = f.get("back", "")
    back = back if back.startswith("/") and not back.startswith("//") else url_for("att_employee", eid=eid, month=month)
    now = dt.datetime.now().strftime(TS_FMT)
    if what == "attendance":
        require_edit()
        if clear:
            g.conn.execute("DELETE FROM month_checks WHERE employee_id=? AND month=? AND kind='attendance'", (eid, month))
            flash(f"{emp['name']} {month}: attendance no longer marked checked", "ok")
        else:
            g.conn.execute("""INSERT OR REPLACE INTO month_checks(employee_id, month, kind, done_by, done_at)
                              VALUES (?,?,'attendance',?,?)""", (eid, month, g.user["username"], now))
            flash(f"{emp['name']} {month}: attendance checked", "ok")
        audit("month_check", {"emp": eid, "month": month, "what": what, "clear": clear})
        return redirect(back)
    require_pay()
    if what not in ("cash", "bank"):
        abort(400)
    rows = [r for r in payroll_rows(month)[1] if r["emp"]["id"] == eid]
    pay = rows[0]["pay"] if rows else {"net": 0}
    try:
        if what == "cash":
            if clear:
                old = g.conn.execute("SELECT * FROM cash_payments WHERE employee_id=? AND month=?", (eid, month)).fetchone()
                if old and old["carried_month"]:
                    raise ValueError(f"the difference was already carried to {old['carried_month']}; undo that first")
                g.conn.execute("DELETE FROM cash_payments WHERE employee_id=? AND month=?", (eid, month))
                flash(f"{emp['name']} {month}: cash no longer marked paid", "ok")
            else:
                amount = round(pay.get("cash", 0), 2)
                if amount <= 0:
                    raise ValueError("no cash is due this month")
                save_cash_paid(eid, month, f"{amount:.2f}", "marked paid")
                flash(f"{emp['name']} {month}: cash {amount:,.2f} marked paid", "ok")
        else:
            if clear:
                g.conn.execute("DELETE FROM bank_payments WHERE employee_id=? AND month=?", (eid, month))
                flash(f"{emp['name']} {month}: bank amount no longer marked paid", "ok")
            else:
                amount = round(pay.get("bank", pay["net"]), 2)
                if amount <= 0:
                    raise ValueError("no bank amount is due this month")
                save_bank_paid(eid, month, amount, dt.date.today().isoformat())
                flash(f"{emp['name']} {month}: bank amount {amount:,.2f} marked paid", "ok")
        audit("month_check", {"emp": eid, "month": month, "what": what, "clear": clear})
    except ValueError as e:
        flash(f"Not saved: {e}", "error")
    return redirect(back)


def cash_paid_map(month, employee_ids=None):
    """{employee_id: row} of cash actually paid for the month."""
    q, args = "SELECT * FROM cash_payments WHERE month = ?", [month]
    if employee_ids:
        q += f" AND employee_id IN ({','.join('?' * len(employee_ids))})"
        args += list(employee_ids)
    return {r["employee_id"]: dict(r) for r in g.conn.execute(q, args)}


def attach_cash_paid(rows, month):
    paid = cash_paid_map(month)
    for r in rows:
        cp = paid.get(r["emp"]["id"])
        r["cash_paid"] = cp
        r["cash_diff"] = round(cp["paid_amount"] - r["pay"].get("cash", 0), 2) if cp else None
    return rows


def save_cash_paid(eid, month, text, note=""):
    """Record (or clear, if blank) the cash actually paid. Allowed after finalizing: it does not change the calculation."""
    text = (text or "").strip()
    if not text:
        n = g.conn.execute("DELETE FROM cash_payments WHERE employee_id=? AND month=? AND carried_month IS NULL", (eid, month)).rowcount
        return n
    clean = re.sub(r"[₹,\s]|/-$|^rs\.?", "", text.lower())
    try:
        amount = round(float(clean), 2)   # any amount (rounded off or not), to the paisa
    except ValueError:
        raise ValueError(f"'{text}' is not an amount") from None
    if amount < 0:
        raise ValueError("negative")
    old = g.conn.execute("SELECT * FROM cash_payments WHERE employee_id=? AND month=?", (eid, month)).fetchone()
    if old and old["carried_month"] and abs(old["paid_amount"] - amount) > 0.005:
        raise ValueError(f"difference already carried to {old['carried_month']}; undo that adjustment first")
    g.conn.execute("""INSERT INTO cash_payments(employee_id, month, paid_amount, note, created_by, created_at) VALUES (?,?,?,?,?,?)
                      ON CONFLICT(employee_id, month) DO UPDATE SET paid_amount=excluded.paid_amount, note=excluded.note,
                      created_by=excluded.created_by, created_at=excluded.created_at""",
                   (eid, month, amount, note, g.user["username"], dt.datetime.now().strftime(TS_FMT)))
    audit("cash_paid", {"emp": eid, "month": month, "paid": amount, "note": note})
    return 1


@app.route("/payroll/cash", methods=["GET", "POST"])
@pay_required
def cash_sheet():
    """Printable cash distribution sheet: calculated cash, cash actually paid, difference, signature."""
    month = cur_month()
    if request.method == "POST":
        f = request.form
        n, errors = 0, []
        for eid in f.getlist("eid"):
            try:
                n += save_cash_paid(int(eid), month, f.get(f"paid_{eid}"), f.get(f"note_{eid}", "").strip())
            except ValueError as e:
                errors.append(f"#{eid}: {e}")
        flash(f"Saved cash paid for {n} employee(s)" + (f"; not saved: {', '.join(errors)}" if errors else ""),
              "error" if errors else "ok")
        return redirect(url_for("cash_sheet", month=month))
    _, rows = payroll_rows(month)
    paid = cash_paid_map(month)
    rows = attach_cash_paid([r for r in rows if r["pay"].get("cash", 0) > 0 or r["emp"]["id"] in paid], month)
    return render_template("cash_sheet.html", rows=rows, month=month, total=sum(r["pay"].get("cash", 0) for r in rows),
                           total_paid=sum(r["cash_paid"]["paid_amount"] for r in rows if r["cash_paid"]),
                           next_month=month_nav(month)[1])


@app.route("/employees/<int:eid>/cash_paid", methods=["POST"])
@pay_required
def cash_paid(eid):
    emp = g.conn.execute("SELECT * FROM employees WHERE id = ?", (eid,)).fetchone() or abort(404)
    f = request.form
    month = f["month"]
    back = f.get("back", "")
    back = back if back.startswith("/") and not back.startswith("//") else url_for("att_employee", eid=eid, month=month)
    text = (f.get("paid_amount") or "").strip()
    had = g.conn.execute("SELECT 1 FROM cash_payments WHERE employee_id=? AND month=?", (eid, month)).fetchone()
    if not text and not had:
        flash("Type the cash amount actually paid in the 'Paid' box, then Save (the grey number is only the calculated amount)", "error")
        return redirect(back)
    try:
        save_cash_paid(eid, month, text, f.get("note", "").strip())
        flash(f"Cash paid to {emp['name']} for {month} saved" if text else f"Cash paid record for {emp['name']} {month} removed", "ok")
    except ValueError as e:
        flash(f"Not saved: {e}", "error")
    return redirect(back)


@app.route("/employees/<int:eid>/cash_carry", methods=["POST"])
@pay_required
def cash_carry(eid):
    """Carry the difference between cash paid and calculated cash into next month's pay."""
    emp = g.conn.execute("SELECT * FROM employees WHERE id = ?", (eid,)).fetchone() or abort(404)
    f = request.form
    month = f["month"]
    nxt = month_nav(month)[1]
    back = f.get("back", "")
    back = back if back.startswith("/") and not back.startswith("//") else url_for("att_employee", eid=eid, month=month)
    cp = g.conn.execute("SELECT * FROM cash_payments WHERE employee_id=? AND month=?", (eid, month)).fetchone()
    rows = attach_cash_paid([r for r in payroll_rows(month)[1] if r["emp"]["id"] == eid], month)
    if not cp or not rows or cp["carried_month"]:
        flash("Nothing to carry (no cash payment recorded, or already carried)", "error")
        return redirect(back)
    ensure_unlocked(nxt)
    diff = rows[0]["cash_diff"]
    if abs(diff) < 0.005:
        flash("Cash paid equals the calculated cash - nothing to carry", "ok")
        return redirect(back)
    kind, amount = ("allowance", -diff) if diff < 0 else ("deduction", diff)
    g.conn.execute("INSERT INTO adjustments(employee_id, month, kind, amount, note) VALUES (?,?,?,?,?)",
                   (eid, nxt, kind, round(amount, 2), f"cash {'short-paid' if diff < 0 else 'over-paid'} in {month}"))
    g.conn.execute("UPDATE cash_payments SET carried_month=? WHERE id=?", (nxt, cp["id"]))
    audit("cash_carry", {"emp": eid, "from": month, "to": nxt, "kind": kind, "amount": amount})
    flash(f"{emp['name']}: {abs(diff):,.2f} {'added to' if diff < 0 else 'deducted from'} {nxt} pay", "ok")
    return redirect(back)


def esi_rows(month):
    _, rows = payroll_rows(month)
    covered = [r for r in rows if r["pay"].get("esi_covered")]
    out = [r for r in rows if not r["pay"].get("esi_covered") and r["pay"].get("esi_wages", 0) > 0
           and payroll.esi_applicable(r["emp"], g.settings)]
    return covered, out


@app.route("/reports/esi")
@pay_required
def esi_report():
    """Monthly ESI contribution statement (employee 0.75% + employer 3.25% on wages u/s 2(88))."""
    month = cur_month()
    covered, out = esi_rows(month)
    for r in covered:   # the statement shows the contribution worked out on the wages; a hand-edited deduction is marked
        r["pay"] = dict(r["pay"], esi_deducted=r["pay"]["esi"], esi=r["pay"].get("esi_calc", r["pay"]["esi"]))
    tot = {k: sum(r["pay"].get(k, 0) for r in covered) for k in ("esi_wages", "esi", "esi_employer")}
    y, m = map(int, month.split("-"))
    due = dt.date(y + (m == 12), 1 if m == 12 else m + 1, 15)
    period = payroll.contribution_period(month)
    prev, nxt = month_nav(month)
    return render_template("esi_report.html", covered=covered, out=out, tot=tot, month=month, due=due, period=period,
                           prev=prev, nxt=nxt)


@app.route("/export/esic_mc.csv")
@pay_required
def export_esic_mc():
    """Monthly contribution file in the ESIC portal's upload layout (IP number, name, days, wages, reason code)."""
    month = cur_month()
    covered, _ = esi_rows(month)
    return csv_response(f"esic_monthly_contribution_{month}.csv",
                        ["IP Number (10 Digits)", "IP Name (Only alphabets and space)", "No of Days for which wages paid/payable during the month",
                         "Total Monthly Wages", "Reason Code for Zero workings days", "Last Working Day"],
                        [[r["emp"].get("esi_no", ""), "".join(ch for ch in r["emp"]["name"] if ch.isalpha() or ch == " ").strip(),
                          int(r["summary"]["payable_days"]) if float(r["summary"]["payable_days"]).is_integer() else r["summary"]["payable_days"],
                          int(round(r["pay"]["esi_wages"])), "" if r["summary"]["payable_days"] else "0", ""] for r in covered])


@app.route("/export/muster.xlsx")
def export_muster():
    month = cur_month()
    rows = sort_rows(payroll.compute_month(g.conn, month))
    start, end = engine.month_range(month)
    dates = [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]
    header = ["Emp ID", "Name"] + [d.strftime("%d %a") for d in dates] + ["Present", "Half", "Absent", "WO", "WOP", "MP", "Payable", "Worked Hrs", "OT Hrs"]
    status_rows, hours_rows = [], []
    for r in rows:
        s = r["summary"]
        tail = [s.get("cnt_P", 0), s.get("cnt_HD", 0), s.get("cnt_A", 0), s.get("cnt_WO", 0), s.get("cnt_WOP", 0),
                s.get("cnt_MP", 0), s["payable_days"], round(s["worked_min"] / 60, 2), round(s["ot_min"] / 60, 2)]
        status_rows.append([r["emp"]["device_user_id"], r["emp"]["name"]] + [d["status"] for d in r["days"]] + tail)
        hours_rows.append([r["emp"]["device_user_id"], r["emp"]["name"]] +
                          [(f"{d['in']:%H:%M}-{d['out']:%H:%M} ({engine.fmt_min(d['worked_min'])})" if d["in"] and d["out"]
                            else (f"{d['in']:%H:%M} ?" if d["in"] else "")) for d in r["days"]] + tail)
    return xlsx_response(f"muster_{month}.xlsx", [("Status", header, status_rows), ("In-Out Hours", header, hours_rows)])


@app.route("/export/punches.csv")
def export_punches():
    month = cur_month()
    rows = g.conn.execute("""SELECT p.device_user_id, e.name, p.ts, p.source, p.deleted FROM punches p
                             LEFT JOIN employees e ON e.device_user_id = p.device_user_id WHERE p.ts LIKE ? ORDER BY p.ts""",
                          (month + "%",)).fetchall()
    return csv_response(f"punches_{month}.csv", ["Emp ID", "Name", "Timestamp", "Source", "Deleted"], [list(r) for r in rows])


# ------------------------------------------------------------------ settings / users / audit

# Number settings: (lowest, highest, may be blank)
SETTINGS_NUMBERS = {
    "fixed_month_days": (1, 31, False), "late_marks_per_halfday": (0, 100, False), "dedup_seconds": (0, 3600, False),
    "pf_rate": (0, 100, False), "pf_wage_ceiling": (0, 10**7, False), "esi_rate": (0, 100, False),
    "esi_gross_ceiling": (0, 10**7, False), "min_wage_monthly": (0, 10**7, True), "esi_employer_rate": (0, 100, False),
    "esi_disabled_ceiling": (0, 10**7, False), "esi_low_wage_daily": (0, 10**6, False), "auto_sync_minutes": (0, 1440, False),
    "max_duty_hours": (1, 72, False), "long_duty_flag_hours": (1, 72, False), "late_penalty_per_mark_min": (0, 1440, False),
    "late_penalty_factor": (0, 100, False),
}
SETTINGS_LABELS = {
    "fixed_month_days": "Fixed days", "late_marks_per_halfday": "Late marks per ½-day cut", "dedup_seconds": "Ignore repeat punches",
    "pf_rate": "Employee PF %", "pf_wage_ceiling": "PF wage ceiling", "esi_rate": "Employee ESI %", "esi_gross_ceiling": "ESI wage ceiling",
    "min_wage_monthly": "Legal minimum wage", "esi_employer_rate": "Employer ESI %", "esi_disabled_ceiling": "ESI ceiling, disability",
    "esi_low_wage_daily": "ESI low-wage limit", "auto_sync_minutes": "Auto-sync minutes", "max_duty_hours": "Longest duty",
    "long_duty_flag_hours": "Flag duties longer than", "late_penalty_per_mark_min": "Fixed OT minutes per late day",
    "late_penalty_factor": "Plus × minutes late",
}


@app.route("/settings", methods=["GET", "POST"])
def settings_view():
    if request.method == "POST":
        require_admin()
        f = request.form
        act = f.get("action")
        if act == "settings":
            bad = []
            for k in db.DEFAULT_SETTINGS:
                if k in f:
                    v = f[k].strip()
                    if k in SETTINGS_NUMBERS:      # a mistyped number would break every calculation: keep the old value
                        lo, hi, blank_ok = SETTINGS_NUMBERS[k]
                        try:
                            ok = (v == "" and blank_ok) or (lo <= float(v) <= hi)
                        except ValueError:
                            ok = False
                        if not ok:
                            bad.append(f"{SETTINGS_LABELS.get(k, k)} ('{v}')")
                            continue
                    if k == "company_name" and not v:
                        bad.append("Company name (empty)")
                        continue
                    g.conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)", (k, v))
            for k in ("weekly_off_paid_monthly", "weekly_off_paid_daily", "sandwich_rule", "sandwich_paid_leave", "short_day_rule",
                      "salary_components"):
                g.conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)", (k, "1" if f.get(k) else "0"))
            audit("settings_save", {k: f[k] for k in f if k != "csrf"})
            if bad:
                flash("Saved, except these (not a valid number - old value kept): " + "; ".join(bad), "error")
            else:
                flash("Settings saved", "ok")
        elif act == "shopfloor_token":
            g.conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('shopfloor_token', ?)",
                           ("" if f.get("off") else secrets.token_urlsafe(24),))
            audit("shopfloor_token", "switched off" if f.get("off") else "new token")
            flash("Shop-floor link switched off" if f.get("off") else "New shop-floor link token made: paste it into ToolTrack > Admin", "ok")
        elif act == "mcp_key_add":
            target = g.conn.execute("SELECT * FROM app_users WHERE id=?", (int(f["uid"]),)).fetchone() or abort(404)
            tok = "sptp_" + secrets.token_urlsafe(32)
            name = (f.get("name") or "").strip() or "Claude"
            g.conn.execute("INSERT INTO api_tokens(user_id, name, token_hash, created_by, created_at) VALUES (?,?,?,?,?)",
                           (target["id"], name, mcp_server.hash_token(tok), g.user["username"], dt.datetime.now().strftime(TS_FMT)))
            audit("mcp_key_add", {"user": target["username"], "name": name})
            session["new_mcp_key"] = {"token": tok, "user": target["username"], "name": name}
            flash(f"Access key '{name}' made for {target['username']} - copy it now, it is shown only once", "ok")
        elif act == "mcp_key_revoke":
            k = g.conn.execute("SELECT * FROM api_tokens WHERE id=?", (int(f["kid"]),)).fetchone() or abort(404)
            g.conn.execute("UPDATE api_tokens SET revoked=1 WHERE id=?", (k["id"],))
            audit("mcp_key_revoke", {"id": k["id"], "name": k["name"]})
            flash(f"Access key '{k['name']}' switched off", "ok")
        elif act == "add_user":
            role = f.get("role") if f.get("role") in ROLES else "hr"
            if len(f["password"]) < 6:
                flash("Password must be at least 6 characters", "error")
            else:
                try:
                    g.conn.execute("INSERT INTO app_users(username, password_hash, role) VALUES (?,?,?)",
                                   (f["username"].strip(), generate_password_hash(f["password"]), role))
                    audit("user_add", {"username": f["username"].strip(), "role": role})
                    flash(f"User {f['username'].strip()} added as {ROLES[role]}", "ok")
                except Exception as e:
                    flash(f"Could not add user: {e}", "error")
        elif act in ("delete_user", "set_role", "reset_password"):
            target = g.conn.execute("SELECT * FROM app_users WHERE id=?", (int(f["uid"]),)).fetchone() or abort(404)
            admins = g.conn.execute("SELECT COUNT(*) FROM app_users WHERE role='admin'").fetchone()[0]
            if act == "delete_user":
                if target["id"] == g.user["id"]:
                    flash("You cannot delete yourself", "error")
                elif target["role"] == "admin" and admins <= 1:
                    flash("Cannot delete the last admin", "error")
                else:
                    g.conn.execute("DELETE FROM app_users WHERE id=?", (target["id"],))
                    audit("user_delete", target["username"])
                    flash(f"Deleted user {target['username']}", "ok")
            elif act == "set_role":
                role = f.get("role")
                if role not in ROLES:
                    abort(400)
                if target["role"] == "admin" and role != "admin" and admins <= 1:
                    flash("Cannot remove the last admin", "error")
                else:
                    g.conn.execute("UPDATE app_users SET role=? WHERE id=?", (role, target["id"]))
                    audit("user_role", {"username": target["username"], "from": target["role"], "to": role})
                    flash(f"{target['username']} is now {ROLES[role]}", "ok")
            else:
                if len(f.get("password", "")) < 6:
                    flash("Password must be at least 6 characters", "error")
                else:
                    g.conn.execute("UPDATE app_users SET password_hash=? WHERE id=?", (generate_password_hash(f["password"]), target["id"]))
                    audit("user_password_reset", target["username"])
                    flash(f"Password reset for {target['username']}", "ok")
        return redirect(url_for("settings_view"))
    users = g.conn.execute("SELECT id, username, role, created_at FROM app_users").fetchall()
    keys = g.conn.execute("""SELECT t.*, u.username, u.role FROM api_tokens t JOIN app_users u ON u.id = t.user_id
                             WHERE t.revoked = 0 ORDER BY t.id""").fetchall() if is_admin() else []
    return render_template("settings.html", users=users, mcp_keys=keys, new_mcp_key=session.pop("new_mcp_key", None),
                           mcp_url=request.host_url.rstrip("/") + "/mcp")


@app.route("/password", methods=["POST"])
def change_password():
    f = request.form
    if not check_password_hash(g.user["password_hash"], f["old"]):
        flash("Current password is wrong", "error")
    elif len(f["new"]) < 6:
        flash("New password must be at least 6 characters", "error")
    else:
        g.conn.execute("UPDATE app_users SET password_hash=? WHERE id=?", (generate_password_hash(f["new"]), g.user["id"]))
        audit("password_change")
        flash("Password changed", "ok")
    return redirect(url_for("settings_view"))


@app.route("/audit")
@admin_required
def audit_view():
    rows = g.conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 500").fetchall()
    return render_template("audit.html", rows=rows)


@app.route("/backup")
@admin_required
def backup():
    g.conn.commit()
    path = os.path.join(os.path.dirname(db.DB_PATH), f"backup_{dt.datetime.now():%Y%m%d_%H%M%S}.db")
    src = db.connect()
    dst = __import__("sqlite3").connect(path)
    src.backup(dst)
    dst.close()
    src.close()
    audit("backup", path)
    return send_file(path, as_attachment=True, download_name=os.path.basename(path))


@app.errorhandler(400)
@app.errorhandler(403)
@app.errorhandler(404)
@app.errorhandler(409)
def http_error(e):
    return render_template("error.html", e=e), e.code


from . import mcp_server  # noqa: E402,F401  (registers /mcp; imported last because it uses the functions above)


def create_app(start_sync=True):
    db.init_db()
    if start_sync:
        device.start_auto_sync()
    return app
