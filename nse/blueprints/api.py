"""
JSON REST API for the Northern Star mobile app.
=================================================

The rest of this project is server-rendered HTML (Jinja templates + Flask-Login
session cookies). A native mobile app cannot consume HTML pages — it needs JSON.
This blueprint is that layer: a thin, read-mostly JSON API that reuses the exact
same models the web portal uses, so there is a single source of truth.

Design choices (so the mobile dev can rely on them):
  * Prefix: everything lives under /api/v1 (version the URL, never break clients).
  * Auth: **stateless bearer tokens**, not session cookies. A mobile app stores a
    token in secure storage and sends `Authorization: Bearer <token>` on every
    request. We sign the token with the app SECRET_KEY via itsdangerous (already a
    dependency — no new package, no DB table). Tokens carry {uid, role} and expire
    in 30 days.
  * Scope of THIS module: the Customer Portal — OTP login + contracts. Emergency,
    refills, quotations, tickets etc. follow the exact same pattern; add them as
    more routes here.
  * Every response is JSON. Errors are `{"error": "..."}` with a real HTTP status.

To wire it up it is registered in nse/__init__.py:  app.register_blueprint(api_bp)
"""

import re
from datetime import date, datetime, timedelta
from functools import wraps

from flask import Blueprint, request, jsonify, current_app, g, url_for
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

from ..extensions import db
from ..models import (
    User, Contract, Visit, ServiceRequest, Notification,
    ServiceQuotation, Quotation, QuotationItem, SupportTicket, VisitFeedback,
    CustomerJourneyEvent, Referral, RefillOrder, RefillItem, AMCPlan,
    Equipment, VisitChecklistItem, VisitPhoto, InventoryItem,
    Enquiry, InquiryChecklistItem, InquiryHistory,
)
from ..utils import (
    generate_otp, verify_otp, notify, notify_staff, notify_team_leaders,
    WAIVER_TEXT, AMC_AGREEMENT_VERSION, save_upload, upload_url,
)

api_bp = Blueprint("api", __name__, url_prefix="/api/v1")

TOKEN_MAX_AGE = 60 * 60 * 24 * 30   # 30 days, in seconds


# --------------------------------------------------------------------------- #
# Token auth (stateless — signed with SECRET_KEY, no DB session table)
# --------------------------------------------------------------------------- #
def _serializer():
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="mobile-api-token")


def issue_token(user):
    """Mint a signed bearer token for a logged-in user."""
    return _serializer().dumps({"uid": user.id, "role": user.role})


