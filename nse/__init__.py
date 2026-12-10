from datetime import date, datetime

from flask import Flask, request
from flask_login import current_user

from .config import Config
from .extensions import db, login_manager, mail
from .utils import rupees, upload_url


def create_app(config_class=Config, root=None):
    import os
    # If a project root is passed (e.g. from api/index.py on Vercel), use it to
    # build explicit absolute paths so Flask can find templates and static files
    # regardless of the working directory the serverless container uses.
    if root is None:
        root = os.path.dirname(os.path.abspath(__file__))  # nse/ package dir
        template_folder = os.path.join(root, "templates")
        static_folder   = os.path.join(root, "static")
    else:
        # root is the project root (parent of nse/)
        template_folder = os.path.join(root, "nse", "templates")
        static_folder   = os.path.join(root, "nse", "static")

    app = Flask(
        __name__,
        template_folder=template_folder,
        static_folder=static_folder,
    )

    app.config.from_object(config_class)
    app.config.setdefault("SERVER_PORT", int(os.getenv("PORT", "5055")))
    app.config.setdefault("SEND_FILE_MAX_AGE_DEFAULT", 86400)

    db.init_app(app)
    login_manager.init_app(app)
    mail.init_app(app)

    # Blueprints
    from .blueprints.public import public_bp
    from .blueprints.auth import auth_bp
    from .blueprints.portal import portal_bp
    from .blueprints.admin import admin_bp
    from .blueprints.chat import chat_bp
    from .blueprints.sq import sq_bp
    from .blueprints.api import api_bp   # JSON REST API for the mobile app

    app.register_blueprint(public_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(portal_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(chat_bp)
    app.register_blueprint(sq_bp)
    app.register_blueprint(api_bp)

    @app.route("/notifications/poll")
    def live_notifications_poll():
        from flask import jsonify, url_for
        from .models import Notification
        if not (current_user and current_user.is_authenticated):
            return jsonify({"unread": 0, "items": []}), 401
        uid = current_user.id
        unread = Notification.query.filter_by(user_id=uid, read=False).count()
        rows = (Notification.query
                .filter_by(user_id=uid)
                .order_by(Notification.created_at.desc())
                .limit(8).all())
        items = [{
            "id": n.id,
            "title": n.title,
            "body": (n.body or "")[:80],
            "link": url_for("portal.open_notification", notif_id=n.id),
            "read": bool(n.read),
            "date": n.created_at.strftime("%d %b %Y") if n.created_at else "",
        } for n in rows]
        return jsonify({"unread": unread, "items": items})

    @app.route("/media/<path:file_path>")
    def serve_media(file_path):
        from flask import Response, abort
        from .models import UploadedFile
        uf = UploadedFile.query.filter_by(path=file_path).first()
        if not uf:
            abort(404)
        data = uf.data or b""
        total = len(data)
        mime = uf.mimetype or "application/octet-stream"
        range_header = request.headers.get("Range")
        if range_header and total > 0:
            import re as _re
            m = _re.match(r"bytes=(\d+)-(\d*)", range_header.strip())
            if m:
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else total - 1
                end = min(end, total - 1)
                if start <= end < total:
                    chunk = data[start:end + 1]
                    resp = Response(chunk, status=206, mimetype=mime, direct_passthrough=True)
                    resp.headers["Content-Range"] = f"bytes {start}-{end}/{total}"
                    resp.headers["Accept-Ranges"] = "bytes"
                    resp.headers["Content-Length"] = str(len(chunk))
                    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
                    return resp
        resp = Response(data, mimetype=mime)
        resp.headers["Accept-Ranges"] = "bytes"
        resp.headers["Content-Length"] = str(total)
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp

    # Jinja helpers
    app.jinja_env.filters["rupees"] = rupees
    app.jinja_env.filters["upload_url"] = upload_url
    app.jinja_env.globals.update(
        getattr=getattr,
        hasattr=hasattr,
        isinstance=isinstance,
        type=type,
        len=len,
        str=str,
        int=int,
        float=float,
        bool=bool,
        round=round,
        sum=sum,
        min=min,
        max=max,
        list=list,
        dict=dict,
        set=set,
        enumerate=enumerate,
        zip=zip,
        any=any,
        all=all,
    )

    _last_reminders_run = 0
    _staff_badge_cache = {}  # (user_id, is_manager) -> (timestamp, dict)
    _user_notif_cache = {}   # user_id -> (timestamp, unread_count, recent_list)

    @app.context_processor
    def inject_globals():
        nonlocal _last_reminders_run
        import time as _t
        import threading as _th
        from sqlalchemy import text as _sql_text
        from sqlalchemy.orm import joinedload
        from .models import Notification, ServiceQuotation, SupportTicket

        # Skip all DB queries for static/media/poll asset requests
        if request.endpoint in ("static", "serve_media", "live_notifications_poll"):
            return {}

        uid = current_user.id if (current_user and current_user.is_authenticated) else None
        if request.method != "GET" and uid is not None:
            _user_notif_cache.pop(uid, None)
            _staff_badge_cache.pop((uid, False), None)
            _staff_badge_cache.pop((uid, True), None)

        unread = 0
        recent_notifications = []
        sq_action_count = 0
        reminder_count = 0
        open_ticket_count = 0
        renewal_count = 0
        open_lead_count = 0
        open_rework_count = 0
        open_enquiry_count = 0
        pending_visit_review = None

        if uid is not None:
            if getattr(current_user, "role", None) == "customer":
                try:
                    from flask import url_for
                    from .models import Visit, Contract, VisitFeedback, Enquiry
                    from sqlalchemy import or_
                    unrated_visit = (
                        Visit.query.join(Contract, Visit.contract_id == Contract.id)
                        .outerjoin(VisitFeedback, VisitFeedback.visit_id == Visit.id)
                        .filter(
                            Contract.customer_id == current_user.id,
                            Visit.status == "completed",
                            VisitFeedback.id.is_(None),
                        )
                        .order_by(Visit.completed_date.desc().nullslast(), Visit.id.desc())
                        .first()
                    )
                    if unrated_visit:
                        pending_visit_review = {
                            "kind": "visit",
                            "id": unrated_visit.id,
                            "reference": f"{unrated_visit.contract.reference} (Visit #{unrated_visit.visit_number})",
                            "title": unrated_visit.contract.site_name or "AMC Service Visit",
                            "post_url": url_for("public.visit_feedback", visit_id=unrated_visit.id),
                        }
                    else:
                        p_digits = "".join(filter(str.isdigit, current_user.phone or ""))
                        p_last10 = p_digits[-10:] if len(p_digits) >= 10 else p_digits
                        e_filters = [Enquiry.customer_id == current_user.id]
                        if current_user.phone:
                            e_filters.append(Enquiry.phone == current_user.phone)
                            if p_last10:
                                e_filters.append(Enquiry.phone.ilike(f"%{p_last10}%"))
                        enqs = (
                            Enquiry.query.filter(or_(*e_filters))
                            .order_by(Enquiry.created_at.desc())
                            .limit(15)
                            .all()
                        )
                        for eq in enqs:
                            has_completed_visit = (
                                eq.visit_completed_at is not None
                                or eq.status in ("checklist_submitted", "quotation_generated", "closed", "responded")
                                or any(rv.status == "completed" for rv in (eq.repair_visits or []))
                            )
                            already_rated = any(h.action == "Customer Rating & Review" for h in (eq.history_logs or []))
                            if has_completed_visit and not already_rated:
                                pending_visit_review = {
                                    "kind": "enquiry",
                                    "id": eq.id,
                                    "reference": eq.ref_code,
                                    "title": eq.subject or eq.service_requirement or "Site Visit",
                                    "post_url": url_for("portal.enquiry_rate", enq_id=eq.id),
                                }
                                break
                except Exception:
                    pending_visit_review = None
            now = _t.time()
            ncached = _user_notif_cache.get(uid)
            if ncached and (now - ncached[0]) < 15 and request.endpoint != "portal.notifications":
                unread, recent_notifications = ncached[1], ncached[2]
            else:
                unread = Notification.query.filter_by(
                    user_id=uid, read=False).count()
                recent_notifications = (Notification.query
                    .filter_by(user_id=uid)
                    .order_by(Notification.created_at.desc())
                    .limit(8).all())
                # Detach lightweight Notification rows so they remain safe across requests
                for _n in recent_notifications:
                    try:
                        db.session.expunge(_n)
                    except Exception:
                        pass
                _user_notif_cache[uid] = (now, unread, recent_notifications)

            # Staff-only sidebar counts: cached for 20s per user to avoid 8+ DB round-trips per page load
            if current_user.is_staff:
                cache_key = (uid, bool(getattr(current_user, "is_manager", False)))
                cached = _staff_badge_cache.get(cache_key)
                if cached and (now - cached[0]) < 20:
                    counts = cached[1]
                    sq_action_count = counts["sq"]
                    reminder_count = counts["rem"]
                    open_ticket_count = counts["tkt"]
                    renewal_count = counts["ren"]
                    open_lead_count = counts["lead"]
                    open_rework_count = counts["rwk"]
                    open_enquiry_count = counts["enq"]
                else:
                    pending_sq = ServiceQuotation.query.options(
                        joinedload(ServiceQuotation.contract)
                    ).filter(
                        ServiceQuotation.status.in_(
                            ["negotiation_requested", "accepted"])).all()
                    sq_action_count = sum(
                        1 for q in pending_sq
                        if q.status == "negotiation_requested"
                        or q.contract is None or q.contract.status != "active")
                    try:
                        from .reminders import payment_reminder_count
                        reminder_count = payment_reminder_count()
                    except Exception:
                        reminder_count = 0
                    try:
                        from .reminders import renewal_reminder_count
                        renewal_count = renewal_reminder_count()
                    except Exception:
                        renewal_count = 0
                    try:
                        if not getattr(current_user, "is_manager", False):
                            row = db.session.execute(_sql_text("""
                                SELECT
                                  (SELECT COUNT(*) FROM support_tickets WHERE status IN ('open', 'acknowledged')) AS tkt,
                                  (SELECT COUNT(*) FROM contracts WHERE inspection_technician_id = :uid AND lead_stage IN ('new', 'inspection_scheduled')) AS lead,
                                  (SELECT COUNT(*) FROM enquiries WHERE assigned_to_id = :uid AND status NOT IN ('closed', 'responded')) AS enq,
                                  (SELECT COUNT(*) FROM rework_items WHERE status = 'open') AS rwk
                            """), {"uid": uid}).first()
                        else:
                            row = db.session.execute(_sql_text("""
                                SELECT
                                  (SELECT COUNT(*) FROM support_tickets WHERE status IN ('open', 'acknowledged')) AS tkt,
                                  (SELECT COUNT(*) FROM contracts WHERE lead_stage IS NOT NULL AND lead_stage != 'rework') AS lead,
                                  (SELECT COUNT(*) FROM enquiries WHERE status IN ('new', 'assigned')) AS enq,
                                  (SELECT COUNT(*) FROM rework_items WHERE status = 'open') AS rwk
                            """)).first()
                        if row:
                            open_ticket_count = int(row.tkt or 0)
                            open_lead_count = int(row.lead or 0)
                            open_enquiry_count = int(row.enq or 0)
                            open_rework_count = int(row.rwk or 0)
                    except Exception:
                        db.session.rollback()
                        open_ticket_count = 0
                        open_lead_count = 0
                        open_rework_count = 0
                        open_enquiry_count = 0

                    _staff_badge_cache[cache_key] = (now, {
                        "sq": sq_action_count,
                        "rem": reminder_count,
                        "tkt": open_ticket_count,
                        "ren": renewal_count,
                        "lead": open_lead_count,
                        "rwk": open_rework_count,
                        "enq": open_enquiry_count,
                    })

                # Run background reminders non-blocking so cold starts don't stall page load
                if now - _last_reminders_run > 1800:
                    _last_reminders_run = now
                    def _run_bg_reminders(flask_app):
                        with flask_app.app_context():
                            try:
                                from .reminders import process_visit_reminders, process_milestones
                                process_visit_reminders()
                                process_milestones()
                            except Exception:
                                pass
                    _th.Thread(target=_run_bg_reminders, args=(app,), daemon=True).start()
        return {
            "COMPANY_NAME": app.config["COMPANY_NAME"],
            "COMPANY_CITY": app.config["COMPANY_CITY"],
            "COMPANY_TAGLINE": app.config["COMPANY_TAGLINE"],
            "EMERGENCY_HOTLINE": app.config["EMERGENCY_HOTLINE"],
            "COMPANY_PHONE": app.config["COMPANY_PHONE"],
            "COMPANY_EMAIL": app.config["COMPANY_EMAIL"],
            "COMPANY_ADDRESS": app.config["COMPANY_ADDRESS"],
            "COMPANY_UPI_ID": app.config.get("COMPANY_UPI_ID", ""),
            "GOOGLE_REVIEW_URL": app.config.get("GOOGLE_REVIEW_URL", "https://search.google.com/local/writereview?placeid=ChIJNorthernStarFire"),
            "AI_ENABLED": Config.ai_enabled(),
            "unread_notifications": unread,
            "recent_notifications": recent_notifications,
            "pending_visit_review": pending_visit_review,
            "sq_action_count": sq_action_count,
            "payment_reminder_count": reminder_count,
            "open_ticket_count": open_ticket_count,
            "renewal_reminder_count": renewal_count,
            "open_lead_count": open_lead_count,
            "open_rework_count": open_rework_count,
            "open_enquiry_count": open_enquiry_count if current_user and current_user.is_authenticated and current_user.is_staff else 0,
            "RAZORPAY_ENABLED": Config.razorpay_enabled(),
            "can_see_customer_contact": (
                bool(current_user and getattr(current_user, "is_authenticated", False) and (
                    getattr(current_user, "is_manager", False) or
                    getattr(current_user, "is_admin", False) or
                    getattr(current_user, "role", None) in ("owner", "customer")
                ))
            ),
            "now": datetime.utcnow(),
            "today": date.today(),
        }

    @app.template_filter("privacy_phone")
    def privacy_phone(phone):
        if not phone:
            return "—"
        if current_user and current_user.is_authenticated and getattr(current_user, "is_staff", False) and not getattr(current_user, "is_manager", False):
            digits = "".join(filter(str.isdigit, str(phone)))
            if len(digits) >= 10:
                return f"+91 ••••• ••{digits[-2:]} [Office Only]"
            return "•••••••••• [Protected]"
        return phone

    @app.template_filter("privacy_email")
    def privacy_email(email):
        if not email:
            return "—"
        if current_user and current_user.is_authenticated and getattr(current_user, "is_staff", False) and not getattr(current_user, "is_manager", False):
            parts = str(email).split("@")
            if len(parts) == 2:
                return f"{parts[0][:2]}••••@{parts[1]} [Protected]"
            return "••••@••••.com [Protected]"
        return email

    @app.template_filter("datefmt")
    def datefmt(value, fmt="%d %b %Y"):
        if not value:
            return "—"
        return value.strftime(fmt)

    @app.after_request
    def _no_cache_html(response):
        """Every page here is dynamic/session-specific (notifications, role-gated
        content, live statuses) — never let a browser serve a stale cached copy.
        This matters a lot during phone-based testing: Safari's back-forward
        cache in particular will happily show a page from before your last
        template edit unless the response explicitly forbids it. Static files
        (CSS/JS/images/uploads) are left alone so they keep normal caching."""
        if request.path.startswith("/static/"):
            response.headers["Cache-Control"] = "public, max-age=2592000, stale-while-revalidate=86400"
        elif (
            request.method == "GET"
            and response.status_code == 200
            and request.endpoint in ("public.home", "public.policy")
            and not (current_user and getattr(current_user, "is_authenticated", False))
        ):
            response.headers["Cache-Control"] = "public, max-age=60, s-maxage=300, stale-while-revalidate=600"
        else:
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
        return response

    # Safe idempotent schema auto-sync: skip during serverless runtime (Vercel)
    # where all migrations are already present. Only runs locally when explicitly
    # triggered with RUN_DB_MIGRATIONS=true to eliminate 60-70s cold start delay.
    if os.getenv("RUN_DB_MIGRATIONS") == "true":
        with app.app_context():
            try:
                db.create_all()
            except Exception as e:
                app.logger.warning(f"db.create_all deferred: {e}")
            try:
                from sqlalchemy import text
                with db.engine.begin() as conn:
                    for table, cols in [
                        ("contracts", [
                            ("cash_collected_amount", "DOUBLE PRECISION"),
                            ("cash_collected_by_id", "INTEGER REFERENCES users(id)"),
                            ("cash_collected_at", "TIMESTAMP"),
                            ("cash_collected_notes", "TEXT"),
                            ("cash_collection_status", "VARCHAR(30) DEFAULT 'none'"),
                            ("voice_note", "VARCHAR(255)"),
                            ("free_amc", "BOOLEAN DEFAULT FALSE"),
                            ("project_type", "VARCHAR(50) DEFAULT 'amc'"),
                            ("spoc_name", "VARCHAR(120)"),
                            ("spoc_phone", "VARCHAR(20)"),
                            ("spoc_role", "VARCHAR(60)"),
                            ("handover_engineer", "VARCHAR(120)"),
                            ("handover_technician", "VARCHAR(120)"),
                            ("handover_signed_at", "TIMESTAMP"),
                            ("handover_doc_path", "VARCHAR(255)"),
                            ("handover_report_id", "INTEGER REFERENCES health_check_reports(id)")
                        ]),
                        ("quotations", [
                            ("cash_collected_amount", "DOUBLE PRECISION"),
                            ("cash_collected_by_id", "INTEGER REFERENCES users(id)"),
                            ("cash_collected_at", "TIMESTAMP"),
                            ("cash_collected_notes", "TEXT"),
                            ("cash_collection_status", "VARCHAR(30) DEFAULT 'none'"),
                            ("waiver_text", "TEXT"),
                            ("rejection_acknowledged", "BOOLEAN DEFAULT FALSE"),
                            ("negotiation_note", "TEXT"),
                            ("staff_response", "TEXT")
                        ]),
                        ("service_quotations", [
                            ("cash_collected_amount", "DOUBLE PRECISION"),
                            ("cash_collected_by_id", "INTEGER REFERENCES users(id)"),
                            ("cash_collected_at", "TIMESTAMP"),
                            ("cash_collected_notes", "TEXT"),
                            ("cash_collection_status", "VARCHAR(30) DEFAULT 'none'"),
                            ("staff_response", "TEXT")
                        ]),
                        ("visits", [
                            ("custom_label", "VARCHAR(120)"),
                            ("visit_type", "VARCHAR(50) DEFAULT 'regular'")
                        ]),
                        ("support_tickets", [
                            ("source", "VARCHAR(50) DEFAULT 'portal'"),
                            ("category", "VARCHAR(50) DEFAULT 'complaint'"),
                            ("site_name", "VARCHAR(150)"),
                            ("caller_name", "VARCHAR(120)"),
                            ("caller_phone", "VARCHAR(30)"),
                            ("assigned_to_id", "INTEGER REFERENCES users(id)"),
                            ("scheduled_date", "DATE")
                        ])
                    ]:
                        for col_name, col_type in cols:
                            try:
                                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col_name} {col_type}"))
                            except Exception:
                                pass
                    try:
                        conn.execute(text("ALTER TABLE support_tickets ALTER COLUMN customer_id DROP NOT NULL"))
                    except Exception:
                        pass
            except Exception:
                pass

    @app.errorhandler(403)
    def forbidden_error(e):
        from flask import redirect, url_for, flash
        from flask_login import current_user
        if current_user and current_user.is_authenticated:
            if getattr(current_user, "is_technician", False):
                flash("Access restricted to authorized personnel.", "warning")
                return redirect(url_for("admin.day_plan"))
            elif getattr(current_user, "is_staff", False):
                flash("Access restricted to authorized personnel.", "warning")
                return redirect(url_for("admin.dashboard"))
            else:
                flash("Staff console is for authorized staff only. Redirected to your portal.", "info")
                return redirect(url_for("portal.dashboard"))
        flash("Please log in to continue.", "info")
        return redirect(url_for("auth.login"))

    @app.after_request
    def _no_cache_html(resp):
        if resp.mimetype == "text/html":
            resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            resp.headers["Pragma"] = "no-cache"
        return resp

    return app