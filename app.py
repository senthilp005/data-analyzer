import csv
import hashlib
import io
import json
import logging
import math
import os
import secrets
import statistics
import time
from collections import defaultdict
from functools import wraps

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, redirect, render_template, request, session, url_for
from sqlalchemy import String, cast, func, or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool
from werkzeug.security import check_password_hash, generate_password_hash

from db_sync import (
    SecondaryMirror,
    clip_row_for_dialect,
    dialect_from_url,
    ensure_mysql_database,
    ensure_schema_columns,
    normalize_db_url,
)
from ingest import UNLABELED, inspect_upload, parse_upload
from models import AppUser, BillRow, UploadedFile, db
from report_export import build_docx_report, build_pdf_report

load_dotenv()

log = logging.getLogger(__name__)

ITEM_EXPR = func.coalesce(func.nullif(func.trim(BillRow.product), ""), UNLABELED)
NOT_TOTAL = ~func.lower(ITEM_EXPR).in_(["total", "grand total", "grandtotal"])

TOPIC_PROFILES = {
    "sales": {
        "mode": "sales",
        "agg": "sum",
        "show_planner": True,
        "item_label": "Product",
        "entries_label": "Entries",
        "value_label": "Sales Value",
        "total_kpi_label": "Total Value",
        "suggestions_tab": "💡 Product Suggestions",
        "top_title": "🔥 Top Sellers",
        "low_title": "⚠️ Low Sales (Avoid / Lean)",
        "rec_prefix": "📦 Recommended",
    },
    "marks": {
        "mode": "marks",
        "agg": "avg",
        "show_planner": False,
        "item_label": "Student / Subject",
        "entries_label": "Assessments",
        "value_label": "Avg Mark",
        "total_kpi_label": "Overall Avg Mark",
        "suggestions_tab": "💡 Student Insights",
        "top_title": "🏅 Top Scorers",
        "low_title": "📚 Needs Attention",
        "rec_prefix": "🎯 Standing",
    },
    "attendance": {
        "mode": "attendance",
        "agg": "avg",
        "show_planner": False,
        "item_label": "Person / Dept",
        "entries_label": "Logs",
        "value_label": "Attendance %",
        "total_kpi_label": "Avg Attendance %",
        "suggestions_tab": "💡 Attendance Insights",
        "top_title": "✅ Most Consistent",
        "low_title": "⚠️ Low Attendance",
        "rec_prefix": "📋 Status",
    },
    "expenses": {
        "mode": "expenses",
        "agg": "sum",
        "show_planner": False,
        "item_label": "Expense Item",
        "entries_label": "Entries",
        "value_label": "Total Spend",
        "total_kpi_label": "Total Spend",
        "suggestions_tab": "💡 Cost Optimization",
        "top_title": "💸 Highest Spend",
        "low_title": "🪙 Lowest Spend",
        "rec_prefix": "💳 Spend Tier",
    },
    "general": {
        "mode": "general",
        "agg": "sum",
        "show_planner": False,
        "item_label": "Item",
        "entries_label": "Entries",
        "value_label": "Value",
        "total_kpi_label": "Total Value",
        "suggestions_tab": "💡 Item Insights",
        "top_title": "🔥 Top Performers",
        "low_title": "⚠️ Low Activity",
        "rec_prefix": "📊 Tier",
    },
}


def get_topic_profile(topic):
    """Map a workspace topic name to its domain-specific UI/report profile."""
    t = (topic or "").lower()
    if any(k in t for k in ("sale", "retail", "inventory", "stock", "product", "shop", "store", "pharmacy", "commerce", "mart")):
        mode = "sales"
    elif any(k in t for k in ("mark", "student", "exam", "grade", "school", "college", "academic", "score", "result")):
        mode = "marks"
    elif any(k in t for k in ("attend", "hr", "employee", "staff", "leave", "shift", "roster")):
        mode = "attendance"
    elif any(k in t for k in ("expense", "finance", "budget", "cost", "spend", "accounting")):
        mode = "expenses"
    else:
        mode = "general"
    return dict(TOPIC_PROFILES[mode])


def _apply_scope_filter(query, file_id, accessible_ids=None):
    if accessible_ids is not None:
        if not accessible_ids:
            return query.filter(BillRow.id == -1)
        query = query.filter(BillRow.file_id.in_(accessible_ids))
    if file_id is not None:
        return query.filter(BillRow.file_id == file_id)
    return query