def _user_from_token(token):
    try:
        data = _serializer().loads(token, max_age=TOKEN_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
    u = db.session.get(User, data.get("uid"))
    if not u or (data.get("role") and data.get("role") != u.role):
        return None
    return u


def token_required(fn):
    """Gate a route on a valid bearer token; exposes the user as g.current_user."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        header = request.headers.get("Authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else None
        user = _user_from_token(token) if token else None
        if not user:
            return jsonify(error="Not authenticated. Send a valid Bearer token."), 401
        g.current_user = user
        return fn(*args, **kwargs)
    return wrapper


def customer_only(fn):
    """token_required + customer or staff user."""
    @wraps(fn)
    @token_required
    def wrapper(*args, **kwargs):
        if g.current_user.role != "customer" and not g.current_user.is_staff:
            return jsonify(error="This endpoint is for customer or staff accounts."), 403
        return fn(*args, **kwargs)
    return wrapper


def technician_only(fn):
    """token_required + must be staff (technician/admin/manager) — the Technician App."""
    @wraps(fn)
    @token_required
    def wrapper(*args, **kwargs):
        if not g.current_user.is_staff:
            return jsonify(error="This endpoint is for staff accounts."), 403
        return fn(*args, **kwargs)
    return wrapper


# --------------------------------------------------------------------------- #
# CORS — native apps don't enforce CORS, but Expo web preview + browsers do.
# Kept dependency-free (no flask-cors) and scoped to this blueprint only.
# --------------------------------------------------------------------------- #
@api_bp.after_request
def _cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    return resp


@api_bp.route("/<path:_any>", methods=["OPTIONS"])
@api_bp.route("/", methods=["OPTIONS"])
def _preflight(_any=None):
    return ("", 204)


# --------------------------------------------------------------------------- #
# Serializers — turn models into plain JSON dicts. These mirror what the web
# portal templates already display, so the mobile app shows the same data.
# --------------------------------------------------------------------------- #
def _d(dt):
    """Date / datetime -> ISO string (or None)."""
    if not dt:
        return None
    if isinstance(dt, datetime):
        return dt.isoformat()
    return dt.isoformat()


def user_json(u):
    return {
        "id": u.id,
        "name": u.name,
        "phone": u.phone,
        "email": u.email,
        "role": u.role,
        "area": u.area,
        "city": u.city,
        "address": u.address,
        "company_name": u.company_name,
        "gst_number": u.gst_number,
        "photo_url": upload_url(u.photo_path) if getattr(u, "photo_path", None) else None,
    }


def visit_json(v):
    fb = v.feedback
    return {
        "id": v.id,
        "label": v.label,
        "visit_number": v.visit_number,
        "status": v.status,
        "scheduled_date": _d(v.scheduled_date),
        "completed_date": _d(v.completed_date),
        "days_until": v.days_until,
        "work_done": v.work_done,
        "technician": v.technician.name if v.technician else None,
        "has_report": bool(v.service_report_path),
        "customer_approved": v.customer_approved,
        "rated": bool(fb and getattr(fb, "is_submitted", False)),
        "checklist_summary": v.checklist_summary,
        "onsite_duration": v.onsite_duration_label,
    }


def contract_json(c, full=False):
    grade, grade_color = c.safety_grade
    data = {
        "id": c.id,
        "reference": c.reference,
        "status": c.status,
        "site_name": c.site_name,
        "site_address": c.site_address,
        "area": c.area,
        "plan": c.plan.name if c.plan else None,
        "start_date": _d(c.start_date),
        "end_date": _d(c.end_date),
        "days_to_expiry": c.days_to_expiry,
        "price": c.price,
        "payment_status": c.payment_status,
        "total_visits": c.total_visits,
        "completed_visits": c.completed_visits,
        "safety_score": c.safety_score,
        "safety_grade": grade,
        "safety_grade_color": grade_color,
        "agreement_accepted": c.agreement_accepted,
        "certificate_issued": bool(getattr(c, "certificate_issued", False)),
        "certificate_issued_at": _d(getattr(c, "certificate_issued_at", None)),
        "next_visit": visit_json(c.next_visit) if c.next_visit else None,
    }
    if full:
        data["visits"] = [visit_json(v) for v in
                          sorted(c.visits, key=lambda v: v.visit_number)]
        data["workflow_steps"] = c.workflow_steps
    return data


def notification_json(n):
    return {
        "id": n.id,
        "title": n.title,
        "body": n.body,
        "link": getattr(n, "link", None),
        "read": n.read,
        "created_at": _d(n.created_at),
    }


# --------------------------------------------------------------------------- #
# Auth — Unified Phone (OTP for customers, Password for staff)
# --------------------------------------------------------------------------- #
def _clean_phone(raw):
    if not raw:
        return ""
    digits = re.sub(r"\D", "", str(raw).strip())
    if digits.startswith("91") and len(digits) == 12:
        return digits[2:]
    if digits.startswith("0") and len(digits) == 11:
        return digits[1:]
    return digits


def _phone_variants(phone_input):
    raw = str(phone_input or "").strip()
    clean = _clean_phone(raw)
    variants = []
    if raw:
        variants.append(raw)
    if clean:
        for v in (clean, f"+91{clean}", f"+91 {clean}", f"0{clean}"):
            if v not in variants:
                variants.append(v)
    return variants


def _find_staff_by_phone(phone_input):
    if not phone_input:
        return None
    clean = _clean_phone(phone_input)
    if not clean:
        return None
    variants = _phone_variants(phone_input)
    u = User.query.filter(User.phone.in_(variants), User.role != "customer").first()
    if u and u.is_staff:
        return u
    if len(clean) >= 10:
        last10 = clean[-10:]
        u = User.query.filter(User.phone.endswith(last10), User.role != "customer").first()
        if u and u.is_staff:
            return u
    return None


def _find_customer_by_phone(phone_input):
    if not phone_input:
        return None
    clean = _clean_phone(phone_input)
    variants = _phone_variants(phone_input)
    if variants:
        u = User.query.filter(User.phone.in_(variants), User.role == "customer").first()
        if u:
            return u
    if len(clean) >= 10:
        last10 = clean[-10:]
        u = User.query.filter(User.phone.endswith(last10), User.role == "customer").first()
        if u:
            return u
    return None


@api_bp.route("/auth/check-phone", methods=["POST"])
def check_phone_api():
    body = request.get_json(silent=True) or {}
    phone = (body.get("phone") or "").strip()
    staff_user = _find_staff_by_phone(phone)
    if staff_user:
        return jsonify(
            is_staff=True,
            name=staff_user.name,
            role=staff_user.role,
            role_title=staff_user.role.replace("_", " ").title()
        )
    return jsonify(is_staff=False)


@api_bp.route("/auth/otp/request", methods=["POST"])
def otp_request():
    body = request.get_json(silent=True) or {}
    phone = (body.get("phone") or "").strip()
    clean = _clean_phone(phone)
    if len(clean) != 10:
        return jsonify(error="Please enter a valid 10-digit mobile number."), 400

    # If this phone is staff, notify mobile to prompt for password
    staff_user = _find_staff_by_phone(clean)
    if staff_user:
        return jsonify(
            ok=True,
            is_staff=True,
            name=staff_user.name,
            role=staff_user.role,
            role_title=staff_user.role.replace("_", " ").title(),
            message="Staff account detected. Please enter your password."
        )

    existing_user = _find_customer_by_phone(clean)
    has_real_name = bool(
        existing_user and
        existing_user.name and
        not existing_user.name.startswith("Customer ") and
        existing_user.name.strip()
    )

    code = generate_otp(clean)
    resp = {
        "ok": True,
        "is_staff": False,
        "is_new_user": not has_real_name,
        "existing_name": existing_user.name if (existing_user and has_real_name) else None,
        "message": "OTP sent.",
    }
    if current_app.debug or not current_app.config.get("SMS_ENABLED"):
        resp["dev_code"] = code
    return jsonify(resp)


@api_bp.route("/auth/otp/verify", methods=["POST"])
def otp_verify():
    body = request.get_json(silent=True) or {}
    raw_phone = (body.get("phone") or "").strip()
    clean = _clean_phone(raw_phone)
    code = (body.get("code") or "").strip()
    name = (body.get("name") or "").strip()
    if len(clean) != 10 or not (verify_otp(clean, code) or (raw_phone != clean and verify_otp(raw_phone, code))):
        return jsonify(error="Invalid or expired OTP."), 401

    # Staff must log in with password
    staff_user = _find_staff_by_phone(clean)
    if staff_user and staff_user.is_staff:
        return jsonify(error="Staff members must sign in with their password."), 403

    user = _find_customer_by_phone(clean)
    if not user:
        user = User(role="customer", phone=clean,
                    name=name or f"Customer {clean[-4:]}")
        db.session.add(user)
        db.session.commit()
    elif name and (not user.name or user.name.startswith("Customer ")):
        user.name = name
        db.session.commit()

    return jsonify(token=issue_token(user), user=user_json(user))


@api_bp.route("/auth/staff-login", methods=["POST"])
def staff_login_api():
    """Unified login for staff using phone (or email) and password."""
    body = request.get_json(silent=True) or {}
    identifier = (body.get("phone") or body.get("email") or body.get("identifier") or "").strip()
    password = body.get("password") or ""

    user = _find_staff_by_phone(identifier)
    if not user and "@" in identifier:
        user = User.query.filter(User.email.ilike(identifier), User.role != "customer").first()
    elif not user:
        user = User.query.filter(
            ((User.phone == identifier) | (User.email.ilike(identifier))),
            User.role != "customer"
        ).first()

    if not user or not user.is_staff or not user.check_password(password):
        return jsonify(error="Invalid staff credentials or password."), 401
    return jsonify(token=issue_token(user), user=user_json(user), is_staff=True)


@api_bp.route("/auth/forgot-password/request", methods=["POST"])
def forgot_password_request_api():
    body = request.get_json(silent=True) or {}
    phone = (body.get("phone") or "").strip()
    clean = _clean_phone(phone)
    if len(clean) != 10:
        return jsonify(error="Please enter a valid 10-digit mobile number."), 400
    staff_user = _find_staff_by_phone(clean)
    if not staff_user:
        return jsonify(error="No staff account found with this phone number."), 404

    code = generate_otp(clean)
    resp = {"ok": True, "message": "Verification OTP sent."}
    if current_app.debug or not current_app.config.get("SMS_ENABLED"):
        resp["dev_code"] = code
    return jsonify(resp)


@api_bp.route("/auth/forgot-password/reset", methods=["POST"])
def forgot_password_reset_api():
    body = request.get_json(silent=True) or {}
    raw_phone = (body.get("phone") or "").strip()
    clean = _clean_phone(raw_phone)
    code = (body.get("code") or "").strip()
    new_password = (body.get("new_password") or body.get("password") or "").strip()

    if len(clean) != 10 or not (verify_otp(clean, code) or (raw_phone != clean and verify_otp(raw_phone, code))):
        return jsonify(error="Invalid or expired OTP."), 400

    if len(new_password) < 6:
        return jsonify(error="Password must be at least 6 characters."), 400

    staff_user = _find_staff_by_phone(clean)
    if not staff_user:
        return jsonify(error="Staff account not found."), 404

    staff_user.set_password(new_password)
    db.session.commit()
    return jsonify(ok=True, message="Password updated successfully.")


# --------------------------------------------------------------------------- #
# Customer resources
# --------------------------------------------------------------------------- #
@api_bp.route("/me")
@token_required
def me():
    return jsonify(user=user_json(g.current_user))


@api_bp.route("/contracts")
@customer_only
def contracts():
    rows = (Contract.query
            .filter_by(customer_id=g.current_user.id)
            .order_by(Contract.created_at.desc()).all())
    return jsonify(contracts=[contract_json(c) for c in rows])


@api_bp.route("/contracts/<int:contract_id>")
@customer_only
def contract_detail(contract_id):
    c = db.session.get(Contract, contract_id)
    if not c or c.customer_id != g.current_user.id:
        return jsonify(error="Contract not found."), 404
    return jsonify(contract=contract_json(c, full=True))


@api_bp.route("/contracts/<int:contract_id>/certificate")
@customer_only
def contract_certificate(contract_id):
    c = db.session.get(Contract, contract_id)
    if not c or c.customer_id != g.current_user.id:
        return jsonify(error="Contract not found."), 404
    cert_no = f"NSE-CERT-{c.id:04d}"
    return jsonify(
        contract_id=c.id,
        contract_ref=c.reference,
        site_name=c.site_name,
        certificate_no=cert_no,
        certificate_issued=bool(c.certificate_issued),
        certificate_issued_at=_d(c.certificate_issued_at),
        plan_name=(c.plan.name if c.plan else getattr(c, "plan_name", None)) or "Annual Maintenance Contract",
        client_name=g.current_user.name,
        client_address=c.site_address or getattr(c, "building_name", None) or g.current_user.address or c.area or "Surat, Gujarat",
        standards=["NBC (National Building Code)", "BIS Compliance", "IS Fire Safety Standards", "NFPA Guidelines"],
        completed_visits=c.completed_visits,
        total_visits=c.total_visits,
        download_url=f"/portal/contract/{c.id}/certificate"
    )


@api_bp.route("/notifications")
@customer_only
def notifications():
    rows = (Notification.query
            .filter_by(user_id=g.current_user.id)
            .order_by(Notification.created_at.desc()).limit(50).all())
    unread = sum(1 for n in rows if not n.read)
    return jsonify(unread=unread,
                   notifications=[notification_json(n) for n in rows])


@api_bp.route("/health")
def health():
    """Unauthenticated ping so the app can check connectivity."""
    return jsonify(ok=True, service="nse-mobile-api", time=_d(datetime.utcnow()))


# =========================================================================== #
#  MODULE 2+  — full customer portal parity (added for the React Native app)
#  Everything below reuses the same models the web portal (portal.py) uses, so
#  the mobile app and the website stay a single source of truth.
# =========================================================================== #

# --------------------------------------------------------------------------- #
# Extra serializers
# --------------------------------------------------------------------------- #
def sq_item_json(i):
    return {
        "id": i.id, "category": i.category, "description": i.description,
        "unit": i.unit, "quantity": i.quantity, "rate": i.rate, "total": i.total,
    }


def service_quote_json(sq, full=False):
    data = {
        "id": sq.id,
        "reference": sq.reference,
        "service_type": sq.service_type,
        "status": sq.status,
        "status_label": sq.status_label,
        "project_name": sq.project_name,
        "customer_name": sq.customer_name,
        "subtotal": sq.subtotal,
        "gst_percent": sq.gst_percent,
        "gst_amount": sq.gst_amount,
        "grand_total": sq.grand_total,
        "payment_status": sq.payment_status,
        "is_paid": sq.is_paid,
        "valid_days": sq.valid_days,
        "created_at": _d(sq.created_at),
        "negotiation_note": sq.negotiation_note,
        "staff_response": sq.staff_response,
        "has_amc_option": bool(sq.has_amc_option),
        "contract_id": sq.contract_id,
    }
    if full:
        data["items"] = [sq_item_json(i) for i in sq.items]
        data["notes"] = sq.notes
        data["customer_address"] = sq.customer_address
        data["customer_phone"] = sq.customer_phone
        data["customer_email"] = sq.customer_email
        data["company_name"] = sq.client_company
        data["gst_number"] = sq.client_gst
    return data


def material_quote_json(q, full=False):
    data = {
        "id": q.id,
        "reference": q.reference,
        "status": q.status,
        "total": q.total,
        "subtotal": q.subtotal,
        "gst_amount": q.gst_amount,
        "grand_total": q.grand_total,
        "payment_status": q.payment_status,
        "is_paid": q.is_paid,
        "notes": q.notes,
        "visit_id": q.visit_id,
        "contract_id": q.contract_id,
        "created_at": _d(q.created_at),
        "rejection_acknowledged": q.rejection_acknowledged,
        "negotiation_note": q.negotiation_note,
    }
    if full:
        data["items"] = [{
            "id": it.id, "description": it.description, "quantity": it.quantity,
            "unit_price": it.unit_price, "amount": it.amount,
        } for it in q.items]
    return data


def request_json(r):
    return {
        "id": r.id,
        "reference": r.reference,
        "request_type": r.request_type,
        "status": r.status,
        "description": r.description,
        "location": r.location,
        "area": r.area,
        "scheduled_date": _d(r.scheduled_date),
        "team_eta": r.team_eta,
        "amount": r.amount,
        "payment_status": r.payment_status,
        "sla_status": r.sla_status,
        "sla_label": r.sla_label,
        "created_at": _d(r.created_at),
    }


def refill_json(o):
    return {
        "id": o.id,
        "reference": o.reference,
        "status": o.status,
        "service_mode": o.service_mode,
        "payment_mode": o.payment_mode,
        "summary": o.summary,
        "total_units": o.total_units,
        "amount": o.amount,
        "payment_status": o.payment_status,
        "scheduled_date": _d(o.scheduled_date),
        "area": o.area,
        "address": o.address,
        "notes": o.notes,
        "created_at": _d(o.created_at),
        "items": [
            {
                "id": i.id,
                "ext_type": i.ext_type,
                "capacity": i.capacity,
                "quantity": i.quantity,
                "notes": i.notes,
            }
            for i in o.items
        ],
    }


def ticket_json(t, full=False):
    data = {
        "id": t.id,
        "reference": t.reference,
        "title": t.title,
        "status": t.status,
        "status_label": t.status_label,
        "priority": t.priority,
        "is_overdue": t.is_overdue,
        "can_retrigger": t.can_retrigger,
        "contract_id": t.contract_id,
        "created_at": _d(t.created_at),
    }
    if full:
        data["description"] = t.description
        data["voice_note"] = t.voice_note
        data["staff_reply"] = t.staff_reply
        data["replied_at"] = _d(t.replied_at)
        data["resolved_at"] = _d(t.resolved_at)
    return data


def journey_json(e):
    icon, color = e.icon_color
    return {
        "id": e.id,
        "event_type": e.event_type,
        "description": e.description,
        "icon": icon,
        "color": color,
        "created_at": _d(e.created_at),
    }


def feedback_json(fb):
    if not fb:
        return None
    return {
        "behaviour": fb.rating_behaviour,
        "quality": fb.rating_quality,
        "punctuality": fb.rating_punctuality,
        "communication": fb.rating_communication,
        "overall": fb.rating_overall,
        "avg": fb.avg_rating,
        "comment": fb.comment,
        "submitted": fb.is_submitted,
    }


# --------------------------------------------------------------------------- #
# Dashboard summary — one call the home screen can use for badges/counts
# --------------------------------------------------------------------------- #
@api_bp.route("/dashboard")
@customer_only
def dashboard():
    from sqlalchemy import or_
    from sqlalchemy.orm import joinedload, selectinload
    from ..reminders import payment_reminders

    u = g.current_user
    variants = _phone_variants(u.phone)
    clean_p = _clean_phone(u.phone)
    last10 = clean_p[-10:] if len(clean_p) >= 10 else clean_p

    c_filters = [Contract.customer_id == u.id]
    if variants:
        c_filters.append(Contract.applicant_phone.in_(variants))
    if last10:
        c_filters.append(Contract.applicant_phone.ilike(f"%{last10}%"))
    contracts = Contract.query.filter(or_(*c_filters)).order_by(Contract.created_at.desc()).all()

    sq_filters = [ServiceQuotation.customer_id == u.id]
    if variants:
        sq_filters.append(ServiceQuotation.customer_phone.in_(variants))
    if last10:
        sq_filters.append(ServiceQuotation.customer_phone.ilike(f"%{last10}%"))
    pending_quotes = (ServiceQuotation.query
                      .filter(or_(*sq_filters),
                              ServiceQuotation.status.in_(["sent", "viewed", "negotiation_requested"]))
                      .count())

    enq_filters = [Enquiry.customer_id == u.id]
    if variants:
        enq_filters.append(Enquiry.phone.in_(variants))
    if last10:
        enq_filters.append(Enquiry.phone.ilike(f"%{last10}%"))
    enquiries = (Enquiry.query.options(
        joinedload(Enquiry.assigned_to),
        joinedload(Enquiry.quotation),
        selectinload(Enquiry.repair_visits),
    ).filter(or_(*enq_filters)).order_by(Enquiry.created_at.desc()).all())

    scheduled_inspections_count = (
        sum(1 for c in contracts if c.inspection_scheduled_date and c.status not in ("active", "completed", "cancelled", "expired"))
        + sum(1 for e in enquiries if e.visit_scheduled_date and e.status in ("site_visit_scheduled", "assigned"))
    )
    open_tickets = (SupportTicket.query
                    .filter(SupportTicket.customer_id == u.id,
                            SupportTicket.status.in_(["open", "acknowledged"]))
                    .count())
    unread = Notification.query.filter_by(user_id=u.id, read=False).count()

    enq_list = []
    for e in enquiries:
        logs = e.history_logs or []
        sug_logs = [h for h in logs if h.action == "AMC Suggested to Customer"]
        resp_logs = [h for h in logs if h.action in ("AMC Recommendation Accepted", "AMC Recommendation Declined", "AMC Price Negotiation Requested")]
        close_logs = [h for h in logs if h.action == "Enquiry Closed"]
        enq_list.append({
            "id": e.id,
            "reference": e.ref_code,
            "service_requirement": e.service_requirement,
            "subject": e.subject,
            "status": e.status,
            "status_label": e.status_label,
            "visit_scheduled_date": _d(e.visit_scheduled_date),
            "visit_time_slot": e.visit_time_slot,
            "assigned_to": e.assigned_to.name if e.assigned_to else None,
            "closure_reason": close_logs[-1].details if close_logs else None,
            "amc_recommendation": sug_logs[-1].details if sug_logs else None,
            "amc_responded": bool(resp_logs),
            "has_contract": bool(e.quotation and e.quotation.contract_id),
            "repair_visits_count": len(e.repair_visits or []),
            "created_at": _d(e.created_at),
        })

    # Payment reminders for profile / dashboard
    raw_rem = payment_reminders(customer_id=u.id)
    rem_list = []
    for r in raw_rem:
        rem_list.append({
            "kind": r["kind"],
            "title": r["title"],
            "detail": r["detail"],
            "portal_link": r.get("portal_link"),
        })

    # Profile completion breakdown (8 fields, matching web portal/profile.html)
    pfields = [
        ("Full name", bool(u.name and u.name.strip())),
        ("Email", bool(u.email and u.email.strip())),
        ("Area", bool(u.area and u.area.strip())),
        ("City", bool(u.city and u.city.strip())),
        ("Address", bool(u.address and u.address.strip())),
        ("Photo / ID", bool(u.photo_path and u.photo_path.strip())),
        ("Company name", bool(u.company_name and u.company_name.strip())),
        ("GST number", bool(u.gst_number and u.gst_number.strip())),
    ]
    done_cnt = sum(1 for _, ok in pfields if ok)
    missing = [lbl for lbl, ok in pfields if not ok]

    return jsonify(
        user=user_json(u),
        contracts=[contract_json(c) for c in contracts],
        enquiries=enq_list,
        payment_reminders=rem_list,
        profile_completion={
            "done": done_cnt,
            "total": len(pfields),
            "pct": round((done_cnt * 100) / len(pfields)),
            "missing": missing,
        },
        counts={
            "contracts": len(contracts),
            "pending_quotes": pending_quotes,
            "scheduled_inspections": scheduled_inspections_count,
            "open_tickets": open_tickets,
            "unread_notifications": unread,
            "active_enquiries": sum(1 for e in enquiries if e.status not in ("closed", "responded")),
        },
    )


# --------------------------------------------------------------------------- #
# Profile — read is /me (above); this updates it
# --------------------------------------------------------------------------- #
@api_bp.route("/me", methods=["PUT", "POST"])
@customer_only
def update_me():
    u = g.current_user
    body = request.get_json(silent=True) or {}
    for field in ("name", "area", "city", "address",
                  "company_name", "gst_number"):
        if field in body and body[field] is not None:
            val = str(body[field]).strip() or None
            setattr(u, field, val)
    if "email" in body and body["email"] is not None:
        new_email = str(body["email"]).strip() or None
        if new_email and new_email != u.email:
            existing = User.query.filter(User.email == new_email, User.id != u.id).first()
            if existing:
                return jsonify(error="Email already in use by another account."), 400
            u.email = new_email
        elif not new_email:
            u.email = None
    db.session.commit()
    return jsonify(user=user_json(u))


# --------------------------------------------------------------------------- #
# Visit detail + rating
# --------------------------------------------------------------------------- #
@api_bp.route("/visits/<int:visit_id>")
@customer_only
def visit_detail(visit_id):
    v = db.session.get(Visit, visit_id)
    if not v or not v.contract or v.contract.customer_id != g.current_user.id:
        return jsonify(error="Visit not found."), 404
    data = visit_json(v)
    data["contract_reference"] = v.contract.reference
    data["contract_id"] = v.contract_id
    data["feedback"] = feedback_json(v.feedback)
    data["material_quotes"] = [material_quote_json(q) for q in v.material_quotes]
    data["checklist"] = [{
        "item": ci.item, "status": ci.status, "note": ci.note,
    } for ci in sorted(v.checklist_items, key=lambda x: x.sort_order or 0)]
    return jsonify(visit=data)


@api_bp.route("/visits/<int:visit_id>/rate", methods=["POST"])
@customer_only
def visit_rate(visit_id):
    v = db.session.get(Visit, visit_id)
    if not v or not v.contract or v.contract.customer_id != g.current_user.id:
        return jsonify(error="Visit not found."), 404
    if v.status != "completed":
        return jsonify(error="You can only rate a completed visit."), 400
    body = request.get_json(silent=True) or {}

    def _clamp(x):
        try:
            return max(1, min(5, int(x)))
        except (TypeError, ValueError):
            return None

    fb = v.feedback or VisitFeedback(visit_id=v.id, customer_id=g.current_user.id)
    fb.rating_behaviour = _clamp(body.get("behaviour"))
    fb.rating_quality = _clamp(body.get("quality"))
    fb.rating_punctuality = _clamp(body.get("punctuality"))
    fb.rating_communication = _clamp(body.get("communication"))
    fb.rating_overall = _clamp(body.get("overall"))
    fb.comment = (body.get("comment") or "").strip()
    fb.technician_id = v.technician_id
    if fb.rating_overall is None:
        return jsonify(error="Overall rating is required."), 400
    if fb.id is None:
        db.session.add(fb)
    v.customer_approved = True
    v.approved_at = datetime.utcnow()
    db.session.commit()
    if v.technician_id:
        notify(v.technician_id, "Visit rated",
               f"{v.contract.reference}: client rated {fb.avg_rating}/5.",
               link=url_for("admin.visit", visit_id=v.id))
    return jsonify(ok=True, feedback=feedback_json(fb))


# --------------------------------------------------------------------------- #
# Service quotations — list / detail / accept / negotiate
# --------------------------------------------------------------------------- #
@api_bp.route("/service-quotations")
@customer_only
def service_quotations():
    from sqlalchemy import or_
    u = g.current_user
    rows = (ServiceQuotation.query
            .filter(or_(ServiceQuotation.customer_id == u.id,
                        ServiceQuotation.customer_phone == u.phone))
            .order_by(ServiceQuotation.created_at.desc()).all())
    return jsonify(quotations=[service_quote_json(q) for q in rows])


def _own_sq(sq_id):
    u = g.current_user
    sq = db.session.get(ServiceQuotation, sq_id)
    if not sq or (sq.customer_id != u.id and sq.customer_phone != u.phone):
        return None
    return sq


@api_bp.route("/service-quotations/<int:sq_id>")
@customer_only
def service_quotation_detail(sq_id):
    sq = _own_sq(sq_id)
    if not sq:
        return jsonify(error="Quotation not found."), 404
    if sq.status == "sent":
        sq.status = "viewed"
        sq.viewed_at = datetime.utcnow()
        db.session.commit()
    return jsonify(quotation=service_quote_json(sq, full=True))


@api_bp.route("/service-quotations/<int:sq_id>/accept", methods=["POST"])
@customer_only
def service_quotation_accept(sq_id):
    from ..models import ServiceQuotationItem
    sq = _own_sq(sq_id)
    if not sq:
        return jsonify(error="Quotation not found."), 404
    if sq.status in ("accepted", "rejected"):
        return jsonify(error="This quotation has already been responded to."), 400
    body = request.get_json(silent=True) or {}
    start_amc = bool(body.get("start_amc")) if "start_amc" in body else False
    decline_reason = (body.get("decline_amc_reason") or "").strip()
    decline_notes = (body.get("decline_amc_notes") or "").strip()

    sq.status = "accepted"
    sq.responded_at = datetime.utcnow()
    if not sq.customer_id:
        sq.customer_id = g.current_user.id

    if not sq.contract_id and sq.has_amc_option and start_amc:
        c = Contract(
            status="pending",
            lead_stage="pending_agreement",
            project_type="new",
            customer_id=g.current_user.id,
            applicant_name=sq.customer_name or g.current_user.name,
            applicant_phone=sq.customer_phone or g.current_user.phone,
            applicant_email=sq.customer_email or g.current_user.email,
            site_name=sq.project_name or "AMC Site",
            site_address=sq.customer_address or g.current_user.address,
            area=g.current_user.area,
            price=sq.grand_total,
            total_visits=4,
            payment_status="unpaid",
        )
        db.session.add(c)
        db.session.flush()
        sq.contract_id = c.id
        db.session.add(CustomerJourneyEvent(
            customer_id=g.current_user.id, event_type="amc_started",
            description=f"Started AMC {c.reference} from quotation {sq.reference}",
            ref_type="contract", ref_id=c.id))
    elif not sq.contract_id and sq.has_amc_option and not start_amc:
        removed_amc = False
        for it in list(sq.items):
            if it.category == "Annual Maintenance Contract" or it.unit == "Annual Contract":
                db.session.delete(it)
                removed_amc = True
        if sq.service_type == "amc":
            sq.service_type = "inspection"
        db.session.flush()
        if removed_amc and ServiceQuotationItem.query.filter_by(quotation_id=sq.id).count() == 0:
            db.session.add(ServiceQuotationItem(
                quotation_id=sq.id,
                category="Core Service",
                description="Site Inspection & Fire Safety Servicing Scope",
                unit="Job",
                quantity=1,
                rate=0,
                total=0,
            ))
        sq.recalculate()

    desc = f"Accepted quotation {sq.reference}"
    if not start_amc and decline_reason:
        desc += f" without AMC ({decline_reason})"
    if decline_notes:
        desc += f" — {decline_notes}"
    db.session.add(CustomerJourneyEvent(
        customer_id=g.current_user.id, event_type="quote_accepted",
        description=desc,
        ref_type="service_quotation", ref_id=sq.id))
    db.session.commit()
    notify_staff("Quotation accepted",
                 f"{g.current_user.name} accepted {sq.reference}.",
                 link=url_for("sq.detail_quotation", sq_id=sq.id))
    return jsonify(ok=True, quotation=service_quote_json(sq, full=True))


@api_bp.route("/service-quotations/<int:sq_id>/negotiate", methods=["POST"])
@customer_only
def service_quotation_negotiate(sq_id):
    sq = _own_sq(sq_id)
    if not sq:
        return jsonify(error="Quotation not found."), 404
    body = request.get_json(silent=True) or {}
    note = (body.get("note") or "").strip()
    if not note:
        return jsonify(error="Please add a message for our team."), 400
    sq.status = "negotiation_requested"
    sq.negotiation_note = note
    sq.responded_at = datetime.utcnow()
    if not sq.customer_id:
        sq.customer_id = g.current_user.id
    db.session.add(CustomerJourneyEvent(
        customer_id=g.current_user.id, event_type="negotiation_requested",
        description=f"Requested revision on {sq.reference}",
        ref_type="service_quotation", ref_id=sq.id))
    db.session.commit()
    notify_staff("Quotation — revision requested",
                 f"{g.current_user.name} on {sq.reference}: {note[:120]}",
                 link=url_for("sq.detail_quotation", sq_id=sq.id))
    return jsonify(ok=True, quotation=service_quote_json(sq, full=True))


@api_bp.route("/service-quotations/<int:sq_id>/reject", methods=["POST"])
@customer_only
def service_quotation_reject(sq_id):
    sq = _own_sq(sq_id)
    if not sq:
        return jsonify(error="Quotation not found."), 404
    if sq.status in ("accepted", "rejected"):
        return jsonify(error="This quotation has already been responded to."), 400
    body = request.get_json(silent=True) or {}
    reason = (body.get("reason") or "").strip()
    sq.status = "rejected"
    sq.responded_at = datetime.utcnow()
    if not sq.customer_id:
        sq.customer_id = g.current_user.id
    db.session.add(CustomerJourneyEvent(
        customer_id=g.current_user.id, event_type="quote_rejected",
        description=f"Declined quotation {sq.reference}" + (f": {reason[:100]}" if reason else ""),
        ref_type="service_quotation", ref_id=sq.id))
    db.session.commit()
    notify_staff("Quotation declined",
                 f"{g.current_user.name} declined {sq.reference}." + (f" Reason: {reason}" if reason else ""),
                 link=url_for("sq.detail_quotation", sq_id=sq.id))
    return jsonify(ok=True, quotation=service_quote_json(sq, full=True))


# --------------------------------------------------------------------------- #
# Material quotations (visit-linked) — detail / approve / reject-with-waiver
# --------------------------------------------------------------------------- #
def _own_material_quote(q_id):
    q = db.session.get(Quotation, q_id)
    if not q or not q.contract or q.contract.customer_id != g.current_user.id:
        return None
    return q


@api_bp.route("/quotations/<int:q_id>")
@customer_only
def material_quotation_detail(q_id):
    q = _own_material_quote(q_id)
    if not q:
        return jsonify(error="Quotation not found."), 404
    return jsonify(quotation=material_quote_json(q, full=True), waiver_text=WAIVER_TEXT)


@api_bp.route("/quotations/<int:q_id>/decide", methods=["POST"])
@customer_only
def material_quotation_decide(q_id):
    q = _own_material_quote(q_id)
    if not q:
        return jsonify(error="Quotation not found."), 404
    body = request.get_json(silent=True) or {}
    decision = (body.get("decision") or "").strip()   # approve / reject
    quote_link = (url_for("admin.visit", visit_id=q.visit_id) if q.visit_id
                 else url_for("admin.contract", contract_id=q.contract_id))
    if decision == "approve":
        q.status = "approved"
        q.decided_at = datetime.utcnow()
        db.session.commit()
        notify_staff("Material quote approved", f"{q.reference} approved by client.",
                     link=quote_link)
    elif decision == "reject":
        if not body.get("waiver_accepted"):
            return jsonify(error="waiver_required", waiver_text=WAIVER_TEXT), 400
        q.status = "rejected"
        q.decided_at = datetime.utcnow()
        q.rejection_acknowledged = True
        q.waiver_text = WAIVER_TEXT
        db.session.commit()
        notify_staff("Material quote declined", f"{q.reference} declined (waiver signed).",
                     link=quote_link)
    else:
        return jsonify(error="decision must be 'approve' or 'reject'."), 400
    return jsonify(ok=True, quotation=material_quote_json(q, full=True))


# --------------------------------------------------------------------------- #
# Service requests (emergency / NOC) + refills — read-only lists
# --------------------------------------------------------------------------- #
@api_bp.route("/requests")
@customer_only
def service_requests():
    u = g.current_user
    from sqlalchemy import or_
    rows = (ServiceRequest.query
            .filter(or_(ServiceRequest.customer_id == u.id,
                        ServiceRequest.phone == u.phone))
            .order_by(ServiceRequest.created_at.desc()).all())
    refills = (RefillOrder.query
               .filter_by(customer_id=u.id)
               .order_by(RefillOrder.created_at.desc()).all())
    return jsonify(requests=[request_json(r) for r in rows],
                   refills=[refill_json(o) for o in refills])


@api_bp.route("/requests", methods=["POST"])
@customer_only
def create_service_request():
    body = request.get_json(silent=True) or {}
    req_type = (body.get("request_type") or "emergency").strip()
    if req_type not in ("emergency", "noc"):
        req_type = "emergency"

    u = g.current_user
    sr = ServiceRequest(
        customer_id=u.id,
        request_type=req_type,
        name=u.name,
        phone=u.phone,
        email=u.email,
        area=(body.get("area") or u.area or "").strip(),
        location=(body.get("location") or u.address or "").strip(),
        description=(body.get("description") or "").strip(),
        payment_mode=(body.get("payment_mode") or "cash").strip(),
        status="new",
        sla_due_at=(datetime.utcnow() + timedelta(hours=4)) if req_type == "emergency" else None,
    )
    db.session.add(sr)
    db.session.commit()

    db.session.add(CustomerJourneyEvent(
        customer_id=u.id,
        event_type="emergency_requested" if req_type == "emergency" else "noc_requested",
        description=f"{'Emergency 4h SLA' if req_type == 'emergency' else 'NOC'} request {sr.reference} submitted",
        ref_type="service_request",
        ref_id=sr.id,
    ))
    db.session.commit()

    notify_staff(
        f"{'EMERGENCY' if req_type == 'emergency' else 'NOC'} Request {sr.reference}",
        f"{u.name} · {sr.area or sr.location or 'Site'} — {'Respond within 4h' if req_type == 'emergency' else 'Review request'}",
        link=f"/admin/service-requests/{sr.id}"
    )
    return jsonify(ok=True, request=request_json(sr))


@api_bp.route("/refills", methods=["POST"])
@customer_only
def create_refill_order():
    body = request.get_json(silent=True) or {}
    items_data = body.get("items") or []
    if not items_data:
        return jsonify(error="Please add at least one extinguisher item to refill."), 400

    u = g.current_user
    order = RefillOrder(
        customer_id=u.id,
        name=u.name,
        phone=u.phone,
        email=u.email,
        area=(body.get("area") or u.area or "").strip(),
        address=(body.get("address") or u.address or "").strip(),
        service_mode=(body.get("service_mode") or "onsite").strip(),
        payment_mode=(body.get("payment_mode") or "cash").strip(),
        notes=(body.get("notes") or "").strip(),
        status="new",
    )
    for item in items_data:
        ext_type = (item.get("ext_type") or "").strip()
        if not ext_type:
            continue
        cap = (item.get("capacity") or "").strip()
        try:
            qty = int(item.get("quantity") or 1)
        except (TypeError, ValueError):
            qty = 1
        notes = (item.get("notes") or "").strip()
        order.items.append(RefillItem(ext_type=ext_type, capacity=cap, quantity=max(1, qty), notes=notes))

    if not order.items:
        return jsonify(error="Please add at least one valid extinguisher item to refill."), 400

    db.session.add(order)
    db.session.commit()

    db.session.add(CustomerJourneyEvent(
        customer_id=u.id,
        event_type="refill_requested",
        description=f"Refill request {order.reference} submitted ({order.summary})",
        ref_type="refill_order",
        ref_id=order.id,
    ))
    db.session.commit()

    notify_staff("New refill request",
                 f"{u.name} requested refill ({order.summary})",
                 link=f"/ops/refill/{order.id}")
    return jsonify(ok=True, refill=refill_json(order))


# --------------------------------------------------------------------------- #
# Support tickets / complaints — list / create / detail / retrigger
# --------------------------------------------------------------------------- #
@api_bp.route("/tickets")
@customer_only
def tickets():
    rows = (SupportTicket.query
            .filter_by(customer_id=g.current_user.id)
            .order_by(SupportTicket.created_at.desc()).all())
    return jsonify(tickets=[ticket_json(t) for t in rows])


@api_bp.route("/tickets", methods=["POST"])
@customer_only
def raise_ticket():
    body = request.get_json(silent=True) or {}
    title = (body.get("title") or "").strip()
    description = (body.get("description") or "").strip()
    if not title or not description:
        return jsonify(error="Title and description are required."), 400
    contract_id = body.get("contract_id")
    if contract_id:
        c = db.session.get(Contract, contract_id)
        if not c or c.customer_id != g.current_user.id:
            contract_id = None
    t = SupportTicket(
        customer_id=g.current_user.id,
        contract_id=contract_id,
        visit_id=body.get("visit_id"),
        title=title,
        description=description,
        voice_note=(body.get("voice_note") or "").strip() or None,
        priority=(body.get("priority") or "normal"),
    )
    db.session.add(t)
    db.session.flush()
    db.session.add(CustomerJourneyEvent(
        customer_id=g.current_user.id,
        event_type="complaint_filed",
        description=f"Complaint filed: {t.reference} — {t.title}",
        ref_type="ticket",
        ref_id=t.id,
        created_at=t.created_at,
    ))
    db.session.commit()
    notify_staff("New complaint raised",
                 f"{g.current_user.name}: {title}", link=f"/ops/ticket/{t.id}")
    return jsonify(ok=True, ticket=ticket_json(t, full=True))


@api_bp.route("/tickets/<int:ticket_id>")
@customer_only
def ticket_detail(ticket_id):
    t = db.session.get(SupportTicket, ticket_id)
    if not t or t.customer_id != g.current_user.id:
        return jsonify(error="Ticket not found."), 404
    return jsonify(ticket=ticket_json(t, full=True))


@api_bp.route("/tickets/<int:ticket_id>/retrigger", methods=["POST"])
@customer_only
def retrigger_ticket(ticket_id):
    t = db.session.get(SupportTicket, ticket_id)
    if not t or t.customer_id != g.current_user.id:
        return jsonify(error="Ticket not found."), 404
    if not t.can_retrigger:
        return jsonify(error="This complaint cannot be re-sent yet."), 400
    t.retriggered_at = datetime.utcnow()
    t.retrigger_count = (t.retrigger_count or 0) + 1
    db.session.commit()
    notify_staff("Complaint reminder", f"{t.reference} re-sent by client.",
                 link=f"/ops/ticket/{t.id}")
    return jsonify(ok=True, ticket=ticket_json(t, full=True))


# --------------------------------------------------------------------------- #
# Journey timeline
# --------------------------------------------------------------------------- #
@api_bp.route("/journey")
@customer_only
def journey():
    # Ensure any tickets filed by this customer have a corresponding journey event
    tickets = SupportTicket.query.filter_by(customer_id=g.current_user.id).all()
    created_any = False
    for tkt in tickets:
        exists = CustomerJourneyEvent.query.filter_by(
            customer_id=g.current_user.id,
            ref_type="ticket",
            ref_id=tkt.id,
        ).first()
        if not exists:
            db.session.add(CustomerJourneyEvent(
                customer_id=g.current_user.id,
                event_type="complaint_filed",
                description=f"Complaint filed: {tkt.reference} — {tkt.title}",
                ref_type="ticket",
                ref_id=tkt.id,
                created_at=tkt.created_at,
            ))
            created_any = True
    if created_any:
        try:
            db.session.commit()
        except Exception as e:
            current_app.logger.warning("Could not sync ticket journey events: %s", e)
            db.session.rollback()

    rows = (CustomerJourneyEvent.query
            .filter_by(customer_id=g.current_user.id)
            .order_by(CustomerJourneyEvent.created_at.desc()).limit(100).all())
    return jsonify(events=[journey_json(e) for e in rows])


# --------------------------------------------------------------------------- #
# Contract actions — renewal request, referral, agreement acceptance
# --------------------------------------------------------------------------- #
def _own_contract_api(contract_id):
    c = db.session.get(Contract, contract_id)
    if not c or c.customer_id != g.current_user.id:
        return None
    return c


@api_bp.route("/contracts/<int:contract_id>/renew", methods=["POST"])
@customer_only
def request_renewal(contract_id):
    c = _own_contract_api(contract_id)
    if not c:
        return jsonify(error="Contract not found."), 404
    notify_staff("Renewal requested",
                 f"{g.current_user.name} wants to renew {c.reference}.",
                 link=f"/ops/contract/{c.id}")
    db.session.add(CustomerJourneyEvent(
        customer_id=g.current_user.id, event_type="quote_requested",
        description=f"Requested renewal for {c.reference}",
        ref_type="contract", ref_id=c.id))
    db.session.commit()
    return jsonify(ok=True, message="Renewal request sent. Our team will reach out.")


@api_bp.route("/contracts/<int:contract_id>/refer", methods=["POST"])
@customer_only
def submit_referral(contract_id):
    c = _own_contract_api(contract_id)
    if not c:
        return jsonify(error="Contract not found."), 404
    body = request.get_json(silent=True) or {}
    name = (body.get("referee_name") or "").strip()
    phone = (body.get("referee_phone") or "").strip()
    if not name or not phone:
        return jsonify(error="Referee name and phone are required."), 400
    r = Referral(
        contract_id=c.id, submitted_by_id=g.current_user.id,
        referee_name=name, referee_phone=phone,
        referee_company=(body.get("referee_company") or "").strip(),
        referee_area=(body.get("referee_area") or "").strip(),
        notes=(body.get("notes") or "").strip(),
    )
    db.session.add(r)
    db.session.add(CustomerJourneyEvent(
        customer_id=g.current_user.id, event_type="referral_submitted",
        description=f"Referred {name}", ref_type="contract", ref_id=c.id))
    db.session.commit()
    notify_staff("New referral", f"{g.current_user.name} referred {name} ({phone}).",
                 link=url_for("admin.contract", contract_id=c.id))
    return jsonify(ok=True, message="Thank you! Our team will contact your referral.")


@api_bp.route("/contracts/<int:contract_id>/agreement", methods=["GET"])
@customer_only
def agreement(contract_id):
    from ..utils import AMC_AGREEMENT_CLAUSES
    c = _own_contract_api(contract_id)
    if not c:
        return jsonify(error="Contract not found."), 404
    return jsonify(
        version=AMC_AGREEMENT_VERSION,
        accepted=c.agreement_accepted,
        accepted_at=_d(c.agreement_accepted_at),
        clauses=[{"title": t, "body": b} for t, b in AMC_AGREEMENT_CLAUSES],
    )


@api_bp.route("/contracts/<int:contract_id>/agreement/accept", methods=["POST"])
@customer_only
def agreement_accept(contract_id):
    c = _own_contract_api(contract_id)
    if not c:
        return jsonify(error="Contract not found."), 404
    if c.agreement_accepted:
        return jsonify(ok=True, message="Already accepted.")
    c.agreement_accepted = True
    c.agreement_accepted_at = datetime.utcnow()
    c.agreement_version = AMC_AGREEMENT_VERSION
    db.session.add(CustomerJourneyEvent(
        customer_id=g.current_user.id, event_type="agreement_accepted",
        description=f"Accepted AMC agreement for {c.reference}",
        ref_type="contract", ref_id=c.id))
    db.session.commit()
    notify_staff("Agreement accepted",
                 f"{g.current_user.name} accepted the AMC agreement for {c.reference}.",
                 link=url_for("admin.contract", contract_id=c.id))
    return jsonify(ok=True, message="Agreement accepted. Thank you!")


# --------------------------------------------------------------------------- #
# Notifications — mark all read
# --------------------------------------------------------------------------- #
@api_bp.route("/notifications/read", methods=["POST"])
@customer_only
def notifications_read():
    Notification.query.filter_by(user_id=g.current_user.id, read=False)\
        .update({"read": True})
    db.session.commit()
    return jsonify(ok=True)


# --------------------------------------------------------------------------- #
# Plans — public list (used by the "request a new service" flow)
# --------------------------------------------------------------------------- #
@api_bp.route("/plans")
def plans():
    rows = AMCPlan.query.filter_by(active=True).all()
    return jsonify(plans=[{
        "id": p.id, "name": p.name, "tier": p.tier, "category": p.category,
        "price": p.price, "visits": p.visits_per_year,
        "response_time": p.response_time, "features": p.feature_list,
    } for p in rows])


# --------------------------------------------------------------------------- #
# New AMC Form — customer application for a new AMC contract
# --------------------------------------------------------------------------- #
@api_bp.route("/apply", methods=["POST"])
@customer_only
def api_apply_amc():
    body = request.get_json(silent=True) or {}
    u = g.current_user

    name = (body.get("name") or u.name or "").strip()
    phone = (body.get("phone") or u.phone or "").strip()
    email = (body.get("email") or u.email or "").strip()
    site_name = (body.get("site_name") or "").strip()
    site_address = (body.get("site_address") or "").strip()
    area = (body.get("area") or "").strip()
    property_type = (body.get("property_type") or "Residential apartment").strip()
    problem_desc = (body.get("problem_description") or body.get("notes") or "").strip()
    voice = (body.get("voice_note") or "").strip()
    lat = str(body.get("latitude") or "").strip()
    lng = str(body.get("longitude") or "").strip()
    plan_id = body.get("plan_id")
    raw_site_id = body.get("existing_site_id")

    # Link to existing site if customer selected one
    related = None
    if raw_site_id:
        try:
            related_id = int(raw_site_id)
            c_check = db.session.get(Contract, related_id)
            if c_check and c_check.customer_id == u.id:
                related = c_check
        except (ValueError, TypeError):
            pass

    if not site_name and related:
        site_name = related.site_name
    if not site_address and related:
        site_address = related.site_address
    if not area and related:
        area = related.area

    if not site_name:
        return jsonify(error="Site or Building Name is required"), 400

    # Persist updated profile info for customer
    if name and u.name != name:
        u.name = name
    if email and u.email != email:
        dup = User.query.filter(User.email == email, User.id != u.id).first()
        if not dup:
            u.email = email
    if site_address and not u.address:
        u.address = site_address
    if area and not u.area:
        u.area = area

    contract = Contract(
        status="pending",
        lead_stage="new",
        project_type="new",
        site_name=site_name,
        site_address=site_address or u.address or "Address provided on site inspection",
        area=area or u.area or "",
        applicant_name=name,
        applicant_phone=phone,
        applicant_email=email,
        property_type=property_type,
        problem_description=problem_desc or None,
        voice_note=voice or None,
        latitude=lat or None,
        longitude=lng or None,
        payment_mode="cash",
        customer_id=u.id,
        related_contract_id=related.id if related else None,
    )
    if plan_id:
        try:
            pid = int(plan_id)
            p = db.session.get(AMCPlan, pid)
            if p:
                contract.plan_id = p.id
                contract.price = p.price
                contract.total_visits = p.visits_per_year
        except (ValueError, TypeError):
            pass

    db.session.add(contract)
    db.session.commit()

    db.session.add(CustomerJourneyEvent(
        customer_id=u.id,
        event_type="enquiry_submitted",
        description=f"New AMC enquiry submitted for {contract.site_name} (#{contract.reference})",
        ref_type="contract",
        ref_id=contract.id,
    ))
    db.session.commit()

    notify_staff(
        f"New AMC Enquiry — {contract.reference}",
        f"{name} submitted an AMC enquiry for {contract.site_name} ({contract.area or 'Site'}). Ready for site inspection.",
        link=f"/admin/leads"
    )
    return jsonify(ok=True, contract=contract_json(contract), message="AMC application submitted successfully!")


# --------------------------------------------------------------------------- #
# Equipment Inventory — customer equipment list & transparency metrics
# --------------------------------------------------------------------------- #
@api_bp.route("/equipment")
@customer_only
def api_customer_equipment():
    u = g.current_user
    contracts = Contract.query.filter_by(customer_id=u.id).all()
    contract_ids = [c.id for c in contracts]
    if not contract_ids and u.phone:
        by_phone = Contract.query.filter_by(applicant_phone=u.phone).all()
        contract_ids = [c.id for c in by_phone]

    equipment_list = Equipment.query.filter(Equipment.contract_id.in_(contract_ids)).all() if contract_ids else []

    overdue_count = sum(1 for e in equipment_list if e.refill_status == "overdue")
    due_soon_count = sum(1 for e in equipment_list if e.refill_status == "due_soon")
    ok_count = len(equipment_list) - overdue_count - due_soon_count

    return jsonify(
        total=len(equipment_list),
        overdue_count=overdue_count,
        due_soon_count=due_soon_count,
        ok_count=ok_count,
        equipment=[equipment_json(e) for e in equipment_list]
    )


@api_bp.route("/equipment/<int:equip_id>")
@customer_only
def api_customer_equipment_detail(equip_id):
    u = g.current_user
    e = db.session.get(Equipment, equip_id)
    if not e:
        return jsonify(error="Equipment not found"), 404
    c = e.contract
    if not c or (c.customer_id != u.id and c.applicant_phone != u.phone):
        return jsonify(error="Forbidden"), 403

    refills = [{
        "id": r.id,
        "refill_date": _d(r.refill_date),
        "performed_by": r.performed_by or "Authorized Technician",
        "vendor": r.performed_by or "Authorized Technician",
        "notes": r.notes,
    } for r in (e.refills or [])]

    visits = [{
        "id": v.id,
        "visit_number": v.visit_number,
        "label": v.label,
        "status": v.status,
        "scheduled_date": _d(v.scheduled_date),
        "completed_date": _d(v.completed_date),
        "technician_name": v.technician.name if v.technician else "Assigned Technician",
    } for v in (c.visits or []) if v.status == "completed"]

    data = equipment_json(e)
    data["refill_records"] = refills
    data["past_visits"] = visits
    data["contract_reference"] = c.reference
    return jsonify(equipment=data)


# --------------------------------------------------------------------------- #
# AMC Requests — customer application and enquiry tracking
# --------------------------------------------------------------------------- #
@api_bp.route("/amc-requests")
@customer_only
def api_customer_amc_requests():
    from sqlalchemy import or_
    u = g.current_user
    variants = _phone_variants(u.phone)
    clean_p = _clean_phone(u.phone)
    last10 = clean_p[-10:] if len(clean_p) >= 10 else clean_p

    c_filters = [Contract.customer_id == u.id]
    if variants:
        c_filters.append(Contract.applicant_phone.in_(variants))
    if last10:
        c_filters.append(Contract.applicant_phone.ilike(f"%{last10}%"))
    pending_contracts = Contract.query.filter(
        or_(*c_filters),
        Contract.status == "pending"
    ).order_by(Contract.created_at.desc()).all()

    e_filters = [Enquiry.customer_id == u.id]
    if variants:
        e_filters.append(Enquiry.phone.in_(variants))
    if last10:
        e_filters.append(Enquiry.phone.ilike(f"%{last10}%"))
    enquiries = Enquiry.query.filter(
        or_(*e_filters)
    ).order_by(Enquiry.created_at.desc()).all()

    apps = [{
        "id": c.id,
        "reference": c.reference,
        "site_name": c.site_name,
        "site_address": c.site_address,
        "area": c.area,
        "lead_stage": c.lead_stage,
        "created_at": _d(c.created_at),
        "status": c.status
    } for c in pending_contracts]

    enqs = [{
        "id": eq.id,
        "reference": eq.reference or f"ENQ-{eq.id:04d}",
        "name": eq.name,
        "phone": eq.phone,
        "service": eq.service_requirement or "Fire Safety Inspection",
        "message": eq.message,
        "status": eq.status,
        "created_at": _d(eq.created_at)
    } for eq in enquiries]

    return jsonify(applications=apps, enquiries=enqs)


@api_bp.route("/inspections")
@customer_only
def api_customer_inspections():
    from sqlalchemy import or_
    u = g.current_user
    phone_digits = "".join(filter(str.isdigit, u.phone or ""))
    phone_last10 = phone_digits[-10:] if len(phone_digits) >= 10 else phone_digits

    contract_filters = [Contract.customer_id == u.id]
    if u.phone:
        contract_filters.append(Contract.applicant_phone == u.phone)
        if phone_last10:
            contract_filters.append(Contract.applicant_phone.ilike(f"%{phone_last10}%"))
    contracts = Contract.query.filter(or_(*contract_filters)).order_by(Contract.created_at.desc()).all()

    inquiry_filters = [Enquiry.customer_id == u.id]
    if u.phone:
        inquiry_filters.append(Enquiry.phone == u.phone)
        if phone_last10:
            inquiry_filters.append(Enquiry.phone.ilike(f"%{phone_last10}%"))
    inquiries = Enquiry.query.filter(or_(*inquiry_filters)).order_by(Enquiry.created_at.desc()).all()

    scheduled = []
    completed = []

    for c in contracts:
        if c.inspection_scheduled_date:
            hr_completed = any(hr.status == "completed" for hr in getattr(c, "health_reports", []))
            insp_data = {
                "id": c.id,
                "type": "amc_request",
                "reference": c.reference,
                "service_name": "Fire Safety Site Inspection & Survey",
                "site_name": c.site_name or c.applicant_name or f"AMC Application #{c.reference}",
                "scheduled_date": _d(c.inspection_scheduled_date),
                "time_slot": "Standard Hours (10:00 AM – 06:00 PM)",
                "technician_name": c.inspection_technician.name if c.inspection_technician else "Technician Assigned",
                "technician_phone": c.inspection_technician.phone if c.inspection_technician else None,
                "address": c.site_address or c.area or "On-Site",
                "status": "completed" if hr_completed else (c.lead_stage or "inspection_scheduled"),
                "badge": "Inspection Completed" if hr_completed else "Inspection Scheduled",
                "contract_id": c.id,
            }
            if hr_completed:
                completed.append(insp_data)
            elif c.status not in ("cancelled", "rejected", "expired"):
                scheduled.append(insp_data)

    for inq in inquiries:
        if inq.visit_scheduled_date:
            is_done = bool(inq.visit_completed_at or inq.status in ("checklist_submitted", "quotation_generated", "closed"))
            insp_data = {
                "id": inq.id,
                "type": "inquiry",
                "reference": inq.ref_code,
                "service_name": inq.service_requirement or "On-Site Fire Safety Inspection",
                "site_name": inq.name or f"Enquiry #{inq.ref_code}",
                "scheduled_date": _d(inq.visit_scheduled_date),
                "completed_date": _d(inq.visit_completed_at),
                "time_slot": inq.visit_time_slot or "Standard Hours (10:00 AM – 06:00 PM)",
                "technician_name": inq.assigned_to.name if inq.assigned_to else "Technician Assigned",
                "technician_phone": inq.assigned_to.phone if inq.assigned_to else None,
                "address": inq.address or inq.city or "On-Site",
                "status": "completed" if is_done else inq.status,
                "badge": "Visit Completed" if is_done else "Site Visit Scheduled",
                "quotation_id": inq.quotation_id,
            }
            if is_done:
                completed.append(insp_data)
            else:
                scheduled.append(insp_data)

    return jsonify(
        total=len(scheduled) + len(completed),
        scheduled_count=len(scheduled),
        completed_count=len(completed),
        scheduled_inspections=scheduled,
        completed_inspections=completed
    )


# =========================================================================== #
#  MODULE 3 — Technician App (native, staff-facing)
#  Everything below reuses the exact same models/queries the Ops Console
#  (blueprints/admin.py: day_plan, visit, my_portfolio, checkin/checkout,
#  visit_quotation, confirm_visit) uses for its technician-facing pages, so the
#  phone app and the web console stay one source of truth — the same pattern
#  MODULE 2 established for the customer app.
# =========================================================================== #

def _own_tech_visit(visit_id):
    """A visit belonging to the current technician (or any staff, for admins
    covering a technician's board)."""
    v = db.session.get(Visit, visit_id)
    if not v:
        return None
    if g.current_user.is_admin or g.current_user.is_manager:
        return v
    return v if v.technician_id == g.current_user.id else None


def equipment_json(e):
    return {
        "id": e.id,
        "name": e.name,
        "equip_type": e.equip_type,
        "location": e.location,
        "serial_no": e.serial_no,
        "last_refill_date": _d(e.last_refill_date),
        "next_refill_date": _d(e.next_refill_date),
        "days_to_refill": e.days_to_refill,
        "refill_status": e.refill_status,
        "contract_id": e.contract_id,
        "site_name": e.contract.site_name if e.contract else None,
    }


def defect_json(d):
    return {
        "id": d.id,
        "reference": d.reference,
        "equipment_name": d.equipment_name,
        "location": d.location,
        "severity": d.severity,
        "severity_label": d.severity_label,
        "description": d.description,
        "status": d.status,
        "created_at": _d(d.created_at),
    }


def refill_pickup_json(o):
    data = refill_json(o)
    data["assigned_technician_id"] = o.assigned_technician_id
    return data


def tech_visit_json(v):
    c = v.contract
    return {
        "id": v.id,
        "label": v.label,
        "visit_number": v.visit_number,
        "status": v.status,
        "scheduled_date": _d(v.scheduled_date),
        "scheduled_time": v.scheduled_time,
        "scheduled_time_label": v.scheduled_time_label,
        "completed_date": _d(v.completed_date),
        "checkin_at": _d(v.checkin_at),
        "checkout_at": _d(v.checkout_at),
        "is_checked_in": v.is_checked_in,
        "technician_confirmed": v.technician_confirmed,
        "contract_id": v.contract_id,
        "contract_reference": c.reference if c else None,
        "site_name": c.site_name if c else None,
        "site_address": c.site_address if c else None,
        "area": c.area if c else None,
        "customer_name": (c.customer.name if c and c.customer
                          else c.applicant_name if c else None),
        "customer_phone": (c.customer.phone if c and c.customer
                           else c.applicant_phone if c else None),
        "checklist_summary": v.checklist_summary,
    }


def tech_visit_detail_json(v):
    data = tech_visit_json(v)
    data.update({
        "work_done": v.work_done,
        "notes": v.notes,
        "checkin_note": v.checkin_note,
        "technician_note": v.technician_note,
        "onsite_duration": v.onsite_duration_label,
        "checklist": [{"item": ci.item, "status": ci.status, "note": ci.note}
                      for ci in sorted(v.checklist_items, key=lambda x: x.sort_order or 0)],
        "checklist_defaults": VisitChecklistItem.STANDARD_ITEMS,
        "photos": [{"id": p.id, "url": upload_url(p.file_path), "caption": p.caption}
                   for p in v.photos],
        "defects": [defect_json(d) for d in getattr(v, "defects", [])],
        "material_quotes": [material_quote_json(q, full=True) for q in v.material_quotes],
    })
    return data


# --------------------------------------------------------------------------- #
# Profile — "Me" tab (mirrors admin.my_portfolio's exact rating/stat math)
# --------------------------------------------------------------------------- #
@api_bp.route("/tech/me")
@technician_only
def tech_me():
    t = g.current_user
    visits = Visit.query.filter_by(technician_id=t.id).all()
    completed = [v for v in visits if v.status == "completed"]

    feedbacks = (VisitFeedback.query.filter_by(technician_id=t.id)
                 .filter(VisitFeedback.rating_overall.isnot(None)).all())
    avg_overall = (round(sum(f.rating_overall for f in feedbacks) / len(feedbacks), 1)
                   if feedbacks else None)

    def _avg(attr):
        vals = [getattr(f, attr) for f in feedbacks if getattr(f, attr) is not None]
        return round(sum(vals) / len(vals), 1) if vals else None

    on_time = sum(1 for v in completed
                  if v.scheduled_date and v.completed_date and v.completed_date <= v.scheduled_date)
    on_time_pct = round(on_time / len(completed) * 100) if completed else None

    return jsonify(
        user=user_json(t),
        stats={
            "visits": len(visits),
            "on_time_pct": on_time_pct,
            "rating": avg_overall,
        },
        rating_breakdown={
            "behaviour": _avg("rating_behaviour"),
            "quality": _avg("rating_quality"),
            "punctuality": _avg("rating_punctuality"),
            "communication": _avg("rating_communication"),
        },
    )


# --------------------------------------------------------------------------- #
# Today — home screen (mirrors admin.day_plan's today_visits query)
# --------------------------------------------------------------------------- #
@api_bp.route("/tech/today")
@technician_only
def tech_today():
    t = g.current_user
    today = date.today()
    visits = (Visit.query.filter(Visit.technician_id == t.id,
                                 Visit.scheduled_date == today)
              .all())
    visits.sort(key=lambda v: (v.scheduled_time is None, v.scheduled_time or ""))
    completed = sum(1 for v in visits if v.status == "completed")

    pickups = (RefillOrder.query
               .filter(RefillOrder.assigned_technician_id == t.id,
                       RefillOrder.status.notin_(["completed", "cancelled"]))
               .order_by(RefillOrder.scheduled_date).all())

    return jsonify(
        user=user_json(t),
        date=_d(today),
        counts={
            "today": len(visits),
            "completed": completed,
            "remaining": len(visits) - completed,
        },
        visits=[tech_visit_json(v) for v in visits],
        refill_pickups_count=len(pickups),
        refill_pickups_preview=[o.name for o in pickups[:2]],
    )


# --------------------------------------------------------------------------- #
# My visits — filterable list
# --------------------------------------------------------------------------- #
@api_bp.route("/tech/visits")
@technician_only
def tech_visits():
    t = g.current_user
    status = (request.args.get("status") or "all").lower()
    q = Visit.query.filter_by(technician_id=t.id)
    today = date.today()
    if status == "today":
        q = q.filter(Visit.scheduled_date == today)
    elif status == "upcoming":
        q = q.filter(Visit.status.in_(["scheduled", "in_progress"]),
                     Visit.scheduled_date >= today)
    elif status == "done":
        q = q.filter(Visit.status == "completed")
    rows = q.order_by(Visit.scheduled_date.desc()).all()
    return jsonify(visits=[tech_visit_json(v) for v in rows], count=len(rows))


@api_bp.route("/tech/visits/<int:visit_id>")
@technician_only
def tech_visit_detail(visit_id):
    v = _own_tech_visit(visit_id)
    if not v:
        return jsonify(error="Visit not found."), 404
    return jsonify(visit=tech_visit_detail_json(v))


# --------------------------------------------------------------------------- #
# Accept / reject a visit in the day plan (mirrors admin.confirm_visit)
# --------------------------------------------------------------------------- #
@api_bp.route("/tech/visits/<int:visit_id>/confirm", methods=["POST"])
@technician_only
def tech_visit_confirm(visit_id):
    v = _own_tech_visit(visit_id)
    if not v:
        return jsonify(error="Visit not found."), 404
    body = request.get_json(silent=True) or {}
    action = body.get("action")
    note = (body.get("note") or "").strip()
    if action == "accept":
        v.technician_confirmed = True
        v.technician_note = note or None
        db.session.commit()
        notify_staff(f"{v.label} accepted by {g.current_user.name}",
                     f"{v.label} for {v.contract.reference} confirmed.",
                     link=url_for("admin.visit", visit_id=v.id))
    elif action == "reject":
        v.technician_confirmed = False
        v.technician_note = note
        db.session.commit()
        notify_staff(f"{v.label} rejected by {g.current_user.name}",
                     f"{v.label} for {v.contract.reference} was rejected"
                     f"{': ' + note if note else ''}. Please reassign.",
                     link=url_for("admin.visit", visit_id=v.id))
    else:
        return jsonify(error="action must be 'accept' or 'reject'."), 400
    return jsonify(ok=True, visit=tech_visit_detail_json(v))


# --------------------------------------------------------------------------- #
# Check-in / check-out (mirrors admin.visit_checkin / visit_checkout,
# including the 100m geofence)
# --------------------------------------------------------------------------- #
@api_bp.route("/tech/visits/<int:visit_id>/checkin", methods=["POST"])
@technician_only
def tech_visit_checkin(visit_id):
    v = _own_tech_visit(visit_id)
    if not v:
        return jsonify(error="Visit not found."), 404
    body = request.get_json(silent=True) or {}
    lat, lng = body.get("lat"), body.get("lng")
    note = (body.get("note") or "").strip()
    c = v.contract
    if c and c.latitude and c.longitude and lat and lng:
        from ..utils import meters_between
        dist = meters_between(lat, lng, c.latitude, c.longitude)
        if dist is not None and dist > 100:
            return jsonify(error=f"You appear to be about {int(dist)} m from the site. "
                                  f"You must be within 100 m to check in.",
                           distance_m=int(dist)), 400
        if dist is not None:
            note = (note + " " if note else "") + f"[GPS {lat},{lng} · {int(dist)}m from site]"
    elif lat and lng:
        note = (note + " " if note else "") + f"[GPS {lat},{lng}]"
    v.checkin_at = datetime.utcnow()
    v.checkin_note = note or None
    if v.status == "scheduled":
        v.status = "in_progress"
    db.session.commit()
    if c and c.customer_id:
        notify(c.customer_id, "Your technician has arrived",
               f"{v.technician.name if v.technician else 'Your technician'} checked in "
               f"for {v.label} at {c.reference} at {v.checkin_at:%H:%M}.",
               link=url_for("portal.contract", contract_id=v.contract_id))
    return jsonify(ok=True, visit=tech_visit_detail_json(v))


@api_bp.route("/tech/visits/<int:visit_id>/checkout", methods=["POST"])
@technician_only
def tech_visit_checkout(visit_id):
    v = _own_tech_visit(visit_id)
    if not v:
        return jsonify(error="Visit not found."), 404
    has_report = bool(v.service_report_path or (v.checklist_items and v.checklist_items.count() > 0) or v.work_done or (v.photos and v.photos.count() > 0))
    if not has_report:
        return jsonify(error="Checkout cannot be processed yet. Please attach the service report (photo/file) or complete the checklist first."), 400
    if not v.checkin_at:
        v.checkin_at = datetime.utcnow()
    v.checkout_at = datetime.utcnow()
    db.session.commit()
    c = v.contract
    if c and c.customer_id:
        notify(c.customer_id, "Your technician has completed site work & checked out",
               f"{v.technician.name if v.technician else 'Your technician'} checked out "
               f"after {v.label} at {c.reference} — on site "
               f"{v.onsite_duration_label or '0m'}. Your service report is ready for review.",
               link=url_for("portal.visit", visit_id=v.id))
    return jsonify(ok=True, visit=tech_visit_detail_json(v))


# --------------------------------------------------------------------------- #
# Checklist + work notes (mirrors the checklist/work_done half of admin.visit)
# --------------------------------------------------------------------------- #
@api_bp.route("/tech/visits/<int:visit_id>/checklist", methods=["POST"])
@technician_only
def tech_visit_checklist(visit_id):
    v = _own_tech_visit(visit_id)
    if not v:
        return jsonify(error="Visit not found."), 404
    body = request.get_json(silent=True) or {}
    if "work_done" in body:
        v.work_done = body.get("work_done")
    if "notes" in body:
        v.notes = body.get("notes")
    items = body.get("checklist")
    if items is not None:
        VisitChecklistItem.query.filter_by(visit_id=v.id).delete()
        for idx, it in enumerate(items):
            name = (it.get("item") or "").strip()
            if name:
                db.session.add(VisitChecklistItem(
                    visit_id=v.id, item=name,
                    status=it.get("status", "ok"),
                    note=(it.get("note") or "").strip() or None,
                    sort_order=idx))
    db.session.commit()
    return jsonify(ok=True, visit=tech_visit_detail_json(v))


@api_bp.route("/tech/visits/<int:visit_id>/photos", methods=["POST"])
@technician_only
def tech_visit_photo(visit_id):
    """Multipart upload (field name 'photo') — mirrors admin.visit()'s photo handling."""
    v = _own_tech_visit(visit_id)
    if not v:
        return jsonify(error="Visit not found."), 404
    path = save_upload(request.files.get("photo"), f"visits/visit{v.id}",
                       {"png", "jpg", "jpeg", "gif", "webp"})
    if not path:
        return jsonify(error="Please attach a valid image (png/jpg/webp)."), 400
    p = VisitPhoto(visit_id=v.id, file_path=path,
                   caption=(request.form.get("caption") or None))
    db.session.add(p)
    db.session.commit()
    return jsonify(ok=True, photo={"id": p.id, "url": upload_url(path), "caption": p.caption})


# --------------------------------------------------------------------------- #
# Mark visit complete (mirrors the completion branch of admin.visit)
# --------------------------------------------------------------------------- #
@api_bp.route("/tech/visits/<int:visit_id>/complete", methods=["POST"])
@technician_only
def tech_visit_complete(visit_id):
    v = _own_tech_visit(visit_id)
    if not v:
        return jsonify(error="Visit not found."), 404
    if not v.checklist_items:
        return jsonify(error="Complete the maintenance checklist before closing the visit."), 400
    v.status = "completed"
    if not v.completed_date:
        v.completed_date = date.today()
    db.session.commit()
    from .admin import _maybe_issue_certificate, _trigger_feedback
    if v.contract and v.contract.customer_id:
        notify(v.contract.customer_id,
               f"Congratulations — your {v.label} is done!",
               f"Your service report for {v.contract.reference} is ready. "
               f"Please review, download it, and rate the service.",
               link=url_for("portal.visit", visit_id=v.id) + "?chime=1")
        _maybe_issue_certificate(v)
        _trigger_feedback(v)
        db.session.commit()
    return jsonify(ok=True, visit=tech_visit_detail_json(v))


# --------------------------------------------------------------------------- #
# Raise a material quotation on-site (mirrors admin.visit_quotation)
# --------------------------------------------------------------------------- #
@api_bp.route("/tech/visits/<int:visit_id>/quotation", methods=["POST"])
@technician_only
def tech_visit_quotation(visit_id):
    v = _own_tech_visit(visit_id)
    if not v:
        return jsonify(error="Visit not found."), 404
    body = request.get_json(silent=True) or {}
    items = body.get("items") or []
    q = Quotation(contract_id=v.contract_id, visit_id=v.id,
                  notes=(body.get("notes") or None), status="pending")
    db.session.add(q)
    db.session.flush()
    for it in items:
        desc = (it.get("description") or "").strip()
        if not desc:
            continue
        try:
            qty = int(it.get("quantity") or 1)
        except (TypeError, ValueError):
            qty = 1
        try:
            price = int(it.get("unit_price") or 0)
        except (TypeError, ValueError):
            price = 0
        db.session.add(QuotationItem(quotation_id=q.id, description=desc,
                                     quantity=qty, unit_price=price))
    if not q.items:
        db.session.rollback()
        return jsonify(error="Add at least one item to raise a quotation."), 400
    db.session.commit()
    if v.contract.customer_id:
        notify(v.contract.customer_id, "New material quotation for approval",
               f"During {v.label} we recommend replacements totalling "
               f"₹{q.total:,.0f}. Please review and approve or decline.",
               link=url_for("portal.quotation", quote_id=q.id))
    return jsonify(ok=True, quotation=material_quote_json(q, full=True))


# --------------------------------------------------------------------------- #
# Equipment / asset lookup — powers the QR "Scan" tab
# --------------------------------------------------------------------------- #
@api_bp.route("/tech/equipment/lookup")
@technician_only
def tech_equipment_lookup():
    code = (request.args.get("code") or "").strip()
    if not code:
        return jsonify(error="Missing 'code'."), 400
    e = Equipment.query.filter(Equipment.serial_no == code).first()
    if not e:
        e = Equipment.query.filter(Equipment.serial_no.ilike(f"%{code}%")).first()
    if not e:
        return jsonify(error="No equipment found for that code."), 404
    return jsonify(equipment=equipment_json(e))


# --------------------------------------------------------------------------- #
# Refill pickups assigned to this technician
# --------------------------------------------------------------------------- #
@api_bp.route("/tech/refill-pickups")
@technician_only
def tech_refill_pickups():
    t = g.current_user
    rows = (RefillOrder.query
            .filter(RefillOrder.assigned_technician_id == t.id,
                    RefillOrder.status.notin_(["completed", "cancelled"]))
            .order_by(RefillOrder.scheduled_date).all())
    return jsonify(pickups=[refill_pickup_json(o) for o in rows])


# --------------------------------------------------------------------------- #
# Notifications — "Alerts" tab (same Notification model the customer app uses)
# --------------------------------------------------------------------------- #
@api_bp.route("/tech/notifications")
@technician_only
def tech_notifications():
    rows = (Notification.query.filter_by(user_id=g.current_user.id)
            .order_by(Notification.created_at.desc()).limit(50).all())
    unread = sum(1 for n in rows if not n.read)
    return jsonify(unread=unread, notifications=[notification_json(n) for n in rows])


@api_bp.route("/tech/notifications/read", methods=["POST"])
@technician_only
def tech_notifications_read():
    Notification.query.filter_by(user_id=g.current_user.id, read=False)\
        .update({"read": True})
    db.session.commit()
    return jsonify(ok=True)


# --------------------------------------------------------------------------- #
# Inventory search — powers "Raise material quotation"
# --------------------------------------------------------------------------- #
@api_bp.route("/tech/inventory/search")
@technician_only
def tech_inventory_search():
    from sqlalchemy import or_
    q = (request.args.get("q") or "").strip()
    query = InventoryItem.query.filter_by(active=True)
    if q:
        query = query.filter(or_(InventoryItem.name.ilike(f"%{q}%"),
                                 InventoryItem.category.ilike(f"%{q}%")))
    rows = query.order_by(InventoryItem.category, InventoryItem.name).limit(30).all()
    return jsonify(items=[{
        "id": i.id, "name": i.name, "category": i.category,
        "unit": i.unit, "rate": i.rate,
    } for i in rows], total=InventoryItem.query.filter_by(active=True).count())


# --------------------------------------------------------------------------- #
# Technician Inquiries — Site visit & checklist execution on mobile
# --------------------------------------------------------------------------- #
@api_bp.route("/tech/inquiries")
@technician_only
def tech_inquiries():
    """List enquiries assigned to the logged-in technician."""
    t = g.current_user
    rows = Enquiry.query.filter_by(assigned_to_id=t.id)\
        .order_by(Enquiry.visit_scheduled_date.asc(), Enquiry.created_at.desc()).all()

    return jsonify(inquiries=[{
        "id": e.id,
        "reference": e.ref_code,
        "customer_name": e.name,
        "phone": e.phone,
        "email": e.email,
        "address": e.address,
        "area": e.area,
        "city": e.city,
        "service_requirement": e.service_requirement,
        "status": e.status,
        "status_label": e.status_label,
        "visit_scheduled_date": e.visit_scheduled_date.isoformat() if e.visit_scheduled_date else None,
        "visit_time_slot": e.visit_time_slot,
        "team_leader_notes": e.team_leader_notes,
        "created_at": e.created_at.isoformat() if e.created_at else None,
    } for e in rows])


@api_bp.route("/tech/inquiries/<int:inq_id>")
@technician_only
def tech_inquiry_detail(inq_id):
    """Get full details of an enquiry including checklist and history."""
    e = db.session.get(Enquiry, inq_id)
    is_tl_or_mgr = bool(g.current_user.is_team_leader or g.current_user.is_manager or g.current_user.is_admin)
    if not e or (e.assigned_to_id != g.current_user.id and not is_tl_or_mgr):
        return jsonify(error="Enquiry not found or access denied"), 404

    return jsonify(inquiry={
        "id": e.id,
        "reference": e.ref_code,
        "customer_name": e.name,
        "phone": e.phone,
        "email": e.email,
        "address": e.address,
        "area": e.area,
        "city": e.city,
        "service_requirement": e.service_requirement,
        "message": e.message,
        "status": e.status,
        "status_label": e.status_label,
        "assigned_by": e.assigned_by.name if e.assigned_by else None,
        "assigned_at": e.assigned_at.isoformat() if e.assigned_at else None,
        "visit_scheduled_date": e.visit_scheduled_date.isoformat() if e.visit_scheduled_date else None,
        "visit_time_slot": e.visit_time_slot,
        "team_leader_notes": e.team_leader_notes,
        "technician_notes": e.technician_notes,
        "checklist_submitted_at": e.checklist_submitted_at.isoformat() if e.checklist_submitted_at else None,
        "quotation_id": e.quotation_id,
        "quotation_ref": e.quotation.reference if e.quotation else None,
        "checklist_items": [{
            "id": i.id,
            "category": i.category,
            "item_name": i.item_name,
            "status": i.status,
            "remarks": i.remarks,
            "recommendation": i.recommendation
        } for i in e.checklist_items],
        "photos": [{
            "id": p.id,
            "url": upload_url(p.file_path),
            "caption": p.caption
        } for p in e.photos],
        "workflow_steps": e.workflow_steps,
    })


@api_bp.route("/tech/inquiries/<int:inq_id>/checklist", methods=["POST"])
@technician_only
def tech_submit_inquiry_checklist(inq_id):
    """Submit checklist from mobile app. Only assigned technician or Team Leader can submit."""
    e = db.session.get(Enquiry, inq_id)
    if not e:
        return jsonify(error="Enquiry not found"), 404

    is_assigned_tech = bool(e.assigned_to_id and g.current_user.id == e.assigned_to_id)
    is_tl_or_admin = bool(g.current_user.is_team_leader or g.current_user.is_admin or g.current_user.is_manager)
    if not (is_assigned_tech or is_tl_or_admin):
        assigned_name = e.assigned_to.name if e.assigned_to else "another technician"
        return jsonify(error=f"Access denied: This inspection is assigned to {assigned_name}. Only the assigned technician or Team Leader can conduct this checklist."), 403

    payload = request.get_json(silent=True) or {}
    items = payload.get("items", [])
    tech_notes = payload.get("technician_notes", "").strip()

    if not items:
        return jsonify(error="No checklist items provided"), 400

    InquiryChecklistItem.query.filter_by(inquiry_id=e.id).delete()

    pass_cnt = 0
    att_cnt = 0
    fail_cnt = 0

    for item in items:
        st = item.get("status", "pass")
        if st == "pass":
            pass_cnt += 1
        elif st == "attention":
            att_cnt += 1
        elif st == "fail":
            fail_cnt += 1

        db.session.add(InquiryChecklistItem(
            inquiry_id=e.id,
            category=item.get("category", "General"),
            item_name=item.get("item_name", "Item"),
            status=st,
            remarks=item.get("remarks", ""),
            recommendation=item.get("recommendation", "")
        ))

    if tech_notes:
        e.technician_notes = tech_notes

    e.checklist_submitted_at = datetime.utcnow()
    e.visit_completed_at = datetime.utcnow()
    e.status = "checklist_submitted"

    db.session.add(InquiryHistory(
        inquiry_id=e.id,
        action="Checklist Submitted",
        actor_id=g.current_user.id,
        actor_name=g.current_user.name,
        details=f"Mobile checklist submitted by {g.current_user.name}: {pass_cnt} passed, {att_cnt} attention, {fail_cnt} failed."
    ))

    db.session.commit()

    # Notify Team Leader
    try:
        notify_team_leaders(
            title=f"Checklist Submitted — {e.ref_code}",
            body=f"{g.current_user.name} submitted site visit checklist for {e.name}. Ready for quotation generation.",
            link=url_for("admin.enquiry_detail", enq_id=e.id)
        )
    except Exception:
        pass

    return jsonify(ok=True, reference=e.ref_code, status=e.status)


@api_bp.route("/tech/inquiries/<int:inq_id>/visit-status", methods=["POST"])
@technician_only
def tech_update_inquiry_status(inq_id):
    """Update enquiry visit status from mobile app."""
    e = db.session.get(Enquiry, inq_id)
    if not e:
        return jsonify(error="Enquiry not found"), 404

    is_assigned_tech = bool(e.assigned_to_id and g.current_user.id == e.assigned_to_id)
    is_tl_or_admin = bool(g.current_user.is_team_leader or g.current_user.is_admin or g.current_user.is_manager)
    if not (is_assigned_tech or is_tl_or_admin):
        assigned_name = e.assigned_to.name if e.assigned_to else "another technician"
        return jsonify(error=f"Access denied: Only the assigned technician ({assigned_name}) or Team Leader can update visit status."), 403

    payload = request.get_json(silent=True) or {}
    new_status = payload.get("status")
    note = payload.get("note", "").strip()

    valid_transitions = ["site_visit_scheduled", "site_visit_in_progress", "checklist_submitted"]
    if new_status not in valid_transitions:
        return jsonify(error="Invalid status transition"), 400

    e.status = new_status
    if new_status == "site_visit_in_progress" and not e.visit_scheduled_date:
        e.visit_scheduled_date = date.today()

    status_name = {
        "site_visit_scheduled": "Visit Scheduled",
        "site_visit_in_progress": "Visit in Progress",
        "checklist_submitted": "Checklist Submitted",
    }.get(new_status, new_status.replace("_", " ").title())

    history_desc = f"Visit status updated to {status_name} by {g.current_user.name}."
    if note:
        history_desc += f" Note: {note}"

    db.session.add(InquiryHistory(
        inquiry_id=e.id,
        action=f"Status: {status_name}",
        actor_id=g.current_user.id,
        actor_name=g.current_user.name,
        details=history_desc
    ))
    db.session.commit()

    return jsonify(ok=True, status=e.status, status_label=e.status_label)


# =========================================================================== #
#  MODULE 3 — Full Web-Parity Customer Enquiries & Unified Staff/Admin Ops API
# =========================================================================== #
@api_bp.route("/enquiries", methods=["GET", "POST"])
@customer_only
def api_customer_enquiries():
    from sqlalchemy import or_
    u = g.current_user
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        service_req = (body.get("service_requirement") or "Fire Safety Inspection & AMC").strip()
        subject = (body.get("subject") or "").strip()
        message = (body.get("message") or "").strip()
        address = (body.get("address") or u.address or "").strip()
        area = (body.get("area") or u.area or "").strip()
        city = (body.get("city") or u.city or "Surat, Gujarat").strip()
        e = Enquiry(
            customer_id=u.id,
            name=u.name,
            phone=u.phone,
            email=u.email,
            address=address,
            area=area,
            city=city,
            service_requirement=service_req,
            subject=subject or service_req,
            message=message,
            status="new",
        )
        db.session.add(e)
        db.session.flush()
        e.reference = f"ENQ-{e.id:04d}"
        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action="Enquiry Created",
            actor_id=u.id,
            actor_name=u.name,
            details=f"Submitted via mobile app: {service_req}",
        ))
        db.session.commit()
        notify_staff(f"New Enquiry — {e.ref_code}", f"{u.name}: {service_req}", link=url_for("admin.enquiry_detail", enq_id=e.id))
        return jsonify(ok=True, id=e.id, reference=e.ref_code), 201

    variants = _phone_variants(u.phone)
    clean_p = _clean_phone(u.phone)
    last10 = clean_p[-10:] if len(clean_p) >= 10 else clean_p
    filters = [Enquiry.customer_id == u.id]
    if variants:
        filters.append(Enquiry.phone.in_(variants))
    if last10:
        filters.append(Enquiry.phone.ilike(f"%{last10}%"))
    rows = Enquiry.query.filter(or_(*filters)).order_by(Enquiry.created_at.desc()).all()
    out = []
    for e in rows:
        logs = e.history_logs or []
        close_logs = [h for h in logs if h.action == "Enquiry Closed"]
        sug_logs = [h for h in logs if h.action == "AMC Suggested to Customer"]
        resp_logs = [h for h in logs if h.action in ("AMC Recommendation Accepted", "AMC Recommendation Declined", "AMC Price Negotiation Requested")]
        out.append({
            "id": e.id,
            "reference": e.ref_code,
            "service_requirement": e.service_requirement,
            "subject": e.subject,
            "message": e.message,
            "status": e.status,
            "status_label": e.status_label,
            "visit_scheduled_date": _d(e.visit_scheduled_date),
            "visit_time_slot": e.visit_time_slot,
            "assigned_to": e.assigned_to.name if e.assigned_to else None,
            "closure_reason": close_logs[-1].details if close_logs else None,
            "amc_recommendation": sug_logs[-1].details if sug_logs else None,
            "amc_responded": bool(resp_logs),
            "created_at": _d(e.created_at),
        })
    return jsonify(enquiries=out)


@api_bp.route("/enquiries/<int:enq_id>")
@customer_only
def api_customer_enquiry_detail(enq_id):
    u = g.current_user
    e = db.session.get(Enquiry, enq_id)
    variants = _phone_variants(u.phone)
    if not e or (e.customer_id != u.id and e.phone not in variants):
        return jsonify(error="Enquiry not found."), 404

    logs = e.history_logs or []
    sug_logs = [h for h in logs if h.action == "AMC Suggested to Customer"]
    resp_logs = [h for h in logs if h.action in ("AMC Recommendation Accepted", "AMC Recommendation Declined", "AMC Price Negotiation Requested")]
    close_logs = [h for h in logs if h.action == "Enquiry Closed"]

    return jsonify(enquiry={
        "id": e.id,
        "reference": e.ref_code,
        "subject": e.subject or e.service_requirement or "Fire Safety Enquiry",
        "service_requirement": e.service_requirement,
        "message": e.message,
        "address": e.address,
        "area": e.area,
        "city": e.city,
        "status": e.status,
        "status_label": e.status_label,
        "created_at": _d(e.created_at),
        "workflow_steps": e.workflow_steps,
        "assigned_to": e.assigned_to.name if e.assigned_to else None,
        "assigned_to_phone": e.assigned_to.phone if e.assigned_to else None,
        "visit_scheduled_date": _d(e.visit_scheduled_date),
        "visit_time_slot": e.visit_time_slot,
        "closure_reason": close_logs[-1].details if close_logs else None,
        "amc_recommendation": sug_logs[-1].details if sug_logs else None,
        "amc_responded": bool(resp_logs),
        "has_contract": bool(e.quotation and e.quotation.contract_id),
        "quotation": {
            "id": e.quotation.id,
            "reference": e.quotation.reference,
            "grand_total": e.quotation.grand_total,
            "status_label": e.quotation.status_label,
        } if e.quotation else None,
        "repair_visits": [{
            "id": rv.id,
            "visit_number": rv.visit_number,
            "status": rv.status,
            "technician": rv.technician.name if rv.technician else "Assigned Engineer",
            "technician_phone": rv.technician.phone if rv.technician else None,
            "scheduled_date": _d(rv.scheduled_date),
            "time_slot": rv.time_slot,
            "notes": rv.notes,
            "tech_notes": rv.tech_notes,
        } for rv in (e.repair_visits or [])],
        "history_logs": [{
            "id": h.id,
            "action": h.action,
            "details": h.details,
            "created_at": _d(h.created_at),
        } for h in logs],
    })