def _attendance_pct_by_item(file_id=None, accessible_ids=None):
    """Compute Present % per item when attendance rows carry Present/Absent/Late status text."""
    q = db.session.query(ITEM_EXPR, BillRow.raw, BillRow.amount).filter(NOT_TOTAL)
    q = _apply_scope_filter(q, file_id, accessible_ids)
    stats = {}
    saw_status_text = False
    for name, raw, amt in q.all():
        rec = stats.setdefault(name, {"present": 0, "total": 0})
        rec["total"] += 1
        status_val = None
        if isinstance(raw, dict):
            for k, v in raw.items():
                if k and any(tok in str(k).lower() for tok in ("status", "attend", "present", "state")):
                    status_val = str(v or "").strip().lower()
                    break
        if status_val in ("present", "p", "yes", "1", "true", "attended"):
            saw_status_text = True
            rec["present"] += 1
        elif status_val in ("absent", "a", "late", "l", "leave", "no", "0", "false"):
            saw_status_text = True
        elif amt and float(amt) > 0:
            rec["present"] += 1
    if not saw_status_text:
        return None
    return {
        name: round(100.0 * s["present"] / s["total"], 1) if s["total"] else 0.0
        for name, s in stats.items()
    }


def build_analysis(file_id=None, high_boost=25, high_min=0, low_level=5, accessible_ids=None, topic="General Analytics"):
    profile = get_topic_profile(topic)
    mode = profile["mode"]
    use_avg = profile.get("agg") == "avg"
    high_boost = max(0, min(int(high_boost), 500))
    high_min = max(0, min(int(high_min), 1_000_000))
    low_level = max(0, min(int(low_level), 1_000_000))

    val_agg = func.avg(BillRow.amount) if use_avg else func.sum(BillRow.amount)
    group_key = func.coalesce(BillRow.bill_no, cast(BillRow.id, String))
    prod_q = (
        db.session.query(
            ITEM_EXPR,
            func.coalesce(func.sum(BillRow.qty), 0),
            func.coalesce(val_agg, 0),
            func.count(func.distinct(group_key)),
        )
        .filter(NOT_TOTAL)
    )
    prod_q = _apply_scope_filter(prod_q, file_id, accessible_ids).group_by(ITEM_EXPR).all()

    items = [
        {
            "name": name,
            "qty": round(float(q), 2),
            "value": round(float(v), 2),
            "entries": int(e),
        }
        for name, q, v, e in prod_q
    ]
    if mode == "attendance":
        att_pcts = _attendance_pct_by_item(file_id, accessible_ids)
        if att_pcts is not None:
            for it in items:
                if it["name"] in att_pcts:
                    it["value"] = att_pcts[it["name"]]
    items.sort(key=lambda p: (-p["value"], -p["qty"], p["name"]))

    daily_q = (
        db.session.query(BillRow.sale_date, val_agg, func.count(BillRow.id))
        .filter(BillRow.sale_date.isnot(None), NOT_TOTAL)
    )
    daily_rows = _apply_scope_filter(daily_q, file_id, accessible_ids).group_by(BillRow.sale_date).order_by(BillRow.sale_date).all()
    daily = [
        {"date": d.isoformat(), "value": round(float(s or 0), 2), "count": int(c)}
        for d, s, c in daily_rows
    ]
    if daily_rows:
        span_days = max(1, (daily_rows[-1][0] - daily_rows[0][0]).days + 1)
        months_span = max(1.0, round(span_days / 30.0, 2))
    else:
        span_days = None
        months_span = 1.0

    sum_item_values = sum(p["value"] for p in items)
    avg = sum_item_values / len(items) if items else 0.0
    total_value = round(avg, 2) if use_avg else round(sum_item_values, 2)
    low_ratio = 0.65 if mode == "marks" else 0.25
    status_counts = {"star": 0, "steady": 0, "avoid": 0}

    for p in items:
        p["avg_value"] = p["value"] if use_avg else (round(p["value"] / p["entries"], 2) if p["entries"] else 0.0)
        p["share_pct"] = round(100.0 * p["value"] / sum_item_values, 1) if sum_item_values > 0 else 0.0
        p["monthly_qty"] = round(p["qty"] / months_span, 2)
        p["monthly_value"] = round(p["value"] / months_span, 2)

        if p["value"] <= 0 or p["value"] < low_ratio * avg:
            p["status"] = "avoid"
        elif p["value"] >= avg:
            p["status"] = "star"
        else:
            p["status"] = "steady"
        status_counts[p["status"]] += 1

        m_qty = p["monthly_qty"]
        active = p["qty"] > 0 or p["value"] > 0
        if mode == "sales":
            if p["status"] == "star":
                boosted = math.ceil(m_qty * (1.0 + high_boost / 100.0)) if m_qty > 0 else 0
                if m_qty > 0 and high_boost > 0 and boosted <= math.ceil(m_qty):
                    boosted = math.ceil(m_qty) + 1
                rec_qty = max(high_min, boosted)
                p["tier_label"] = "High Demand"
                p["suggestion"] = (
                    f"Top performer ({p['share_pct']}% share, {m_qty}/mo). "
                    f"Increase monthly stock to {rec_qty} units (+{high_boost}% boost) to prevent stockouts."
                )
            elif p["status"] == "steady":
                rec_qty = math.ceil(m_qty * 1.10) if m_qty > 0 else 0
                p["tier_label"] = "Steady Mover"
                p["suggestion"] = (
                    f"Consistent seller ({m_qty}/mo across {p['entries']} entries). "
                    f"Maintain {rec_qty} units/month (+10% buffer) and bundle with top items."
                )
            elif active:
                rec_qty = low_level
                p["tier_label"] = "Low Sale (Active)"
                p["suggestion"] = (
                    f"Still selling ({m_qty}/mo, {p['share_pct']}% share). "
                    f"Keep at a lean {rec_qty} units/month level; promote or bundle instead of heavy restocking."
                )
            else:
                rec_qty = 0
                p["tier_label"] = "Inactive"
                p["suggestion"] = "No positive sales recorded. Pause reordering and review pricing or clear stock."
        elif mode == "marks":
            rec_qty = 0
            if p["status"] == "star":
                p["tier_label"] = "Top Scorer"
                p["suggestion"] = f"Top performer (avg {p['value']} across {p['entries']} assessments). Strong mastery — ready for advanced practice."
            elif p["status"] == "steady":
                p["tier_label"] = "Steady Progress"
                p["suggestion"] = f"Consistent score (avg {p['value']} across {p['entries']} assessments). Target weak topics to reach the top tier."
            elif active:
                p["tier_label"] = "Needs Attention"
                p["suggestion"] = f"Below class average (avg {p['value']} vs {round(avg, 1)} overall). Extra coaching and practice tests recommended."
            else:
                p["tier_label"] = "No Score"
                p["suggestion"] = "No positive marks recorded. Check for missing assessments."
        elif mode == "attendance":
            rec_qty = 0
            if p["status"] == "star":
                p["tier_label"] = "High Attendance"
                p["suggestion"] = f"High consistency ({p['value']}% / {p['entries']} logs). Maintain current schedule."
            elif p["status"] == "steady":
                p["tier_label"] = "Regular"
                p["suggestion"] = f"Steady attendance ({p['value']}%, {p['entries']} logs). Occasional check-ins only."
            elif active:
                p["tier_label"] = "Low Attendance"
                p["suggestion"] = f"Low attendance ({p['value']}%, {p['entries']} logs). Follow up on absences or leave records."
            else:
                p["tier_label"] = "Unlogged"
                p["suggestion"] = "No positive attendance logs recorded."
        elif mode == "expenses":
            rec_qty = 0
            if p["status"] == "star":
                p["tier_label"] = "Major Cost Driver"
                p["suggestion"] = f"Accounts for {p['share_pct']}% of total spend ({p['entries']} entries). Review vendor rates or caps for savings."
            elif p["status"] == "steady":
                p["tier_label"] = "Moderate Spend"
                p["suggestion"] = f"Recurring expense ({p['avg_value']} avg/entry). Keep within monthly budget."
            elif active:
                p["tier_label"] = "Minor Spend"
                p["suggestion"] = f"Low budget impact ({p['share_pct']}% share). No immediate cost reduction needed."
            else:
                p["tier_label"] = "Zero Spend"
                p["suggestion"] = "No positive expense recorded."
        else:
            rec_qty = 0
            if p["status"] == "star":
                p["tier_label"] = "Top Contributor"
                p["suggestion"] = f"Leads the dataset ({p['share_pct']}% share across {p['entries']} entries)."
            elif p["status"] == "steady":
                p["tier_label"] = "Steady"
                p["suggestion"] = f"Consistent contributor ({p['avg_value']} avg/entry across {p['entries']} entries)."
            elif active:
                p["tier_label"] = "Low Activity"
                p["suggestion"] = f"Below 25% of average ({p['share_pct']}% share). Review or follow up if needed."
            else:
                p["tier_label"] = "Inactive"
                p["suggestion"] = "No positive value recorded."

        p["recommended_qty"] = int(rec_qty)
        p["qty_delta"] = round(rec_qty - m_qty, 1)

    values = [p["value"] for p in items]
    median_value = round(statistics.median(values), 2) if values else 0.0
    max_value = round(max(values), 2) if values else 0.0
    min_value = round(min(values), 2) if values else 0.0
    top3_sum = sum(values[:3])
    top3_share_pct = round(100.0 * top3_sum / sum_item_values, 1) if sum_item_values > 0 else 0.0

    monthly_map = {}
    for row in daily:
        ym = row["date"][:7]
        bucket = monthly_map.setdefault(ym, {"month": ym, "sum_val": 0.0, "days": 0, "count": 0})
        bucket["sum_val"] += row["value"]
        bucket["days"] += 1
        bucket["count"] += row["count"]
    monthly = [
        {
            "month": k,
            "value": round(b["sum_val"] / b["days"], 2) if (use_avg and b["days"]) else round(b["sum_val"], 2),
            "count": b["count"],
        }
        for k, b in sorted(monthly_map.items())
    ]

    groups_q = (
        db.session.query(BillRow.bill_no, val_agg, func.count(BillRow.id))
        .filter(BillRow.bill_no.isnot(None), BillRow.bill_no != "", NOT_TOTAL)
    )
    group_rows = (
        _apply_scope_filter(groups_q, file_id, accessible_ids)
        .group_by(BillRow.bill_no)
        .order_by(val_agg.desc())
        .limit(15)
        .all()
    )
    groups = [
        {"name": g, "value": round(float(s or 0), 2), "rows": int(c)}
        for g, s, c in group_rows
    ]

    rows_q = _apply_scope_filter(BillRow.query, file_id, accessible_ids)
    if file_id is not None:
        allowed = accessible_ids is None or file_id in accessible_ids
        file_count = 1 if (allowed and db.session.get(UploadedFile, file_id)) else 0
    else:
        file_count = len(accessible_ids) if accessible_ids is not None else UploadedFile.query.count()

    planning = {
        "months_span": months_span,
        "span_days": span_days,
        "high_boost_pct": high_boost,
        "high_min_qty": high_min,
        "low_level_qty": low_level,
        "total_recommended_qty": sum(p["recommended_qty"] for p in items),
        "high_qty_total": sum(p["recommended_qty"] for p in items if p["status"] == "star"),
        "steady_qty_total": sum(p["recommended_qty"] for p in items if p["status"] == "steady"),
        "low_qty_total": sum(p["recommended_qty"] for p in items if p["status"] == "avoid"),
    }

    return {
        "rows_stored": rows_q.count(),
        "files": file_count,
        "total_value": round(total_value, 2),
        "total_units": round(sum(p["qty"] for p in items), 2),
        "avg_value": round(avg, 2),
        "median_value": median_value,
        "max_value": max_value,
        "min_value": min_value,
        "top3_share_pct": top3_share_pct,
        "status_counts": status_counts,
        "has_dates": len(daily) > 0,
        "has_groups": len(groups) > 0,
        "profile": profile,
        "planning": planning,
        "items": items,
        "daily": daily,
        "monthly": monthly,
        "groups": groups,
    }