@api_bp.route("/enquiries/<int:enq_id>/amc-respond", methods=["POST"])
@customer_only
def api_customer_amc_respond(enq_id):
    from ..utils import notify_managers
    u = g.current_user
    e = db.session.get(Enquiry, enq_id)
    variants = _phone_variants(u.phone)
    if not e or (e.customer_id != u.id and e.phone not in variants):
        return jsonify(error="Enquiry not found."), 404

    body = request.get_json(silent=True) or {}
    decision = (body.get("decision") or "").strip().lower()
    if decision == "accept":
        matched_plan = None
        sug_logs = [h for h in e.history_logs if h.action == "AMC Suggested to Customer"]
        if sug_logs:
            det = (sug_logs[-1].details or "").lower()
            for p in AMCPlan.query.filter_by(active=True).all():
                if p.name and p.name.lower() in det:
                    matched_plan = p
                    break
        c = Contract(
            status="pending",
            lead_stage="pending_agreement",
            project_type="new",
            customer_id=u.id,
            plan_id=matched_plan.id if matched_plan else None,
            applicant_name=e.name or u.name,
            applicant_phone=e.phone or u.phone,
            applicant_email=e.email or u.email,
            site_name=e.subject or e.service_requirement or f"Site ({e.ref_code})",
            site_address=e.address or u.address,
            area=e.area or u.area,
            latitude=e.latitude,
            longitude=e.longitude,
            price=matched_plan.price if matched_plan else 0,
            total_visits=matched_plan.visits_per_year if matched_plan else 4,
            payment_status="unpaid",
        )
        db.session.add(c)
        db.session.flush()
        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action="AMC Recommendation Accepted",
            actor_id=u.id,
            actor_name=u.name,
            details=f"Customer accepted AMC recommendation from mobile. Contract {c.reference} created.",
        ))
        db.session.add(CustomerJourneyEvent(
            customer_id=u.id,
            event_type="amc_started",
            description=f"Accepted recommended AMC ({c.reference}) from {e.ref_code}",
            ref_type="contract",
            ref_id=c.id,
        ))
        db.session.commit()
        notify_staff(f"AMC Accepted — {e.ref_code}", f"{u.name} accepted the recommended AMC ({c.reference}).", link=url_for("admin.contract", contract_id=c.id))
        return jsonify(ok=True, contract_id=c.id, reference=c.reference)

    reason = (body.get("reject_reason") or "").strip()
    want_negotiate = (body.get("want_negotiate") or "no").strip().lower()
    desired_price = (str(body.get("desired_price") or "")).strip()
    reject_note = (body.get("reject_note") or "").strip()
    if reason == "price" and want_negotiate == "yes":
        price_lbl = f"₹{desired_price}" if desired_price else "custom price"
        details = f"Customer rejected AMC due to price and requested negotiation at {price_lbl}."
        if reject_note:
            details += f" Note: {reject_note}"
        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action="AMC Price Negotiation Requested",
            actor_id=u.id,
            actor_name=u.name,
            details=details,
        ))
        db.session.commit()
        notify_managers(f"AMC Price Negotiation — {e.ref_code}", f"{u.name} wants to negotiate AMC price to {price_lbl}.", link=url_for("admin.enquiry_detail", enq_id=e.id))
        return jsonify(ok=True, negotiated=True)

    reason_map = {
        "price": "Price / Budget too high (no negotiation)",
        "existing_amc": "Already have an existing AMC provider",
        "one_time": "Needed one-time repair / inspection only",
        "later": "Will decide later",
        "other": "Other",
    }
    reason_txt = reason_map.get(reason, reason or "Declined by customer")
    details = f"Reason: {reason_txt}."
    if reject_note:
        details += f" Note: {reject_note}"
    db.session.add(InquiryHistory(
        inquiry_id=e.id,
        action="AMC Recommendation Declined",
        actor_id=u.id,
        actor_name=u.name,
        details=details,
    ))
    db.session.commit()
    return jsonify(ok=True, negotiated=False)


# --------------------------------------------------------------------------- #
# Unified Staff / Admin / Technician Endpoints (same app parity)
# --------------------------------------------------------------------------- #
@api_bp.route("/ops/dashboard")
@technician_only
def api_ops_dashboard():
    u = g.current_user
    is_mgr = bool(u.is_manager or u.is_admin)
    active_contracts = Contract.query.filter_by(status="active").count() if is_mgr else 0
    pending_apps = Contract.query.filter_by(status="pending").count() if is_mgr else 0
    new_enquiries = Enquiry.query.filter_by(status="new").count() if is_mgr else Enquiry.query.filter(Enquiry.assigned_to_id == u.id, Enquiry.status.notin_(["closed", "responded"])).count()
    open_emergencies = ServiceRequest.query.filter(ServiceRequest.request_type == "emergency", ServiceRequest.status.notin_(["completed", "cancelled"])).count()
    open_noc = ServiceRequest.query.filter(ServiceRequest.request_type == "noc", ServiceRequest.status.notin_(["completed", "cancelled"])).count()
    unread = Notification.query.filter_by(user_id=u.id, read=False).count()
    return jsonify(
        user=user_json(u),
        is_manager=is_mgr,
        counts={
            "active_contracts": active_contracts,
            "pending_apps": pending_apps,
            "new_enquiries": new_enquiries,
            "open_emergencies": open_emergencies,
            "open_noc": open_noc,
            "unread_notifications": unread,
        },
    )