def _parse_file_id():
    raw_id = request.args.get("file_id")
    if not raw_id or raw_id == "all":
        return None
    try:
        return int(raw_id)
    except ValueError:
        return None


def _parse_plan_params():
    def _int_arg(name, default):
        try:
            return int(request.args.get(name, default))
        except (TypeError, ValueError):
            return default

    return {
        "high_boost": _int_arg("high_boost", 25),
        "high_min": _int_arg("high_min", 0),
        "low_level": _int_arg("low_level", 5),
    }


def _clean_topic(raw_topic):
    t = (raw_topic or "").strip()
    return t[:80] if t else "General Analytics"


def configure_app(app, database_uri=None, secondary_uri=None):
    url = normalize_db_url(database_uri or os.environ["DATABASE_URL"])
    primary_dialect = dialect_from_url(url)
    ensure_mysql_database(url)

    is_vercel = bool(os.environ.get("VERCEL"))
    if is_vercel and not url.startswith("sqlite"):
        engine_opts = {"poolclass": NullPool}
    else:
        engine_opts = {"pool_pre_ping": True}
        if not url.startswith("sqlite"):
            engine_opts["pool_recycle"] = 300

    secret = os.environ.get("SECRET_KEY")
    if not secret:
        is_prod = bool(
            os.environ.get("FLASK_ENV") == "production"
            or os.environ.get("REQUIRE_SECRET_KEY") == "1"
            or os.environ.get("VERCEL")
            or os.environ.get("RENDER")
        )
        if database_uri is None and is_prod:
            raise RuntimeError("SECRET_KEY environment variable must be set in production")
        log.warning("SECRET_KEY is not set; using an ephemeral development secret key.")
        secret = secrets.token_hex(32)
    app.config.update(
        SECRET_KEY=secret,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="None" if is_vercel else "Lax",
        SESSION_COOKIE_SECURE=is_vercel,
        SQLALCHEMY_DATABASE_URI=url,
        SQLALCHEMY_ENGINE_OPTIONS=engine_opts,
        MAX_CONTENT_LENGTH=25 * 1024 * 1024,
    )
    db.init_app(app)
    with app.app_context():
        try:
            db.create_all()
        except IntegrityError:
            db.session.rollback()
        ensure_schema_columns(db.engine)

    sec_val = os.environ.get("SECONDARY_DATABASE_URL") if secondary_uri is None else secondary_uri
    mirror = SecondaryMirror(sec_val)
    app.extensions["secondary_mirror"] = mirror
    login_attempts = defaultdict(list)
    app.extensions["login_attempts"] = login_attempts
    RATE_LIMIT_MAX = 10
    RATE_LIMIT_WINDOW = 900  # 15 minutes

    def _client_ip():
        fwd = request.headers.get("X-Forwarded-For", "")
        if fwd:
            return fwd.split(",")[0].strip()
        return request.remote_addr or "unknown"

    def _auth_state():
        uid = session.get("user_id")
        if uid is not None:
            user = db.session.get(AppUser, uid)
            if user:
                is_guest = bool(session.get("guest"))
                return {
                    "authenticated": True,
                    "guest": is_guest,
                    "user": user,
                    "username": "Guest" if is_guest else user.username,
                    "topic": session.get("topic") or user.topic,
                }
            session.clear()
        return {"authenticated": False, "guest": False, "user": None, "username": None, "topic": None}

    def _accessible_file_filter(user):
        if user is None:
            return UploadedFile.id == -1
        return UploadedFile.user_id == user.id

    def _accessible_file_ids(user):
        rows = db.session.query(UploadedFile.id).filter(_accessible_file_filter(user)).all()
        return [r[0] for r in rows]

    def _require_api_auth(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            state = _auth_state()
            if not state["authenticated"]:
                return jsonify(error="Authentication required"), 401
            return fn(state, *args, **kwargs)
        return wrapper

    @app.errorhandler(413)
    def payload_too_large(_err):
        return (
            jsonify(error="File too large (max ~4.5 MB on Vercel, 25 MB locally). Split the file or use the Render deployment."),
            413,
        )

    @app.get("/")
    def index():
        if not _auth_state()["authenticated"]:
            return redirect(url_for("login_page"))
        return render_template("index.html")

    @app.get("/login")
    def login_page():
        return render_template("login.html")

    @app.get("/healthz")
    def healthz():
        try:
            db.session.execute(text("SELECT 1"))
            return jsonify({
                "ok": True,
                "database": "ok",
                "primary_dialect": primary_dialect,
                "secondary_configured": mirror.configured,
            })
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)[:150]}), 503

    @app.get("/api/db-status")
    @_require_api_auth
    def db_status(state):
        return jsonify({
            "primary": {"dialect": primary_dialect, "ok": True},
            "secondary": mirror.status(),
        })

    @app.get("/api/auth/me")
    def auth_me():
        st = _auth_state()
        return jsonify({
            "authenticated": st["authenticated"],
            "guest": st["guest"],
            "username": st["username"],
            "topic": st["topic"],
        })

    @app.post("/api/auth/register")
    def auth_register():
        data = request.get_json(silent=True) or {}
        username = (data.get("username") or "").strip().lower()
        password = data.get("password") or ""
        topic = _clean_topic(data.get("topic"))

        if len(username) < 2:
            return jsonify(error="Username must be at least 2 characters"), 400
        if len(password) < 4:
            return jsonify(error="Password must be at least 4 characters"), 400
        if AppUser.query.filter_by(username=username).first():
            return jsonify(error="Username already exists"), 409

        user = AppUser(
            username=username,
            password_hash=generate_password_hash(password),
            topic=topic,
        )
        db.session.add(user)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return jsonify(error="Username already exists"), 409

        mirror.mirror_user(user.username, user.password_hash, user.topic, user.created_at)

        session.clear()
        session["user_id"] = user.id
        session["topic"] = user.topic
        return jsonify({"ok": True, "username": user.username, "topic": user.topic, "guest": False})

    @app.post("/api/auth/login")
    def auth_login():
        ip = _client_ip()
        now = time.monotonic()
        recent = [ts for ts in login_attempts[ip] if now - ts < RATE_LIMIT_WINDOW]
        login_attempts[ip] = recent
        if len(recent) >= RATE_LIMIT_MAX:
            retry_after = max(1, int(RATE_LIMIT_WINDOW - (now - recent[0])))
            return (
                jsonify(error="Too many login attempts. Please wait 15 minutes and try again."),
                429,
                {"Retry-After": str(retry_after)},
            )

        data = request.get_json(silent=True) or {}
        username = (data.get("username") or "").strip().lower()
        password = data.get("password") or ""
        raw_topic = (data.get("topic") or "").strip()

        user = AppUser.query.filter_by(username=username).first()
        if not user or not check_password_hash(user.password_hash, password):
            login_attempts[ip].append(now)
            return jsonify(error="Invalid username or password"), 401
        login_attempts.pop(ip, None)

        if raw_topic:
            user.topic = _clean_topic(raw_topic)
            db.session.commit()

        mirror.mirror_user(user.username, user.password_hash, user.topic, user.created_at)

        session.clear()
        session["user_id"] = user.id
        session["topic"] = user.topic
        return jsonify({"ok": True, "username": user.username, "topic": user.topic, "guest": False})

    @app.post("/api/auth/guest")
    def auth_guest():
        data = request.get_json(silent=True) or {}
        topic = _clean_topic(data.get("topic"))
        guest_user = AppUser(
            username=f"guest_{secrets.token_hex(6)}",
            password_hash=generate_password_hash(secrets.token_hex(16)),
            topic=topic,
        )
        db.session.add(guest_user)
        db.session.commit()
        mirror.mirror_user(guest_user.username, guest_user.password_hash, guest_user.topic, guest_user.created_at)

        session.clear()
        session["user_id"] = guest_user.id
        session["guest"] = True
        session["topic"] = topic
        return jsonify({"ok": True, "username": "Guest", "topic": topic, "guest": True})

    @app.post("/api/auth/topic")
    @_require_api_auth
    def auth_update_topic(state):
        data = request.get_json(silent=True) or {}
        topic = _clean_topic(data.get("topic"))
        if state["user"] is not None:
            state["user"].topic = topic
            db.session.commit()
            mirror.mirror_user_topic(state["user"].username, topic)
        session["topic"] = topic
        return jsonify({"ok": True, "topic": topic})

    @app.post("/api/auth/logout")
    def auth_logout():
        session.clear()
        return jsonify({"ok": True})

    @app.post("/api/inspect")
    @_require_api_auth
    def inspect_route(state):
        f = request.files.get("file") or (request.files.getlist("files") or [None])[0]
        if not f:
            return jsonify(error="No file provided"), 400
        data = f.read()
        if not data:
            return jsonify(error="Empty file"), 400
        digest = hashlib.sha256(data).hexdigest()
        already_exists = (
            UploadedFile.query.filter(_accessible_file_filter(state["user"]), UploadedFile.sha256 == digest).first()
            is not None
        )
        try:
            info = inspect_upload(f.filename, data)
            info["already_exists"] = already_exists
            return jsonify(info)
        except Exception as e:
            return jsonify(error=str(e)[:250]), 400

    @app.post("/api/upload")
    @_require_api_auth
    def upload(state):
        mapping = None
        raw_mapping = request.form.get("mapping")
        if raw_mapping:
            try:
                parsed = json.loads(raw_mapping)
                if isinstance(parsed, dict):
                    mapping = {
                        k: (parsed.get(k) or None)
                        for k in ("item", "value", "qty", "date", "group")
                    }
            except json.JSONDecodeError:
                return jsonify([{"file": "mapping", "status": "error", "message": "invalid mapping JSON"}]), 400

        files = request.files.getlist("files")
        use_mapping = mapping if len(files) == 1 else None
        replace = request.form.get("replace") in ("1", "true", "yes")
        results = []
        owner_id = state["user"].id if state["user"] is not None else None
        owner_username = state["user"].username if state["user"] is not None else None
        active_topic = state["topic"]

        for f in files:
            data = f.read()
            if not data:
                results.append({"file": f.filename, "status": "error", "message": "empty file"})
                continue
            digest = hashlib.sha256(data).hexdigest()
            existing = UploadedFile.query.filter(
                _accessible_file_filter(state["user"]), UploadedFile.sha256 == digest
            ).first()
            if existing and not replace:
                results.append({
                    "file": f.filename,
                    "status": "skipped",
                    "message": "identical file already stored",
                })
                continue
            try:
                rows = parse_upload(f.filename, data, mapping=use_mapping)
                if not rows:
                    results.append({"file": f.filename, "status": "error", "message": "no data rows found"})
                    continue
                replaced = False
                if existing and replace:
                    db.session.query(BillRow).filter(BillRow.file_id == existing.id).delete(synchronize_session=False)
                    db.session.delete(existing)
                    db.session.flush()
                    replaced = True
                uf = UploadedFile(
                    filename=f.filename,
                    sha256=digest,
                    user_id=owner_id,
                    topic=active_topic,
                )
                db.session.add(uf)
                db.session.flush()
                mappings = [
                    {"file_id": uf.id, **clip_row_for_dialect(r, primary_dialect)}
                    for r in rows
                ]
                db.session.bulk_insert_mappings(BillRow, mappings)
                db.session.commit()  # all-or-nothing per file
                if replaced:
                    mirror.mirror_delete_file(owner_username, digest)
                mirror.mirror_upload(
                    f.filename,
                    digest,
                    owner_username,
                    active_topic,
                    uf.uploaded_at,
                    rows,
                )
                results.append({
                    "file": f.filename,
                    "status": "replaced" if replaced else "stored",
                    "rows": len(rows),
                    "id": uf.id,
                })
            except Exception as e:
                db.session.rollback()
                results.append({"file": f.filename, "status": "error", "message": str(e)[:200]})
        return jsonify(results)

    def _user_files_list(user):
        rows = (
            db.session.query(
                UploadedFile.id,
                UploadedFile.filename,
                UploadedFile.uploaded_at,
                UploadedFile.topic,
                func.count(BillRow.id),
            )
            .outerjoin(BillRow, BillRow.file_id == UploadedFile.id)
            .filter(_accessible_file_filter(user))
            .group_by(UploadedFile.id, UploadedFile.filename, UploadedFile.uploaded_at, UploadedFile.topic)
            .order_by(UploadedFile.uploaded_at.desc())
            .all()
        )
        return [
            {"id": i, "filename": f, "uploaded_at": t.isoformat(), "topic": tp, "rows": n}
            for i, f, t, tp, n in rows
        ]

    def _resolve_scope(file_id, state, files=None):
        """Scope analysis to the selected file's topic, or only files matching the active topic mode."""
        if files is None:
            files = _user_files_list(state["user"])
        if file_id is not None:
            match = next((f for f in files if f["id"] == file_id), None)
            if match:
                return file_id, [file_id], (match["topic"] or state["topic"])
            return file_id, [], state["topic"]
        active_mode = get_topic_profile(state["topic"])["mode"]
        matching_ids = [
            f["id"]
            for f in files
            if get_topic_profile(f.get("topic") or state["topic"])["mode"] == active_mode
        ]
        return None, matching_ids, state["topic"]

    @app.get("/api/dashboard")
    @_require_api_auth
    def dashboard(state):
        files = _user_files_list(state["user"])
        req_fid, scoped_ids, effective_topic = _resolve_scope(_parse_file_id(), state, files=files)
        ana = build_analysis(
            file_id=req_fid,
            accessible_ids=scoped_ids,
            topic=effective_topic,
            **_parse_plan_params(),
        )
        return jsonify({
            "me": {
                "authenticated": state["authenticated"],
                "guest": state["guest"],
                "username": state["username"],
                "topic": state["topic"],
            },
            "analysis": ana,
            "files": files,
            "db": {
                "primary_dialect": primary_dialect,
                "secondary_configured": mirror.configured,
            },
        })

    @app.get("/api/analysis")
    @_require_api_auth
    def analysis(state):
        req_fid, scoped_ids, effective_topic = _resolve_scope(_parse_file_id(), state)
        return jsonify(build_analysis(
            file_id=req_fid,
            accessible_ids=scoped_ids,
            topic=effective_topic,
            **_parse_plan_params(),
        ))

    @app.get("/api/rows")
    @_require_api_auth
    def list_rows(state):
        file_id = _parse_file_id()
        item_filter = request.args.get("item")
        q_text = (request.args.get("q") or "").strip()
        try:
            limit = min(max(int(request.args.get("limit", 100)), 1), 500)
        except ValueError:
            limit = 100
        try:
            offset = max(int(request.args.get("offset", 0)), 0)
        except ValueError:
            offset = 0

        ids = _accessible_file_ids(state["user"])
        query = (
            db.session.query(BillRow, UploadedFile.filename)
            .join(UploadedFile, UploadedFile.id == BillRow.file_id)
        )
        query = _apply_scope_filter(query, file_id, ids)
        if item_filter:
            query = query.filter(ITEM_EXPR == item_filter)
        if q_text:
            like = f"%{q_text}%"
            query = query.filter(
                or_(
                    ITEM_EXPR.ilike(like),
                    BillRow.bill_no.ilike(like),
                    cast(BillRow.raw, String).ilike(like),
                )
            )

        total = query.count()
        records = (
            query.order_by(BillRow.id.desc())
            .offset(offset)
            .limit(limit)
            .all()
        )
        return jsonify({
            "total": total,
            "rows": [
                {
                    "id": r.id,
                    "file_id": r.file_id,
                    "filename": fname,
                    "sheet": r.sheet,
                    "row_number": r.row_number,
                    "item": r.product or UNLABELED,
                    "group": r.bill_no,
                    "qty": r.qty,
                    "value": r.amount,
                    "date": r.sale_date.isoformat() if r.sale_date else None,
                    "raw": r.raw,
                }
                for r, fname in records
            ],
        })

    @app.get("/api/export/summary")
    @_require_api_auth
    def export_summary(state):
        req_fid, scoped_ids, effective_topic = _resolve_scope(_parse_file_id(), state)
        data = build_analysis(
            file_id=req_fid,
            accessible_ids=scoped_ids,
            topic=effective_topic,
            **_parse_plan_params(),
        )
        prof = data["profile"]
        buf = io.StringIO()
        writer = csv.writer(buf)
        if prof["show_planner"]:
            writer.writerow([
                "Rank", prof["item_label"], prof["entries_label"], "Quantity", "Monthly_Pace",
                "Recommended_Monthly_Qty", prof["value_label"], "Avg_Per_Entry", "Share_Pct", "Status", "Suggestion"
            ])
            for idx, item in enumerate(data["items"], start=1):
                writer.writerow([
                    idx, item["name"], item["entries"], item["qty"], item["monthly_qty"],
                    item["recommended_qty"], item["value"], item["avg_value"], item["share_pct"],
                    item["status"], item["suggestion"],
                ])
        else:
            writer.writerow([
                "Rank", prof["item_label"], prof["entries_label"], "Quantity",
                prof["value_label"], "Avg_Per_Entry", "Share_Pct", "Tier", "Insight"
            ])
            for idx, item in enumerate(data["items"], start=1):
                writer.writerow([
                    idx, item["name"], item["entries"], item["qty"],
                    item["value"], item["avg_value"], item["share_pct"],
                    item["tier_label"], item["suggestion"],
                ])
        return Response(
            buf.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=data-analysis-summary.csv"},
        )

    @app.get("/api/export/raw")
    @_require_api_auth
    def export_raw(state):
        file_id = _parse_file_id()
        ids = _accessible_file_ids(state["user"])
        query = (
            db.session.query(BillRow, UploadedFile.filename)
            .join(UploadedFile, UploadedFile.id == BillRow.file_id)
        )
        query = _apply_scope_filter(query, file_id, ids)
        records = query.order_by(BillRow.id.asc()).all()

        raw_keys = []
        seen_keys = set()
        for r, _ in records:
            if isinstance(r.raw, dict):
                for k in r.raw:
                    if k not in seen_keys:
                        seen_keys.add(k)
                        raw_keys.append(k)

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["File", "Sheet", "Row_Number", "Mapped_Item", "Mapped_Group", "Mapped_Qty", "Mapped_Value", "Mapped_Date", *raw_keys])
        for r, fname in records:
            raw_dict = r.raw if isinstance(r.raw, dict) else {}
            writer.writerow([
                fname,
                r.sheet or "",
                r.row_number or "",
                r.product or UNLABELED,
                r.bill_no or "",
                r.qty if r.qty is not None else "",
                r.amount if r.amount is not None else "",
                r.sale_date.isoformat() if r.sale_date else "",
                *[raw_dict.get(k, "") for k in raw_keys],
            ])
        return Response(
            buf.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=data-rows-raw.csv"},
        )

    def _scope_label(file_id, state):
        if file_id is not None and state["user"] is not None:
            uf = db.session.get(UploadedFile, file_id)
            if uf and uf.user_id == state["user"].id:
                return f"{uf.filename} ({uf.topic or state['topic']})"
        return f"All stored datasets ({state['topic']})"

    @app.get("/api/export/pdf")
    @_require_api_auth
    def export_pdf(state):
        req_fid, scoped_ids, effective_topic = _resolve_scope(_parse_file_id(), state)
        data = build_analysis(file_id=req_fid, accessible_ids=scoped_ids, topic=effective_topic, **_parse_plan_params())
        pdf_bytes = build_pdf_report(data, scope_label=_scope_label(req_fid, state))
        return Response(
            pdf_bytes,
            mimetype="application/pdf",
            headers={"Content-Disposition": "attachment; filename=data-analyzer-report.pdf"},
        )

    @app.get("/api/export/docx")
    @_require_api_auth
    def export_docx(state):
        req_fid, scoped_ids, effective_topic = _resolve_scope(_parse_file_id(), state)
        data = build_analysis(file_id=req_fid, accessible_ids=scoped_ids, topic=effective_topic, **_parse_plan_params())
        docx_bytes = build_docx_report(data, scope_label=_scope_label(req_fid, state))
        return Response(
            docx_bytes,
            mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": "attachment; filename=data-analyzer-report.docx"},
        )

    @app.get("/api/files")
    @_require_api_auth
    def list_files(state):
        return jsonify(_user_files_list(state["user"]))

    @app.delete("/api/files/<int:file_id>")
    @_require_api_auth
    def delete_file(state, file_id):
        uf = db.session.get(UploadedFile, file_id)
        if not uf:
            return jsonify(error="not found"), 404
        if not state["user"] or uf.user_id != state["user"].id:
            return jsonify(error="forbidden"), 403
        sha = uf.sha256
        db.session.query(BillRow).filter(BillRow.file_id == uf.id).delete(synchronize_session=False)
        db.session.delete(uf)
        db.session.commit()
        mirror.mirror_delete_file(state["user"].username if state["user"] else None, sha)
        return jsonify(ok=True)

    @app.delete("/api/files")
    @_require_api_auth
    def delete_all(state):
        ids = _accessible_file_ids(state["user"])
        if ids:
            db.session.query(BillRow).filter(BillRow.file_id.in_(ids)).delete(synchronize_session=False)
            db.session.query(UploadedFile).filter(UploadedFile.id.in_(ids)).delete(synchronize_session=False)
            db.session.commit()
        mirror.mirror_delete_all(state["user"].username if state["user"] else None)
        return jsonify(ok=True)

    return app


def create_app(database_uri=None, secondary_uri=None):
    return configure_app(Flask(__name__), database_uri=database_uri, secondary_uri=secondary_uri)


app = Flask(__name__)
if os.environ.get("DATABASE_URL") and __name__ != "__main__":
    configure_app(app)


if __name__ == "__main__":
    configure_app(app)
    app.run(debug=True)