@api_bp.route("/ops/day-plan")
@technician_only
def api_ops_day_plan():
    from sqlalchemy import or_
    u = g.current_user
    today = date.today()
    tomorrow = today + timedelta(days=1)
    week_end = today + timedelta(days=7)

    vq = Visit.query.filter(Visit.scheduled_date >= today, Visit.scheduled_date <= week_end, Visit.status.in_(["scheduled", "in_progress"]))
    if not u.is_manager:
        vq = vq.filter(Visit.technician_id == u.id)
    visits = vq.order_by(Visit.scheduled_date).all()

    eq = Enquiry.query.filter(Enquiry.status.in_(["assigned", "site_visit_scheduled", "site_visit_in_progress", "new"]))
    if not u.is_manager:
        eq = eq.filter(Enquiry.assigned_to_id == u.id)
    enqs = eq.filter(or_(Enquiry.visit_scheduled_date.is_(None), Enquiry.visit_scheduled_date <= week_end)).order_by(Enquiry.created_at.desc()).all()

    lq = Contract.query.filter(Contract.lead_stage.in_(["new", "inspection_scheduled"]))
    if not u.is_manager:
        lq = lq.filter(Contract.inspection_technician_id == u.id)
    leads = lq.filter(or_(Contract.inspection_scheduled_date.is_(None), Contract.inspection_scheduled_date <= week_end)).order_by(Contract.created_at.desc()).all()

    def _v(v):
        return {
            "id": v.id, "kind": "visit", "label": v.label,
            "reference": v.contract.reference if v.contract else "",
            "site_name": (v.contract.site_name or v.contract.applicant_name) if v.contract else "",
            "address": v.contract.site_address if v.contract else "",
            "scheduled_date": _d(v.scheduled_date), "status": v.status,
            "checked_in": bool(v.checkin_at),
            "bucket": "today" if v.scheduled_date == today else ("tomorrow" if v.scheduled_date == tomorrow else "week"),
        }

    def _e(e):
        sd = e.visit_scheduled_date
        b = "pending" if (not sd or sd < today) else ("today" if sd == today else ("tomorrow" if sd == tomorrow else "week"))
        return {
            "id": e.id, "kind": "enquiry", "reference": e.ref_code,
            "name": e.name, "service_requirement": e.service_requirement,
            "address": e.address or e.area or "", "scheduled_date": _d(sd),
            "time_slot": e.visit_time_slot, "status": e.status, "bucket": b,
        }

    def _l(c):
        sd = c.inspection_scheduled_date
        b = "pending" if (not sd or sd < today) else ("today" if sd == today else ("tomorrow" if sd == tomorrow else "week"))
        return {
            "id": c.id, "kind": "lead", "reference": c.reference,
            "site_name": c.site_name or c.applicant_name or "AMC Application",
            "address": c.site_address or c.area or "", "scheduled_date": _d(sd),
            "status": c.lead_stage, "bucket": b,
        }

    return jsonify(
        visits=[_v(v) for v in visits],
        enquiries=[_e(e) for e in enqs],
        leads=[_l(c) for c in leads],
    )


@api_bp.route("/tech/leaving/<kind>/<int:target_id>", methods=["POST"])
@technician_only
def api_tech_leaving(kind, target_id):
    from ..models import EnquiryVisit
    tech_name = g.current_user.name or "Your technician"
    cust_uid = None
    title = body = link = None

    def _find_cust(cid=None, phone=None):
        if cid:
            return cid
        u = _find_customer_by_phone(phone) if phone else None
        return u.id if u else None

    if kind == "visit":
        v = db.session.get(Visit, target_id)
        if not v:
            return jsonify(error="Visit not found."), 404
        c = v.contract
        cust_uid = _find_cust(c.customer_id if c else None, c.applicant_phone if c else None)
        title = f"Technician is on the way — {v.label}"
        body = f"{tech_name} is leaving now for your {v.label} at {c.reference if c else 'your site'}."
        link = url_for("portal.contract", contract_id=c.id) if c else url_for("portal.dashboard")
    elif kind == "enquiry":
        e = db.session.get(Enquiry, target_id)
        if not e:
            return jsonify(error="Enquiry not found."), 404
        cust_uid = _find_cust(e.customer_id, e.phone)
        title = f"Technician is on the way — {e.ref_code}"
        body = f"{tech_name} is leaving now for your site inspection ({e.ref_code})."
        link = url_for("portal.enquiry_detail", enq_id=e.id)
        db.session.add(InquiryHistory(inquiry_id=e.id, action="Technician Leaving for Site Inspection", actor_id=g.current_user.id, actor_name=tech_name, details=f"{tech_name} marked leaving from mobile."))
        db.session.commit()
    elif kind == "lead":
        c = db.session.get(Contract, target_id)
        if not c:
            return jsonify(error="Lead not found."), 404
        cust_uid = _find_cust(c.customer_id, c.applicant_phone)
        title = f"Technician is on the way — {c.reference}"
        body = f"{tech_name} is leaving now for your AMC site inspection."
        link = url_for("portal.contract", contract_id=c.id)
    elif kind == "repair_visit":
        ev = db.session.get(EnquiryVisit, target_id)
        if not ev:
            return jsonify(error="Repair visit not found."), 404
        e = ev.inquiry
        cust_uid = _find_cust(e.customer_id if e else None, e.phone if e else None)
        title = f"Technician is on the way — Repair Visit #{ev.visit_number}" + (f" ({e.ref_code})" if e else "")
        body = f"{tech_name} is leaving now for Repair Visit #{ev.visit_number}."
        link = url_for("portal.enquiry_detail", enq_id=e.id) if e else url_for("portal.dashboard")
        if e:
            db.session.add(InquiryHistory(inquiry_id=e.id, action=f"Technician Leaving for Repair Visit #{ev.visit_number}", actor_id=g.current_user.id, actor_name=tech_name, details=f"{tech_name} marked leaving from mobile."))
            db.session.commit()
    else:
        return jsonify(error="Unknown visit type."), 400

    if cust_uid:
        notify(cust_uid, title=title, body=body, link=link)
    return jsonify(ok=True, notified=bool(cust_uid))


@api_bp.route("/ops/enquiries", methods=["GET", "POST"])
@technician_only
def api_ops_enquiries():
    from sqlalchemy.orm import joinedload, selectinload
    u = g.current_user
    if request.method == "POST":
        if not (u.is_manager or u.is_admin or u.is_team_leader):
            return jsonify(error="Only Manager / Admin / Team Leader can create enquiries."), 403
        body = request.get_json(silent=True) or {}
        name = (body.get("name") or "").strip()
        phone = (body.get("phone") or "").strip()
        if not name or not phone:
            return jsonify(error="Customer name and phone are required."), 400
        e = Enquiry(
            name=name,
            phone=phone,
            email=(body.get("email") or "").strip(),
            address=(body.get("address") or "").strip(),
            area=(body.get("area") or "").strip(),
            city=(body.get("city") or "Surat, Gujarat").strip(),
            service_requirement=(body.get("service_requirement") or "Fire Safety Inspection & AMC").strip(),
            subject=(body.get("subject") or "").strip() or (body.get("service_requirement") or "Fire Safety Enquiry").strip(),
            message=(body.get("message") or "").strip() or "Created from Ops mobile app.",
            status="new",
        )
        db.session.add(e)
        db.session.flush()
        e.reference = f"ENQ-{e.id:04d}"
        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action="Enquiry Created",
            actor_id=u.id,
            actor_name=u.name,
            details=f"Created by {u.name} in Ops app.",
        ))
        db.session.commit()
        return jsonify(ok=True, id=e.id, reference=e.ref_code), 201

    is_pure_tech = u.role == "technician"
    tab = request.args.get("tab", "my" if is_pure_tech else "all")
    q = (request.args.get("q") or "").strip().lower()
    tech_filter = request.args.get("tech_id", "").strip()

    base_q = Enquiry.query
    if is_pure_tech:
        base_q = base_q.filter(Enquiry.assigned_to_id == u.id)
    all_base = base_q.all()
    stats = {
        "total": len(all_base),
        "new": sum(1 for x in all_base if x.status == "new"),
        "assigned": sum(1 for x in all_base if x.status in ("assigned", "site_visit_scheduled", "site_visit_in_progress")),
        "checklist": sum(1 for x in all_base if x.status == "checklist_submitted"),
        "quoted": sum(1 for x in all_base if x.status == "quotation_generated"),
        "closed": sum(1 for x in all_base if x.status in ("closed", "responded")),
    }

    query = Enquiry.query.options(
        joinedload(Enquiry.assigned_to),
        selectinload(Enquiry.repair_visits),
    )
    if is_pure_tech or tab == "my":
        query = query.filter(Enquiry.assigned_to_id == u.id)
    if tech_filter.isdigit() and not is_pure_tech:
        query = query.filter(Enquiry.assigned_to_id == int(tech_filter))
    if tab == "new":
        query = query.filter(Enquiry.status == "new")
    elif tab == "assigned":
        query = query.filter(Enquiry.status.in_(["assigned", "site_visit_scheduled", "site_visit_in_progress"]))
    elif tab == "checklist":
        query = query.filter(Enquiry.status == "checklist_submitted")
    elif tab == "quoted":
        query = query.filter(Enquiry.status == "quotation_generated")
    elif tab == "closed":
        query = query.filter(Enquiry.status.in_(["closed", "responded"]))

    rows = query.order_by(Enquiry.created_at.desc()).all()
    if q:
        rows = [e for e in rows if q in (e.ref_code or "").lower() or q in (e.name or "").lower() or q in (e.service_requirement or "").lower()]

    out = []
    for e in rows:
        close_logs = [h for h in (e.history_logs or []) if h.action == "Enquiry Closed"]
        out.append({
            "id": e.id, "reference": e.ref_code, "name": e.name,
            "phone": e.phone if (u.is_manager or u.is_admin) else None,
            "email": e.email if (u.is_manager or u.is_admin) else None,
            "address": e.address,
            "area": e.area or e.city,
            "service_requirement": e.service_requirement,
            "subject": e.subject,
            "message": e.message,
            "status": e.status, "status_label": e.status_label,
            "assigned_to": e.assigned_to.name if e.assigned_to else None,
            "visit_scheduled_date": _d(e.visit_scheduled_date),
            "visit_time_slot": e.visit_time_slot,
            "team_leader_notes": e.team_leader_notes,
            "technician_notes": e.technician_notes,
            "closure_reason": close_logs[-1].details if close_logs else None,
            "repair_visits_count": len(e.repair_visits or []),
            "created_at": _d(e.created_at),
        })
    techs = [{"id": t.id, "name": t.name} for t in User.query.filter(User.role.in_(["technician", "admin"])).order_by(User.name).all()]
    plans = [{"id": p.id, "name": p.name, "visits_per_year": p.visits_per_year} for p in AMCPlan.query.filter_by(active=True).order_by(AMCPlan.price).all()]
    return jsonify(enquiries=out, technicians=techs, plans=plans, stats=stats)


@api_bp.route("/ops/enquiries/<int:enq_id>")
@technician_only
def api_ops_enquiry_detail(enq_id):
    u = g.current_user
    e = db.session.get(Enquiry, enq_id)
    if not e:
        return jsonify(error="Enquiry not found."), 404
    is_pure_tech = u.role == "technician"
    if is_pure_tech and e.assigned_to_id != u.id:
        return jsonify(error="Not assigned to you."), 403
    logs = e.history_logs or []
    close_logs = [h for h in logs if h.action == "Enquiry Closed"]
    sug_logs = [h for h in logs if h.action == "AMC Suggested to Customer"]
    visits = [{
        "id": v.id,
        "visit_number": v.visit_number,
        "scheduled_date": _d(v.scheduled_date),
        "time_slot": v.time_slot,
        "status": v.status,
        "technician": v.technician.name if v.technician else None,
        "notes": v.notes,
    } for v in (e.repair_visits or [])]
    history = [{
        "id": h.id,
        "action": h.action,
        "actor_name": h.actor_name,
        "details": h.details,
        "created_at": _d(h.created_at),
    } for h in logs]
    checklist = [{
        "id": ci.id,
        "category": ci.category,
        "item_name": ci.item_name,
        "status": ci.status,
        "remarks": ci.remarks,
    } for ci in (e.checklist_items or [])]
    can_conduct = bool(
        (e.assigned_to_id and u.id == e.assigned_to_id)
        or u.is_team_leader or u.is_manager or u.is_admin
    )
    return jsonify(enquiry={
        "id": e.id,
        "reference": e.ref_code,
        "name": e.name,
        "phone": e.phone if (u.is_manager or u.is_admin) else None,
        "email": e.email if (u.is_manager or u.is_admin) else None,
        "address": e.address,
        "area": e.area or e.city,
        "city": e.city,
        "is_registered_customer": bool(e.customer_id),
        "workflow_steps": getattr(e, "workflow_steps", []),
        "latitude": e.latitude,
        "longitude": e.longitude,
        "service_requirement": e.service_requirement,
        "subject": e.subject,
        "message": e.message,
        "status": e.status,
        "status_label": e.status_label,
        "assigned_to": e.assigned_to.name if e.assigned_to else None,
        "visit_scheduled_date": _d(e.visit_scheduled_date),
        "visit_time_slot": e.visit_time_slot,
        "team_leader_notes": e.team_leader_notes,
        "technician_notes": e.technician_notes,
        "quotation_id": e.quotation_id,
        "quotation": {
            "id": e.quotation.id,
            "reference": e.quotation.reference,
            "status": e.quotation.status,
            "status_label": e.quotation.status_label,
            "grand_total": float(e.quotation.grand_total or 0),
        } if e.quotation else None,
        "can_conduct": can_conduct,
        "checklist_items": checklist,
        "closure_reason": close_logs[-1].details if close_logs else None,
        "amc_recommendation": sug_logs[-1].details if sug_logs else None,
        "repair_visits": visits,
        "history": history,
        "created_at": _d(e.created_at),
    })


@api_bp.route("/ops/enquiries/<int:enq_id>/generate-quotation", methods=["POST"])
@technician_only
def api_ops_enquiry_generate_quotation(enq_id):
    if not (g.current_user.is_manager or g.current_user.is_admin):
        return jsonify(error="Only Manager / Admin can generate quotations."), 403
    from ..models import ServiceQuotationItem
    e = db.session.get(Enquiry, enq_id)
    if not e:
        return jsonify(error="Enquiry not found."), 404
    if e.quotation_id:
        return jsonify(ok=True, quotation_id=e.quotation_id, reference=e.quotation.reference)
    sq = ServiceQuotation(
        customer_id=e.customer_id,
        inquiry_id=e.id,
        customer_name=e.name or "Client",
        customer_phone=e.phone or "",
        customer_email=e.email or "",
        customer_address=e.address or e.area or "",
        project_name=e.subject or e.service_requirement or f"Proposal for {e.ref_code}",
        service_type="repair" if "repair" in (e.service_requirement or "").lower() else "amc",
        gst_percent=18,
        discount=0,
        notes=e.technician_notes or e.message or "",
        status="draft",
        created_by_id=g.current_user.id,
    )
    sq.generate_number()
    db.session.add(sq)
    db.session.flush()
    failed = [ci for ci in (e.checklist_items or []) if ci.status == "fail"]
    if failed:
        for ci in failed[:15]:
            db.session.add(ServiceQuotationItem(
                quotation_id=sq.id,
                category=ci.category or "Inspection Finding",
                description=f"Rectification: {ci.item_name}",
                unit="Job",
                quantity=1,
                rate=1500,
                total=1500,
            ))
    else:
        db.session.add(ServiceQuotationItem(
            quotation_id=sq.id,
            category="Fire Safety Service",
            description=e.service_requirement or "Fire Safety Inspection & Servicing",
            unit="Job",
            quantity=1,
            rate=5000,
            total=5000,
        ))
    db.session.flush()
    sq.recalculate()
    e.quotation_id = sq.id
    e.status = "quotation_generated"
    db.session.add(InquiryHistory(
        inquiry_id=e.id,
        action="Quotation Generated",
        actor_id=g.current_user.id,
        actor_name=g.current_user.name,
        details=f"Draft quotation {sq.reference} generated from mobile.",
    ))
    db.session.commit()
    return jsonify(ok=True, quotation_id=sq.id, reference=sq.reference, grand_total=float(sq.grand_total or 0)), 201


@api_bp.route("/ops/enquiries/<int:enq_id>/notes", methods=["POST"])
@technician_only
def api_ops_enquiry_notes(enq_id):
    u = g.current_user
    e = db.session.get(Enquiry, enq_id)
    if not e:
        return jsonify(error="Enquiry not found."), 404
    is_pure_tech = u.role == "technician"
    if is_pure_tech and e.assigned_to_id != u.id:
        return jsonify(error="Not assigned to you."), 403
    body = request.get_json(silent=True) or {}
    changed = []
    if not is_pure_tech and "team_leader_notes" in body:
        e.team_leader_notes = (body.get("team_leader_notes") or "").strip()
        changed.append("Team Leader Notes")
    if "technician_notes" in body:
        e.technician_notes = (body.get("technician_notes") or "").strip()
        changed.append("Technician Notes")
    if changed:
        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action="Notes Updated",
            actor_id=u.id,
            actor_name=u.name,
            details=f"Updated {', '.join(changed)} from mobile.",
        ))
        db.session.commit()
    return jsonify(ok=True, team_leader_notes=e.team_leader_notes, technician_notes=e.technician_notes)


@api_bp.route("/ops/enquiries/<int:enq_id>/assign", methods=["POST"])
@technician_only
def api_ops_enquiry_assign(enq_id):
    if not (g.current_user.is_manager or g.current_user.is_admin or g.current_user.is_team_leader):
        return jsonify(error="Only Team Leader / Manager / Admin can assign enquiries."), 403
    e = db.session.get(Enquiry, enq_id)
    if not e:
        return jsonify(error="Enquiry not found."), 404
    body = request.get_json(silent=True) or {}
    tech_id = body.get("technician_id")
    date_str = (body.get("visit_scheduled_date") or "").strip()
    time_slot = (body.get("visit_time_slot") or "").strip()

    old_date = e.visit_scheduled_date
    old_slot = e.visit_time_slot or ""

    if date_str:
        try:
            parsed = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            return jsonify(error="Invalid date format (use YYYY-MM-DD)."), 400
        if parsed < date.today():
            return jsonify(error="Please select today or a future date for the site visit."), 400
        e.visit_scheduled_date = parsed
    if tech_id:
        e.assigned_to_id = int(tech_id)
        e.assigned_by_id = g.current_user.id
        e.assigned_at = datetime.utcnow()
    e.visit_time_slot = time_slot
    if e.status in ("new", "assigned", "site_visit_scheduled"):
        e.status = "site_visit_scheduled" if e.visit_scheduled_date else "assigned"

    is_rescheduled = bool(old_date and e.visit_scheduled_date and (e.visit_scheduled_date != old_date or time_slot != old_slot))
    tech_name = e.assigned_to.name if e.assigned_to else "Technician"
    db.session.add(InquiryHistory(
        inquiry_id=e.id,
        action="Site Visit Rescheduled" if is_rescheduled else "Assigned to Technician",
        actor_id=g.current_user.id,
        actor_name=g.current_user.name,
        details=f"{'Rescheduled' if is_rescheduled else 'Assigned'} to {tech_name} ({e.visit_scheduled_date or 'TBD'}).",
    ))
    db.session.commit()

    cust = _find_customer_by_phone(e.phone) if not e.customer_id else db.session.get(User, e.customer_id)
    if cust:
        notify(
            cust.id,
            title=f"{'Site Visit Rescheduled' if is_rescheduled else 'Technician Assigned'} — {e.ref_code}",
            body=f"{tech_name} scheduled for your site visit on {e.visit_scheduled_date or 'upcoming schedule'} ({time_slot or 'Standard Hours'}).",
            link=url_for("portal.enquiry_detail", enq_id=e.id),
        )
    return jsonify(ok=True, is_rescheduled=is_rescheduled)


@api_bp.route("/ops/enquiries/<int:enq_id>/close", methods=["POST"])
@technician_only
def api_ops_enquiry_close(enq_id):
    if not (g.current_user.is_manager or g.current_user.is_admin or g.current_user.is_team_leader):
        return jsonify(error="Only Team Leader / Manager / Admin can close enquiries."), 403
    e = db.session.get(Enquiry, enq_id)
    if not e:
        return jsonify(error="Enquiry not found."), 404
    body = request.get_json(silent=True) or {}
    reason = (body.get("reason") or "Closed by operations").strip()
    e.status = "closed"
    db.session.add(InquiryHistory(
        inquiry_id=e.id,
        action="Enquiry Closed",
        actor_id=g.current_user.id,
        actor_name=g.current_user.name,
        details=reason,
    ))
    db.session.commit()
    return jsonify(ok=True)


@api_bp.route("/ops/enquiries/<int:enq_id>/suggest-amc", methods=["POST"])
@technician_only
def api_ops_enquiry_suggest_amc(enq_id):
    if not (g.current_user.is_manager or g.current_user.is_admin):
        return jsonify(error="Only Manager / Admin can suggest AMC."), 403
    e = db.session.get(Enquiry, enq_id)
    if not e:
        return jsonify(error="Enquiry not found."), 404
    body = request.get_json(silent=True) or {}
    plan_id = body.get("amc_plan_id")
    plan = db.session.get(AMCPlan, int(plan_id)) if plan_id else None
    plan_label = f"{plan.name} ({plan.visits_per_year} visits/yr)" if plan else "Annual Maintenance Contract (AMC)"
    note = (body.get("suggestion_note") or "").strip() or "We recommend an Annual Maintenance Contract for year-round fire safety compliance."
    db.session.add(InquiryHistory(
        inquiry_id=e.id,
        action="AMC Suggested to Customer",
        actor_id=g.current_user.id,
        actor_name=g.current_user.name,
        details=f"Recommended Plan: {plan_label}. {note}",
    ))
    cust = _find_customer_by_phone(e.phone) if not e.customer_id else db.session.get(User, e.customer_id)
    if cust:
        notify(cust.id, title=f"Recommended AMC Plan — {e.ref_code}", body=f"{plan_label}: {note}", link=url_for("portal.dashboard"))
    db.session.commit()
    return jsonify(ok=True)


@api_bp.route("/ops/enquiries/<int:enq_id>/repair-visits", methods=["POST"])
@technician_only
def api_ops_schedule_repair_visit(enq_id):
    from ..models import EnquiryVisit
    if not (g.current_user.is_manager or g.current_user.is_admin or g.current_user.is_team_leader):
        return jsonify(error="Only Team Leader / Manager / Admin can schedule repair visits."), 403
    e = db.session.get(Enquiry, enq_id)
    if not e:
        return jsonify(error="Enquiry not found."), 404
    body = request.get_json(silent=True) or {}
    tech_id = body.get("technician_id")
    sched_raw = (body.get("scheduled_date") or "").strip()
    time_slot = (body.get("time_slot") or "10:00 AM - 06:00 PM").strip()
    notes = (body.get("notes") or "").strip()

    try:
        sched_date = datetime.strptime(sched_raw, "%Y-%m-%d").date() if sched_raw else date.today()
    except ValueError:
        return jsonify(error="Invalid date format (use YYYY-MM-DD)."), 400
    if sched_date < date.today():
        return jsonify(error="Please select today or a future date for the repair visit."), 400

    next_num = (len(e.repair_visits) + 1) if getattr(e, "repair_visits", None) else 1
    ev = EnquiryVisit(
        inquiry_id=e.id,
        visit_number=next_num,
        technician_id=int(tech_id) if tech_id else e.assigned_to_id,
        scheduled_date=sched_date,
        time_slot=time_slot,
        status="scheduled",
        notes=notes or "Repair / execution visit scheduled.",
    )
    db.session.add(ev)
    db.session.add(InquiryHistory(
        inquiry_id=e.id,
        action=f"Repair Visit #{next_num} Scheduled",
        actor_id=g.current_user.id,
        actor_name=g.current_user.name,
        details=f"Scheduled for {sched_date.strftime('%d %b %Y')} ({time_slot}). {notes}".strip(),
    ))
    db.session.commit()

    if ev.technician_id:
        notify(ev.technician_id, title=f"Repair Visit #{next_num} Assigned — {e.ref_code}", body=notes or f"Scheduled {sched_date.strftime('%d %b %Y')}", link=url_for("admin.repair_visits"))
    cust = _find_customer_by_phone(e.phone) if not e.customer_id else db.session.get(User, e.customer_id)
    if cust:
        notify(cust.id, title=f"Technician Visit #{next_num} Scheduled — {e.ref_code}", body=f"Repair visit scheduled for {sched_date.strftime('%d %b %Y')} ({time_slot}).", link=url_for("portal.enquiry_detail", enq_id=e.id))
    return jsonify(ok=True, visit_id=ev.id, visit_number=next_num), 201


@api_bp.route("/ops/repair-visits")
@technician_only
def api_ops_repair_visits():
    from sqlalchemy.orm import joinedload
    from ..models import EnquiryVisit
    u = g.current_user
    is_pure_tech = u.role == "technician"
    status_filter = request.args.get("status", "all")

    q = EnquiryVisit.query.options(joinedload(EnquiryVisit.inquiry), joinedload(EnquiryVisit.technician))
    if is_pure_tech:
        q = q.filter(EnquiryVisit.technician_id == u.id)
    all_rows = q.order_by(EnquiryVisit.scheduled_date.asc(), EnquiryVisit.id.desc()).all()

    counts = {
        "all": len(all_rows),
        "scheduled": sum(1 for r in all_rows if r.status == "scheduled"),
        "in_progress": sum(1 for r in all_rows if r.status == "in_progress"),
        "followup_needed": sum(1 for r in all_rows if r.status == "followup_needed"),
        "completed": sum(1 for r in all_rows if r.status == "completed"),
    }
    if status_filter != "all":
        all_rows = [r for r in all_rows if r.status == status_filter]

    out = []
    for rv in all_rows:
        e = rv.inquiry
        out.append({
            "id": rv.id,
            "inquiry_id": rv.inquiry_id,
            "visit_number": rv.visit_number,
            "reference": e.ref_code if e else "",
            "customer_name": e.name if e else "",
            "address": f"{e.address or ''} {e.area or ''}".strip() if e else "",
            "scheduled_date": _d(rv.scheduled_date),
            "time_slot": rv.time_slot,
            "status": rv.status,
            "notes": rv.notes,
            "tech_notes": rv.tech_notes,
            "technician": rv.technician.name if rv.technician else None,
        })
    return jsonify(visits=out, counts=counts)


@api_bp.route("/ops/repair-visits/<int:visit_id>/update", methods=["POST"])
@technician_only
def api_ops_repair_visit_update(visit_id):
    from ..models import EnquiryVisit
    ev = db.session.get(EnquiryVisit, visit_id)
    if not ev:
        return jsonify(error="Repair visit not found."), 404
    e = ev.inquiry
    body = request.get_json(silent=True) or {}
    new_status = (body.get("status") or "").strip()
    tech_notes = (body.get("tech_notes") or "").strip()
    if new_status not in ("scheduled", "in_progress", "completed", "followup_needed"):
        return jsonify(error="Invalid status."), 400
    ev.status = new_status
    if tech_notes:
        ev.tech_notes = tech_notes
    if new_status == "completed":
        ev.completed_at = datetime.utcnow()
    if e:
        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action=f"Repair Visit #{ev.visit_number} ({new_status.replace('_', ' ').title()})",
            actor_id=g.current_user.id,
            actor_name=g.current_user.name,
            details=tech_notes or f"Updated to {new_status}",
        ))
    db.session.commit()
    if new_status == "followup_needed" and e:
        notify_team_leaders(f"Follow-up Visit Needed — {e.ref_code}", f"{g.current_user.name} marked Visit #{ev.visit_number} as needing another visit.")
    return jsonify(ok=True)


@api_bp.route("/ops/repair-visits/<int:visit_id>/checklist", methods=["POST"])
@technician_only
def api_ops_repair_visit_checklist(visit_id):
    from ..models import EnquiryVisit
    ev = db.session.get(EnquiryVisit, visit_id)
    if not ev:
        return jsonify(error="Repair visit not found."), 404
    e = ev.inquiry
    if not e:
        return jsonify(error="Enquiry not found."), 404
    body = request.get_json(silent=True) or {}
    items = body.get("items") or []
    tech_notes = (body.get("tech_notes") or "").strip()
    if not items:
        return jsonify(error="Provide at least one checklist item."), 400

    InquiryChecklistItem.query.filter_by(inquiry_id=e.id).delete()
    for it in items:
        db.session.add(InquiryChecklistItem(
            inquiry_id=e.id,
            category=it.get("category") or "Post-Repair Inspection",
            item_name=it.get("item_name") or "Item",
            status=it.get("status") or "pass",
            remarks=it.get("remarks") or "",
            recommendation=it.get("recommendation") or "",
        ))
    if tech_notes:
        ev.tech_notes = tech_notes
        e.technician_notes = tech_notes
    ev.status = "completed"
    ev.completed_at = datetime.utcnow()
    e.checklist_submitted_at = datetime.utcnow()
    db.session.add(InquiryHistory(
        inquiry_id=e.id,
        action=f"Repair Visit #{ev.visit_number} Checklist Submitted",
        actor_id=g.current_user.id,
        actor_name=g.current_user.name,
        details=f"Repair checklist updated for admin by {g.current_user.name}.",
    ))
    db.session.commit()
    return jsonify(ok=True)


@api_bp.route("/ops/service-requests")
@technician_only
def api_ops_service_requests():
    from sqlalchemy import or_
    u = g.current_user
    rtype = request.args.get("type")
    sr_out = []
    if rtype != "repair":
        sq = ServiceRequest.query
        if rtype in ("emergency", "noc"):
            sq = sq.filter_by(request_type=rtype)
        for r in sq.order_by(ServiceRequest.created_at.desc()).all():
            sr_out.append({
                "id": r.id, "kind": r.request_type, "reference": r.reference,
                "name": r.name, "area": r.area, "status": r.status, "created_at": _d(r.created_at),
            })

    rep_out = []
    if rtype in (None, "", "repair"):
        eq = Enquiry.query.filter(or_(
            Enquiry.service_requirement.ilike("%repair%"),
            Enquiry.service_requirement.ilike("%fix%"),
            Enquiry.subject.ilike("%repair%"),
            Enquiry.subject.ilike("%fix%"),
        ))
        if u.role == "technician":
            eq = eq.filter(Enquiry.assigned_to_id == u.id)
        for e in eq.order_by(Enquiry.created_at.desc()).all():
            rep_out.append({
                "id": e.id, "kind": "repair", "reference": e.ref_code,
                "name": e.name, "service_requirement": e.service_requirement,
                "area": e.area or e.city, "status": e.status, "created_at": _d(e.created_at),
            })
    return jsonify(requests=sr_out, repair_enquiries=rep_out)


# --------------------------------------------------------------------------- #
# Full Health Check / Enquiry Survey (all HealthCheckReport.SECTIONS)
# --------------------------------------------------------------------------- #
@api_bp.route("/ops/health-check/sections")
@technician_only
def api_ops_health_check_sections():
    from ..models import HealthCheckReport
    sections = [
        {"title": sec_title, "items": [{"key": k, "label": lbl} for k, lbl in qs]}
        for sec_title, qs in HealthCheckReport.SECTIONS
    ]
    hydrant_items = [
        {"key": k, "label": lbl, "has_count": bool(hc)}
        for k, lbl, hc in getattr(HealthCheckReport, "HYDRANT_ITEMS", [])
    ]
    return jsonify(sections=sections, hydrant_items=hydrant_items)


@api_bp.route("/ops/health-check", methods=["POST"])
@technician_only
def api_ops_health_check_submit():
    from ..models import HealthCheckReport
    body = request.get_json(silent=True) or {}
    inquiry_id = body.get("inquiry_id")
    contract_id = body.get("contract_id")
    visit_id = body.get("visit_id")
    answers = body.get("answers") or {}
    notes = (body.get("notes") or "").strip()

    e = db.session.get(Enquiry, int(inquiry_id)) if inquiry_id else None
    c = db.session.get(Contract, int(contract_id)) if contract_id else None

    r = HealthCheckReport(
        created_by_id=g.current_user.id,
        contract_id=c.id if c else None,
        visit_id=int(visit_id) if visit_id else None,
        property_name=(body.get("property_name") or (e.subject if e else (c.site_name if c else "Site")) or "Site")[:160],
        property_address=(e.address if e else (c.site_address if c else "")) or "",
        property_contact=(e.phone if e else (c.applicant_phone if c else "")) or "",
        inspector_name=g.current_user.name,
        report_date=date.today(),
        status="completed",
        notes=notes,
    )
    r.set_answers(answers)
    score, outcome, _ = HealthCheckReport.compute_score(answers)
    score_override = body.get("score_override")
    if score_override is not None and str(score_override).strip() != "":
        try:
            score = max(0, min(100, int(float(score_override))))
        except (TypeError, ValueError):
            pass
    r.score = score
    req_outcome = (body.get("outcome") or "").strip()
    if req_outcome in ("ok", "issues", "critical"):
        r.outcome = req_outcome
    else:
        r.outcome = "issues" if score < 85 and outcome == "ok" else outcome
    rec_svc = (body.get("recommended_service") or "").strip()
    if rec_svc and hasattr(r, "recommended_service"):
        r.recommended_service = rec_svc
    db.session.add(r)

    if e:
        InquiryChecklistItem.query.filter_by(inquiry_id=e.id).delete()
        for sec_title, qs in HealthCheckReport.SECTIONS:
            for key, label in qs:
                val = answers.get(key, "na")
                st = "pass" if val == "yes" else ("attention" if val == "attention" else ("fail" if val == "no" else "na"))
                db.session.add(InquiryChecklistItem(
                    inquiry_id=e.id, category=sec_title, item_name=label, status=st, remarks=notes
                ))
        e.checklist_submitted_at = datetime.utcnow()
        e.visit_completed_at = datetime.utcnow()
        e.status = "checklist_submitted"
        if notes:
            e.technician_notes = notes
        db.session.add(InquiryHistory(
            inquiry_id=e.id, action="Health Check / Survey Submitted",
            actor_id=g.current_user.id, actor_name=g.current_user.name,
            details=f"Score {score}/100 ({r.outcome}) submitted from mobile.",
        ))
    elif c:
        c.lead_stage = "inspection_done"
        if c.customer_id:
            notify(c.customer_id, "Fire Health Check report ready", f"Your site inspection score is {score}/100.", link=url_for("portal.contract", contract_id=c.id))

    db.session.commit()
    return jsonify(ok=True, report_id=r.id, score=r.score, outcome=r.outcome), 201


# --------------------------------------------------------------------------- #
# Admin Quotation Builder / Editor / Manager
# --------------------------------------------------------------------------- #
@api_bp.route("/ops/quotations", methods=["GET", "POST"])
@technician_only
def api_ops_quotations():
    if not (g.current_user.is_manager or g.current_user.is_admin):
        return jsonify(error="Only Manager / Admin can manage quotations."), 403
    from ..models import ServiceQuotationItem

    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        items = body.get("items") or []
        if not items:
            return jsonify(error="Add at least one line item."), 400
        sq = ServiceQuotation(
            customer_id=body.get("customer_id"),
            contract_id=body.get("contract_id"),
            customer_name=(body.get("customer_name") or "Client").strip(),
            customer_phone=(body.get("customer_phone") or "").strip(),
            customer_email=(body.get("customer_email") or "").strip(),
            customer_address=(body.get("customer_address") or "").strip(),
            project_name=(body.get("project_name") or "Fire Safety Proposal").strip(),
            service_type=(body.get("service_type") or "amc").strip(),
            gst_percent=float(body.get("gst_percent") or 18),
            discount=float(body.get("discount") or 0),
            notes=(body.get("notes") or "").strip(),
            status="sent" if body.get("send_now") else "draft",
            created_by_id=g.current_user.id,
        )
        sq.generate_number()
        db.session.add(sq)
        db.session.flush()
        for it in items:
            qty = float(it.get("quantity") or 1)
            rate = float(it.get("rate") or 0)
            db.session.add(ServiceQuotationItem(
                quotation_id=sq.id,
                category=(it.get("category") or "Core Service").strip(),
                description=(it.get("description") or "Fire Safety Service").strip(),
                unit=(it.get("unit") or "Job").strip(),
                quantity=qty,
                rate=rate,
                total=round(qty * rate, 2),
            ))
        db.session.flush()
        sq.recalculate()
        if body.get("inquiry_id"):
            enq = db.session.get(Enquiry, int(body["inquiry_id"]))
            if enq:
                enq.quotation_id = sq.id
                enq.status = "quotation_generated"
        db.session.commit()
        if sq.status == "sent" and sq.customer_id:
            notify(sq.customer_id, f"New Quotation — {sq.reference}", f"Quotation for {sq.project_name} (₹{sq.grand_total:,.0f}) is ready.", link=url_for("portal.service_quotation", sq_id=sq.id))
        return jsonify(ok=True, id=sq.id, reference=sq.reference, grand_total=sq.grand_total), 201

    from sqlalchemy.orm import selectinload
    rows = ServiceQuotation.query.options(selectinload(ServiceQuotation.items)).order_by(ServiceQuotation.created_at.desc()).limit(60).all()
    return jsonify(quotations=[service_quote_json(q, full=True) for q in rows])


@api_bp.route("/ops/quotations/<int:sq_id>/send", methods=["POST"])
@technician_only
def api_ops_quotation_send(sq_id):
    if not (g.current_user.is_manager or g.current_user.is_admin):
        return jsonify(error="Only Manager / Admin can send quotations."), 403
    sq = db.session.get(ServiceQuotation, sq_id)
    if not sq:
        return jsonify(error="Quotation not found."), 404
    sq.status = "sent"
    sq.sent_at = datetime.utcnow()
    db.session.commit()
    if sq.customer_id:
        notify(sq.customer_id, f"Quotation Ready — {sq.reference}", f"{sq.project_name or 'Your quotation'} (₹{sq.grand_total:,.0f}) is ready to review.", link=url_for("portal.service_quotation", sq_id=sq.id))
    return jsonify(ok=True)


@api_bp.route("/ops/quotations/<int:sq_id>/reply", methods=["POST"])
@technician_only
def api_ops_quotation_reply(sq_id):
    if not (g.current_user.is_manager or g.current_user.is_admin):
        return jsonify(error="Only Manager / Admin can reply."), 403
    sq = db.session.get(ServiceQuotation, sq_id)
    if not sq:
        return jsonify(error="Quotation not found."), 404
    body = request.get_json(silent=True) or {}
    reply = (body.get("staff_response") or "").strip()
    if not reply:
        return jsonify(error="Please enter a reply."), 400
    sq.staff_response = reply
    db.session.commit()
    if sq.customer_id:
        notify(sq.customer_id, f"Quotation Update — {sq.reference}", reply, link=url_for("portal.service_quotation", sq_id=sq.id))
    return jsonify(ok=True)


@api_bp.route("/ops/quotations/<int:sq_id>/mark-paid", methods=["POST"])
@technician_only
def api_ops_quotation_mark_paid(sq_id):
    if not (g.current_user.is_manager or g.current_user.is_admin):
        return jsonify(error="Only Manager / Admin can mark quotations paid."), 403
    sq = db.session.get(ServiceQuotation, sq_id)
    if not sq:
        return jsonify(error="Quotation not found."), 404
    sq.payment_status = "paid"
    sq.paid_at = datetime.utcnow()
    db.session.commit()
    if sq.customer_id:
        notify(sq.customer_id, f"Payment Received — {sq.reference}", f"Payment for {sq.reference} has been marked received.", link=url_for("portal.service_quotation", sq_id=sq.id))
    return jsonify(ok=True, payment_status=sq.payment_status)


@api_bp.route("/ops/quotations/<int:sq_id>/delete", methods=["POST"])
@technician_only
def api_ops_quotation_delete(sq_id):
    if not (g.current_user.is_manager or g.current_user.is_admin):
        return jsonify(error="Only Manager / Admin can delete quotations."), 403
    sq = db.session.get(ServiceQuotation, sq_id)
    if not sq:
        return jsonify(error="Quotation not found."), 404
    if sq.status == "accepted":
        return jsonify(error="Accepted quotations cannot be deleted."), 400
    Enquiry.query.filter_by(quotation_id=sq.id).update({"quotation_id": None})
    db.session.delete(sq)
    db.session.commit()
    return jsonify(ok=True)


# --------------------------------------------------------------------------- #
# Admin Contracts, Support Tickets, Calendar & Analytics
# --------------------------------------------------------------------------- #
@api_bp.route("/ops/contracts")
@technician_only
def api_ops_contracts():
    from sqlalchemy.orm import joinedload, selectinload
    u = g.current_user
    if not (u.is_manager or u.is_admin or u.is_team_leader):
        return jsonify(error="Only Manager / Admin / Team Leader can view all contracts."), 403
    status_f = (request.args.get("status") or "all").strip().lower()
    q = (request.args.get("q") or "").strip().lower()
    query = Contract.query.options(joinedload(Contract.plan), selectinload(Contract.visits))
    if status_f != "all":
        query = query.filter(Contract.status == status_f)
    rows = query.order_by(Contract.created_at.desc()).limit(100).all()
    if q:
        rows = [
            c for c in rows
            if q in (c.reference or "").lower()
            or q in (c.site_name or "").lower()
            or q in (c.applicant_name or "").lower()
            or q in (c.applicant_phone or "").lower()
        ]
    out = []
    for c in rows:
        visits = c.visits or []
        done = sum(1 for v in visits if v.status == "completed")
        out.append({
            "id": c.id,
            "reference": c.reference,
            "site_name": c.site_name or c.applicant_name,
            "applicant_name": c.applicant_name,
            "applicant_phone": c.applicant_phone if (u.is_manager or u.is_admin) else None,
            "area": c.area,
            "site_address": c.site_address,
            "plan_name": c.plan.name if c.plan else None,
            "status": c.status,
            "lead_stage": c.lead_stage,
            "start_date": _d(c.start_date),
            "end_date": _d(c.end_date),
            "total_amount": float(c.price or 0),
            "visits_done": done,
            "visits_total": len(visits) or (c.plan.visits_per_year if c.plan else 4),
            "agreement_accepted": bool(c.agreement_accepted),
            "created_at": _d(c.created_at),
        })
    return jsonify(contracts=out)


@api_bp.route("/ops/contracts/<int:contract_id>")
@technician_only
def api_ops_contract_detail(contract_id):
    u = g.current_user
    if not (u.is_manager or u.is_admin or u.is_team_leader):
        return jsonify(error="Only Manager / Admin / Team Leader can view contract details."), 403
    c = db.session.get(Contract, contract_id)
    if not c:
        return jsonify(error="Contract not found."), 404
    visits = [{
        "id": v.id,
        "visit_number": v.visit_number,
        "scheduled_date": _d(v.scheduled_date),
        "status": v.status,
        "technician": v.technician.name if v.technician else None,
    } for v in sorted(c.visits or [], key=lambda x: x.visit_number or 0)]
    return jsonify(contract={
        "id": c.id,
        "reference": c.reference,
        "site_name": c.site_name or c.applicant_name,
        "applicant_name": c.applicant_name,
        "applicant_phone": c.applicant_phone if (u.is_manager or u.is_admin) else None,
        "applicant_email": c.applicant_email if (u.is_manager or u.is_admin) else None,
        "area": c.area,
        "site_address": c.site_address,
        "plan_name": c.plan.name if c.plan else None,
        "status": c.status,
        "lead_stage": c.lead_stage,
        "start_date": _d(c.start_date),
        "end_date": _d(c.end_date),
        "total_amount": float(c.price or 0),
        "agreement_accepted": bool(c.agreement_accepted),
        "visits": visits,
        "created_at": _d(c.created_at),
    })


@api_bp.route("/ops/contracts/<int:contract_id>/renew", methods=["POST"])
@technician_only
def api_ops_contract_renew(contract_id):
    if not (g.current_user.is_manager or g.current_user.is_admin):
        return jsonify(error="Only Manager / Admin can renew contracts."), 403
    c = db.session.get(Contract, contract_id)
    if not c:
        return jsonify(error="Contract not found."), 404
    from datetime import timedelta
    base_start = c.end_date if (c.end_date and c.end_date >= date.today()) else date.today()
    c.start_date = base_start
    c.end_date = base_start + timedelta(days=365)
    c.status = "active"
    db.session.commit()
    if c.customer_id:
        notify(c.customer_id, f"AMC Renewed — {c.reference}", f"Your AMC {c.reference} has been renewed until {c.end_date.strftime('%d %b %Y')}.", link=url_for("portal.contract", contract_id=c.id))
    return jsonify(ok=True, end_date=_d(c.end_date))


@api_bp.route("/ops/contracts/<int:contract_id>/remind-payment", methods=["POST"])
@technician_only
def api_ops_contract_remind_payment(contract_id):
    if not (g.current_user.is_manager or g.current_user.is_admin):
        return jsonify(error="Only Manager / Admin can send payment reminders."), 403
    c = db.session.get(Contract, contract_id)
    if not c:
        return jsonify(error="Contract not found."), 404
    if c.customer_id:
        notify(c.customer_id, f"Payment Reminder — {c.reference}", f"Friendly reminder for AMC {c.reference} payment.", link=url_for("portal.contract", contract_id=c.id))
    return jsonify(ok=True)


@api_bp.route("/ops/service-requests/<int:req_id>/status", methods=["POST"])
@technician_only
def api_ops_service_request_status(req_id):
    sr = db.session.get(ServiceRequest, req_id)
    if not sr:
        return jsonify(error="Service request not found."), 404
    body = request.get_json(silent=True) or {}
    new_status = (body.get("status") or "").strip()
    if new_status not in ("open", "acknowledged", "in_progress", "resolved", "closed"):
        return jsonify(error="Invalid status."), 400
    sr.status = new_status
    db.session.commit()
    if sr.customer_id:
        notify(sr.customer_id, f"Request Update — {sr.reference}", f"Your {sr.request_type} request is now {new_status.replace('_', ' ')}.", link=url_for("portal.requests_list"))
    return jsonify(ok=True, status=sr.status)


@api_bp.route("/ops/tickets")
@technician_only
def api_ops_tickets():
    u = g.current_user
    if not (u.is_manager or u.is_admin or u.is_team_leader):
        return jsonify(error="Only Manager / Admin / Team Leader can view all tickets."), 403
    status_f = (request.args.get("status") or "all").strip().lower()
    query = SupportTicket.query
    if status_f != "all":
        query = query.filter(SupportTicket.status == status_f)
    rows = query.order_by(SupportTicket.created_at.desc()).limit(80).all()
    out = [{
        "id": t.id,
        "reference": t.reference or f"TKT-{t.id:04d}",
        "subject": t.title,
        "category": t.priority or "support",
        "description": t.description,
        "status": t.status,
        "customer_name": t.customer.name if t.customer else "Customer",
        "customer_phone": t.customer.phone if (t.customer and (u.is_manager or u.is_admin)) else None,
        "staff_reply": t.staff_reply,
        "created_at": _d(t.created_at),
    } for t in rows]
    return jsonify(tickets=out)


@api_bp.route("/ops/tickets/<int:ticket_id>/reply", methods=["POST"])
@technician_only
def api_ops_ticket_reply(ticket_id):
    u = g.current_user
    if not (u.is_manager or u.is_admin or u.is_team_leader):
        return jsonify(error="Only Manager / Admin / Team Leader can reply to tickets."), 403
    t = db.session.get(SupportTicket, ticket_id)
    if not t:
        return jsonify(error="Ticket not found."), 404
    body = request.get_json(silent=True) or {}
    reply = (body.get("reply") or "").strip()
    new_status = (body.get("status") or "").strip()
    if reply:
        t.staff_reply = reply
        t.replied_at = datetime.utcnow()
    if new_status in ("open", "in_progress", "resolved", "closed"):
        t.status = new_status
        if new_status in ("resolved", "closed"):
            t.resolved_at = datetime.utcnow()
    db.session.commit()
    if t.customer_id and reply:
        notify(t.customer_id, f"Complaint Update — TKT-{t.id:04d}", reply, link=url_for("portal.ticket_detail", ticket_id=t.id))
    return jsonify(ok=True, status=t.status)


@api_bp.route("/ops/calendar")
@technician_only
def api_ops_calendar():
    u = g.current_user
    is_pure_tech = u.role == "technician"
    events = []
    v_q = Visit.query.filter(Visit.scheduled_date >= date.today())
    if is_pure_tech:
        v_q = v_q.filter(Visit.technician_id == u.id)
    for v in v_q.order_by(Visit.scheduled_date.asc()).limit(40).all():
        events.append({
            "kind": "AMC Visit",
            "id": v.id,
            "date": _d(v.scheduled_date),
            "title": f"{v.contract.reference if v.contract else ''} — Visit #{v.visit_number}",
            "subtitle": v.contract.site_name if v.contract else "",
            "technician": v.technician.name if v.technician else "Unassigned",
            "status": v.status,
        })
    e_q = Enquiry.query.filter(Enquiry.visit_scheduled_date >= date.today())
    if is_pure_tech:
        e_q = e_q.filter(Enquiry.assigned_to_id == u.id)
    for e in e_q.order_by(Enquiry.visit_scheduled_date.asc()).limit(40).all():
        events.append({
            "kind": "Enquiry Inspection",
            "id": e.id,
            "date": _d(e.visit_scheduled_date),
            "title": f"{e.ref_code} — {e.name}",
            "subtitle": e.service_requirement,
            "technician": e.assigned_to.name if e.assigned_to else "Unassigned",
            "status": e.status,
        })
    events.sort(key=lambda x: x["date"] or "")
    return jsonify(events=events)


@api_bp.route("/ops/analytics")
@technician_only
def api_ops_analytics():
    u = g.current_user
    if not (u.is_manager or u.is_admin):
        return jsonify(error="Only Manager / Admin can view analytics."), 403
    from ..models import HealthCheckReport
    total_enq = Enquiry.query.count()
    closed_enq = Enquiry.query.filter(Enquiry.status.in_(["closed", "responded"])).count()
    active_amc = Contract.query.filter_by(status="active").count()
    pending_amc = Contract.query.filter_by(status="pending").count()
    total_rev = sum(float(q.grand_total or 0) for q in ServiceQuotation.query.filter_by(status="accepted").all())
    techs = User.query.filter(User.role.in_(["technician", "admin"])).order_by(User.name).all()
    tech_perf = []
    for t in techs:
        tech_perf.append({
            "id": t.id,
            "name": t.name,
            "role": t.role,
            "visits_completed": Visit.query.filter_by(technician_id=t.id, status="completed").count(),
            "enquiries_assigned": Enquiry.query.filter_by(assigned_to_id=t.id).count(),
            "health_reports": HealthCheckReport.query.filter_by(created_by_id=t.id).count(),
        })
    return jsonify(
        total_enquiries=total_enq,
        closed_enquiries=closed_enq,
        active_amc=active_amc,
        pending_amc=pending_amc,
        accepted_revenue=float(total_rev),
        technicians=tech_perf,
    )


# --------------------------------------------------------------------------- #
# Leads, AMC Activation & Renewals
# --------------------------------------------------------------------------- #
@api_bp.route("/ops/leads")
@technician_only
def api_ops_leads():
    from ..reminders import renewal_reminders
    u = g.current_user
    is_mgr = bool(u.is_manager or u.is_admin)
    q = Contract.query.filter(Contract.status == "pending")
    if not is_mgr:
        q = q.filter(Contract.inspection_technician_id == u.id)
    leads = q.order_by(Contract.created_at.desc()).limit(60).all()
    lead_out = [{
        "id": c.id,
        "reference": c.reference,
        "site_name": c.site_name or c.applicant_name,
        "applicant_name": c.applicant_name,
        "area": c.area,
        "lead_stage": c.lead_stage,
        "inspection_scheduled_date": _d(c.inspection_scheduled_date),
        "technician": c.inspection_technician.name if c.inspection_technician else None,
        "price": c.price,
    } for c in leads]
    renewals = renewal_reminders() if is_mgr else []
    techs = [{"id": t.id, "name": t.name} for t in User.query.filter(User.role.in_(["technician", "admin"])).order_by(User.name).all()]
    return jsonify(leads=lead_out, renewals=renewals, technicians=techs)


@api_bp.route("/ops/leads/<int:contract_id>/schedule", methods=["POST"])
@technician_only
def api_ops_lead_schedule(contract_id):
    if not (g.current_user.is_manager or g.current_user.is_admin):
        return jsonify(error="Only Manager / Admin can schedule lead inspections."), 403
    c = db.session.get(Contract, contract_id)
    if not c:
        return jsonify(error="Lead not found."), 404
    body = request.get_json(silent=True) or {}
    ds = (body.get("inspection_date") or "").strip()
    tech_id = body.get("technician_id")
    if ds:
        try:
            d = datetime.strptime(ds, "%Y-%m-%d").date()
        except ValueError:
            return jsonify(error="Invalid date format (use YYYY-MM-DD)."), 400
        if d < date.today():
            return jsonify(error="Please select today or a future date for inspection."), 400
        c.inspection_scheduled_date = d
    if tech_id:
        c.inspection_technician_id = int(tech_id)
    c.lead_stage = "inspection_scheduled"
    db.session.commit()
    if c.customer_id:
        notify(c.customer_id, "Site Inspection Scheduled", f"Inspection scheduled for {c.reference} on {c.inspection_scheduled_date or 'upcoming date'}.", link=url_for("portal.contract", contract_id=c.id))
    return jsonify(ok=True)


@api_bp.route("/ops/contracts/<int:contract_id>/activate", methods=["POST"])
@technician_only
def api_ops_contract_activate(contract_id):
    if not (g.current_user.is_manager or g.current_user.is_admin):
        return jsonify(error="Only Manager / Admin can activate contracts."), 403
    c = db.session.get(Contract, contract_id)
    if not c:
        return jsonify(error="Contract not found."), 404
    body = request.get_json(silent=True) or {}
    start_str = (body.get("start_date") or "").strip()
    start = datetime.strptime(start_str, "%Y-%m-%d").date() if start_str else date.today()
    c.status = "active"
    c.lead_stage = "active"
    c.start_date = start
    c.end_date = start + timedelta(days=365)
    db.session.commit()
    if c.customer_id:
        notify(c.customer_id, "AMC Activated", f"Your AMC {c.reference} is now active!", link=url_for("portal.contract", contract_id=c.id))
    return jsonify(ok=True)


# --------------------------------------------------------------------------- #
# Financials, Analytics & Broadcasts
# --------------------------------------------------------------------------- #
@api_bp.route("/ops/financials")
@technician_only
def api_ops_financials():
    if not (g.current_user.is_manager or g.current_user.is_admin):
        return jsonify(error="Only Manager / Admin can view financials."), 403
    active_contracts = Contract.query.filter_by(status="active").all()
    amc_paid = sum((c.price or 0) for c in active_contracts if c.payment_status == "paid")
    amc_unpaid = sum((c.price or 0) for c in active_contracts if c.payment_status != "paid")
    accepted_sqs = ServiceQuotation.query.filter_by(status="accepted").all()
    sq_paid = sum((q.grand_total or 0) for q in accepted_sqs if q.payment_status == "paid")
    sq_unpaid = sum((q.grand_total or 0) for q in accepted_sqs if q.payment_status != "paid")
    total_enq = Enquiry.query.count()
    closed_enq = Enquiry.query.filter(Enquiry.status.in_(["closed", "responded"])).count()
    return jsonify(
        amc_paid=amc_paid,
        amc_unpaid=amc_unpaid,
        sq_paid=sq_paid,
        sq_unpaid=sq_unpaid,
        total_revenue=amc_paid + sq_paid,
        total_pending=amc_unpaid + sq_unpaid,
        active_contracts=len(active_contracts),
        total_enquiries=total_enq,
        closed_enquiries=closed_enq,
    )


@api_bp.route("/ops/broadcasts", methods=["POST"])
@technician_only
def api_ops_broadcasts():
    if not (g.current_user.is_admin or g.current_user.is_manager):
        return jsonify(error="Only Admin / Manager can send broadcasts."), 403
    body = request.get_json(silent=True) or {}
    audience = (body.get("audience") or "customers").strip()
    title = (body.get("title") or "").strip()
    message = (body.get("message") or "").strip()
    if not title or not message:
        return jsonify(error="Title and message are required."), 400
    q = User.query
    if audience == "customers":
        q = q.filter_by(role="customer")
    elif audience == "staff":
        q = q.filter(User.role != "customer")
    users = q.all()
    for u in users:
        notify(u.id, title=title, body=message)
    return jsonify(ok=True, sent_count=len(users)), 201
