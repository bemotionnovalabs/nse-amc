from datetime import datetime, date, timedelta

from flask import (Blueprint, render_template, request, redirect, url_for,
                   flash, abort, session)
from flask_login import login_required, current_user
from sqlalchemy import or_
from sqlalchemy.orm import joinedload, selectinload

from ..extensions import db
from ..models import (User, AMCPlan, Contract, Visit, VisitPhoto, Equipment,
                      RefillRecord, Quotation, QuotationItem, ServiceRequest,
                      Enquiry, RefillOrder, FormAttachment,
                      VisitFeedback, CustomerJourneyEvent, ServiceQuotation,
                      ServiceQuotationItem, VisitChecklistItem, InventoryItem,
                      HealthCheckReport, SystemCheckList, SupportTicket,
                      VisitDefect, Broadcast, Installment,
                      ReworkItem, InquiryChecklistItem, InquiryPhoto, InquiryHistory, EnquiryVisit,
                      contract_technicians, visit_technicians, enquiry_visit_technicians, SavedProperty,
                      ServiceVisitChecklistItem)
from ..utils import (staff_required, admin_required, manager_required, save_upload, notify,
                     notify_staff, notify_team_leaders, notify_managers, whatsapp_url, public_url)
from ..email_service import send_feedback_request, send_health_report_email

admin_bp = Blueprint("admin", __name__, url_prefix="/ops")


MEDIA_EXTS = {"png", "jpg", "jpeg", "gif", "webp", "mp4", "mov", "webm", "m4v", "avi"}


def _save_media_uploads(subdir):
    """Save per-file image/video uploads paired with individual notes, plus legacy 'photos'."""
    saved = []
    files = request.files.getlist("media_files")
    notes = request.form.getlist("media_notes")
    for idx, fobj in enumerate(files):
        if not fobj or not fobj.filename:
            continue
        p = save_upload(fobj, subdir, MEDIA_EXTS)
        if p:
            note = (notes[idx] if idx < len(notes) else "").strip() or None
            saved.append((p, note))
    legacy_cap = (request.form.get("photo_caption") or "").strip() or None
    for fobj in request.files.getlist("photos"):
        if not fobj or not fobj.filename:
            continue
        p = save_upload(fobj, subdir, MEDIA_EXTS)
        if p:
            saved.append((p, legacy_cap))
    return saved


def _ensure_tech_tables():
    """Ensure multi-technician and service-checklist tables exist without manual DB migration."""
    contract_technicians.create(db.engine, checkfirst=True)
    visit_technicians.create(db.engine, checkfirst=True)
    enquiry_visit_technicians.create(db.engine, checkfirst=True)
    ServiceVisitChecklistItem.__table__.create(db.engine, checkfirst=True)
    ServiceVisitChecklistItem.ensure_inquiry_column()
    EnquiryVisit.ensure_followup_columns()


def _assign_contract_technicians(c, tech_ids, apply_to_visits=True):
    """Assign one or more technicians to a contract and optionally its open visits."""
    _ensure_tech_tables()
    clean_ids = []
    for tid in (tech_ids or []):
        try:
            val = int(tid)
            if val and val not in clean_ids:
                clean_ids.append(val)
        except (ValueError, TypeError):
            pass
    prev_ids = {t.id for t in (c.assigned_technicians or [])}
    if clean_ids:
        users = User.query.filter(User.id.in_(clean_ids)).all()
        by_id = {u.id: u for u in users}
        c.assigned_technicians = [by_id[i] for i in clean_ids if i in by_id]
    else:
        c.assigned_technicians = []

    if apply_to_visits:
        for v in (c.visits or []):
            if v.status in ("scheduled", "in_progress"):
                v.set_technicians(clean_ids)

    newly_added = [t for t in c.assigned_technicians if t.id not in prev_ids]
    for t in newly_added:
        notify(
            t.id,
            f"AMC Assigned — {c.reference}",
            f"You have been assigned to AMC {c.reference} ({c.site_name or c.applicant_name or 'Site'}).",
            link=url_for("admin.day_plan"),
        )


def _apply_reschedule(v, new_date):
    """Move a visit to a new date, logging it on the customer journey and
    notifying the client. Returns True if the date actually changed."""
    if not new_date or new_date == v.scheduled_date:
        return False
    old = v.scheduled_date
    if v.contract.customer_id:
        db.session.add(CustomerJourneyEvent(
            customer_id=v.contract.customer_id,
            event_type="visit_rescheduled",
            description=(f"{v.label} of {v.contract.reference} moved "
                         f"{('from ' + old.strftime('%d %b %Y') + ' ') if old else ''}"
                         f"to {new_date:%d %b %Y}"),
            ref_type="visit", ref_id=v.id,
            created_by_id=current_user.id if (current_user and current_user.is_authenticated) else None))
        notify(v.contract.customer_id, f"{v.label} rescheduled",
               f"{v.label} for {v.contract.reference} is now on {new_date:%d %b %Y}.",
               link=url_for("portal.contract", contract_id=v.contract_id))
    v.scheduled_date = new_date
    return True


# --------------------------------------------------------------------------- #
# Dashboard
# --------------------------------------------------------------------------- #
@admin_bp.route("/")
@login_required
@staff_required
def dashboard():
    if current_user.is_technician and not (current_user.is_manager or current_user.is_admin):
        return redirect(url_for("admin.day_plan"))
    pending_apps = Contract.query.options(joinedload(Contract.customer))\
        .filter_by(status="pending")\
        .order_by(Contract.created_at.desc()).all()
    active = Contract.query.filter_by(status="active").count()
    open_srs = ServiceRequest.query.filter(
        ServiceRequest.request_type.in_(["emergency", "noc"]),
        ServiceRequest.status.notin_(["completed", "cancelled"])
    ).all()
    open_emergencies = [s for s in open_srs if s.request_type == "emergency"]
    open_noc = [s for s in open_srs if s.request_type == "noc"]
    new_enquiries = Enquiry.query.filter_by(status="new").count()
    upcoming = Visit.query.options(
        joinedload(Visit.contract), joinedload(Visit.technician)
    ).filter(
        Visit.status.in_(["scheduled", "in_progress"]),
        Visit.scheduled_date != None)\
        .order_by(Visit.scheduled_date).limit(8).all()
    # Equipment due soon / overdue (only top 10 due items instead of full table scan)
    today = date.today()
    due_limit = today + timedelta(days=30)
    due_refills = Equipment.query.options(joinedload(Equipment.contract)).filter(
        Equipment.next_refill_date != None,
        Equipment.next_refill_date <= due_limit
    ).order_by(Equipment.next_refill_date.asc()).limit(10).all()
    open_refills = RefillOrder.query.options(
        joinedload(RefillOrder.items)
    ).filter(
        RefillOrder.status.notin_(["completed", "cancelled"]))\
        .order_by(RefillOrder.created_at.desc()).all()
    # Quotations needing staff action (eager load items and contract)
    sq_attention = [q for q in ServiceQuotation.query.options(
        joinedload(ServiceQuotation.items), joinedload(ServiceQuotation.contract)
    ).filter(
        ServiceQuotation.status.in_(["negotiation_requested", "accepted"]))
        .order_by(ServiceQuotation.created_at.desc()).all()
        if q.status == "negotiation_requested"
        or q.contract is None or q.contract.status != "active"]
    return render_template("admin/dashboard.html",
                           pending_apps=pending_apps, active=active,
                           open_emergencies=open_emergencies, open_noc=open_noc,
                           new_enquiries=new_enquiries, upcoming=upcoming,
                           due_refills=due_refills, open_refills=open_refills,
                           sq_attention=sq_attention)


# --------------------------------------------------------------------------- #
# AMC Module hub
# --------------------------------------------------------------------------- #
@admin_bp.route("/amc")
@login_required
@manager_required
def amc_module():
    active_count  = Contract.query.filter_by(status="active").count()
    all_pending = Contract.query.filter_by(status="pending")\
        .options(selectinload(Contract.service_quotations))\
        .order_by(Contract.created_at.desc()).all()
    pending_apps = [c for c in all_pending if c.show_in_contracts]
    pending_count = len(pending_apps)
    expired_count = Contract.query.filter(
        Contract.status.in_(["expired", "cancelled"])).count()
    upcoming = Visit.query.filter(
        Visit.status.in_(["scheduled", "in_progress"]),
        Visit.scheduled_date != None)\
        .order_by(Visit.scheduled_date).limit(12).all()
    return render_template("admin/amc_module.html",
                           active_count=active_count, pending_count=pending_count,
                           expired_count=expired_count, pending_apps=pending_apps,
                           upcoming=upcoming)


# --------------------------------------------------------------------------- #
# Client portfolio
# --------------------------------------------------------------------------- #
@admin_bp.route("/client/<int:user_id>")
@login_required
@staff_required
def client_portfolio(user_id):
    client = db.session.get(User, user_id) or abort(404)
    contracts = Contract.query.filter_by(customer_id=user_id)\
        .order_by(Contract.created_at.desc()).all()
    # All visits across all contracts
    all_visits = []
    for c in contracts:
        all_visits.extend(c.visits)
    all_visits.sort(key=lambda v: v.scheduled_date or date.min, reverse=True)
    # Service quotations (linked by customer_id or phone)
    service_quotations = ServiceQuotation.query.filter(
        or_(ServiceQuotation.customer_id == user_id,
            ServiceQuotation.customer_phone == client.phone)
    ).order_by(ServiceQuotation.created_at.desc()).all()
    return render_template("admin/client_portfolio.html",
                           client=client, contracts=contracts,
                           all_visits=all_visits,
                           service_quotations=service_quotations)


# --------------------------------------------------------------------------- #
# Registered Users directory & full activity detail
# --------------------------------------------------------------------------- #
@admin_bp.route("/users")
@login_required
@manager_required
def users_list():
    """List all registered users with role filter & search."""
    role_filter = (request.args.get("role") or "").strip().lower()
    q_str = (request.args.get("q") or "").strip()

    query = User.query
    if role_filter:
        query = query.filter(User.role == role_filter)
    if q_str:
        like = f"%{q_str}%"
        query = query.filter(or_(
            User.name.ilike(like),
            User.phone.ilike(like),
            User.email.ilike(like),
            User.company_name.ilike(like),
            User.area.ilike(like),
        ))

    users = query.order_by(User.created_at.desc()).all()
    all_users = User.query.all()
    role_counts = {
        "all": len(all_users),
        "customer": sum(1 for u in all_users if u.role == "customer"),
        "technician": sum(1 for u in all_users if u.role == "technician"),
        "manager": sum(1 for u in all_users if u.role in ("manager", "team_leader")),
        "admin": sum(1 for u in all_users if u.role in ("admin", "owner")),
    }
    return render_template("admin/users.html",
                           users=users,
                           role_filter=role_filter,
                           q_str=q_str,
                           role_counts=role_counts)


@admin_bp.route("/users/<int:user_id>")
@login_required
@manager_required
def user_detail(user_id):
    """Full activity view for a registered user: contracts, enquiries, quotations, complaints, requests, refills, properties."""
    SupportTicket.ensure_project_columns()
    SavedProperty.__table__.create(db.engine, checkfirst=True)
    u = db.session.get(User, user_id) or abort(404)

    phone_digits = "".join(filter(str.isdigit, u.phone or ""))
    phone_last10 = phone_digits[-10:] if len(phone_digits) >= 10 else phone_digits

    def _phone_or_uid(col_uid, col_phone):
        conds = [col_uid == u.id]
        if u.phone:
            conds.append(col_phone == u.phone)
            if phone_last10:
                conds.append(col_phone.ilike(f"%{phone_last10}%"))
        return or_(*conds)

    contracts = Contract.query.filter(_phone_or_uid(Contract.customer_id, Contract.applicant_phone))\
        .order_by(Contract.created_at.desc()).all()
    enquiries = Enquiry.query.filter(_phone_or_uid(Enquiry.customer_id, Enquiry.phone))\
        .order_by(Enquiry.created_at.desc()).all()
    quotations = ServiceQuotation.query.filter(_phone_or_uid(ServiceQuotation.customer_id, ServiceQuotation.customer_phone))\
        .order_by(ServiceQuotation.created_at.desc()).all()
    tickets = SupportTicket.query.filter_by(customer_id=u.id)\
        .order_by(SupportTicket.created_at.desc()).all()
    service_requests = ServiceRequest.query.filter(_phone_or_uid(ServiceRequest.customer_id, ServiceRequest.phone))\
        .order_by(ServiceRequest.created_at.desc()).all()
    refill_orders = RefillOrder.query.filter(_phone_or_uid(RefillOrder.customer_id, RefillOrder.phone))\
        .order_by(RefillOrder.created_at.desc()).all()
    saved_properties = SavedProperty.query.filter_by(customer_id=u.id)\
        .order_by(SavedProperty.created_at.desc()).all()

    return render_template("admin/user_detail.html",
                           u=u,
                           contracts=contracts,
                           enquiries=enquiries,
                           quotations=quotations,
                           tickets=tickets,
                           service_requests=service_requests,
                           refill_orders=refill_orders,
                           saved_properties=saved_properties)


# --------------------------------------------------------------------------- #
# Staff notifications (bell / popup feed)
# --------------------------------------------------------------------------- #
@admin_bp.route("/notifications")
@login_required
@staff_required
def notifications():
    from ..models import Notification
    notes = Notification.query.filter_by(user_id=current_user.id)\
        .order_by(Notification.created_at.desc()).limit(100).all()
    return render_template("admin/notifications.html", notes=notes)


# --------------------------------------------------------------------------- #
# Payment reminders (money still owed across all clients)
# --------------------------------------------------------------------------- #
@admin_bp.route("/reminders")
@login_required
@manager_required
def reminders():
    from ..reminders import payment_reminders
    items = payment_reminders()
    # high severity first
    order = {"high": 0, "medium": 1, "low": 2}
    items.sort(key=lambda r: order.get(r.get("severity"), 9))
    return render_template("admin/reminders.html", items=items)


# --------------------------------------------------------------------------- #
# AMC applications & contracts
# --------------------------------------------------------------------------- #
@admin_bp.route("/contracts")
@login_required
@staff_required
def contracts():
    if current_user.is_technician and not (current_user.is_manager or current_user.is_admin):
        flash("Contracts management is reserved for operations and management.", "info")
        return redirect(url_for("admin.day_plan"))
    status = request.args.get("status")
    q = Contract.query.options(
        joinedload(Contract.customer),
        selectinload(Contract.visits),
        selectinload(Contract.service_quotations),
    )
    if status:
        q = q.filter_by(status=status)
    items = q.order_by(Contract.created_at.desc()).all()
    items = [c for c in items if c.show_in_contracts]
    return render_template("admin/contracts.html", contracts=items, status=status)


@admin_bp.route("/inspection-requests")
@login_required
@staff_required
def inspection_requests():
    """Dedicated Ops view for Site Inspection Requests (new & scheduled inspections)."""
    items = (
        Contract.query.options(
            joinedload(Contract.customer),
            joinedload(Contract.inspection_technician),
        )
        .filter(
            Contract.lead_stage.isnot(None),
            or_(
                Contract.application_notes.ilike("%category:inspection%"),
                Contract.lead_stage.in_(["new", "inspection_scheduled", "inspection_done"]),
                Contract.inspection_scheduled_date.isnot(None),
            ),
        )
        .order_by(Contract.created_at.desc())
        .all()
    )
    return render_template("admin/inspection_requests.html", items=items)


@admin_bp.route("/amc-requests")
@login_required
@staff_required
def amc_requests():
    """Dedicated Ops view for customer AMC Requests (pending AMC applications & quotes)."""
    items = (
        Contract.query.options(
            joinedload(Contract.customer),
            joinedload(Contract.plan),
            selectinload(Contract.service_quotations),
        )
        .filter(
            or_(
                Contract.status == "pending",
                Contract.agreement_accepted.is_(False),
            ),
            or_(
                Contract.application_notes.ilike("%category:amc%"),
                Contract.plan_id.isnot(None),
                Contract.lead_stage.is_(None),
                Contract.lead_stage.in_(["agreement_pending", "pending_agreement", "quote_sent"]),
            ),
        )
        .order_by(Contract.created_at.desc())
        .all()
    )
    return render_template("admin/amc_requests.html", items=items)


# =========================================================================== #
# #2/#3 — Onboard a project (Existing vs New) with engineer→maintenance handover
# =========================================================================== #
def _generate_visits(c, start, n_visits, tech_id=None):
    """Create evenly-spaced scheduled visits across the year (mirrors activation).
    Optionally pre-assigns a technician to every visit."""
    if c.visits:
        return
    interval = max(1, 365 // max(1, n_visits))
    for i in range(n_visits):
        db.session.add(Visit(
            contract_id=c.id, visit_number=i + 1,
            scheduled_date=start + timedelta(days=interval * i),
            status="scheduled",
            technician_id=tech_id or None,
        ))


# --------------------------------------------------------------------------- #
# LEADS list — every pre-activation enquiry (customer-submitted or staff-typed
# phone-in enquiry / staff-created handover). Flow 1 (new customer) starts here
# via the customer's own "Send Enquiry"; Flow 2 (engineer handover) is always
# created here by staff since it's an internal process the client doesn't run.
# --------------------------------------------------------------------------- #
@admin_bp.route("/leads", methods=["GET", "POST"])
@login_required
@staff_required
def leads():
    if request.method == "POST":
        f = request.form
        project_type = f.get("project_type", "new")   # new / existing
        category_choice = f.get("lead_category", "amc")
        phone = (f.get("phone") or "").strip()
        customer = User.query.filter_by(phone=phone, role="customer").first() if phone else None

        if category_choice == "handover":
            project_type = "existing"

        c = Contract(
            status="pending", lead_stage="new", project_type=project_type,
            site_name=f.get("site_name"), site_address=f.get("site_address"),
            area=f.get("area"),
            applicant_name=f.get("name"), applicant_phone=phone,
            applicant_email=f.get("email"), property_type=f.get("property_type"),
            problem_description=(f.get("problem_description") or "").strip() or None,
            application_notes=f"category:{category_choice}",
            latitude=(f.get("latitude") or "").strip() or None,
            longitude=(f.get("longitude") or "").strip() or None,
            customer_id=customer.id if customer else None,
        )
        if project_type in ("existing", "handover"):
            c.spoc_name = (f.get("spoc_name") or "").strip() or None
            c.spoc_phone = (f.get("spoc_phone") or "").strip() or None
            c.spoc_role = (f.get("spoc_role") or "").strip() or None
        db.session.add(c)
        db.session.commit()
        flash(f"Lead created ({c.reference}). Schedule the inspection next.", "success")
        return redirect(url_for("admin.lead_detail", lead_id=c.id))

    def classify_stage(lead_stage, has_hr_completed=False, has_quote=False):
        s = (lead_stage or "new").lower()
        if has_hr_completed or s in ("inspection_done", "needs_quote", "visit_completed"):
            if has_quote or s in ("agreement_pending", "pending_agreement", "quote_sent"):
                return "quote_sent", "Quotation Sent"
            return "inspection_done", "Inspection Done"
        if s in ("inspection_scheduled", "site_visit_scheduled"):
            return "scheduled", "Inspection Scheduled"
        if s in ("agreement_pending", "pending_agreement", "quote_sent"):
            return "quote_sent", "Quotation Sent"
        if s in ("rework", "audit_only", "closed"):
            return "rework", "Rework / Closed"
        return "new", "New Request"

    completed_report_cids = set(
        r[0] for r in db.session.query(HealthCheckReport.contract_id).filter_by(status="completed").all()
    )

    is_pure_tech = current_user.is_technician and not (current_user.is_manager or current_user.is_admin)

    # Fetch all Contract leads
    cq = (Contract.query
          .filter(Contract.lead_stage.isnot(None))
          .options(selectinload(Contract.service_quotations), joinedload(Contract.customer), joinedload(Contract.inspection_technician)))
    if is_pure_tech:
        cq = cq.filter(Contract.inspection_technician_id == current_user.id)
    contract_leads = cq.order_by(Contract.created_at.desc()).all()

    # Fetch all Enquiries
    eq = Enquiry.query
    if is_pure_tech:
        eq = eq.filter(Enquiry.assigned_to_id == current_user.id)
    enquiry_records = eq.order_by(Enquiry.created_at.desc()).all()

    # Unify leads
    unified_leads = []
    for c in contract_leads:
        cat = c.lead_category
        has_quote = len(getattr(c, "service_quotations", [])) > 0
        hr_completed = c.id in completed_report_cids
        s_group, s_group_label = classify_stage(c.lead_stage, hr_completed, has_quote)

        unified_leads.append({
            "id": c.id,
            "is_enquiry": False,
            "reference": c.reference,
            "client_name": c.applicant_name or (c.customer.name if c.customer else "Unnamed Client"),
            "phone": c.applicant_phone or (c.customer.phone if c.customer else ""),
            "email": c.applicant_email or (c.customer.email if c.customer else ""),
            "site_desc": c.site_name or c.site_address or c.area or "",
            "category": cat,
            "category_label": c.lead_category_label,
            "stage_group": s_group,
            "stage_group_label": s_group_label,
            "stage_label": (c.lead_stage or "new").replace("_", " ").title(),
            "lead_stage": c.lead_stage,
            "scheduled_date": c.inspection_scheduled_date,
            "technician": c.inspection_technician,
            "spoc_name": c.spoc_name,
            "spoc_role": c.spoc_role,
            "spoc_phone": c.spoc_phone,
            "is_handover": (c.project_type in ("existing", "handover") or getattr(c, "is_handover", False)),
            "detail_url": url_for("admin.lead_detail", lead_id=c.id),
            "created_at": c.created_at,
        })

    for e in enquiry_records:
        cat = e.lead_category
        s_group, s_group_label = classify_stage(e.status, False, False)
        unified_leads.append({
            "id": e.id,
            "is_enquiry": True,
            "reference": e.ref_code,
            "client_name": e.name or "Unnamed Client",
            "phone": e.phone or "",
            "email": e.email or "",
            "site_desc": e.subject or e.address or e.area or e.city or "",
            "category": cat,
            "category_label": e.lead_category_label,
            "stage_group": s_group,
            "stage_group_label": s_group_label,
            "stage_label": (e.status or "new").replace("_", " ").title(),
            "lead_stage": e.status,
            "scheduled_date": e.visit_scheduled_date,
            "technician": e.assigned_to,
            "spoc_name": None,
            "spoc_role": None,
            "spoc_phone": None,
            "is_handover": False,
            "detail_url": url_for("admin.enquiry_detail", enq_id=e.id),
            "created_at": e.created_at,
        })

    unified_leads.sort(key=lambda x: x["created_at"] or datetime.min, reverse=True)

    stats = {
        "all": len(unified_leads),
        "amc": sum(1 for l in unified_leads if l["category"] == "amc"),
        "enquiry": sum(1 for l in unified_leads if l["category"] in ("enquiry", "inquiry")),
        "inspection": sum(1 for l in unified_leads if l["category"] == "inspection"),
        "handover": sum(1 for l in unified_leads if l["category"] == "handover"),
    }

    stage_stats = {
        "all": len(unified_leads),
        "new": sum(1 for l in unified_leads if l["stage_group"] == "new"),
        "scheduled": sum(1 for l in unified_leads if l["stage_group"] == "scheduled"),
        "inspection_done": sum(1 for l in unified_leads if l["stage_group"] == "inspection_done"),
        "quote_sent": sum(1 for l in unified_leads if l["stage_group"] == "quote_sent"),
        "rework": sum(1 for l in unified_leads if l["stage_group"] == "rework"),
    }

    selected_category = request.args.get("category", "all")
    selected_stage = request.args.get("stage", "all")
    search_q = request.args.get("q", "").strip()

    return render_template(
        "admin/leads.html",
        leads=unified_leads,
        stats=stats,
        stage_stats=stage_stats,
        selected_category=selected_category,
        selected_stage=selected_stage,
        search_query=search_q,
    )


@admin_bp.route("/lead/<int:lead_id>")
@login_required
@staff_required
def lead_detail(lead_id):
    c = db.session.get(Contract, lead_id) or abort(404)
    if current_user.is_technician and not (current_user.is_manager or current_user.is_admin):
        if c.inspection_technician_id != current_user.id:
            flash("You can only view inspections assigned to you.", "warning")
            return redirect(url_for("admin.day_plan"))
    technicians = User.query.filter_by(role="technician").order_by(User.name).all()
    fshcr = (HealthCheckReport.query.filter_by(contract_id=c.id)
             .order_by(HealthCheckReport.created_at.desc()).first())
    rework = ReworkItem.query.filter_by(contract_id=c.id).order_by(ReworkItem.created_at.desc()).all()
    quote = (ServiceQuotation.query.filter_by(contract_id=c.id)
             .order_by(ServiceQuotation.created_at.desc()).first())
    attachments = FormAttachment.query.filter_by(ref_type="contract", ref_id=c.id).all()
    
    # Query full journey timeline
    journey = (CustomerJourneyEvent.query
               .filter_by(ref_type="contract", ref_id=c.id)
               .order_by(CustomerJourneyEvent.created_at.asc()).all())

    # Generate pre-filled WhatsApp message URL
    client_phone = c.applicant_phone or (c.customer.phone if c.customer else "")
    client_name = c.applicant_name or (c.customer.name if c.customer else "Valued Client")
    site_desc = c.site_name or c.site_address or c.area or "your site"

    whatsapp_share = None
    wa_preview_text = None
    if client_phone:
        if c.inspection_scheduled_date:
            when = c.inspection_scheduled_date.strftime("%d %b %Y")
            tech_name = c.inspection_technician.name if c.inspection_technician else "our technician"
            tech_phone = f" ({c.inspection_technician.phone})" if (c.inspection_technician and c.inspection_technician.phone) else ""
            wa_preview_text = (
                f"Hello {client_name},\n\n"
                f"Your fire safety inspection for *{site_desc}* (Ref: {c.reference}) is scheduled for *{when}*.\n\n"
                f"👤 *Technician Visiting:* {tech_name}{tech_phone}\n"
                f"📅 *Date of Visit:* {when}\n\n"
                f"Our technician will visit to inspect your site and share a detailed safety report and AMC quotation — no payment is required now.\n\n"
                f"— Northern Star Fire Safety"
            )
        else:
            wa_preview_text = (
                f"Hello {client_name},\n\n"
                f"Thank you for contacting Northern Star Fire Safety regarding *{site_desc}* (Ref: {c.reference}).\n\n"
                f"Our maintenance manager is reviewing your enquiry and will assign a technician for your site inspection shortly.\n\n"
                f"— Northern Star Fire Safety"
            )
        whatsapp_share = whatsapp_url(client_phone, wa_preview_text)

    just_scheduled = (session.pop("just_scheduled_lead", None) == c.id)

    return render_template("admin/lead_detail.html", c=c, technicians=technicians,
                           fshcr=fshcr, rework=rework, quote=quote, attachments=attachments,
                           journey=journey, whatsapp_share=whatsapp_share,
                           wa_preview_text=wa_preview_text, client_phone=client_phone,
                           just_scheduled=just_scheduled)


@admin_bp.route("/lead/<int:lead_id>/schedule-inspection", methods=["POST"])
@login_required
@staff_required
def schedule_inspection(lead_id):
    c = db.session.get(Contract, lead_id) or abort(404)
    f = request.form
    tech = db.session.get(User, f.get("technician_id", type=int)) if f.get("technician_id") else None
    date_str = f.get("inspection_date")
    
    was_scheduled = bool(c.lead_stage == "inspection_scheduled" or c.inspection_scheduled_date)

    parsed_date = (datetime.strptime(date_str, "%Y-%m-%d").date() if date_str else None)
    if parsed_date and parsed_date < date.today():
        flash("Please select today or a future date for the inspection.", "warning")
        return redirect(url_for("admin.lead_detail", lead_id=c.id))

    c.inspection_technician_id = tech.id if tech else None
    c.inspection_scheduled_date = parsed_date
    c.lead_stage = "inspection_scheduled"

    # Auto-link or create customer account so they can log in and receive notifications
    if not c.customer_id and c.applicant_phone:
        existing = User.query.filter_by(phone=c.applicant_phone, role="customer").first()
        if not existing:
            existing = User(
                role="customer",
                name=c.applicant_name or "Customer",
                phone=c.applicant_phone,
                email=c.applicant_email or None,
                address=c.site_address or None,
                area=c.area or None
            )
            db.session.add(existing)
            db.session.flush()
        c.customer_id = existing.id

    when = c.inspection_scheduled_date.strftime("%d %b %Y") if c.inspection_scheduled_date else "soon"
    tech_str = tech.name if tech else "unassigned"

    # Log in full timeline / CustomerJourneyEvent
    event_type = "inspection_rescheduled" if was_scheduled else "inspection_scheduled"
    desc = (f"Inspection rescheduled to {when} with technician {tech_str}."
            if was_scheduled else
            f"Inspection scheduled for {when} with technician {tech_str}.")
    
    if c.customer_id:
        db.session.add(CustomerJourneyEvent(
            customer_id=c.customer_id,
            event_type=event_type,
            description=desc,
            ref_type="contract",
            ref_id=c.id,
            created_by_id=current_user.id
        ))

    # In-app notifications
    cust_uid = c.customer_id
    if not cust_uid and c.applicant_phone:
        _cu = User.query.filter_by(phone=c.applicant_phone).first()
        if _cu:
            cust_uid = _cu.id
    if cust_uid:
        cust_title = "Your inspection date has been updated" if was_scheduled else "Your site inspection is scheduled"
        cust_body = (f"Our technician {tech.name if tech else 'from Northern Star'} will now visit {c.site_name or 'your site'} on {when}."
                     if was_scheduled else
                     f"Our technician {tech.name if tech else 'from Northern Star'} will visit {c.site_name or 'your site'} on {when}.")
        notify(cust_uid, cust_title, cust_body, link=url_for("portal.contract", contract_id=c.id))

    if tech:
        tech_title = f"Inspection rescheduled — {c.reference}" if was_scheduled else f"Inspection assigned — {c.reference}"
        tech_body = f"Visit {c.site_name or c.site_address or 'the site'} on {when} for a fire safety health check-up."
        notify(tech.id, tech_title, tech_body, link=url_for("admin.lead_detail", lead_id=c.id))

    db.session.commit()

    session["just_scheduled_lead"] = c.id
    flash(f"Inspection {'rescheduled' if was_scheduled else 'scheduled'} for {when}"
          + (f", assigned to {tech.name}." if tech else ".")
          + " WhatsApp message is ready to send below.", "success")
    return redirect(url_for("admin.lead_detail", lead_id=c.id))


@admin_bp.route("/lead/<int:lead_id>/decide", methods=["GET", "POST"])
@login_required
@staff_required
def lead_decide(lead_id):
    """After the FSHCR records outcome=ok/issues, the manager decides what
    happens commercially: charge an audit fee only, raise a full AMC quotation,
    or (handover leads only) activate a complimentary first-year AMC."""
    c = db.session.get(Contract, lead_id) or abort(404)
    plans = AMCPlan.query.filter_by(active=True).order_by(AMCPlan.category, AMCPlan.price).all()
    technicians = User.query.filter_by(role="technician").order_by(User.name).all()

    if request.method == "POST":
        action = request.form.get("action")
        f = request.form

        # Ensure a customer account exists so customer journey events and portal link cleanly
        if not c.customer_id and c.applicant_phone:
            cust = User.query.filter_by(phone=c.applicant_phone, role="customer").first()
            if not cust:
                cust = User(role="customer", name=c.applicant_name or "Customer",
                            phone=c.applicant_phone, email=c.applicant_email,
                            area=c.area, address=c.site_address)
                db.session.add(cust)
                db.session.flush()
            c.customer_id = cust.id

        if action == "audit_fee":
            amount = float(f.get("amount") or 0)
            months = int(f.get("followup_months") or 5)
            c.next_followup_date = date.today() + timedelta(days=months * 30)
            c.lead_stage = "audit_only"
            
            sq = ServiceQuotation(
                service_type="audit", customer_name=c.applicant_name,
                customer_phone=c.applicant_phone, customer_email=c.applicant_email,
                project_name=c.site_name, customer_address=c.site_address,
                status="accepted" if amount == 0 else "draft",
                payment_status="paid" if amount == 0 else "pending",
                contract_id=c.id, customer_id=c.customer_id,
                gst_percent=18.0, valid_days=15,
                notes=f"Fire Safety Audit — site inspected, everything OK. AMC postponed. Next follow-up in {months} months." if amount > 0 else f"Complimentary Fire Safety Audit (₹0 Fee) — site inspected, everything OK. AMC postponed. Next follow-up in {months} months.",
            )
            sq.generate_number()
            sq.ensure_token()
            db.session.add(sq)
            db.session.flush()
            db.session.add(ServiceQuotationItem(
                quotation_id=sq.id, category="Audit",
                description="Fire Safety Health Check-up — audit fee" if amount > 0 else "Fire Safety Health Check-up — complimentary audit (₹0)",
                unit="Job", quantity=1.0, rate=amount, sort_order=1))
            
            # Third party payment gateway linkage
            from ..payments import enabled as rp_enabled, create_order
            if amount > 0 and rp_enabled():
                order = create_order(sq.grand_total, receipt=sq.reference)
                if order:
                    sq.gateway_order_id = order.get("id")

            if c.customer_id:
                db.session.add(CustomerJourneyEvent(
                    customer_id=c.customer_id,
                    event_type="audit_fee_created",
                    description=f"Fire safety audit completed. Fee: ₹{amount:g}. AMC postponed. Next follow-up reminder: {c.next_followup_date:%d %b %Y}.",
                    ref_type="service_quotation", ref_id=sq.id, created_by_id=current_user.id
                ))
            db.session.commit()
            if amount > 0:
                flash(f"Audit fee quotation {sq.reference} created (₹{amount:g}). Payment link and UPI ready. Follow-up reminder set for {c.next_followup_date:%d %b %Y}.", "success")
            else:
                flash(f"Complimentary Fire Safety Audit recorded (₹0 fee). AMC postponed. Follow-up reminder set for {c.next_followup_date:%d %b %Y}.", "success")
            return redirect(url_for("sq.detail_quotation", sq_id=sq.id))

        elif action == "instant_quote":
            # Instantly create quotation from problems analysed in FSHCR
            fshcr = (HealthCheckReport.query.filter_by(contract_id=c.id)
                     .order_by(HealthCheckReport.created_at.desc()).first())
            defects = fshcr.get_detected_defects() if fshcr else []
            
            sq = ServiceQuotation(
                service_type="amc",
                customer_name=c.applicant_name,
                customer_phone=c.applicant_phone,
                customer_email=c.applicant_email,
                project_name=c.site_name,
                customer_address=c.site_address,
                contract_id=c.id,
                customer_id=c.customer_id,
                gst_percent=18.0,
                valid_days=7,
                status="draft",
                created_by_id=current_user.id,
                notes="Quotation generated automatically based on problems analysed during Fire Safety Health Check-up.",
            )
            sq.generate_number()
            sq.ensure_token()
            db.session.add(sq)
            db.session.flush()

            inv_items = {it.name.lower(): it for it in InventoryItem.query.filter_by(active=True).all()}
            if defects:
                for idx, d in enumerate(defects):
                    lbl = d["label"]
                    matched_rate = 650.0
                    matched_unit = "Nos"
                    for iname, it in inv_items.items():
                        if iname in lbl.lower() or lbl.lower() in iname:
                            matched_rate = float(it.rate or 650.0)
                            matched_unit = it.unit or "Nos"
                            break
                    db.session.add(ServiceQuotationItem(
                        quotation_id=sq.id,
                        category=d.get("category") or "Repairs",
                        description=d.get("description") or lbl,
                        unit=matched_unit,
                        quantity=1.0,
                        rate=matched_rate,
                        sort_order=idx + 1,
                    ))
            else:
                db.session.add(ServiceQuotationItem(
                    quotation_id=sq.id,
                    category="Repairs & AMC",
                    description="Fire Protection System Rectification & AMC Servicing",
                    unit="Job",
                    quantity=1.0,
                    rate=2500.0,
                    sort_order=1,
                ))

            c.lead_stage = "needs_quote"
            if c.customer_id:
                db.session.add(CustomerJourneyEvent(
                    customer_id=c.customer_id,
                    event_type="quote_requested",
                    description=f"Quotation {sq.reference} instantly generated based on inspection problems.",
                    ref_type="service_quotation", ref_id=sq.id, created_by_id=current_user.id
                ))
            db.session.commit()
            flash(f"Quotation {sq.reference} generated instantly from inspection problems. Share with client via WhatsApp or Email.", "success")
            return redirect(url_for("sq.detail_quotation", sq_id=sq.id))

        elif action == "raise_quote":
            c.lead_stage = "needs_quote"
            db.session.commit()
            return redirect(url_for("sq.new_quotation", contract_id=c.id))

        elif action == "free_amc" and (c.project_type in ("existing", "handover") or getattr(c, "is_handover", False)):
            if not c.customer_id and c.applicant_phone:
                cust = User.query.filter_by(phone=c.applicant_phone, role="customer").first()
                if not cust:
                    cust = User(role="customer", name=c.applicant_name or "Customer",
                               phone=c.applicant_phone, email=c.applicant_email,
                               area=c.area, address=c.site_address)
                    db.session.add(cust)
                    db.session.flush()
                c.customer_id = cust.id
            plan = db.session.get(AMCPlan, f.get("plan_id", type=int)) if f.get("plan_id") else None
            start = (datetime.strptime(f.get("start_date"), "%Y-%m-%d").date()
                    if f.get("start_date") else date.today())
            n = int(f.get("total_visits") or (plan.visits_per_year if plan else 4))
            tech_id = f.get("technician_id", type=int)
            c.plan_id = plan.id if plan else c.plan_id
            c.free_amc = True
            c.payment_status = "paid"
            c.payment_date = date.today()
            c.start_date = start
            c.end_date = start + timedelta(days=365)
            c.total_visits = n
            # visits assigned to tech_id below
            c.status = "active"
            c.lead_stage = None
            _generate_visits(c, start, n, tech_id)

            # Record complimentary ₹0 quotation so the customer and company have official records
            sq = ServiceQuotation(
                service_type="amc",
                customer_name=c.applicant_name,
                customer_phone=c.applicant_phone,
                customer_email=c.applicant_email,
                project_name=c.site_name or "Project Handover",
                customer_address=c.site_address,
                contract_id=c.id,
                customer_id=c.customer_id,
                gst_percent=18.0,
                valid_days=30,
                status="accepted",
                payment_status="paid",
                payment_method="cash",
                created_by_id=current_user.id,
                notes="Complimentary 1-year AMC under project handover. Site taken as-is after joint inspection.",
            )
            sq.generate_number()
            sq.ensure_token()
            db.session.add(sq)
            db.session.flush()
            db.session.add(ServiceQuotationItem(
                quotation_id=sq.id,
                category="Handover AMC",
                description="Complimentary First-Year AMC Servicing (4 Scheduled Visits)",
                unit="Year",
                quantity=1.0,
                rate=0.0,
                sort_order=1
            ))

            first_v = Visit.query.filter_by(contract_id=c.id).order_by(Visit.scheduled_date.asc()).first()
            first_date_str = first_v.scheduled_date.strftime("%d-%b-%Y") if first_v else f"{start:%d-%b-%Y}"

            db.session.add(CustomerJourneyEvent(
                customer_id=c.customer_id, event_type="contract_activated",
                description=f"Handover complete — complimentary AMC {c.reference} active "
                            f"until {c.end_date:%d %b %Y} ({n} visits, 1st visit: {first_date_str})",
                ref_type="contract", ref_id=c.id, created_by_id=current_user.id if (current_user and current_user.is_authenticated) else None))
            db.session.commit()
            notify(c.customer_id, "Your AMC is active (complimentary first year)",
                   f"{c.reference} is active with {n} maintenance visits, valid free until "
                   f"{c.end_date:%d %b %Y}. Your first scheduled visit is on {first_date_str}.",
                   link=url_for("portal.contract", contract_id=c.id))
            flash(f"Complimentary AMC activated — valid until {c.end_date:%d %b %Y}, "
                  f"{n} visits scheduled.", "success_chime")
            return redirect(url_for("admin.contract", contract_id=c.id))

        elif action in ("paid_amc", "paid_amc_instant") and (c.project_type in ("existing", "handover") or getattr(c, "is_handover", False)):
            if not c.customer_id and c.applicant_phone:
                cust = User.query.filter_by(phone=c.applicant_phone, role="customer").first()
                if not cust:
                    cust = User(role="customer", name=c.applicant_name or "Customer",
                               phone=c.applicant_phone, email=c.applicant_email,
                               area=c.area, address=c.site_address)
                    db.session.add(cust)
                    db.session.flush()
                c.customer_id = cust.id
            plan_id = f.get("plan_id", type=int)
            plan = db.session.get(AMCPlan, plan_id) if plan_id else None
            rate = float(plan.price) if plan else 15000.0
            plan_name = plan.name if plan else "Standard Annual Maintenance Contract (Handover)"

            sq = ServiceQuotation(
                service_type="amc",
                customer_name=c.applicant_name,
                customer_phone=c.applicant_phone,
                customer_email=c.applicant_email,
                project_name=c.site_name or "Project Handover",
                customer_address=c.site_address,
                contract_id=c.id,
                customer_id=c.customer_id,
                gst_percent=18.0,
                valid_days=15,
                status="draft",
                created_by_id=current_user.id,
                notes="Annual Maintenance Contract following joint project handover inspection. Site taken as-is.",
            )
            sq.generate_number()
            sq.ensure_token()
            db.session.add(sq)
            db.session.flush()
            db.session.add(ServiceQuotationItem(
                quotation_id=sq.id,
                category="AMC",
                description=f"{plan_name} — Routine servicing & maintenance (4 visits/yr)",
                unit="Year",
                quantity=1.0,
                rate=rate,
                sort_order=1
            ))
            c.lead_stage = "needs_quote"
            c.free_amc = False
            if plan:
                c.plan_id = plan.id
            if c.customer_id:
                db.session.add(CustomerJourneyEvent(
                    customer_id=c.customer_id,
                    event_type="quote_requested",
                    description=f"Paid AMC quotation {sq.reference} generated for handover site.",
                    ref_type="service_quotation", ref_id=sq.id, created_by_id=current_user.id
                ))
            db.session.commit()
            flash(f"Paid AMC quotation {sq.reference} generated. Share with client via WhatsApp or review in editor.", "success")
            return redirect(url_for("sq.detail_quotation", sq_id=sq.id))

        flash("Choose an action.", "warning")
        return redirect(url_for("admin.lead_decide", lead_id=c.id))

    fshcr = (HealthCheckReport.query.filter_by(contract_id=c.id)
             .order_by(HealthCheckReport.created_at.desc()).first())
    defects = fshcr.get_detected_defects() if fshcr else []
    return render_template("admin/lead_decide.html", c=c, plans=plans, technicians=technicians,
                           fshcr=fshcr, defects=defects)


# --------------------------------------------------------------------------- #
# Rework queue — flagged list only (manager toggles by hand; no auto re-entry
# into the inspection flow, per explicit product decision).
# --------------------------------------------------------------------------- #
@admin_bp.route("/rework")
@login_required
@staff_required
def rework_list():
    items = ReworkItem.query.order_by(ReworkItem.status, ReworkItem.created_at.desc()).all()
    return render_template("admin/rework.html", items=items)


@admin_bp.route("/rework/<int:item_id>/toggle", methods=["POST"])
@login_required
@staff_required
def rework_toggle(item_id):
    item = db.session.get(ReworkItem, item_id) or abort(404)
    item.status = "done" if item.status == "open" else "open"
    item.resolved_at = datetime.utcnow() if item.status == "done" else None
    db.session.commit()
    flash(f"{item.reference} marked {item.status}.", "success")
    return redirect(url_for("admin.rework_list"))


@admin_bp.route("/contract/<int:contract_id>")
@login_required
@staff_required
def contract(contract_id):
    if current_user.is_technician and not (current_user.is_manager or current_user.is_admin):
        flash("Contracts access is reserved for operations and management.", "info")
        return redirect(url_for("admin.day_plan"))
    _ensure_tech_tables()
    c = db.session.get(Contract, contract_id) or abort(404)
    techs = User.query.filter(User.role.in_(["technician", "admin"])).all()
    attachments = FormAttachment.query.filter(
        FormAttachment.ref_type == "contract", FormAttachment.ref_id == contract_id,
        FormAttachment.attachment_type.in_(["photo", "video"])).all()
    return render_template("admin/contract.html", c=c, techs=techs,
                           attachments=attachments)


@admin_bp.route("/contract/<int:contract_id>/activate", methods=["POST"])
@login_required
@manager_required
def activate_contract(contract_id):
    _ensure_tech_tables()
    c = db.session.get(Contract, contract_id) or abort(404)
    f = request.form

    # ── Gate: a linked AMC quote must be accepted by the client first ──────
    if not c.can_activate:
        q = c.amc_quote
        flash(f"Cannot activate yet — the customer has not accepted quotation "
              f"{q.reference} (currently: {q.status_label}). Activation unlocks "
              f"once the client accepts the price.", "warning")
        return redirect(url_for("admin.contract", contract_id=c.id))

    # Ensure a customer account exists (linked by phone).
    if not c.customer_id and c.applicant_phone:
        user = User.query.filter_by(phone=c.applicant_phone, role="customer").first()
        if not user:
            user = User(role="customer", name=c.applicant_name or "Customer",
                        phone=c.applicant_phone, email=c.applicant_email,
                        area=c.area, address=c.site_address)
            db.session.add(user)
            db.session.flush()
        c.customer_id = user.id

    start = datetime.strptime(f.get("start_date"), "%Y-%m-%d").date() \
        if f.get("start_date") else date.today()
    n_visits = int(f.get("total_visits") or c.total_visits or 4)
    c.start_date = start
    c.end_date = start + timedelta(days=365)
    c.total_visits = n_visits
    # Price is authoritative from the accepted quote when one exists — the figure
    # was already agreed in the quotation and must not be re-edited here.
    locked = c.quote_locked_price
    c.price = locked if locked is not None else int(f.get("price") or c.price or 0)
    c.status = "active"

    # Generate evenly-spaced scheduled visits across the year.
    if not c.visits:
        interval = max(1, 365 // n_visits)
        for i in range(n_visits):
            db.session.add(Visit(contract_id=c.id, visit_number=i + 1,
                                 scheduled_date=start + timedelta(days=interval * i),
                                 status="scheduled"))
        db.session.flush()

    tech_ids = f.getlist("technician_ids", type=int)
    if not tech_ids and f.get("technician_id", type=int):
        tech_ids = [f.get("technician_id", type=int)]
    if tech_ids:
        _assign_contract_technicians(c, tech_ids, apply_to_visits=True)
    # Journey log + confirmation to client (quote reviewed → contract live).
    if c.customer_id:
        db.session.add(CustomerJourneyEvent(
            customer_id=c.customer_id, event_type="contract_activated",
            description=f"Contract {c.reference} activated with {n_visits} visits "
                        f"(₹{c.price:,.0f})",
            ref_type="contract", ref_id=c.id,
            created_by_id=current_user.id if (current_user and current_user.is_authenticated) else None))
    db.session.commit()
    first = c.next_visit
    notify(c.customer_id, "AMC activated — schedule confirmed",
           f"Your contract {c.reference} is active with {n_visits} visits."
           + (f" First visit: {first.scheduled_date:%d %b %Y}." if first and first.scheduled_date else ""),
           link=url_for("portal.contract", contract_id=c.id))
    flash(f"Contract {c.reference} activated with {n_visits} visits.", "success_chime")
    return redirect(url_for("admin.contract", contract_id=c.id))


@admin_bp.route("/contract/<int:contract_id>/assign-technicians", methods=["POST"])
@login_required
@manager_required
def assign_contract_technicians(contract_id):
    """Assign one or multiple technicians to an accepted/active AMC contract."""
    c = db.session.get(Contract, contract_id) or abort(404)
    tech_ids = request.form.getlist("technician_ids", type=int)
    apply_to_visits = request.form.get("apply_to_visits", "1") == "1"
    _assign_contract_technicians(c, tech_ids, apply_to_visits=apply_to_visits)
    db.session.commit()
    names = ", ".join(t.name for t in c.assigned_technicians)
    if names:
        flash(f"Assigned {names} to {c.reference}" + (" and upcoming visits." if apply_to_visits else "."), "success")
    else:
        flash(f"Cleared technician assignment on {c.reference}.", "info")
    return redirect(url_for("admin.contract", contract_id=c.id))


@admin_bp.route("/contract/<int:contract_id>/add-visit", methods=["POST"])
@login_required
@manager_required
def add_extra_visit(contract_id):
    _ensure_tech_tables()
    c = db.session.get(Contract, contract_id) or abort(404)
    f = request.form
    label = (f.get("custom_label") or "").strip()
    v_type = (f.get("visit_type") or "complimentary").strip()
    date_str = f.get("scheduled_date")
    sched_date = datetime.strptime(date_str, "%Y-%m-%d").date() if date_str else date.today()
    sched_time = (f.get("scheduled_time") or "").strip() or None
    tech_ids = f.getlist("technician_ids", type=int)
    if not tech_ids and f.get("technician_id", type=int):
        tech_ids = [f.get("technician_id", type=int)]
    notes = (f.get("notes") or "").strip() or None

    existing_nums = [v.visit_number for v in c.visits]
    next_num = (max(existing_nums) if existing_nums else 0) + 1

    if not label:
        if v_type == "complimentary":
            label = "Diwali Complimentary Visit"
        elif v_type == "emergency":
            label = f"Emergency Site Visit #{next_num}"
        else:
            label = f"Extra Visit #{next_num}"

    v = Visit(
        contract_id=c.id,
        visit_number=next_num,
        custom_label=label,
        visit_type=v_type,
        scheduled_date=sched_date,
        scheduled_time=sched_time,
        notes=notes,
        status="scheduled",
    )
    v.set_technicians(tech_ids)
    db.session.add(v)
    if c.total_visits and next_num > c.total_visits:
        c.total_visits = next_num

    db.session.add(CustomerJourneyEvent(
        customer_id=c.customer_id,
        event_type="visit_scheduled",
        description=f"Special visit scheduled: {label} on {sched_date.strftime('%d %b %Y')}",
        ref_type="visit", ref_id=v.id,
        created_by_id=current_user.id
    ))
    db.session.commit()

    if c.customer_id:
        notify(c.customer_id, f"Special Visit Scheduled: {label}",
               f"{label} has been scheduled for {sched_date.strftime('%d %b %Y')} at {c.site_name or c.reference}.",
               link=url_for("portal.contract", contract_id=c.id))
    if tech_id:
        notify(tech_id, f"Assigned to {label}",
               f"You have been assigned to {label} at {c.site_name or c.reference} on {sched_date.strftime('%d %b %Y')}.",
               link=url_for("admin.visit", visit_id=v.id))

    flash(f"{label} successfully scheduled.", "success")
    return redirect(url_for("admin.contract", contract_id=c.id))


@admin_bp.route("/contract/<int:contract_id>/payment", methods=["POST"])
@login_required
@manager_required
def contract_payment(contract_id):
    _ensure_tech_tables()
    c = db.session.get(Contract, contract_id) or abort(404)
    c.payment_status = request.form.get("payment_status", c.payment_status)
    c.payment_mode = request.form.get("payment_mode", c.payment_mode)
    if c.payment_status == "paid" and not c.payment_date:
        c.payment_date = date.today()
    if c.payment_status != "paid":
        c.payment_date = None
    db.session.commit()
    if c.payment_status == "paid" and c.customer_id:
        db.session.add(CustomerJourneyEvent(
            customer_id=c.customer_id, event_type="payment_received",
            description=f"Contract {c.reference} fee received (₹{c.price:,.0f})",
            ref_type="contract", ref_id=c.id, created_by_id=current_user.id if (current_user and current_user.is_authenticated) else None))
        db.session.commit()
    flash("Payment status updated.", "success")
    return redirect(request.referrer or url_for("admin.contract", contract_id=c.id))


# --------------------------------------------------------------------------- #
# Visits
# --------------------------------------------------------------------------- #
@admin_bp.route("/visit/<int:visit_id>", methods=["GET", "POST"])
@login_required
@staff_required
def visit(visit_id):
    _ensure_tech_tables()
    v = db.session.get(Visit, visit_id) or abort(404)
    techs = User.query.filter(User.role.in_(["technician", "admin"])).all()
    if request.method == "POST":
        f = request.form
        v.status = f.get("status", v.status)
        v.work_done = f.get("work_done")
        v.notes = f.get("notes")
        tech_ids = f.getlist("technician_ids", type=int)
        if not tech_ids and f.get("technician_id", type=int):
            tech_ids = [f.get("technician_id", type=int)]
        if "technician_ids" in f or "technician_id" in f or f.get("technicians_submitted") == "1":
            v.set_technicians(tech_ids)
        if f.get("scheduled_date"):
            new_date = datetime.strptime(f.get("scheduled_date"), "%Y-%m-%d").date()
            _apply_reschedule(v, new_date)
        if "scheduled_time" in f:
            v.scheduled_time = f.get("scheduled_time") or None
        if v.status == "completed" and not v.completed_date:
            v.completed_date = date.today()
        # Completed ahead of its originally scheduled date (client asked to move
        # it up, technician was free early, etc.) — there's no more "locked
        # until the date arrives" restriction, so instead we treat this as an
        # implicit reschedule: snap the scheduled date to today and notify the
        # client via the same path as an explicit reschedule.
        if v.status == "completed" and v.scheduled_date and v.scheduled_date > date.today():
            _apply_reschedule(v, date.today())
        # Report upload — either the regular file picker or the #10a one-tap
        # camera scan (report_scan); prefer whichever one actually has a file.
        report = request.files.get("report")
        if not (report and report.filename):
            report = request.files.get("report_scan")
        path = save_upload(report, f"reports/contract{v.contract_id}", {"pdf", "png", "jpg", "jpeg"})
        if path:
            v.service_report_path = path
        # Photo & video uploads (multiple, each with its own note)
        for p, note in _save_media_uploads(f"visits/visit{v.id}"):
            db.session.add(VisitPhoto(visit_id=v.id, file_path=p, caption=note))
        # ── Wave 2: save checklist items ──────────────────────────────────
        items_raw = f.get("checklist_items_json", "")
        if items_raw:
            import json as _json
            try:
                checklist_data = _json.loads(items_raw)
                # Delete existing, replace with submitted
                VisitChecklistItem.query.filter_by(visit_id=v.id).delete()
                for idx, it in enumerate(checklist_data):
                    if it.get("item", "").strip():
                        db.session.add(VisitChecklistItem(
                            visit_id=v.id,
                            item=it["item"].strip(),
                            status=it.get("status", "ok"),
                            note=it.get("note", "").strip() or None,
                            sort_order=idx,
                        ))
            except (ValueError, TypeError):
                pass
        db.session.commit()
        if v.status == "completed":
            notify(v.contract.customer_id,
                   f"Congratulations — your {v.label} is done!",
                   f"Your service report for {v.contract.reference} is ready. "
                   f"Please review, download it, and rate the service.",
                   link=url_for("portal.visit", visit_id=v.id) + "?chime=1")
            # Issue AMC Fire Safety Certificate after the 4th completed visit
            _maybe_issue_certificate(v)
            # Trigger post-visit feedback email
            _trigger_feedback(v)
            db.session.commit()
        flash("Visit updated.", "success")
        return redirect(url_for("admin.visit", visit_id=v.id))
    inventory = InventoryItem.query.filter_by(active=True)\
        .order_by(InventoryItem.category, InventoryItem.name).all()
    health_reports = HealthCheckReport.query.filter(
        or_(HealthCheckReport.visit_id == v.id,
            HealthCheckReport.contract_id == v.contract_id))\
        .order_by(HealthCheckReport.created_at.desc()).all()
    is_future = (v.scheduled_date > date.today()) if v.scheduled_date else False

    # Generate instant WhatsApp share URL for client
    import urllib.parse
    client_phone = (v.contract.applicant_phone or (v.contract.customer.phone if v.contract.customer else "") or "").strip()
    digits_phone = "".join(ch for ch in client_phone if ch.isdigit())
    if digits_phone and not digits_phone.startswith("91") and len(digits_phone) == 10:
        digits_phone = "91" + digits_phone
    try:
        report_link = url_for("portal.visit", visit_id=v.id, _external=True)
    except Exception:
        report_link = f"/portal/visit/{v.id}"
    whatsapp_msg = (
        f"Hello {v.contract.applicant_name or 'Valued Client'}, your service visit report for "
        f"{v.label} ({v.contract.reference}) is ready. Please view and approve it here: {report_link}"
    )
    whatsapp_share_url = f"https://api.whatsapp.com/send?phone={digits_phone}&text={urllib.parse.quote(whatsapp_msg)}" if digits_phone else None

    return render_template("admin/visit.html", v=v, techs=techs,
                           checklist_defaults=VisitChecklistItem.STANDARD_ITEMS,
                           inventory=inventory, health_reports=health_reports,
                           is_future=is_future, whatsapp_share_url=whatsapp_share_url)


@admin_bp.route("/visit/<int:visit_id>/share-report", methods=["POST"])
@login_required
@staff_required
def visit_share_report(visit_id):
    """Instantly send visit report link to client via in-app notification & feedback email."""
    v = db.session.get(Visit, visit_id) or abort(404)
    c = v.contract
    if c and c.customer_id:
        notify(c.customer_id, f"Service report ready — {v.label}",
               f"Your service report for {c.reference} is ready. "
               f"Please review, acknowledge and rate our technician.",
               link=url_for("portal.visit", visit_id=v.id))
        _trigger_feedback(v)
        flash("Service report and rating link sent to client.", "success")
    else:
        flash("No linked customer account to notify.", "warning")
    return redirect(url_for("admin.visit", visit_id=v.id))


# --------------------------------------------------------------------------- #
# Visit-linked material quotation (technician raises from inventory on-site)
# --------------------------------------------------------------------------- #
@admin_bp.route("/visit/<int:visit_id>/quotation", methods=["POST"])
@login_required
@staff_required
def visit_quotation(visit_id):
    """Technician raises a material quotation linked to this visit, picking from
    the inventory list, and it is instantly shared in-app with the client."""
    v = db.session.get(Visit, visit_id) or abort(404)
    f = request.form
    q = Quotation(contract_id=v.contract_id, visit_id=v.id,
                  notes=f.get("notes"), status="pending")
    db.session.add(q)
    db.session.flush()
    descs  = f.getlist("item_desc")
    qtys   = f.getlist("item_qty")
    prices = f.getlist("item_price")
    for d, qty, pr in zip(descs, qtys, prices):
        if d.strip():
            db.session.add(QuotationItem(
                quotation_id=q.id, description=d.strip(),
                quantity=int(qty or 1), unit_price=int(pr or 0)))
    if not q.items:
        db.session.rollback()
        flash("Add at least one item to raise a quotation.", "warning")
        return redirect(url_for("admin.visit", visit_id=v.id))
    db.session.commit()
    if v.contract.customer_id:
        notify(v.contract.customer_id, "New material quotation for approval",
               f"During {v.label} we recommend replacements totalling "
               f"₹{q.total:,.0f}. Please review and approve or decline.",
               link=url_for("portal.quotation", quote_id=q.id))
    flash(f"Quotation {q.reference} (₹{q.total:,.0f}) raised and shared with the client.",
          "success")
    return redirect(url_for("admin.visit", visit_id=v.id))


@admin_bp.route("/quotation/<int:quote_id>/payment", methods=["POST"])
@login_required
@manager_required
def quotation_payment(quote_id):
    """Technician/ops update the payment status of a visit-linked quote."""
    q = db.session.get(Quotation, quote_id) or abort(404)
    q.payment_status = request.form.get("payment_status", q.payment_status)
    q.payment_mode = request.form.get("payment_mode", q.payment_mode)
    if q.payment_status == "paid" and not q.payment_date:
        q.payment_date = date.today()
    if q.payment_status != "paid":
        q.payment_date = None
    db.session.commit()
    if q.payment_status == "paid" and q.contract and q.contract.customer_id:
        db.session.add(CustomerJourneyEvent(
            customer_id=q.contract.customer_id, event_type="payment_received",
            description=f"Payment received for quotation {q.reference} (₹{q.total:,.0f})",
            ref_type="contract", ref_id=q.contract_id,
            created_by_id=current_user.id if (current_user and current_user.is_authenticated) else None))
        db.session.commit()
    flash(f"Quotation {q.reference} payment marked {q.payment_status}.", "success")
    return redirect(request.referrer or url_for("admin.visit", visit_id=q.visit_id))


# --------------------------------------------------------------------------- #
# #10b — Material quotation edit (item + description). Distinct from
# quotation_resend's "revise" flag, which is specifically for a quote the client
# has already rejected and re-opened; this is a general-purpose edit available
# any time a quote is still pending, e.g. to fix a typo or add a missed item
# before the client acts on it.
# --------------------------------------------------------------------------- #
@admin_bp.route("/quotation/<int:quote_id>/edit", methods=["GET", "POST"])
@login_required
@manager_required
def quotation_edit(quote_id):
    q = db.session.get(Quotation, quote_id) or abort(404)
    if request.method == "POST":
        f = request.form
        descs  = f.getlist("item_desc")
        qtys   = f.getlist("item_qty")
        prices = f.getlist("item_price")
        for item in list(q.items):
            db.session.delete(item)
        db.session.flush()
        for d, qty, pr in zip(descs, qtys, prices):
            if d.strip():
                db.session.add(QuotationItem(
                    quotation_id=q.id, description=d.strip(),
                    quantity=int(qty or 1), unit_price=int(pr or 0)))
        q.notes = f.get("notes", q.notes)
        if not q.items:
            db.session.rollback()
            flash("A quotation needs at least one item.", "warning")
            return redirect(url_for("admin.quotation_edit", quote_id=q.id))
        db.session.commit()
        if q.contract and q.contract.customer_id:
            notify(q.contract.customer_id, f"Quotation {q.reference} updated",
                   f"We've updated {q.reference} — now totalling ₹{q.total:,.0f}. "
                   f"Please review.",
                   link=url_for("portal.quotation", quote_id=q.id))
        flash(f"Quotation {q.reference} updated.", "success")
        return redirect(url_for("admin.visit", visit_id=q.visit_id))

    inventory = InventoryItem.query.filter_by(active=True)\
        .order_by(InventoryItem.category, InventoryItem.name).all()
    return render_template("admin/quotation_edit.html", q=q, inventory=inventory)


@admin_bp.route("/quotation/<int:quote_id>/delete", methods=["POST"])
@login_required
@manager_required
def quotation_delete(quote_id):
    """Delete a visit-linked material quotation — only while it's still
    pending and unpaid. Approved/paid quotes must stay as a record."""
    q = db.session.get(Quotation, quote_id) or abort(404)
    visit_id = q.visit_id
    contract_id = q.contract_id
    if q.is_paid or q.status == "approved":
        flash(f"Quotation {q.reference} has been approved/paid and cannot be deleted.", "danger")
        return redirect(url_for("admin.visit", visit_id=visit_id) if visit_id else url_for("admin.contract", contract_id=contract_id))
    ref = q.reference
    for item in list(q.items):
        db.session.delete(item)
    db.session.delete(q)
    db.session.commit()
    flash(f"Quotation {ref} deleted.", "success")
    return redirect(url_for("admin.visit", visit_id=visit_id) if visit_id else url_for("admin.contract", contract_id=contract_id))


@admin_bp.route("/quotation/<int:quote_id>/resend", methods=["POST"])
@login_required
@manager_required
def quotation_resend(quote_id):
    """Re-send a visit-linked material quotation to the client.

    Used after the client re-opens a previously rejected quote (status → pending +
    negotiation_note set). Staff either re-sends the original or adjusts items via
    the visit page form first, then calls this to notify the client.
    The action reads a `revise` flag: if present, item quantities/prices posted in
    the form are applied before re-notifying.
    """
    q = db.session.get(Quotation, quote_id) or abort(404)
    revise = request.form.get("revise") == "1"
    if revise:
        # Update line-item prices & quantities if the staff revised them
        descs   = request.form.getlist("item_desc")
        qtys    = request.form.getlist("item_qty")
        prices  = request.form.getlist("item_price")
        # Delete existing items and replace
        for item in q.items:
            db.session.delete(item)
        db.session.flush()
        for d, qty, pr in zip(descs, qtys, prices):
            if d.strip():
                db.session.add(QuotationItem(
                    quotation_id=q.id,
                    description=d.strip(),
                    quantity=int(qty or 1),
                    unit_price=int(pr or 0)))
    # Clear negotiation note + re-send
    q.negotiation_note = None
    q.status = "pending"
    db.session.commit()
    if q.contract and q.contract.customer_id:
        action = "revised quotation" if revise else "quotation"
        notify(q.contract.customer_id,
               f"{'Revised' if revise else 'Updated'} material quotation {q.reference}",
               f"We've {'revised' if revise else 'reviewed your request on'} quotation "
               f"{q.reference} totalling ₹{q.total:,.0f}. Please review and approve or decline.",
               link=url_for("portal.quotation", quote_id=q.id))
    flash(f"Quotation {q.reference} {'revised and ' if revise else ''}re-sent to the client.", "success")
    return redirect(url_for("admin.visit", visit_id=q.visit_id))


@admin_bp.route("/visit/<int:visit_id>/reschedule", methods=["POST"])
@login_required
@manager_required
def reschedule_visit(visit_id):
    """Quick date / technician note update from the contract page."""
    v = db.session.get(Visit, visit_id) or abort(404)
    ds = request.form.get("scheduled_date")
    changed = False
    if ds:
        new_date = datetime.strptime(ds, "%Y-%m-%d").date()
        if new_date < date.today():
            flash("Please select today or a future date to reschedule.", "warning")
            return redirect(url_for("admin.contract", contract_id=v.contract_id))
        if _apply_reschedule(v, new_date):
            changed = True
            flash(f"{v.label} rescheduled to {new_date:%d %b %Y}. Client notified.", "success")
    if "scheduled_time" in request.form:
        new_time = (request.form.get("scheduled_time") or "").strip() or None
        if new_time != v.scheduled_time:
            v.scheduled_time = new_time
            changed = True
            flash(f"Timing updated for {v.label}.", "success")
    if "technician_note" in request.form:
        new_note = (request.form.get("technician_note") or "").strip() or None
        if new_note != v.technician_note:
            v.technician_note = new_note
            changed = True
            flash(f"Note to technician updated for {v.label}.", "success")
    if changed:
        db.session.commit()
    else:
        flash("No changes saved.", "info")
    return redirect(request.referrer or url_for("admin.contract", contract_id=v.contract_id))


# --------------------------------------------------------------------------- #
# Equipment & refills
# --------------------------------------------------------------------------- #
@admin_bp.route("/contract/<int:contract_id>/equipment/add", methods=["POST"])
@login_required
@manager_required
def add_equipment(contract_id):
    _ensure_tech_tables()
    c = db.session.get(Contract, contract_id) or abort(404)
    f = request.form
    e = Equipment(
        contract_id=c.id, name=f.get("name"), equip_type=f.get("equip_type"),
        location=f.get("location"), serial_no=f.get("serial_no"),
        refill_interval_months=int(f.get("refill_interval_months") or 12),
    )
    if f.get("install_date"):
        e.install_date = datetime.strptime(f.get("install_date"), "%Y-%m-%d").date()
    if f.get("last_refill_date"):
        e.last_refill_date = datetime.strptime(f.get("last_refill_date"), "%Y-%m-%d").date()
    e.recompute_next_refill()
    db.session.add(e)
    db.session.commit()
    flash("Equipment added.", "success")
    return redirect(url_for("admin.contract", contract_id=c.id))


@admin_bp.route("/equipment/<int:equip_id>/refill", methods=["POST"])
@login_required
@manager_required
def add_refill(equip_id):
    e = db.session.get(Equipment, equip_id) or abort(404)
    f = request.form
    rdate = datetime.strptime(f.get("refill_date"), "%Y-%m-%d").date() \
        if f.get("refill_date") else date.today()
    db.session.add(RefillRecord(equipment_id=e.id, refill_date=rdate,
                                performed_by=f.get("performed_by") or current_user.name,
                                notes=f.get("notes")))
    e.last_refill_date = rdate
    e.recompute_next_refill()
    db.session.commit()
    notify(e.contract.customer_id, "Equipment refilled",
           f"{e.name} was refilled on {rdate.strftime('%d %b %Y')}. "
           f"Next due {e.next_refill_date.strftime('%d %b %Y') if e.next_refill_date else 'TBD'}.",
           link=url_for("portal.contract", contract_id=e.contract_id))
    flash("Refill recorded and next-due date updated.", "success")
    return redirect(url_for("admin.contract", contract_id=e.contract_id))


# --------------------------------------------------------------------------- #
# Quotations
# --------------------------------------------------------------------------- #
@admin_bp.route("/contract/<int:contract_id>/quotation/new", methods=["GET", "POST"])
@login_required
@manager_required
def new_quotation(contract_id):
    _ensure_tech_tables()
    c = db.session.get(Contract, contract_id) or abort(404)
    if request.method == "POST":
        f = request.form
        q = Quotation(contract_id=c.id, notes=f.get("notes"), status="pending")
        if f.get("visit_id"):
            q.visit_id = int(f.get("visit_id"))
        db.session.add(q)
        db.session.flush()
        descs = request.form.getlist("item_desc")
        qtys = request.form.getlist("item_qty")
        prices = request.form.getlist("item_price")
        for d, qty, pr in zip(descs, qtys, prices):
            if d.strip():
                db.session.add(QuotationItem(
                    quotation_id=q.id, description=d.strip(),
                    quantity=int(qty or 1), unit_price=int(pr or 0)))
        db.session.commit()
        notify(c.customer_id, "New quotation for approval",
               f"Quotation {q.reference} (₹{q.total:,.0f}) is ready for your review.",
               link=url_for("portal.quotation", quote_id=q.id))
        flash(f"Quotation {q.reference} created and sent to the customer.", "success")
        return redirect(url_for("admin.contract", contract_id=c.id))
    return render_template("admin/new_quotation.html", c=c)


# --------------------------------------------------------------------------- #
# Wave 6 — Fire System Health Checkup Report (FSHCR)
# --------------------------------------------------------------------------- #
def _collect_health_payload(f):
    """Build the JSON answer payload from a submitted health-report form."""
    import json as _json
    payload = {}
    for _title, qs in HealthCheckReport.SECTIONS:
        for key, _label in qs:
            payload[key] = f.get(key, "")
    for key, _label, has_count in HealthCheckReport.HYDRANT_ITEMS:
        payload[key] = f.get(key, "")
        if has_count:
            payload[key + "_nos"] = f.get(key + "_nos", "")
    for key, _label in HealthCheckReport.PARTICULARS:
        payload[key] = f.get(key, "")
    for key, _label in HealthCheckReport.EXTRAS:
        payload[key] = f.get(key, "")
    payload["ex_other"] = f.get("ex_other", "")
    payload["remarks"] = f.get("remarks", "")
    payload["recommended_service"] = f.get("recommended_service", "").strip()
    payload["recommended_service_notes"] = f.get("recommended_service_notes", "").strip()
    # Floor-wise table — JSON string built client-side
    floors_raw = f.get("floors_json", "")
    try:
        payload["floors"] = _json.loads(floors_raw) if floors_raw else []
    except (ValueError, TypeError):
        payload["floors"] = []
    return payload


@admin_bp.route("/health-reports")
@login_required
@staff_required
def health_reports():
    reports = HealthCheckReport.query.order_by(
        HealthCheckReport.created_at.desc()).all()
    return render_template("admin/health_reports.html", reports=reports)


@admin_bp.route("/health-report/new", methods=["GET", "POST"])
@admin_bp.route("/health-report/<int:report_id>", methods=["GET", "POST"])
@login_required
@staff_required
def health_report(report_id=None):
    r = db.session.get(HealthCheckReport, report_id) if report_id else None
    if report_id and not r:
        abort(404)
    if request.method == "POST":
        f = request.form
        if r is None:
            r = HealthCheckReport(created_by_id=current_user.id)
            db.session.add(r)
        r.contract_id = f.get("contract_id", type=int) or request.args.get("contract_id", type=int)
        r.visit_id = f.get("visit_id", type=int)
        # Flush now so r.contract (accessed below, and further down for the lead
        # branch) resolves immediately — SQLAlchemy's relationship lazy-loader
        # silently returns None for a pending/unflushed object's FK, even once
        # correctly typed, until a flush or commit has happened.
        db.session.flush()
        r.property_name = f.get("property_name", "").strip()
        r.property_address = f.get("property_address", "").strip()
        r.property_contact = f.get("property_contact", "").strip()
        r.inspector_name = f.get("inspector_name", "").strip() or current_user.name
        r.inspector_contact = f.get("inspector_contact", "").strip()
        if f.get("report_date"):
            r.report_date = datetime.strptime(f.get("report_date"), "%Y-%m-%d").date()
        r.status = f.get("status", "draft")
        answers_payload = _collect_health_payload(f)
        r.set_answers(answers_payload)
        calc_score, calc_outcome, detected_defects = HealthCheckReport.compute_score(answers_payload)
        score_raw = f.get("score", "").strip()
        r.score = int(score_raw) if score_raw.isdigit() else calc_score
        r.outcome = f.get("outcome") or calc_outcome
        # Handover-only: joint sign-off by the engineer + maintenance technician
        if r.contract and (r.contract.project_type in ("existing", "handover") or getattr(r.contract, "is_handover", False)):
            eng = (f.get("handover_engineer") or "").strip()
            tech_name = (f.get("handover_technician") or "").strip()
            if eng:
                r.contract.handover_engineer = eng
            if tech_name:
                r.contract.handover_technician = tech_name
            if r.contract.handover_engineer and r.contract.handover_technician and not r.contract.handover_signed_at:
                r.contract.handover_signed_at = datetime.utcnow()
        # Optional scanned-copy upload (fallback when the app form isn't used)
        scan = request.files.get("scan")
        path = save_upload(scan, "health_reports", {"pdf", "png", "jpg", "jpeg"})
        if path:
            r.scan_path = path
            if r.contract and (r.contract.project_type in ("existing", "handover") or getattr(r.contract, "is_handover", False)):
                r.contract.handover_doc_path = path
        db.session.flush()
        for p, note in _save_media_uploads(f"health_reports/report{r.id}"):
            ext = p.rsplit(".", 1)[-1].lower() if "." in p else ""
            atype = "video" if ext in ("mp4", "mov", "webm", "m4v", "avi") else "photo"
            if r.visit_id:
                db.session.add(VisitPhoto(visit_id=r.visit_id, file_path=p, caption=note))
            if r.contract_id:
                db.session.add(FormAttachment(ref_type="contract", ref_id=r.contract_id, file_path=p, attachment_type=atype))
            else:
                db.session.add(FormAttachment(ref_type="health_report", ref_id=r.id, file_path=p, attachment_type=atype))
        db.session.commit()

        # ── Lead branch: only when this report belongs to an open lead ──────
        lead = r.contract if (r.contract and r.contract.lead_stage) else None
        if lead and r.status == "completed" and r.outcome:
            lead.handover_report_id = r.id
            if r.outcome == "needs_rework" and (lead.project_type in ("existing", "handover") or getattr(lead, "is_handover", False)):
                db.session.add(ReworkItem(
                    contract_id=lead.id, health_check_report_id=r.id,
                    description=(f.get("rework_notes") or "").strip()
                                or "Rework required before AMC can start (see FSHCR).",
                    created_by_id=current_user.id if (current_user and current_user.is_authenticated) else None))
                lead.lead_stage = "rework"
                db.session.commit()
                flash(f"Report saved. {lead.reference} flagged for rework — tracked in the "
                      f"Rework list.", "warning")
                return redirect(url_for("admin.lead_detail", lead_id=lead.id))
            else:
                lead.lead_stage = "inspection_done"
                db.session.commit()
                flash(f"Report saved (score {r.score if r.score is not None else '—'}, "
                      f"outcome: {r.outcome}). Decide what happens next.", "success")
                return redirect(url_for("admin.lead_decide", lead_id=lead.id))

        # Notify the client when finalised and linked to their contract (normal,
        # non-lead FSHCR use — unchanged behaviour).
        if r.status == "completed" and r.contract_id and r.contract and r.contract.customer_id:
            notify(r.contract.customer_id, "Fire Health Check report ready",
                   f"Your fire system health checkup report {r.reference} is available to view and download.",
                   link=url_for("portal.contract", contract_id=r.contract_id))
        flash(f"Health checkup report {r.reference} saved.", "success")
        return redirect(url_for("admin.health_report", report_id=r.id))

    cid = request.args.get("contract_id", type=int)
    vid = request.args.get("visit_id", type=int)
    contract = db.session.get(Contract, cid) if cid else None
    visit = db.session.get(Visit, vid) if vid else None
    if visit and not contract:
        contract = visit.contract
    if not contract and r and r.contract_id:
        contract = r.contract
    contracts = Contract.query.order_by(Contract.id.desc()).all()
    # #2/#3 rebuild — when opened for an open lead, show the outcome/score panel
    # and (for handover leads) the joint sign-off fields.
    is_lead = bool(contract and contract.lead_stage)
    whatsapp_share = health_report_whatsapp_url(r) if r else ""
    defects = r.get_detected_defects() if r else []
    return render_template("admin/health_report_form.html", r=r, model=HealthCheckReport,
                           contract=contract, visit=visit, contracts=contracts,
                           is_lead=is_lead, whatsapp_share=whatsapp_share, defects=defects)



def health_report_whatsapp_url(r):
    c = r.contract
    client_name = (c.applicant_name or (c.customer.name if c and c.customer else "Valued Client")) if c else (r.property_contact or "Valued Client")
    phone = (c.applicant_phone or (c.customer.phone if c and c.customer else "")) if c else r.property_contact
    score_str = f"{r.score}/100" if r.score is not None else "Completed"
    
    if r.outcome == "ok":
        outcome_str = "OK (Everything Satisfactory)"
        next_step = "Your fire safety systems are in good working condition. No immediate repairs required. We have scheduled a periodic follow-up check in 4–6 months."
    elif r.outcome == "needs_rework":
        outcome_str = "Needs Rework (Site Defect)"
        next_step = "Certain installation items need rework by the site engineering contractor before AMC maintenance can commence."
    else:
        outcome_str = "Issues Found (Action Required)"
        next_step = "Certain fire protection components require servicing or repair. Our technical manager is preparing an itemized quotation for you today."

    download_link = public_url("public.public_health_report", report_id=r.id, token=r.generate_token())
    msg = (
        f"Hello {client_name},\n\n"
        f"Your *Fire System Health Checkup Report* for *{r.property_name or 'your property'}* has been completed by Inspector {r.inspector_name or 'Northern Star'}.\n\n"
        f"📊 *Fire Safety Score:* {score_str}\n"
        f"🔍 *Inspection Result:* {outcome_str}\n\n"
        f"📋 *Next Step of Action:*\n{next_step}\n\n"
        f"📄 *View & Download Official Inspection Report (PDF):*\n{download_link}\n\n"
        f"Northern Star Engineering\n"
        f"Enlightening Safety"
    )
    return whatsapp_url(phone, msg)


@admin_bp.route("/health-report/<int:report_id>/whatsapp")
@login_required
@staff_required
def health_report_whatsapp(report_id):
    r = db.session.get(HealthCheckReport, report_id) or abort(404)
    return redirect(health_report_whatsapp_url(r))


@admin_bp.route("/health-report/<int:report_id>/email")
@login_required
@staff_required
def health_report_email(report_id):
    from ..email_service import send_health_report_email
    from ..pdf_generator import generate_health_report_pdf
    r = db.session.get(HealthCheckReport, report_id) or abort(404)
    pdf = generate_health_report_pdf(r)
    if not pdf:
        flash("Could not generate report PDF.", "error")
        return redirect(url_for("admin.health_report", report_id=r.id))
    ok = send_health_report_email(r, pdf_bytes=pdf)
    if ok:
        flash(f"Inspection report {r.reference} emailed to client.", "success")
    else:
        flash("Could not send email (please check client email address).", "warning")
    return redirect(url_for("admin.health_report", report_id=r.id))


@admin_bp.route("/health-report/<int:report_id>/pdf")
@login_required
@staff_required
def health_report_pdf(report_id):
    from ..pdf_generator import generate_health_report_pdf
    import io as _io
    from flask import send_file
    r = db.session.get(HealthCheckReport, report_id) or abort(404)
    pdf = generate_health_report_pdf(r)
    if not pdf:
        abort(500)
    return send_file(_io.BytesIO(pdf), mimetype="application/pdf",
                     as_attachment=True, download_name=f"{r.reference}.pdf")


# --------------------------------------------------------------------------- #
# Site System Checking List (floor-by-floor survey → feeds quotations)
# --------------------------------------------------------------------------- #
@admin_bp.route("/surveys")
@login_required
@staff_required
def surveys():
    items = SystemCheckList.query.order_by(SystemCheckList.created_at.desc()).all()
    return render_template("admin/surveys.html", surveys=items)


@admin_bp.route("/survey/new", methods=["GET", "POST"])
@admin_bp.route("/survey/<int:survey_id>", methods=["GET", "POST"])
@login_required
@staff_required
def survey(survey_id=None):
    import json
    s = db.session.get(SystemCheckList, survey_id) if survey_id else None
    if survey_id and not s:
        abort(404)
    if request.method == "POST":
        f = request.form
        if s is None:
            s = SystemCheckList(surveyed_by_id=current_user.id)
            db.session.add(s)
        s.site_name    = f.get("site_name", "").strip()
        s.site_address = f.get("site_address", "").strip()
        s.client_name  = f.get("client_name", "").strip()
        s.client_phone = f.get("client_phone", "").strip()
        s.client_email = f.get("client_email", "").strip()
        s.contract_id  = f.get("contract_id") or None
        if f.get("survey_date"):
            s.survey_date = datetime.strptime(f.get("survey_date"), "%Y-%m-%d").date()
        s.general_remarks = f.get("general_remarks", "").strip()
        s.status = f.get("status", "draft")
        try:
            payload = json.loads(f.get("data_json") or "{}")
        except (ValueError, TypeError):
            payload = {}
        s.set_data(payload)
        db.session.commit()
        flash(f"Site checking list {s.reference} saved.", "success")
        return redirect(url_for("admin.survey", survey_id=s.id))

    cid = request.args.get("contract_id", type=int)
    contract = db.session.get(Contract, cid) if cid else None
    contracts = Contract.query.order_by(Contract.id.desc()).all()
    return render_template("admin/survey_form.html", s=s, model=SystemCheckList,
                           contract=contract, contracts=contracts)


@admin_bp.route("/survey/<int:survey_id>/quote")
@login_required
@staff_required
def survey_to_quote(survey_id):
    """Open the new-quotation form pre-filled with the survey's client details.

    No items are auto-created — the engineer manually adds line items and rates.
    This avoids errors from auto-population and keeps the engineer in control.
    """
    s = db.session.get(SystemCheckList, survey_id) or abort(404)
    # Pass client details as query params so sq.new_quotation can pre-fill the form
    return redirect(url_for("sq.new_quotation",
                            from_survey=s.id,
                            prefill_name=s.client_name or "",
                            prefill_phone=s.client_phone or "",
                            prefill_email=s.client_email or "",
                            prefill_project=s.site_name or "",
                            prefill_address=s.site_address or ""))


# --------------------------------------------------------------------------- #
# Service requests (emergency / NOC)
# --------------------------------------------------------------------------- #
@admin_bp.route("/requests")
@login_required
@staff_required
def requests_list():
    rtype = request.args.get("type")
    items = []
    if rtype != "repair":
        q = ServiceRequest.query
        if rtype:
            q = q.filter_by(request_type=rtype)
        items = q.order_by(ServiceRequest.created_at.desc()).all()

    repair_enquiries = []
    if rtype in (None, "", "repair"):
        eq = Enquiry.query.filter(
            or_(
                Enquiry.service_requirement.ilike("%repair%"),
                Enquiry.service_requirement.ilike("%fix%"),
                Enquiry.subject.ilike("%repair%"),
                Enquiry.subject.ilike("%fix%"),
            )
        )
        is_pure_tech = current_user.is_technician and not (current_user.is_manager or current_user.is_admin)
        if is_pure_tech:
            eq = eq.filter(Enquiry.assigned_to_id == current_user.id)
        repair_enquiries = eq.order_by(Enquiry.created_at.desc()).all()

    return render_template(
        "admin/requests.html",
        requests=items,
        repair_enquiries=repair_enquiries,
        rtype=rtype,
    )


@admin_bp.route("/request/<int:req_id>", methods=["GET", "POST"])
@login_required
@staff_required
def service_request(req_id):
    sr = db.session.get(ServiceRequest, req_id) or abort(404)
    techs = User.query.filter(User.role.in_(["technician", "admin"])).all()
    if request.method == "POST":
        f = request.form
        # Wave 11 — stamp first staff response for SLA tracking
        if not sr.first_response_at and (f.get("status") not in (None, "new")
                                         or f.get("assigned_technician_id")
                                         or f.get("team_eta")):
            sr.first_response_at = datetime.utcnow()
        sr.status = f.get("status", sr.status)
        sr.team_eta = f.get("team_eta")
        sr.amount = int(f.get("amount") or 0)
        sr.payment_mode = f.get("payment_mode", sr.payment_mode)
        sr.payment_status = f.get("payment_status", sr.payment_status)
        if f.get("assigned_technician_id"):
            sr.assigned_technician_id = int(f.get("assigned_technician_id"))
        if f.get("scheduled_date"):
            sr.scheduled_date = datetime.strptime(f.get("scheduled_date"), "%Y-%m-%dT%H:%M")
        db.session.commit()
        if sr.customer_id:
            notify(sr.customer_id, f"{sr.reference} update",
                   f"Status: {sr.status}. ETA: {sr.team_eta or 'TBD'}.",
                   link=url_for("portal.requests_list"))
        flash("Service request updated.", "success")
        return redirect(url_for("admin.service_request", req_id=sr.id))
    attachments = FormAttachment.query.filter_by(
        ref_type="service_request", ref_id=req_id).all()
    return render_template("admin/request.html", sr=sr, techs=techs,
                           attachments=attachments)


# --------------------------------------------------------------------------- #
# Extinguisher refill orders
# --------------------------------------------------------------------------- #
@admin_bp.route("/refills")
@login_required
@staff_required
def refills_list():
    items = RefillOrder.query.order_by(RefillOrder.created_at.desc()).all()
    return render_template("admin/refills.html", orders=items)


@admin_bp.route("/refill/<int:order_id>", methods=["GET", "POST"])
@login_required
@staff_required
def refill_order(order_id):
    o = db.session.get(RefillOrder, order_id) or abort(404)
    techs = User.query.filter(User.role.in_(["technician", "admin"])).all()
    if request.method == "POST":
        f = request.form
        o.status = f.get("status", o.status)
        o.team_eta = f.get("team_eta")
        o.amount = int(f.get("amount") or 0)
        o.payment_mode = f.get("payment_mode", o.payment_mode)
        o.payment_status = f.get("payment_status", o.payment_status)
        prev_tech_id = o.assigned_technician_id
        o.assigned_technician_id = f.get("assigned_technician_id", type=int) or None
        if f.get("scheduled_date"):
            o.scheduled_date = datetime.strptime(f.get("scheduled_date"), "%Y-%m-%dT%H:%M")
        db.session.commit()
        if o.customer_id:
            notify(o.customer_id, f"{o.reference} update",
                   f"Status: {o.status}. ETA: {o.team_eta or 'TBD'}.",
                   link=url_for("portal.requests_list"))
        if o.assigned_technician_id and o.assigned_technician_id != prev_tech_id:
            notify(o.assigned_technician_id, "Refill pickup assigned to you",
                   f"{o.reference} · {o.summary} — {o.area or o.address or 'site TBD'}.",
                   link=url_for("admin.refill_order", order_id=o.id))
        flash("Refill order updated.", "success")
        return redirect(url_for("admin.refill_order", order_id=o.id))
    return render_template("admin/refill.html", o=o, techs=techs)


# --------------------------------------------------------------------------- #
# Enquiries
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# Saved Site Inspection Checklist (archived for future reuse)
# --------------------------------------------------------------------------- #
SAVED_SITE_INSPECTION_CHECKLIST = [
    {
        "category": "Fire Extinguishers",
        "items": [
            "Cylinder physical condition, paint integrity & corrosion check",
            "Pressure gauge needle located in operable green zone",
            "Tamper seal, safety pull pin & discharge hose/nozzle intact",
            "Hydro-static pressure test & refilling validity dates check",
            "Extinguisher mounting height, accessibility & photoluminescent sign"
        ]
    },
    {
        "category": "Fire Alarm & Detection",
        "items": [
            "Main Fire Alarm Control Panel (FACP) AC power & battery backup status",
            "Smoke and heat detectors physical cleanliness & visual inspection",
            "Manual Call Points (MCP) glass integrity & reset key test",
            "Electronic hooters / strobes sounder output & audibility check",
            "Fault, open-circuit & supervisory indicators check on panel"
        ]
    },
    {
        "category": "Hydrant & Hose Reel System",
        "items": [
            "Landing valves operation, wheel smoothness & gland packing leakage",
            "First-aid hose reel drum rotation, rubber hose condition & nozzle shut-off",
            "Fire hose box integrity, canvas delivery hoses & instantaneous couplings",
            "Riser pipeline hydrostatic pressure & booster pump auto cut-in test",
            "Air release valves, drain valves & underground ring main isolation valves"
        ]
    },
    {
        "category": "Automatic Sprinkler System",
        "items": [
            "Main installation control valve (ICV) open, secured & locked",
            "Sprinkler glass bulbs / fusible links unobstructed (minimum 0.5m clearance)",
            "System water pressure gauge readings at riser base & alarm valve",
            "Inspector's test & drain valve functional flow test"
        ]
    },
    {
        "category": "Fire Pumps & Reservoir Water Supply",
        "items": [
            "Main electrical fire pump automatic start on pressure drop",
            "Standby diesel engine fire pump battery health, fuel level & crank test",
            "Jockey pump automatic start/stop pressure regulation settings",
            "Fire water underground / overhead reservoir storage capacity check"
        ]
    },
    {
        "category": "Emergency Exits & Signage",
        "items": [
            "Emergency fire exit staircases & doors unobstructed and unlocked",
            "Photoluminescent exit signs & directional evacuation arrows visibility",
            "Emergency secondary backup lighting units battery operation test",
            "Evacuation floor plan diagram & safe assembly point identification"
        ]
    },
    {
        "category": "Electrical & Risk Observations",
        "items": [
            "Main electrical distribution boards clear of combustible materials",
            "Fire-stopping seals intact on cable tray & pipe wall penetrations",
            "Safe storage of flammable chemicals, gases or hazardous inventory",
            "Overall site housekeeping & fire hazard risk assessment"
        ]
    }
]

DEFAULT_INQUIRY_CHECKLIST = SAVED_SITE_INSPECTION_CHECKLIST


# --------------------------------------------------------------------------- #
# Inquiry Management System Routes
# Workflow: New Inquiry -> Team Leader -> Technician Assignment -> Site Visit -> Checklist Submission -> Quotation Generation
# --------------------------------------------------------------------------- #

@admin_bp.route("/enquiries")
@login_required
@staff_required
def enquiries():
    """Enquiry Management Dashboard: view, search, filter and track enquiries."""
    is_pure_tech = current_user.is_technician and not (current_user.is_manager or current_user.is_admin)
    default_tab = "my" if (current_user.is_authenticated and not current_user.is_manager) else "all"
    tab = request.args.get("tab", default_tab)
    q = request.args.get("q", "").strip()
    tech_filter = request.args.get("tech_id", type=int)

    query = Enquiry.query
    if is_pure_tech:
        query = query.filter(Enquiry.assigned_to_id == current_user.id)

    # Search filter
    if q:
        search_term = f"%{q}%"
        query = query.filter(
            or_(
                Enquiry.reference.ilike(search_term),
                Enquiry.name.ilike(search_term),
                Enquiry.phone.ilike(search_term),
                Enquiry.email.ilike(search_term),
                Enquiry.address.ilike(search_term),
                Enquiry.area.ilike(search_term),
                Enquiry.service_requirement.ilike(search_term),
            )
        )

    # Technician filter
    if tech_filter:
        query = query.filter(Enquiry.assigned_to_id == tech_filter)

    # Tab status filters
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
    elif tab == "my":
        query = query.filter(Enquiry.assigned_to_id == current_user.id)

    items = query.options(
        joinedload(Enquiry.assigned_to),
        joinedload(Enquiry.quotation),
        selectinload(Enquiry.repair_visits),
    ).order_by(Enquiry.created_at.desc()).all()

    # Lightweight KPI counts (fetch only status & assigned_to_id columns instead of full rows)
    stat_q = db.session.query(Enquiry.status, Enquiry.assigned_to_id)
    if is_pure_tech:
        stat_q = stat_q.filter(Enquiry.assigned_to_id == current_user.id)
    stat_rows = stat_q.all()
    stats = {
        "total": len(stat_rows),
        "new": sum(1 for st, _ in stat_rows if st == "new"),
        "assigned": sum(1 for st, _ in stat_rows if st in ("assigned", "site_visit_scheduled", "site_visit_in_progress")),
        "checklist": sum(1 for st, _ in stat_rows if st == "checklist_submitted"),
        "quoted": sum(1 for st, _ in stat_rows if st == "quotation_generated"),
        "closed": sum(1 for st, _ in stat_rows if st in ("closed", "responded")),
        "my": sum(1 for _, aid in stat_rows if aid == current_user.id) if current_user.is_authenticated else 0,
    }

    # Available technicians for assignment / filter
    technicians = User.query.filter(User.role.in_(["technician", "admin"])).order_by(User.name).all()

    return render_template("admin/enquiries.html",
                           enquiries=items,
                           stats=stats,
                           active_tab=tab,
                           search_query=q,
                           tech_filter=tech_filter,
                           technicians=technicians)


@admin_bp.route("/enquiry/new", methods=["GET", "POST"])
@login_required
@manager_required
def enquiry_new():
    """Staff intake: manually record incoming phone/walk-in enquiries."""
    technicians = User.query.filter(User.role.in_(["technician", "admin"])).order_by(User.name).all()

    if request.method == "POST":
        f = request.form
        name = f.get("name", "").strip()
        phone = f.get("phone", "").strip()
        email = f.get("email", "").strip()
        address = f.get("address", "").strip()
        area = f.get("area", "").strip()
        city = f.get("city", "Surat, Gujarat").strip()
        service_requirement = f.get("service_requirement", "Fire Safety Inspection & AMC").strip()
        subject = f.get("subject", "").strip() or f"{service_requirement} Enquiry"
        message = f.get("message", "").strip()
        tech_id = f.get("assigned_to_id", type=int)
        visit_date_str = f.get("visit_scheduled_date")
        time_slot = f.get("visit_time_slot", "").strip()
        exact_time = (f.get("exact_visit_time") or "").strip()
        if exact_time:
            try:
                time_slot = datetime.strptime(exact_time, "%H:%M").strftime("%I:%M %p").lstrip("0")
            except Exception:
                time_slot = exact_time
        leader_notes = f.get("team_leader_notes", "").strip()

        cu_id = None
        if phone:
            existing = User.query.filter_by(phone=phone).first()
            if existing:
                cu_id = existing.id

        e = Enquiry(
            name=name,
            phone=phone,
            email=email,
            address=address,
            area=area,
            city=city,
            service_requirement=service_requirement,
            subject=subject,
            message=message,
            customer_id=cu_id,
            status="new"
        )
        db.session.add(e)
        db.session.flush()

        e.reference = f"ENQ-{e.id:04d}"

        # Initial history
        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action="Enquiry Created",
            actor_id=current_user.id,
            actor_name=current_user.name,
            details=f"Enquiry logged by staff ({current_user.name}). Service: {service_requirement}."
        ))

        # If technician is assigned directly on creation
        if tech_id:
            assigned_tech = db.session.get(User, tech_id)
            if assigned_tech:
                e.assigned_to_id = assigned_tech.id
                e.assigned_by_id = current_user.id
                e.assigned_at = datetime.utcnow()
                if visit_date_str:
                    try:
                        e.visit_scheduled_date = datetime.strptime(visit_date_str, "%Y-%m-%d").date()
                    except Exception:
                        pass
                e.visit_time_slot = time_slot
                e.team_leader_notes = leader_notes
                e.status = "assigned"

                # Log assignment history
                db.session.add(InquiryHistory(
                    inquiry_id=e.id,
                    action="Assigned to Technician",
                    actor_id=current_user.id,
                    actor_name=current_user.name,
                    details=f"Assigned to {assigned_tech.name}. Visit date: {e.visit_scheduled_date or 'TBD'} ({time_slot or 'Flexible'})."
                ))

                # Notify technician
                try:
                    notify(
                        assigned_tech.id,
                        title=f"New Enquiry Assigned — {e.reference}",
                        body=f"Visit scheduled for {e.name} at {e.address or e.city}. Service: {service_requirement}.",
                        link=url_for("admin.enquiry_detail", enq_id=e.id)
                    )
                except Exception:
                    pass
        else:
            # Notify Team Leaders
            try:
                notify_team_leaders(
                    title=f"New Customer Enquiry — {e.reference}",
                    body=f"{name} requested {service_requirement} at {area or city}. Ready for technician assignment.",
                    link=url_for("admin.enquiry_detail", enq_id=e.id)
                )
            except Exception:
                pass

        db.session.commit()
        flash(f"Enquiry {e.reference} created successfully.", "success")
        return redirect(url_for("admin.enquiry_detail", enq_id=e.id))

    return render_template("admin/enquiry_new.html", technicians=technicians)


@admin_bp.route("/enquiry/<int:enq_id>")
@login_required
@staff_required
def enquiry_detail(enq_id):
    """Complete Enquiry detail page with workflow track, assignment, checklist review, and history."""
    _ensure_tech_tables()
    e = db.session.get(Enquiry, enq_id) or abort(404)
    if current_user.is_technician and not (current_user.is_manager or current_user.is_admin):
        is_repair_tech = any(current_user.id in rv.assigned_technician_ids for rv in (e.repair_visits or []))
        if e.assigned_to_id != current_user.id and not is_repair_tech:
            flash("You can only view inspections assigned to you.", "warning")
            return redirect(url_for("admin.day_plan"))
    technicians = User.query.filter(User.role.in_(["technician", "admin"])).order_by(User.name).all()

    # Group checklist items by category if completed
    grouped_checklist = {}
    for item in e.checklist_items:
        grouped_checklist.setdefault(item.category, []).append(item)

    # Checklist finding counts
    checklist_stats = {
        "total": len(e.checklist_items),
        "pass": sum(1 for i in e.checklist_items if i.status == "pass"),
        "attention": sum(1 for i in e.checklist_items if i.status == "attention"),
        "fail": sum(1 for i in e.checklist_items if i.status == "fail"),
        "na": sum(1 for i in e.checklist_items if i.status == "na"),
    }

    attachments = FormAttachment.query.filter_by(
        ref_type="enquiry", ref_id=e.id
    ).order_by(FormAttachment.id.asc()).all()
    needs_repair = bool(
        any(it.status in ("fail", "attention") for it in e.checklist_items)
        or e.repair_visits
    )

    amc_plans = AMCPlan.query.filter_by(active=True).order_by(AMCPlan.price.asc()).all()

    return render_template("admin/enquiry_detail.html",
                           inquiry=e,
                           technicians=technicians,
                           grouped_checklist=grouped_checklist,
                           checklist_stats=checklist_stats,
                           attachments=attachments,
                           needs_repair=needs_repair,
                           amc_plans=amc_plans)


@admin_bp.route("/enquiry/<int:enq_id>/service-visits")
@login_required
@staff_required
def enquiry_service_visits(enq_id):
    """Dedicated, zero-scroll page for managing all Service & Execution Visits of an enquiry."""
    _ensure_tech_tables()
    e = db.session.get(Enquiry, enq_id) or abort(404)
    is_pure_tech = current_user.is_technician and not (current_user.is_manager or current_user.is_admin)
    if is_pure_tech:
        is_repair_tech = any(current_user.id in rv.assigned_technician_ids for rv in (e.repair_visits or []))
        if e.assigned_to_id != current_user.id and not is_repair_tech:
            flash("You can only view service visits assigned to you.", "warning")
            return redirect(url_for("admin.day_plan"))
    technicians = User.query.filter(User.role.in_(["technician", "admin"])).order_by(User.name).all()
    return render_template("admin/enquiry_service_visits.html",
                           inquiry=e,
                           technicians=technicians,
                           is_pure_tech=is_pure_tech)


@admin_bp.route("/enquiry/<int:enq_id>/assign", methods=["POST"])
@login_required
@manager_required
def enquiry_assign(enq_id):
    """Team Leader assigns a technician, sets inspection visit date, time slot & instructions."""
    e = db.session.get(Enquiry, enq_id) or abort(404)
    f = request.form

    tech_id = f.get("assigned_to_id", type=int) or f.get("technician_id", type=int)
    if not tech_id:
        flash("Please select a technician to assign.", "warning")
        return redirect(url_for("admin.enquiry_detail", enq_id=e.id))

    tech = db.session.get(User, tech_id)
    if not tech:
        flash("Selected technician not found.", "danger")
        return redirect(url_for("admin.enquiry_detail", enq_id=e.id))

    visit_date_str = f.get("visit_scheduled_date")
    time_slot = f.get("visit_time_slot", "").strip()
    exact_time = (f.get("exact_visit_time") or "").strip()
    if exact_time:
        try:
            time_slot = datetime.strptime(exact_time, "%H:%M").strftime("%I:%M %p").lstrip("0")
        except Exception:
            time_slot = exact_time
    leader_notes = f.get("team_leader_notes", "").strip()

    old_date = e.visit_scheduled_date
    old_slot = e.visit_time_slot or ""

    e.assigned_to_id = tech.id
    e.assigned_by_id = current_user.id
    e.assigned_at = datetime.utcnow()
    if visit_date_str:
        try:
            parsed_visit_date = datetime.strptime(visit_date_str, "%Y-%m-%d").date()
        except Exception:
            parsed_visit_date = None
        if parsed_visit_date and parsed_visit_date < date.today():
            flash("Please select today or a future date for the site visit.", "warning")
            return redirect(url_for("admin.enquiry_detail", enq_id=e.id))
        if parsed_visit_date:
            e.visit_scheduled_date = parsed_visit_date
    e.visit_time_slot = time_slot
    e.team_leader_notes = leader_notes

    is_rescheduled = bool(
        old_date and e.visit_scheduled_date and
        (e.visit_scheduled_date != old_date or time_slot != old_slot)
    )

    # Progress status to site_visit_scheduled if visit date set, else assigned
    if e.status in ("new", "assigned", "site_visit_scheduled"):
        e.status = "site_visit_scheduled" if e.visit_scheduled_date else "assigned"

    # Log in history
    history_action = "Site Visit Rescheduled" if is_rescheduled else "Assigned to Technician"
    history_desc = (
        f"Site visit rescheduled to {e.visit_scheduled_date.strftime('%d %b %Y')} ({time_slot or 'Standard Hours'}) with Technician {tech.name} by {current_user.name}."
        if is_rescheduled else
        f"Assigned to Technician: {tech.name} by Team Leader ({current_user.name})."
    )
    if not is_rescheduled and e.visit_scheduled_date:
        history_desc += f" Visit Date: {e.visit_scheduled_date.strftime('%d %b %Y')} ({time_slot or 'Standard Hours'})."
    if leader_notes:
        history_desc += f" Notes: {leader_notes}"

    db.session.add(InquiryHistory(
        inquiry_id=e.id,
        action=history_action,
        actor_id=current_user.id,
        actor_name=current_user.name,
        details=history_desc
    ))

    db.session.commit()

    # Notify Technician
    try:
        tech_title = f"Site Visit Rescheduled — {e.ref_code}" if is_rescheduled else f"Enquiry Assigned — {e.ref_code}"
        notify(
            tech.id,
            title=tech_title,
            body=f"Visit scheduled for {e.name} at {e.address or e.city} on {e.visit_scheduled_date or 'TBD'}. Tap to review site details.",
            link=url_for("admin.enquiry_detail", enq_id=e.id)
        )
    except Exception:
        pass

    # Notify Customer if account exists (by customer_id or phone)
    cust_uid = e.customer_id
    if not cust_uid and e.phone:
        _cu = User.query.filter_by(phone=e.phone).first()
        if _cu:
            cust_uid = _cu.id
    if cust_uid:
        try:
            if is_rescheduled:
                cust_title = f"Site Visit Rescheduled — {e.ref_code}"
                cust_body = (
                    f"Your site visit for {e.ref_code} has been rescheduled to "
                    f"{e.visit_scheduled_date.strftime('%d %b %Y')} ({time_slot or 'Standard Hours'}) "
                    f"with technician {tech.name}."
                )
            else:
                cust_title = f"Technician Assigned — {e.ref_code}"
                cust_body = (
                    f"Technician {tech.name} has been assigned for your fire safety visit on "
                    f"{e.visit_scheduled_date.strftime('%d %b %Y') if e.visit_scheduled_date else 'upcoming schedule'}."
                )
            notify(
                cust_uid,
                title=cust_title,
                body=cust_body,
                link=url_for("portal.enquiry_detail", enq_id=e.id)
            )
        except Exception:
            pass

    flash(
        f"Site visit for {e.ref_code} {'rescheduled' if is_rescheduled else 'assigned'} to {tech.name}. Notification sent.",
        "success"
    )
    return redirect(url_for("admin.enquiry_detail", enq_id=e.id))


@admin_bp.route("/enquiry/<int:enq_id>/visit-status", methods=["POST"])
@login_required
@staff_required
def enquiry_visit_status(enq_id):
    """Technician updates site visit status (e.g. In Progress, Arrived at Site)."""
    e = db.session.get(Enquiry, enq_id) or abort(404)
    new_status = request.form.get("status")
    notes = request.form.get("notes", "").strip()

    if new_status in ("site_visit_in_progress", "site_visit_scheduled"):
        e.status = new_status
        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action=f"Status: {e.status_label}",
            actor_id=current_user.id,
            actor_name=current_user.name,
            details=notes or f"Visit status updated to {e.status_label} by {current_user.name}."
        ))
        db.session.commit()
        flash(f"Enquiry status updated to {e.status_label}.", "success")

    return redirect(url_for("admin.enquiry_detail", enq_id=e.id))


@admin_bp.route("/enquiry/<int:enq_id>/checklist", methods=["GET", "POST"])
@login_required
@staff_required
def enquiry_checklist(enq_id):
    """Predefined Visit Checklist Form: Only the assigned technician or Team Leader can conduct/edit it."""
    e = db.session.get(Enquiry, enq_id) or abort(404)

    # STRICT ACCESS CONTROL:
    # When an inspection is assigned to a technician, ONLY that technician or Team Leader / Admin can conduct the checklist.
    is_assigned_tech = bool(e.assigned_to_id and current_user.id == e.assigned_to_id)
    is_tl_or_admin = bool(current_user.is_team_leader or current_user.is_admin or current_user.is_manager)

    if not (is_assigned_tech or is_tl_or_admin):
        assigned_name = e.assigned_to.name if e.assigned_to else "another technician"
        flash(f"Access restricted: This inspection is assigned to {assigned_name}. Only the assigned technician or Team Leader can conduct this checklist.", "danger")
        return redirect(url_for("admin.enquiry_detail", enq_id=e.id))

    if e.quotation_id:
        flash(f"Inspection checklist is locked because quotation {e.quotation.reference} has already been generated.", "warning")
        return redirect(url_for("admin.enquiry_detail", enq_id=e.id))

    if request.method == "POST":
        f = request.form

        # Save full HealthCheckReport (FSHCR) with score, floor equipment, and recommended service
        r = HealthCheckReport(created_by_id=current_user.id)
        db.session.add(r)
        r.property_name = (f.get("property_name") or "").strip() or e.subject or e.name
        r.property_address = (f.get("property_address") or "").strip() or e.address
        r.property_contact = (f.get("property_contact") or "").strip() or e.phone
        r.inspector_name = (f.get("inspector_name") or "").strip() or current_user.name
        r.inspector_contact = (f.get("inspector_contact") or "").strip()
        if f.get("report_date"):
            r.report_date = datetime.strptime(f.get("report_date"), "%Y-%m-%d").date()
        r.status = "completed"
        answers_payload = _collect_health_payload(f)
        r.set_answers(answers_payload)
        calc_score, calc_outcome, detected_defects = HealthCheckReport.compute_score(answers_payload)
        score_raw = f.get("score", "").strip()
        r.score = int(score_raw) if score_raw.isdigit() else calc_score
        r.outcome = f.get("outcome") or calc_outcome
        if r.score < 85 and r.outcome == "ok":
            r.outcome = "issues"

        scan = request.files.get("scan")
        scan_path = save_upload(scan, "health_reports", {"pdf", "png", "jpg", "jpeg"})
        if scan_path:
            r.scan_path = scan_path

        for p, note in _save_media_uploads(f"enquiries/enq{e.id}"):
            db.session.add(InquiryPhoto(inquiry_id=e.id, file_path=p, caption=note))

        # Clear existing checklist items and mirror FSHCR results into InquiryChecklistItem
        InquiryChecklistItem.query.filter_by(inquiry_id=e.id).delete()
        pass_cnt = 0
        att_cnt = 0
        fail_cnt = 0
        rec_service = (f.get("recommended_service") or "").strip()

        for sec_title, qs in HealthCheckReport.SECTIONS:
            for key, label in qs:
                val = answers_payload.get(key, "na")
                st = "pass" if val == "yes" else ("fail" if val == "no" else "na")
                if st == "pass":
                    pass_cnt += 1
                elif st == "fail":
                    fail_cnt += 1
                db.session.add(InquiryChecklistItem(
                    inquiry_id=e.id,
                    category=sec_title,
                    item_name=label,
                    status=st,
                    remarks="",
                    recommendation="Repair / rectify during service" if st == "fail" else ""
                ))

        for key, label, has_count in HealthCheckReport.HYDRANT_ITEMS:
            val = answers_payload.get(key, "na")
            st = "pass" if val == "yes" else ("fail" if val == "no" else "na")
            if st == "pass":
                pass_cnt += 1
            elif st == "fail":
                fail_cnt += 1
            nos = answers_payload.get(f"{key}_nos", "") if has_count else ""
            db.session.add(InquiryChecklistItem(
                inquiry_id=e.id,
                category="Fire Hydrant & Sprinkler System",
                item_name=label,
                status=st,
                remarks=f"Count: {nos}" if nos else "",
                recommendation="Service / replace unit" if st == "fail" else ""
            ))

        remarks_summary = (f.get("remarks") or "").strip()
        summary_parts = [f"FSHCR {r.reference} · Safety Score: {r.score}/100 ({'OK' if r.outcome == 'ok' else 'Issues Found'})"]
        if rec_service:
            summary_parts.append(f"Recommended Service: {rec_service}")
        if remarks_summary:
            summary_parts.append(f"Remarks: {remarks_summary}")
        e.technician_notes = "\n".join(summary_parts)

        e.checklist_submitted_at = datetime.utcnow()
        e.visit_completed_at = datetime.utcnow()
        e.status = "checklist_submitted"

        history_summary = (
            f"Health Checkup Report {r.reference} submitted by {current_user.name}. "
            f"Safety Score: {r.score}/100 · Findings: {pass_cnt} passed, {fail_cnt} defects."
        )
        if rec_service:
            history_summary += f" Recommended: {rec_service}."
        if remarks_summary:
            history_summary += f"\nRemarks: {remarks_summary}"

        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action="Checklist Submitted",
            actor_id=current_user.id,
            actor_name=current_user.name,
            details=history_summary
        ))

        db.session.commit()

        # Notify Team Leader
        try:
            notify_team_leaders(
                title=f"Checklist Submitted — {e.ref_code} (Score {r.score}/100)",
                body=f"{current_user.name} submitted site inspection report for {e.name}. Ready for quotation generation.",
                link=url_for("admin.enquiry_detail", enq_id=e.id)
            )
        except Exception:
            pass

        # Notify Customer if linked
        if e.customer_id:
            try:
                notify(
                    e.customer_id,
                    title=f"Site Inspection Complete — {e.ref_code}",
                    body="Our technician has completed the fire safety inspection. A quotation is being prepared.",
                    link=url_for("portal.dashboard")
                )
            except Exception:
                pass

        flash(f"Inspection health report saved (Score: {r.score}/100) for {e.ref_code}!", "success")
        return redirect(url_for("admin.enquiry_detail", enq_id=e.id))

    # GET: Render the AMC request inspection checklist (HealthCheckReport form with live score)
    return render_template("admin/health_report_form.html",
                           r=None,
                           model=HealthCheckReport,
                           contract=None,
                           visit=None,
                           contracts=[],
                           is_lead=False,
                           enquiry=e,
                           whatsapp_share="",
                           defects=[])


@admin_bp.route("/enquiry/<int:enq_id>/generate-quotation", methods=["GET", "POST"])
@login_required
@manager_required
def enquiry_generate_quotation(enq_id):
    """Generate a ServiceQuotation based on the inspection checklist findings."""
    e = db.session.get(Enquiry, enq_id) or abort(404)

    if e.quotation_id:
        flash(f"Quotation {e.quotation.reference} has already been generated for this enquiry.", "info")
        return redirect(url_for("sq.detail_quotation", sq_id=e.quotation_id))

    # On POST: Create the simple quotation automatically from checklist findings
    if request.method == "POST":
        f = request.form
        req_lower = (e.service_requirement or "").lower()
        stype = f.get("service_type") or ("refilling" if "refill" in req_lower else ("emergency" if "emergency" in req_lower else "inspection"))

        sq = ServiceQuotation(
            service_type=stype,
            customer_name=e.name,
            customer_phone=e.phone or "",
            customer_email=e.email or "",
            project_name=f"{e.name} Site ({e.area or e.city or 'Surat'})",
            customer_address=f"{e.address or ''}{', ' + e.area if e.area else ''}{', ' + e.city if e.city else ''}".strip(", "),
            gst_percent=18.0,
            valid_days=15,
            notes=f"Commercial proposal generated following site inspection visit for {e.ref_code}. Technician: {e.assigned_to.name if e.assigned_to else 'Staff'}.",
            inquiry_id=e.id,
            customer_id=e.customer_id,
            created_by_id=current_user.id,
            status="draft"
        )
        sq.generate_number()
        db.session.add(sq)
        db.session.flush()

        # Primary maintenance / service item
        primary_title = f"{e.service_requirement} — Standard Servicing & Maintenance Scope"
        primary_rate = 24000.0 if stype == "amc" else 4500.0
        db.session.add(ServiceQuotationItem(
            quotation_id=sq.id,
            category="Core Service",
            description=primary_title,
            unit="Annual Contract" if stype == "amc" else "Job",
            quantity=1,
            rate=primary_rate,
            sort_order=0
        ))

        # Add line items for checklist issues (defects/attention)
        issues = [item for item in e.checklist_items if item.status in ("attention", "fail")]
        for idx, iss in enumerate(issues, start=1):
            desc = iss.recommendation or f"Rectification / Overhaul: {iss.item_name} ({iss.remarks or 'Inspection defect'})"
            db.session.add(ServiceQuotationItem(
                quotation_id=sq.id,
                category=iss.category,
                description=desc,
                unit="Nos",
                quantity=1,
                rate=1200.0 if iss.status == "attention" else 2800.0,
                sort_order=idx
            ))

        e.quotation_id = sq.id
        e.status = "quotation_generated"

        # Log history
        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action="Quotation Generated",
            actor_id=current_user.id,
            actor_name=current_user.name,
            details=f"Service quotation {sq.reference} generated based on site visit inspection findings. Total items: {1 + len(issues)}."
        ))

        db.session.commit()

        # Notify Team Leader
        try:
            notify_team_leaders(
                title=f"Quotation Generated — {e.ref_code}",
                body=f"Quotation {sq.reference} generated for {e.name}. Ready for customer review and dispatch.",
                link=url_for("sq.detail_quotation", sq_id=sq.id)
            )
        except Exception:
            pass

        flash(f"Quotation {sq.reference} generated successfully from inspection checklist!", "success")
        return redirect(url_for("sq.detail_quotation", sq_id=sq.id))

    # On GET: Redirect to the full quotation builder with inquiry pre-populated
    return redirect(url_for("sq.new_quotation", inquiry_id=e.id))


@admin_bp.route("/enquiry/<int:enq_id>/close", methods=["POST"])
@login_required
@manager_required
def enquiry_close(enq_id):
    """Mark an enquiry as closed / completed."""
    e = db.session.get(Enquiry, enq_id) or abort(404)
    reason = request.form.get("reason", "").strip()
    custom_reason = request.form.get("custom_reason", "").strip()
    closing_notes = request.form.get("closing_notes", "").strip()
    if reason == "Other" and custom_reason:
        reason = custom_reason
    elif not reason:
        reason = custom_reason or "Closed by staff"
    details = f"Enquiry closed by {current_user.name}. Reason: {reason}"
    if closing_notes:
        details += f"\nNotes: {closing_notes}"

    e.status = "closed"
    db.session.add(InquiryHistory(
        inquiry_id=e.id,
        action="Enquiry Closed",
        actor_id=current_user.id,
        actor_name=current_user.name,
        details=details
    ))
    db.session.commit()
    flash(f"Enquiry {e.ref_code} marked as closed ({reason}).", "success")
    return redirect(url_for("admin.enquiry_detail", enq_id=e.id))


@admin_bp.route("/enquiry/<int:enq_id>/suggest-amc", methods=["POST"])
@login_required
@manager_required
def enquiry_suggest_amc(enq_id):
    """Suggest an AMC plan to the customer after closing an enquiry."""
    e = db.session.get(Enquiry, enq_id) or abort(404)
    plan_id = request.form.get("amc_plan_id", type=int)
    plan = db.session.get(AMCPlan, plan_id) if plan_id else None
    plan_label = f"{plan.name} ({plan.visits_per_year} visits/yr)" if plan else "Annual Maintenance Contract (AMC)"
    note = (request.form.get("suggestion_note") or "").strip() or (
        "Based on your recent site inspection & service, we recommend an Annual Maintenance Contract for year-round fire safety compliance."
    )
    details = f"Recommended Plan: {plan_label}. {note}"

    if request.form.get("mark_complete") == "1" and e.status != "closed":
        e.status = "closed"
        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action="Enquiry Closed",
            actor_id=current_user.id,
            actor_name=current_user.name,
            details=f"Enquiry marked complete & closed by {current_user.name} with AMC recommendation.",
        ))

    db.session.add(InquiryHistory(
        inquiry_id=e.id,
        action="AMC Suggested to Customer",
        actor_id=current_user.id,
        actor_name=current_user.name,
        details=details,
    ))
    cust_uid = e.customer_id
    if not cust_uid and e.phone:
        _cu = User.query.filter_by(phone=e.phone).first()
        if _cu:
            cust_uid = _cu.id
    if cust_uid:
        try:
            # Do not include price in the customer notification
            notify(
                cust_uid,
                title=f"Recommended AMC Plan — {e.ref_code}",
                body=f"{plan_label}: {note}",
                link=url_for("portal.dashboard")
            )
            db.session.add(CustomerJourneyEvent(
                customer_id=cust_uid,
                event_type="amc_suggested",
                description=f"Recommended {plan_label} after {e.ref_code}",
                ref_type="enquiry",
                ref_id=e.id,
            ))
        except Exception:
            pass
    db.session.commit()
    flash(f"AMC suggestion ({plan_label}) sent to {e.name}!", "success")
    return redirect(url_for("admin.enquiry_detail", enq_id=e.id))


@admin_bp.route("/enquiry/<int:enq_id>/add-note", methods=["POST"])
@login_required
@staff_required
def enquiry_add_note(enq_id):
    """Add a manual remark or activity note to the enquiry history."""
    e = db.session.get(Enquiry, enq_id) or abort(404)
    note_text = request.form.get("note", "").strip()

    if note_text:
        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action="Note Added",
            actor_id=current_user.id,
            actor_name=current_user.name,
            details=note_text
        ))
        db.session.commit()
        flash("Note recorded in enquiry history.", "success")

    return redirect(url_for("admin.enquiry_detail", enq_id=e.id))


@admin_bp.route("/enquiry/<int:enq_id>/repair-visit", methods=["POST"])
@login_required
@manager_required
def enquiry_add_repair_visit(enq_id):
    """Assign / schedule a repair or follow-up execution visit for an enquiry after quotation acceptance."""
    _ensure_tech_tables()
    e = db.session.get(Enquiry, enq_id) or abort(404)
    tech_ids = request.form.getlist("technician_ids", type=int)
    if not tech_ids and request.form.get("technician_id", type=int):
        tech_ids = [request.form.get("technician_id", type=int)]
    sched_raw = (request.form.get("scheduled_date") or "").strip()
    time_slot = (request.form.get("time_slot") or "").strip() or "10:00 AM – 01:00 PM"
    exact_time = (request.form.get("exact_time") or "").strip()
    if exact_time:
        try:
            time_slot = datetime.strptime(exact_time, "%H:%M").strftime("%I:%M %p").lstrip("0")
        except Exception:
            time_slot = exact_time
    notes = (request.form.get("notes") or "").strip()

    techs = User.query.filter(User.id.in_(tech_ids)).all() if tech_ids else []
    if not techs:
        flash("Please select at least one technician.", "warning")
        return redirect(request.referrer or url_for("admin.enquiry_detail", enq_id=e.id))

    try:
        sched_date = datetime.strptime(sched_raw, "%Y-%m-%d").date() if sched_raw else date.today()
    except ValueError:
        sched_date = date.today()
    if sched_date < date.today():
        flash("Please select today or a future date for the repair visit.", "warning")
        return redirect(request.referrer or url_for("admin.enquiry_detail", enq_id=e.id))

    next_num = (len(e.repair_visits) + 1) if getattr(e, "repair_visits", None) else 1
    ev = EnquiryVisit(
        inquiry_id=e.id,
        visit_number=next_num,
        scheduled_date=sched_date,
        time_slot=time_slot,
        status="scheduled",
        notes=notes or "Repair / execution visit scheduled.",
    )
    ev.set_technicians(tech_ids)
    db.session.add(ev)
    tech_names = ", ".join(t.name for t in ev.assigned_technicians)

    # Keep enquiry assigned to primary technician so it shows in Enquiries & Day Plan
    e.assigned_to_id = ev.technician_id
    e.visit_scheduled_date = sched_date
    e.visit_time_slot = time_slot
    if e.status in ("quotation_generated", "new", "checklist_submitted"):
        e.status = "assigned"

    db.session.add(InquiryHistory(
        inquiry_id=e.id,
        action=f"Repair Visit #{next_num} Assigned",
        actor_id=current_user.id,
        actor_name=current_user.name,
        details=f"Visit #{next_num} assigned to {tech_names} for {sched_date.strftime('%d %b %Y')} ({time_slot}). {notes}".strip()
    ))
    db.session.commit()

    for t in ev.assigned_technicians:
        try:
            notify(
                t.id,
                title=f"Repair Visit #{next_num} Assigned — {e.ref_code}",
                body=f"Site: {e.name} ({e.area or e.city or 'Surat'}). Scheduled: {sched_date.strftime('%d %b %Y')} ({time_slot}).",
                link=url_for("admin.enquiry_detail", enq_id=e.id)
            )
        except Exception:
            pass

    cust_uid = e.customer_id
    if not cust_uid and e.phone:
        _cu = User.query.filter_by(phone=e.phone).first()
        if _cu:
            cust_uid = _cu.id
    if cust_uid:
        try:
            notify(
                cust_uid,
                title=f"Technician Visit #{next_num} Scheduled — {e.ref_code}",
                body=f"{tech_names} has been assigned for your repair/work visit on {sched_date.strftime('%d %b %Y')} ({time_slot}).",
                link=url_for("portal.enquiry_detail", enq_id=e.id)
            )
        except Exception:
            pass

    flash(f"Service Visit #{next_num} assigned to {tech_names} for {sched_date.strftime('%d %b %Y')}.", "success")
    return redirect(request.referrer or url_for("admin.enquiry_detail", enq_id=e.id))


@admin_bp.route("/enquiry/<int:enq_id>/repair-visit/<int:visit_id>/update", methods=["POST"])
@login_required
@staff_required
def enquiry_update_repair_visit(enq_id, visit_id):
    """Technician or manager updates a repair visit status (in_progress / completed / followup_needed)."""
    e = db.session.get(Enquiry, enq_id) or abort(404)
    ev = db.session.get(EnquiryVisit, visit_id) or abort(404)
    if ev.inquiry_id != e.id:
        abort(404)

    if request.form.get("action") == "save_admin_note":
        admin_note = (request.form.get("admin_note") or "").strip()
        ev.notes = admin_note or None
        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action=f"Note to Technician Updated (Visit #{ev.visit_number})",
            actor_id=current_user.id,
            actor_name=current_user.name,
            details=admin_note or "Note cleared.",
        ))
        db.session.commit()
        if ev.technician_id and admin_note:
            try:
                notify(
                    ev.technician_id,
                    title=f"Note for Visit #{ev.visit_number} — {e.ref_code}",
                    body=admin_note,
                    link=url_for("admin.repair_visits")
                )
            except Exception:
                pass
        flash(f"Note to technician saved for Visit #{ev.visit_number}.", "success")
        return redirect(request.referrer or url_for("admin.enquiry_detail", enq_id=e.id))

    new_status = (request.form.get("status") or "").strip()
    tech_notes = (request.form.get("tech_notes") or "").strip()
    if new_status not in ("scheduled", "in_progress", "completed", "followup_needed"):
        flash("Invalid visit status.", "warning")
        return redirect(url_for("admin.enquiry_detail", enq_id=e.id))

    ev.status = new_status
    if tech_notes:
        ev.tech_notes = tech_notes
    if new_status == "completed":
        ev.completed_at = datetime.utcnow()
        action_lbl = f"Repair Visit #{ev.visit_number} Completed"
        msg = f"Visit #{ev.visit_number} completed by {current_user.name}."
    elif new_status == "followup_needed":
        action_lbl = f"Visit #{ev.visit_number} — Additional Visit Required"
        msg = f"Visit #{ev.visit_number} could not be completed in one visit; another visit is required."
    elif new_status == "in_progress":
        action_lbl = f"Repair Visit #{ev.visit_number} In Progress"
        msg = f"{current_user.name} started work on Visit #{ev.visit_number}."
    else:
        action_lbl = f"Repair Visit #{ev.visit_number} Updated"
        msg = f"Visit #{ev.visit_number} status updated to {new_status}."

    if tech_notes:
        msg += f" Notes: {tech_notes}"

    db.session.add(InquiryHistory(
        inquiry_id=e.id,
        action=action_lbl,
        actor_id=current_user.id,
        actor_name=current_user.name,
        details=msg,
    ))
    db.session.commit()

    if new_status == "followup_needed":
        try:
            notify_team_leaders(
                title=f"Follow-up Visit Needed — {e.ref_code}",
                body=f"{current_user.name} marked Visit #{ev.visit_number} as needing another visit. Please schedule follow-up.",
                link=url_for("admin.enquiry_detail", enq_id=e.id)
            )
        except Exception:
            pass

    if e.customer_id:
        try:
            notify(
                e.customer_id,
                title=f"{action_lbl} — {e.ref_code}",
                body=msg,
                link=url_for("portal.enquiry_detail", enq_id=e.id)
            )
        except Exception:
            pass

    flash(f"Visit #{ev.visit_number} updated.", "success")
    return redirect(request.referrer or url_for("admin.enquiry_detail", enq_id=e.id))


@admin_bp.route("/enquiry/<int:enq_id>/repair-visit/<int:visit_id>/checklist", methods=["GET", "POST"])
@login_required
@staff_required
def enquiry_repair_checklist(enq_id, visit_id):
    """Post-repair inspection checklist for a repair visit; updates the enquiry's checklist for admin."""
    e = db.session.get(Enquiry, enq_id) or abort(404)
    ev = db.session.get(EnquiryVisit, visit_id) or abort(404)
    if ev.inquiry_id != e.id:
        abort(404)

    is_assigned_tech = bool(
        (ev.technician_id and current_user.id == ev.technician_id)
        or (e.assigned_to_id and current_user.id == e.assigned_to_id)
    )
    is_tl_or_admin = bool(current_user.is_team_leader or current_user.is_admin or current_user.is_manager)
    if not (is_assigned_tech or is_tl_or_admin):
        flash("Access restricted: Only the assigned technician or Team Leader can conduct this repair checklist.", "danger")
        return redirect(url_for("admin.repair_visits"))

    if request.method == "POST":
        f = request.form
        r = HealthCheckReport(created_by_id=current_user.id)
        db.session.add(r)
        r.property_name = (f.get("property_name") or "").strip() or e.subject or e.name
        r.property_address = (f.get("property_address") or "").strip() or e.address
        r.property_contact = (f.get("property_contact") or "").strip() or e.phone
        r.inspector_name = (f.get("inspector_name") or "").strip() or current_user.name
        r.inspector_contact = (f.get("inspector_contact") or "").strip()
        if f.get("report_date"):
            r.report_date = datetime.strptime(f.get("report_date"), "%Y-%m-%d").date()
        r.status = "completed"
        answers_payload = _collect_health_payload(f)
        r.set_answers(answers_payload)
        calc_score, calc_outcome, _ = HealthCheckReport.compute_score(answers_payload)
        score_raw = f.get("score", "").strip()
        r.score = int(score_raw) if score_raw.isdigit() else calc_score
        r.outcome = f.get("outcome") or calc_outcome
        if r.score < 85 and r.outcome == "ok":
            r.outcome = "issues"

        scan = request.files.get("scan")
        scan_path = save_upload(scan, "health_reports", {"pdf", "png", "jpg", "jpeg"})
        if scan_path:
            r.scan_path = scan_path

        for p, note in _save_media_uploads(f"enquiries/enq{e.id}"):
            db.session.add(InquiryPhoto(inquiry_id=e.id, file_path=p, caption=note))

        # Update InquiryChecklistItem so admin sees the latest post-repair checklist on the enquiry
        InquiryChecklistItem.query.filter_by(inquiry_id=e.id).delete()
        pass_cnt = 0
        fail_cnt = 0
        rec_service = (f.get("recommended_service") or "").strip()

        for sec_title, qs in HealthCheckReport.SECTIONS:
            for key, label in qs:
                val = answers_payload.get(key, "na")
                st = "pass" if val == "yes" else ("fail" if val == "no" else "na")
                if st == "pass":
                    pass_cnt += 1
                elif st == "fail":
                    fail_cnt += 1
                db.session.add(InquiryChecklistItem(
                    inquiry_id=e.id,
                    category=sec_title,
                    item_name=label,
                    status=st,
                    remarks="",
                    recommendation="Further repair required" if st == "fail" else ""
                ))

        for key, label, has_count in HealthCheckReport.HYDRANT_ITEMS:
            val = answers_payload.get(key, "na")
            st = "pass" if val == "yes" else ("fail" if val == "no" else "na")
            if st == "pass":
                pass_cnt += 1
            elif st == "fail":
                fail_cnt += 1
            nos = answers_payload.get(f"{key}_nos", "") if has_count else ""
            db.session.add(InquiryChecklistItem(
                inquiry_id=e.id,
                category="Fire Hydrant & Sprinkler System",
                item_name=label,
                status=st,
                remarks=f"Count: {nos}" if nos else "",
                recommendation="Further repair required" if st == "fail" else ""
            ))

        remarks_summary = (f.get("remarks") or "").strip()
        summary_parts = [
            f"Post-Repair FSHCR {r.reference} (Visit #{ev.visit_number}) · Safety Score: {r.score}/100 ({'OK' if r.outcome == 'ok' else 'Issues Found'})"
        ]
        if rec_service:
            summary_parts.append(f"Recommended Service: {rec_service}")
        if remarks_summary:
            summary_parts.append(f"Remarks: {remarks_summary}")
        summary_text = "\n".join(summary_parts)

        e.technician_notes = summary_text
        e.checklist_submitted_at = datetime.utcnow()

        visit_outcome = (f.get("repair_visit_status") or "completed").strip()
        if visit_outcome not in ("completed", "followup_needed", "in_progress"):
            visit_outcome = "completed"
        ev.status = visit_outcome
        ev.tech_notes = summary_text
        if visit_outcome == "completed":
            ev.completed_at = datetime.utcnow()

        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action=f"Post-Repair Checklist Submitted (Visit #{ev.visit_number})",
            actor_id=current_user.id,
            actor_name=current_user.name,
            details=f"Updated checklist after repair Visit #{ev.visit_number}. Score: {r.score}/100 ({pass_cnt} passed, {fail_cnt} defects). Visit status: {visit_outcome.replace('_', ' ').title()}."
        ))
        db.session.commit()

        try:
            notify_team_leaders(
                title=f"Post-Repair Checklist Updated — {e.ref_code} (Score {r.score}/100)",
                body=f"{current_user.name} updated the checklist after Repair Visit #{ev.visit_number}.",
                link=url_for("admin.enquiry_detail", enq_id=e.id)
            )
        except Exception:
            pass

        if e.customer_id:
            try:
                notify(
                    e.customer_id,
                    title=f"Repair Visit #{ev.visit_number} Checklist Updated — {e.ref_code}",
                    body=f"Technician {current_user.name} completed the post-repair checkup (Safety Score: {r.score}/100).",
                    link=url_for("portal.enquiry_detail", enq_id=e.id)
                )
            except Exception:
                pass

        flash(f"Post-repair checklist saved (Score: {r.score}/100) and updated on enquiry {e.ref_code}!", "success")
        return redirect(url_for("admin.repair_visits"))

    # Pre-fill answers from the enquiry's current InquiryChecklistItem rows so technician sees prior state
    prefill_answers = {}
    label_to_key = {}
    for _sec, qs in HealthCheckReport.SECTIONS:
        for key, label in qs:
            label_to_key[label] = key
    for key, label, _ in HealthCheckReport.HYDRANT_ITEMS:
        label_to_key[label] = key
    for it in e.checklist_items:
        k = label_to_key.get(it.item_name)
        if k:
            prefill_answers[k] = "yes" if it.status == "pass" else ("no" if it.status == "fail" else "na")

    return render_template("admin/health_report_form.html",
                           r=None,
                           model=HealthCheckReport,
                           contract=None,
                           visit=None,
                           contracts=[],
                           is_lead=False,
                           enquiry=e,
                           repair_visit=ev,
                           prefill_answers=prefill_answers,
                           whatsapp_share="",
                           defects=[])


@admin_bp.route("/repair-visits")
@login_required
@staff_required
def repair_visits():
    """Dedicated Repair Visits tab showing all assigned repair/execution visits."""
    _ensure_tech_tables()
    is_pure_tech = current_user.is_technician and not (current_user.is_manager or current_user.is_admin)
    status_filter = (request.args.get("status") or "all").strip()
    query = EnquiryVisit.query.options(
        joinedload(EnquiryVisit.inquiry),
        joinedload(EnquiryVisit.technician),
    )
    if is_pure_tech:
        query = query.filter(or_(
            EnquiryVisit.technician_id == current_user.id,
            EnquiryVisit.technicians.any(User.id == current_user.id),
        ))
    all_visits = query.order_by(EnquiryVisit.scheduled_date.asc(), EnquiryVisit.id.desc()).all()
    if status_filter != "all":
        visits = [v for v in all_visits if v.status == status_filter]
    else:
        visits = all_visits
    counts = {
        "all": len(all_visits),
        "scheduled": sum(1 for v in all_visits if v.status == "scheduled"),
        "in_progress": sum(1 for v in all_visits if v.status == "in_progress"),
        "followup_needed": sum(1 for v in all_visits if v.status == "followup_needed"),
        "completed": sum(1 for v in all_visits if v.status == "completed"),
    }
    return render_template("admin/repair_visits.html",
                           visits=visits,
                           counts=counts,
                           status_filter=status_filter,
                           is_pure_tech=is_pure_tech)


@admin_bp.route("/amc-visits")
@login_required
@staff_required
def amc_visits():
    """Dedicated AMC Visits tab for technicians (and staff) showing all scheduled/completed AMC visits."""
    _ensure_tech_tables()
    is_pure_tech = current_user.is_technician and not (current_user.is_manager or current_user.is_admin)
    status_filter = (request.args.get("status") or "all").strip().lower()
    query = Visit.query.options(
        joinedload(Visit.contract).joinedload(Contract.customer),
        joinedload(Visit.technician),
    ).join(Contract, Visit.contract_id == Contract.id)
    if is_pure_tech:
        query = query.filter(or_(
            Visit.technician_id == current_user.id,
            Visit.technicians.any(User.id == current_user.id),
            Contract.assigned_technicians.any(User.id == current_user.id),
        ))
    all_visits = query.order_by(Visit.scheduled_date.asc().nullslast(), Visit.id.desc()).all()
    if status_filter != "all":
        visits = [v for v in all_visits if v.status == status_filter]
    else:
        visits = all_visits
    counts = {
        "all": len(all_visits),
        "scheduled": sum(1 for v in all_visits if v.status == "scheduled"),
        "in_progress": sum(1 for v in all_visits if v.status == "in_progress"),
        "completed": sum(1 for v in all_visits if v.status == "completed"),
    }
    return render_template("admin/amc_visits.html",
                           visits=visits,
                           counts=counts,
                           status_filter=status_filter,
                           is_pure_tech=is_pure_tech)


@admin_bp.route("/enquiry/<int:enq_id>/repair-visit/<int:visit_id>/custom-checklist", methods=["GET", "POST"])
@login_required
@staff_required
def enquiry_visit_custom_checklist(enq_id, visit_id):
    """Create & fill a custom site-specific checklist for a service visit (admin or assigned technician)."""
    _ensure_tech_tables()
    e = db.session.get(Enquiry, enq_id) or abort(404)
    ev = db.session.get(EnquiryVisit, visit_id) or abort(404)
    if ev.inquiry_id != e.id:
        abort(404)

    is_pure_tech = current_user.is_technician and not (current_user.is_manager or current_user.is_admin)
    if is_pure_tech and current_user.id not in ev.assigned_technician_ids and e.assigned_to_id != current_user.id:
        flash("You can only access checklists for visits assigned to you.", "warning")
        return redirect(url_for("admin.repair_visits"))

    visit_ids = [v.id for v in (e.repair_visits or [])]
    shared_filter = (
        or_(ServiceVisitChecklistItem.inquiry_id == e.id, ServiceVisitChecklistItem.enquiry_visit_id.in_(visit_ids))
        if visit_ids else (ServiceVisitChecklistItem.inquiry_id == e.id)
    )

    if request.method == "POST":
        names = request.form.getlist("item_name")
        statuses = request.form.getlist("item_status")
        notes = request.form.getlist("item_note")

        ServiceVisitChecklistItem.query.filter(shared_filter).delete(synchronize_session=False)
        count = 0
        for idx, raw_name in enumerate(names):
            name = (raw_name or "").strip()
            if not name:
                continue
            st = (statuses[idx] if idx < len(statuses) else "pending").strip()
            if st not in ("pending", "done", "issue", "na"):
                st = "pending"
            note = (notes[idx] if idx < len(notes) else "").strip() or None
            db.session.add(ServiceVisitChecklistItem(
                inquiry_id=e.id,
                enquiry_visit_id=ev.id,
                item=name,
                status=st,
                note=note,
                created_by_id=current_user.id,
                sort_order=count,
            ))
            count += 1

        for p, note in _save_media_uploads(f"enquiries/enq{e.id}"):
            db.session.add(InquiryPhoto(inquiry_id=e.id, file_path=p, caption=note))

        tech_notes_val = (request.form.get("tech_notes") or "").strip()
        if tech_notes_val:
            ev.tech_notes = tech_notes_val
        visit_status = (request.form.get("visit_status") or "").strip()
        if visit_status in ("scheduled", "in_progress", "completed", "followup_needed"):
            ev.status = visit_status
            if visit_status == "completed" and not ev.completed_at:
                ev.completed_at = datetime.utcnow()

        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action=f"Custom Checklist Updated (Visit #{ev.visit_number})",
            actor_id=current_user.id,
            actor_name=current_user.name,
            details=f"{current_user.name} saved {count} custom checklist item(s) for Visit #{ev.visit_number}.",
        ))
        db.session.commit()
        flash(f"Custom checklist saved ({count} item(s)) for {e.ref_code} (shared across all service visits).", "success")
        return redirect(url_for("admin.enquiry_visit_custom_checklist", enq_id=e.id, visit_id=ev.id))

    shared_items = (
        ServiceVisitChecklistItem.query.filter(shared_filter)
        .order_by(ServiceVisitChecklistItem.sort_order, ServiceVisitChecklistItem.id)
        .all()
    )
    return render_template("admin/service_visit_checklist.html", e=e, ev=ev, items=shared_items)


@admin_bp.route("/enquiry/<int:enq_id>/repair-visit/<int:visit_id>/post-decision", methods=["POST"])
@login_required
@staff_required
def enquiry_visit_post_decision(enq_id, visit_id):
    """Technician submits post-visit decision (keep/reschedule next visit, or work complete/more visit needed).
    Does NOT notify customer — goes to Admin for approval."""
    _ensure_tech_tables()
    e = db.session.get(Enquiry, enq_id) or abort(404)
    ev = db.session.get(EnquiryVisit, visit_id) or abort(404)
    if ev.inquiry_id != e.id:
        abort(404)

    decision = (request.form.get("decision") or "").strip()
    reason = (request.form.get("reason") or "").strip()
    date_str = (request.form.get("requested_date") or "").strip()
    time_str = (request.form.get("requested_time") or "").strip()
    target_vid = request.form.get("target_visit_id", type=int)

    req_date = None
    if date_str:
        try:
            req_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            req_date = None
    if time_str:
        try:
            time_str = datetime.strptime(time_str, "%H:%M").strftime("%I:%M %p").lstrip("0")
        except Exception:
            pass

    if decision == "keep_planned":
        ev.pending_action = "keep_planned"
        ev.pending_status = "done"
        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action=f"Next Visit Kept As Planned (after Visit #{ev.visit_number})",
            actor_id=current_user.id,
            actor_name=current_user.name,
            details=f"{current_user.name} confirmed the next scheduled visit stays as planned.",
        ))
        db.session.commit()
        flash("Next scheduled visit kept as planned.", "success")
    elif decision == "work_complete":
        ev.pending_action = "work_complete"
        ev.pending_status = "done"
        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action=f"Work Confirmed Complete (Visit #{ev.visit_number})",
            actor_id=current_user.id,
            actor_name=current_user.name,
            details=f"{current_user.name} confirmed all work is complete after Visit #{ev.visit_number}.",
        ))
        db.session.commit()
        notify_managers(
            f"All Service Work Complete — {e.ref_code}",
            f"{current_user.name} confirmed all work is complete after Visit #{ev.visit_number}. Ready for admin closure/AMC suggestion.",
            link=url_for("admin.enquiry_detail", enq_id=e.id),
        )
        flash("Marked work complete and notified Admin.", "success")
    elif decision in ("reschedule_next", "more_visit_needed"):
        if not reason or not req_date:
            flash("Please provide both a reason and a requested date.", "warning")
            return redirect(request.referrer or url_for("admin.enquiry_detail", enq_id=e.id))
        ev.pending_action = "reschedule_next" if decision == "reschedule_next" else "add_visit"
        ev.pending_status = "pending"
        ev.pending_reason = reason
        ev.pending_date = req_date
        ev.pending_time = time_str or None
        ev.pending_target_visit_id = target_vid if decision == "reschedule_next" else None
        ev.pending_requested_by_id = current_user.id
        label = "Reschedule Next Visit Requested" if decision == "reschedule_next" else "Additional Visit Requested"
        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action=label,
            actor_id=current_user.id,
            actor_name=current_user.name,
            details=f"{current_user.name} requested {label.lower()} for {req_date:%d %b %Y}"
                    + (f" ({time_str})" if time_str else "")
                    + f". Reason: {reason} (Awaiting Admin approval — client not yet notified).",
        ))
        db.session.commit()
        notify_managers(
            f"{label} — {e.ref_code}",
            f"{current_user.name} requested for {req_date:%d %b %Y}: {reason}. Review and approve in Enquiry Details.",
            link=url_for("admin.enquiry_detail", enq_id=e.id),
        )
        flash("Request sent to Admin for approval. Customer will be notified once Admin approves.", "success")
    else:
        flash("Invalid decision.", "warning")

    return redirect(request.referrer or url_for("admin.enquiry_detail", enq_id=e.id))


@admin_bp.route("/enquiry/<int:enq_id>/repair-visit/<int:visit_id>/admin-approve", methods=["POST"])
@login_required
@manager_required
def enquiry_visit_admin_approve(enq_id, visit_id):
    """Admin approves or rejects technician's reschedule / additional visit request.
    Customer is notified ONLY upon approval."""
    _ensure_tech_tables()
    e = db.session.get(Enquiry, enq_id) or abort(404)
    ev = db.session.get(EnquiryVisit, visit_id) or abort(404)
    if ev.inquiry_id != e.id or ev.pending_status != "pending":
        flash("No pending request to review.", "info")
        return redirect(url_for("admin.enquiry_detail", enq_id=e.id))

    action = (request.form.get("approve_action") or "").strip()
    if action == "reject":
        ev.pending_status = "rejected"
        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action="Technician Visit Request Rejected",
            actor_id=current_user.id,
            actor_name=current_user.name,
            details=f"Admin {current_user.name} rejected the request ({ev.pending_reason}).",
        ))
        db.session.commit()
        if ev.pending_requested_by_id:
            notify(ev.pending_requested_by_id, f"Visit Request Declined — {e.ref_code}",
                   f"Your request for {ev.pending_date:%d %b %Y} was declined by Admin.",
                   link=url_for("admin.enquiry_detail", enq_id=e.id))
        flash("Request rejected.", "info")
        return redirect(url_for("admin.enquiry_detail", enq_id=e.id))

    if action == "approve":
        cust_uid = e.customer_id
        if not cust_uid and e.phone:
            _cu = User.query.filter_by(phone=e.phone).first()
            if _cu:
                cust_uid = _cu.id

        if ev.pending_action == "reschedule_next" and ev.pending_target_visit_id:
            target = db.session.get(EnquiryVisit, ev.pending_target_visit_id)
            if target and target.inquiry_id == e.id:
                target.scheduled_date = ev.pending_date
                if ev.pending_time:
                    target.time_slot = ev.pending_time
                ev.pending_status = "approved"
                db.session.add(InquiryHistory(
                    inquiry_id=e.id,
                    action=f"Visit #{target.visit_number} Rescheduled (Approved)",
                    actor_id=current_user.id,
                    actor_name=current_user.name,
                    details=f"Admin approved reschedule of Visit #{target.visit_number} to {target.scheduled_date:%d %b %Y}"
                            + (f" ({target.time_slot})" if target.time_slot else "")
                            + f". Reason: {ev.pending_reason}",
                ))
                db.session.commit()
                if cust_uid:
                    notify(cust_uid, f"Service Visit #{target.visit_number} Rescheduled — {e.ref_code}",
                           f"Your Visit #{target.visit_number} has been rescheduled to {target.scheduled_date:%d %b %Y} ({target.time_slot or 'Standard'}).",
                           link=url_for("portal.enquiry_detail", enq_id=e.id))
                for t in target.assigned_technicians:
                    notify(t.id, f"Reschedule Approved — {e.ref_code}",
                           f"Visit #{target.visit_number} moved to {target.scheduled_date:%d %b %Y}.",
                           link=url_for("admin.enquiry_detail", enq_id=e.id))
                flash(f"Approved! Visit #{target.visit_number} rescheduled and customer notified.", "success")
        elif ev.pending_action == "add_visit":
            next_num = (len(e.repair_visits) + 1) if getattr(e, "repair_visits", None) else 1
            new_ev = EnquiryVisit(
                inquiry_id=e.id,
                visit_number=next_num,
                scheduled_date=ev.pending_date,
                time_slot=ev.pending_time or "10:00 AM – 01:00 PM",
                status="scheduled",
                notes=ev.pending_reason or "Additional service visit approved by Admin.",
            )
            tech_ids = ev.assigned_technician_ids or ([e.assigned_to_id] if e.assigned_to_id else [])
            new_ev.set_technicians(tech_ids)
            db.session.add(new_ev)
            ev.pending_status = "approved"
            db.session.add(InquiryHistory(
                inquiry_id=e.id,
                action=f"Additional Visit #{next_num} Approved & Scheduled",
                actor_id=current_user.id,
                actor_name=current_user.name,
                details=f"Admin approved additional Visit #{next_num} for {new_ev.scheduled_date:%d %b %Y} ({new_ev.time_slot}). Reason: {ev.pending_reason}",
            ))
            db.session.commit()
            if cust_uid:
                notify(cust_uid, f"Service Visit #{next_num} Scheduled — {e.ref_code}",
                       f"An additional service visit has been scheduled for {new_ev.scheduled_date:%d %b %Y} ({new_ev.time_slot}).",
                       link=url_for("portal.enquiry_detail", enq_id=e.id))
            for t in new_ev.assigned_technicians:
                notify(t.id, f"Visit #{next_num} Approved & Assigned — {e.ref_code}",
                       f"Scheduled for {new_ev.scheduled_date:%d %b %Y} ({new_ev.time_slot}).",
                       link=url_for("admin.enquiry_detail", enq_id=e.id))
            flash(f"Approved! Visit #{next_num} scheduled and customer notified.", "success")

    return redirect(url_for("admin.enquiry_detail", enq_id=e.id))


@admin_bp.route("/enquiry/<int:enq_id>/respond", methods=["POST"])
@login_required
@manager_required
def respond_enquiry(enq_id):
    """Legacy helper for backward compatibility."""
    e = db.session.get(Enquiry, enq_id) or abort(404)
    e.status = "responded"
    db.session.add(InquiryHistory(
        inquiry_id=e.id,
        action="Marked Responded",
        actor_id=current_user.id,
        actor_name=current_user.name,
        details=f"Enquiry marked as responded by {current_user.name}."
    ))
    db.session.commit()
    flash("Marked as responded.", "success")
    return redirect(url_for("admin.enquiries"))


# --------------------------------------------------------------------------- #
# Technician performance dashboard
# --------------------------------------------------------------------------- #
@admin_bp.route("/technician-performance")
@login_required
@manager_required
def technician_performance():
    techs = User.query.filter(User.role.in_(["technician", "admin"])).all()

    stats = []
    for t in techs:
        # All visits assigned to this technician
        all_visits = Visit.query.filter_by(technician_id=t.id).all()
        completed  = [v for v in all_visits if v.status == "completed"]
        pending    = [v for v in all_visits if v.status in ("scheduled", "in_progress")]

        # On-time: completed_date <= scheduled_date (or no scheduled_date)
        on_time = sum(
            1 for v in completed
            if v.scheduled_date and v.completed_date and v.completed_date <= v.scheduled_date
        )

        # Feedback ratings
        feedbacks = VisitFeedback.query.filter_by(
            technician_id=t.id
        ).filter(VisitFeedback.rating_overall != None).all()  # noqa: E711

        avg_overall    = round(sum(f.rating_overall    for f in feedbacks) / len(feedbacks), 1) if feedbacks else None
        avg_quality    = round(sum(f.rating_quality    for f in feedbacks) / len(feedbacks), 1) if feedbacks else None
        avg_behaviour  = round(sum(f.rating_behaviour  for f in feedbacks) / len(feedbacks), 1) if feedbacks else None
        avg_punctuality= round(sum(f.rating_punctuality for f in feedbacks) / len(feedbacks), 1) if feedbacks else None
        avg_communication = round(sum(f.rating_communication for f in feedbacks) / len(feedbacks), 1) if feedbacks else None

        on_time_pct = round(on_time / len(completed) * 100) if completed else None

        stats.append({
            "tech": t,
            "total_visits": len(all_visits),
            "completed": len(completed),
            "pending": len(pending),
            "on_time": on_time,
            "on_time_pct": on_time_pct,
            "feedback_count": len(feedbacks),
            "avg_overall": avg_overall,
            "avg_quality": avg_quality,
            "avg_behaviour": avg_behaviour,
            "avg_punctuality": avg_punctuality,
            "avg_communication": avg_communication,
        })

    # Sort by avg overall rating desc, then by completed visits
    stats.sort(key=lambda s: (s["avg_overall"] or 0, s["completed"]), reverse=True)

    return render_template("admin/technician_performance.html", stats=stats)


# --------------------------------------------------------------------------- #
# #6 — Technician portfolio / self dashboard
# The logged-in technician sees their own performance: sites assigned, work done,
# industry mix, and their average rating from customer feedback. Admins/managers
# can view any technician via ?tech_id=.
# --------------------------------------------------------------------------- #
@admin_bp.route("/my-portfolio")
@login_required
@staff_required
def my_portfolio():
    tech_id = request.args.get("tech_id", type=int)
    if tech_id and (current_user.is_admin or current_user.is_manager):
        tech = db.session.get(User, tech_id) or abort(404)
    else:
        tech = current_user

    visits = Visit.query.filter_by(technician_id=tech.id).all()
    completed = [v for v in visits if v.status == "completed"]
    upcoming = [v for v in visits if v.status in ("scheduled", "in_progress")]

    # Distinct sites (contracts) assigned to this technician
    contracts = {}
    for v in visits:
        if v.contract:
            contracts[v.contract_id] = v.contract
    sites = list(contracts.values())

    # Industry / property-type breakdown
    industries = {}
    for c in sites:
        key = (c.property_type or "Other").strip() or "Other"
        industries[key] = industries.get(key, 0) + 1
    industries = dict(sorted(industries.items(), key=lambda kv: kv[1], reverse=True))

    # Feedback + rating
    feedbacks = (VisitFeedback.query.filter_by(technician_id=tech.id)
                 .filter(VisitFeedback.rating_overall.isnot(None))
                 .order_by(VisitFeedback.created_at.desc()).all())
    avg_overall = round(sum(f.rating_overall for f in feedbacks) / len(feedbacks), 1) if feedbacks else None

    def _avg(attr):
        vals = [getattr(f, attr) for f in feedbacks if getattr(f, attr) is not None]
        return round(sum(vals) / len(vals), 1) if vals else None

    dims = {
        "Quality": _avg("rating_quality"),
        "Behaviour": _avg("rating_behaviour"),
        "Punctuality": _avg("rating_punctuality"),
        "Communication": _avg("rating_communication"),
    }
    recent_comments = [f for f in feedbacks if (f.comment or "").strip()][:5]

    # On-time completion rate
    on_time = sum(1 for v in completed
                  if v.scheduled_date and v.completed_date and v.completed_date <= v.scheduled_date)
    on_time_pct = round(on_time / len(completed) * 100) if completed else None

    # Site-wise visit log (most recent first) with check-in/out
    visit_log = sorted(visits, key=lambda v: (v.scheduled_date or date.min), reverse=True)

    return render_template("admin/my_portfolio.html",
                           tech=tech, sites=sites, visits=visits,
                           completed=completed, upcoming=upcoming,
                           industries=industries, feedbacks=feedbacks,
                           avg_overall=avg_overall, dims=dims,
                           recent_comments=recent_comments,
                           on_time_pct=on_time_pct, visit_log=visit_log)


# --------------------------------------------------------------------------- #
# Trigger feedback email (called after visit marked completed)
# --------------------------------------------------------------------------- #
def _maybe_issue_certificate(visit: Visit) -> None:
    """Issue an AMC Fire Safety Certificate when visit 4 is marked completed.

    Once issued the flag is set permanently on the contract so the notification
    fires only once, even if a visit is accidentally re-saved as completed.
    """
    c = visit.contract
    if not c or c.certificate_issued:
        return
    # Fire when visit_number 4 is the one being completed, or when it was
    # already completed and we now have >= 4 completed visits.
    completed = sum(1 for v in c.visits if v.status == "completed")
    if completed < (c.total_visits or 4):
        return
    # Mark issued
    from datetime import datetime as _dt
    c.certificate_issued = True
    c.certificate_issued_at = _dt.utcnow()
    # Journey event
    if c.customer_id:
        db.session.add(CustomerJourneyEvent(
            customer_id=c.customer_id, event_type="certificate_issued",
            description=f"Framed Fire Safety Certificate issued for {c.reference} after {completed} completed visits.",
            ref_type="contract", ref_id=c.id))
        notify(c.customer_id,
               "Your AMC Fire Safety Certificate is ready!",
               f"Congratulations! {c.reference} has completed its 4th service visit. "
               "Your framed fire safety compliance certificate is now available. View or download it from your portal.",
               link=url_for("portal.contract", contract_id=c.id) + "?chime=1&celebrate=1")
    # Also notify staff
    notify_staff("AMC certificate issued",
                 f"{c.reference} completed 4 visits — framed certificate issued.",
                 link=url_for("admin.contract", contract_id=c.id))


def _trigger_feedback(visit: Visit) -> None:
    """Create a VisitFeedback stub and send the feedback email to the customer."""
    import secrets
    if not visit.contract or not visit.contract.customer_id:
        return
    # Don't create a second one if already exists
    if VisitFeedback.query.filter_by(visit_id=visit.id).first():
        return

    token = secrets.token_urlsafe(32)
    fb = VisitFeedback(
        visit_id=visit.id,
        customer_id=visit.contract.customer_id,
        technician_id=visit.technician_id,
        token=token,
    )
    db.session.add(fb)
    db.session.flush()

    # Build the full URL for the email
    from flask import url_for
    feedback_url = url_for("public.visit_feedback", token=token, _external=True)
    send_feedback_request(visit, token)


# ─────────────────────────────────────────────────────────────────
# Wave 6 — Financial dashboard (contract + visit-quote payments)
# ─────────────────────────────────────────────────────────────────
@admin_bp.route("/financials")
@login_required
@manager_required
def financials():
    """Contract-wise payment tracking: the AMC fee plus every visit-linked
    material quotation, each with paid/unpaid status and date."""
    contracts = Contract.query.filter(Contract.status.in_(["active", "expired"]))\
        .order_by(Contract.created_at.desc()).all()
    rows = []
    tot_contract_billed = tot_contract_paid = 0
    tot_quote_billed = tot_quote_paid = 0
    for c in contracts:
        vquotes = [q for q in c.quotations if q.visit_id and q.status == "approved"]
        c_paid = c.payment_status == "paid"
        tot_contract_billed += c.price or 0
        if c_paid:
            tot_contract_paid += c.price or 0
        q_billed = sum(q.total for q in vquotes)
        q_paid = sum(q.total for q in vquotes if q.is_paid)
        tot_quote_billed += q_billed
        tot_quote_paid += q_paid
        rows.append({"c": c, "c_paid": c_paid, "vquotes": vquotes,
                     "q_billed": q_billed, "q_paid": q_paid})
    totals = {
        "contract_billed": tot_contract_billed, "contract_paid": tot_contract_paid,
        "quote_billed": tot_quote_billed, "quote_paid": tot_quote_paid,
        "grand_billed": tot_contract_billed + tot_quote_billed,
        "grand_paid": tot_contract_paid + tot_quote_paid,
        "outstanding": (tot_contract_billed + tot_quote_billed)
                       - (tot_contract_paid + tot_quote_paid),
    }
    return render_template("admin/financials.html", rows=rows, totals=totals)


# ─────────────────────────────────────────────────────────────────
# Wave 3 — Visit Calendar
# ─────────────────────────────────────────────────────────────────

@admin_bp.route("/calendar")
@login_required
@staff_required
def calendar():
    """Monthly calendar view of all scheduled visits."""
    import calendar as _cal
    year  = request.args.get("year",  type=int, default=date.today().year)
    month = request.args.get("month", type=int, default=date.today().month)
    # Clamp
    if month < 1:  month = 12; year -= 1
    if month > 12: month = 1;  year += 1

    first_day = date(year, month, 1)
    last_day  = date(year, month, _cal.monthrange(year, month)[1])

    visits = (Visit.query
              .filter(Visit.scheduled_date >= first_day,
                      Visit.scheduled_date <= last_day)
              .order_by(Visit.scheduled_date)
              .all())

    # Group visits by day number
    by_day = {}
    for v in visits:
        day = v.scheduled_date.day
        by_day.setdefault(day, []).append(v)

    # Group scheduled maintenance tasks / complaints by day number
    scheduled_tickets = (SupportTicket.query
                         .filter(SupportTicket.scheduled_date >= first_day,
                                 SupportTicket.scheduled_date <= last_day)
                         .all())
    by_day_tickets = {}
    for t in scheduled_tickets:
        by_day_tickets.setdefault(t.scheduled_date.day, []).append(t)

    # Build calendar grid (list of weeks, each week = 7 day numbers / 0=blank)
    cal_grid = _cal.monthcalendar(year, month)
    month_name = first_day.strftime("%B %Y")
    prev_month = (month - 1) or 12
    prev_year  = year - 1 if month == 1 else year
    next_month = (month % 12) + 1
    next_year  = year + 1 if month == 12 else year

    return render_template("admin/calendar.html",
                           cal_grid=cal_grid, by_day=by_day,
                           by_day_tickets=by_day_tickets,
                           scheduled_tickets=scheduled_tickets,
                           month_name=month_name, year=year, month=month,
                           prev_month=prev_month, prev_year=prev_year,
                           next_month=next_month, next_year=next_year)


# ─────────────────────────────────────────────────────────────────
# Wave 3 — Analytics Dashboard
# ─────────────────────────────────────────────────────────────────

@admin_bp.route("/analytics")
@login_required
@staff_required
def analytics():
    """KPI analytics: contract revenue, visit completion, equipment health."""
    from sqlalchemy import func
    total_contracts  = Contract.query.count()
    active_contracts = Contract.query.filter_by(status="active").count()
    pending          = Contract.query.filter_by(status="pending").count()
    total_revenue    = db.session.query(func.sum(Contract.price))\
                         .filter(Contract.status.in_(["active", "expired"])).scalar() or 0
    total_visits     = Visit.query.count()
    completed_visits = Visit.query.filter_by(status="completed").count()
    completion_rate  = round(completed_visits / total_visits * 100) if total_visits else 0
    overdue_equip    = Equipment.query.filter(
                         Equipment.next_refill_date < date.today()).count()
    total_customers  = User.query.filter_by(role="customer").count()
    open_emergencies = ServiceRequest.query.filter(
                         ServiceRequest.request_type == "emergency",
                         ServiceRequest.status.notin_(["resolved", "closed"])).count()
    open_refills     = RefillOrder.query.filter(
                         RefillOrder.status.notin_(["completed", "cancelled"])).count()

    # Monthly contract activations (last 6 months)
    from datetime import datetime as _dt
    monthly = []
    for i in range(5, -1, -1):
        mo = date.today().replace(day=1)
        for _ in range(i):
            mo = (mo - timedelta(days=1)).replace(day=1)
        nxt = date(mo.year + (mo.month // 12), (mo.month % 12) + 1, 1)
        count = Contract.query.filter(
            Contract.created_at >= _dt.combine(mo, _dt.min.time()),
            Contract.created_at <  _dt.combine(nxt, _dt.min.time()),
        ).count()
        monthly.append({"label": mo.strftime("%b %Y"), "count": count})

    return render_template("admin/analytics.html",
                           total_contracts=total_contracts,
                           active_contracts=active_contracts,
                           pending=pending,
                           total_revenue=total_revenue,
                           completion_rate=completion_rate,
                           completed_visits=completed_visits,
                           total_visits=total_visits,
                           overdue_equip=overdue_equip,
                           total_customers=total_customers,
                           open_emergencies=open_emergencies,
                           open_refills=open_refills,
                           monthly=monthly)


# --------------------------------------------------------------------------- #
# Support Tickets / Complaints (staff side)
# --------------------------------------------------------------------------- #

@admin_bp.route("/tickets")
@login_required
@staff_required
def tickets():
    """List all support tickets & site backlog tasks for staff."""
    SupportTicket.ensure_project_columns()
    is_pure_tech = current_user.is_technician and not (current_user.is_manager or current_user.is_admin)
    status_filter = request.args.get("status", "").strip().lower()
    base_q = SupportTicket.query
    if is_pure_tech:
        base_q = base_q.filter(~or_(
            SupportTicket.contract_id.isnot(None),
            SupportTicket.enquiry_id.isnot(None),
            SupportTicket.complaint_scope.isnot(None),
            SupportTicket.category == "project_complaint",
        ))
    q = base_q

    today = date.today()
    if status_filter == "today":
        q = q.filter(SupportTicket.created_at >= datetime.combine(today, datetime.min.time()))
    elif status_filter == "backlog":
        q = q.filter(SupportTicket.status.in_(["open", "acknowledged"]), SupportTicket.scheduled_date == None)
    elif status_filter == "scheduled":
        q = q.filter(SupportTicket.status.in_(["open", "acknowledged"]), SupportTicket.scheduled_date != None)
    elif status_filter in ("open", "acknowledged", "resolved", "closed"):
        q = q.filter(SupportTicket.status == status_filter)

    all_tickets = q.order_by(SupportTicket.created_at.desc()).all()
    open_count = base_q.filter(
        SupportTicket.status.in_(["open", "acknowledged"])).count()
    today_count = base_q.filter(
        SupportTicket.created_at >= datetime.combine(today, datetime.min.time())).count()
    backlog_count = base_q.filter(
        SupportTicket.status.in_(["open", "acknowledged"]), SupportTicket.scheduled_date == None).count()
    scheduled_count = base_q.filter(
        SupportTicket.status.in_(["open", "acknowledged"]), SupportTicket.scheduled_date != None).count()

    active_contracts = Contract.query.filter(Contract.status.in_(["active", "pending"])).order_by(Contract.site_name).all()
    techs = User.query.filter(User.role.in_(["technician", "admin", "manager"])).all()

    return render_template("admin/tickets.html",
                           tickets=all_tickets, open_count=open_count,
                           today_count=today_count, backlog_count=backlog_count,
                           scheduled_count=scheduled_count,
                           status_filter=status_filter,
                           active_contracts=active_contracts, techs=techs)


@admin_bp.route("/project-complaints")
@login_required
@manager_required
def project_complaints():
    """Dedicated Admin tab for project-level complaints (visit or whole project, against technician/admin, reason & problem)."""
    SupportTicket.ensure_project_columns()
    scope_filter = request.args.get("scope", "").strip().lower()
    against_filter = request.args.get("against", "").strip().lower()
    status_filter = request.args.get("status", "").strip().lower()

    base_q = SupportTicket.query.filter(
        or_(
            SupportTicket.contract_id.isnot(None),
            SupportTicket.enquiry_id.isnot(None),
            SupportTicket.complaint_scope.isnot(None),
            SupportTicket.category == "project_complaint",
        )
    )
    q = base_q
    if scope_filter in ("visit", "whole_project"):
        q = q.filter(SupportTicket.complaint_scope == scope_filter)
    if against_filter in ("technician", "admin", "both", "service_quality", "other"):
        q = q.filter(SupportTicket.complaint_against == against_filter)
    if status_filter in ("open", "acknowledged", "resolved", "closed"):
        q = q.filter(SupportTicket.status == status_filter)

    items = q.order_by(SupportTicket.created_at.desc()).all()
    all_proj = base_q.all()
    counts = {
        "total": len(all_proj),
        "open": sum(1 for t in all_proj if t.status in ("open", "acknowledged")),
        "visit": sum(1 for t in all_proj if t.complaint_scope == "visit"),
        "whole_project": sum(1 for t in all_proj if t.complaint_scope == "whole_project"),
        "technician": sum(1 for t in all_proj if t.complaint_against in ("technician", "both")),
        "admin": sum(1 for t in all_proj if t.complaint_against in ("admin", "both")),
    }
    return render_template(
        "admin/project_complaints.html",
        tickets=items,
        counts=counts,
        scope_filter=scope_filter,
        against_filter=against_filter,
        status_filter=status_filter,
    )


@admin_bp.route("/ticket/new", methods=["POST"])
@login_required
@staff_required
def ticket_create():
    """Manual complaint / maintenance work backlog entry by manager or staff."""
    f = request.form
    title = (f.get("title") or "").strip()
    description = (f.get("description") or "").strip()
    if not title:
        flash("Please provide a title or work summary.", "warning")
        return redirect(url_for("admin.tickets"))

    contract_id = f.get("contract_id", type=int) or None
    c = db.session.get(Contract, contract_id) if contract_id else None
    customer_id = c.customer_id if c else None
    if not customer_id:
        customer_id = current_user.id

    category = (f.get("category") or "complaint").strip()
    source = (f.get("source") or "diary").strip()
    site_name = (f.get("site_name") or (c.site_name if c else "")).strip() or None
    caller_name = (f.get("caller_name") or (c.applicant_name if c else "")).strip() or None
    caller_phone = (f.get("caller_phone") or (c.applicant_phone if c else "")).strip() or None
    priority = (f.get("priority") or "normal").strip()

    tech_id = f.get("assigned_to_id", type=int) or None
    date_str = (f.get("scheduled_date") or "").strip()
    sched_date = datetime.strptime(date_str, "%Y-%m-%d").date() if date_str else None

    t = SupportTicket(
        customer_id=customer_id,
        contract_id=contract_id,
        title=title,
        description=description or f"Logged from {source}: {title}",
        category=category,
        source=source,
        site_name=site_name,
        caller_name=caller_name,
        caller_phone=caller_phone,
        priority=priority,
        assigned_to_id=tech_id,
        scheduled_date=sched_date,
        status="open"
    )
    db.session.add(t)
    if customer_id:
        db.session.flush()
        db.session.add(CustomerJourneyEvent(
            customer_id=customer_id,
            event_type="complaint_filed",
            description=f"Complaint registered: {t.reference} — {t.title}",
            ref_type="ticket",
            ref_id=t.id,
            created_by_id=current_user.id,
            created_at=t.created_at,
        ))
    db.session.commit()

    if tech_id and sched_date:
        notify(tech_id, f"Work Task Assigned: {t.reference}",
               f"Assigned task: '{title}' scheduled for {sched_date.strftime('%d %b %Y')}.",
               link=url_for("admin.ticket_detail", ticket_id=t.id))
        flash(f"{t.reference} logged and scheduled for {sched_date.strftime('%d %b %Y')}.", "success")
    else:
        flash(f"{t.reference} saved to Maintenance Backlog. You can assign and take into calendar when team is free.", "success")

    return redirect(url_for("admin.tickets"))


@admin_bp.route("/ticket/<int:ticket_id>", methods=["GET", "POST"])
@login_required
@staff_required
def ticket_detail(ticket_id):
    """View and respond to a support ticket."""
    SupportTicket.ensure_project_columns()
    t = db.session.get(SupportTicket, ticket_id) or abort(404)
    is_pure_tech = current_user.is_technician and not (current_user.is_manager or current_user.is_admin)
    if is_pure_tech and (t.contract_id or t.enquiry_id or t.complaint_scope or t.category == "project_complaint"):
        flash("Project-specific complaints are reserved for management.", "warning")
        return redirect(url_for("admin.tickets"))

    if request.method == "POST":
        if is_pure_tech:
            flash("Only managers or admins can reply to or update complaints.", "warning")
            return redirect(url_for("admin.ticket_detail", ticket_id=t.id))
        action = request.form.get("action")

        if action == "acknowledge":
            reply = request.form.get("staff_reply", "").strip()
            t.status = "acknowledged"
            t.staff_reply = reply or "We have received your complaint and are looking into it."
            t.replied_by_id = current_user.id
            t.replied_at = datetime.utcnow()
            db.session.commit()
            # Notify customer
            if t.customer_id:
                notify(t.customer_id,
                       f"Complaint {t.reference} acknowledged",
                       t.staff_reply[:120],
                       link=url_for("portal.ticket_detail", ticket_id=t.id))
            flash(f"{t.reference} acknowledged and customer notified.", "success")

        elif action == "resolve":
            reply = request.form.get("staff_reply", "").strip()
            t.status = "resolved"
            t.staff_reply = reply or t.staff_reply
            t.replied_by_id = current_user.id
            t.replied_at = t.replied_at or datetime.utcnow()
            t.resolved_at = datetime.utcnow()
            t.resolved_by_id = current_user.id
            if t.customer_id:
                db.session.add(CustomerJourneyEvent(
                    customer_id=t.customer_id,
                    event_type="complaint_resolved",
                    description=f"Complaint resolved: {t.reference} — {t.title}",
                    ref_type="ticket",
                    ref_id=t.id,
                    created_by_id=current_user.id,
                ))
            db.session.commit()
            if t.customer_id:
                notify(t.customer_id,
                       f"Complaint {t.reference} resolved",
                       (reply or "Your complaint has been resolved.")[:120],
                       link=url_for("portal.ticket_detail", ticket_id=t.id))
            flash(f"{t.reference} marked resolved.", "success_chime")

        elif action == "assign_schedule":
            tech_id = request.form.get("assigned_to_id", type=int) or None
            date_str = (request.form.get("scheduled_date") or "").strip()
            sched_date = datetime.strptime(date_str, "%Y-%m-%d").date() if date_str else None
            t.assigned_to_id = tech_id
            t.scheduled_date = sched_date
            if tech_id and sched_date and t.status == "open":
                t.status = "acknowledged"
            db.session.commit()
            if tech_id:
                notify(tech_id, f"Work Task Scheduled: {t.reference}",
                       f"Task '{t.title}' scheduled for {sched_date.strftime('%d %b %Y') if sched_date else 'TBD'}.",
                       link=url_for("admin.ticket_detail", ticket_id=t.id))
            flash(f"{t.reference} updated in schedule.", "success")

        elif action == "close":
            t.status = "closed"
            db.session.commit()
            if t.customer_id:
                notify(t.customer_id,
                       f"Complaint {t.reference} closed",
                       f"Complaint '{t.title}' has been closed. Tap to view details.",
                       link=url_for("portal.ticket_detail", ticket_id=t.id))
            flash(f"{t.reference} closed.", "info")

        return redirect(url_for("admin.ticket_detail", ticket_id=t.id))

    users = User.query.filter(User.role.in_(["technician", "admin", "manager"])).all()
    return render_template("admin/ticket_detail.html", ticket=t, users=users)


# --------------------------------------------------------------------------- #
# Technician Day Plan
# --------------------------------------------------------------------------- #

@admin_bp.route("/my-plan")
@admin_bp.route("/day-plan")
@login_required
@staff_required
def day_plan():
    """Today's, tomorrow's, and this week's visits + inspections assigned to the logged-in technician."""
    _ensure_tech_tables()
    tomorrow = date.today() + timedelta(days=1)
    today    = date.today()
    week_end = today + timedelta(days=7)

    # 1. Maintenance Visits (Visit) — 1 query instead of 3, with eager-loaded contract/customer
    visit_q = Visit.query.options(
        joinedload(Visit.contract).joinedload(Contract.customer)
    ).filter(
        Visit.scheduled_date >= today,
        Visit.scheduled_date <= week_end,
        Visit.status.in_(["scheduled", "in_progress"]),
    )
    if not current_user.is_manager:
        visit_q = visit_q.filter(or_(
            Visit.technician_id == current_user.id,
            Visit.technicians.any(User.id == current_user.id),
        ))
    all_visits = visit_q.order_by(Visit.scheduled_date).all()
    today_visits = [v for v in all_visits if v.scheduled_date == today]
    tomorrow_visits = [v for v in all_visits if v.scheduled_date == tomorrow]
    week_visits = [v for v in all_visits if v.scheduled_date > tomorrow]

    # 2. Inquiries assigned for site inspection (Enquiry) — 1 query instead of 4
    active_enq_status = ["assigned", "site_visit_scheduled", "site_visit_in_progress", "new"]
    enq_base = Enquiry.query.filter(Enquiry.status.in_(active_enq_status))
    if not current_user.is_manager:
        enq_base = enq_base.filter(Enquiry.assigned_to_id == current_user.id)
    all_enqs = enq_base.filter(
        or_(Enquiry.visit_scheduled_date.is_(None), Enquiry.visit_scheduled_date <= week_end)
    ).order_by(Enquiry.created_at.desc()).all()
    today_enquiries = [e for e in all_enqs if e.visit_scheduled_date == today]
    tomorrow_enquiries = [e for e in all_enqs if e.visit_scheduled_date == tomorrow]
    week_enquiries = sorted(
        [e for e in all_enqs if e.visit_scheduled_date and tomorrow < e.visit_scheduled_date <= week_end],
        key=lambda e: e.visit_scheduled_date,
    )
    pending_enquiries = [e for e in all_enqs if not e.visit_scheduled_date or e.visit_scheduled_date < today]

    # 3. AMC Lead Inspections (Contract) — 1 query instead of 4
    lead_stages = ["new", "inspection_scheduled"]
    lead_base = Contract.query.filter(Contract.lead_stage.in_(lead_stages))
    if not current_user.is_manager:
        lead_base = lead_base.filter(Contract.inspection_technician_id == current_user.id)
    all_leads = lead_base.filter(
        or_(Contract.inspection_scheduled_date.is_(None), Contract.inspection_scheduled_date <= week_end)
    ).order_by(Contract.created_at.desc()).all()
    today_leads = [c for c in all_leads if c.inspection_scheduled_date == today]
    tomorrow_leads = [c for c in all_leads if c.inspection_scheduled_date == tomorrow]
    week_leads = sorted(
        [c for c in all_leads if c.inspection_scheduled_date and tomorrow < c.inspection_scheduled_date <= week_end],
        key=lambda c: c.inspection_scheduled_date,
    )
    pending_leads = [c for c in all_leads if not c.inspection_scheduled_date or c.inspection_scheduled_date < today]

    return render_template("admin/day_plan.html",
                           today_visits=today_visits,
                           tomorrow_visits=tomorrow_visits,
                           week_visits=week_visits,
                           today_enquiries=today_enquiries,
                           tomorrow_enquiries=tomorrow_enquiries,
                           week_enquiries=week_enquiries,
                           pending_enquiries=pending_enquiries,
                           today_leads=today_leads,
                           tomorrow_leads=tomorrow_leads,
                           week_leads=week_leads,
                           pending_leads=pending_leads,
                           tomorrow=tomorrow, today=today)


@admin_bp.route("/visit/<int:visit_id>/confirm", methods=["POST"])
@login_required
@staff_required
def confirm_visit(visit_id):
    """Technician accepts or rejects a visit in their day plan."""
    _ensure_tech_tables()
    v = db.session.get(Visit, visit_id) or abort(404)
    if current_user.id not in v.assigned_technician_ids:
        abort(403)

    action = request.form.get("action")
    note   = request.form.get("note", "").strip()

    if action == "accept":
        v.technician_confirmed = True
        v.technician_note = note or None
        db.session.commit()
        # Notify ops/admin
        notify_staff(
            f"{v.label} accepted by {current_user.name}",
            f"{v.label} for {v.contract.reference} on "
            f"{v.scheduled_date.strftime('%d %b %Y')} confirmed.",
            link=url_for("admin.visit", visit_id=v.id),
        )
        flash(f"{v.label} accepted.", "success")

    elif action == "reject":
        v.technician_confirmed = False
        v.technician_note = note
        db.session.commit()
        # Notify all admins so they can reassign
        notify_staff(
            f"{v.label} rejected by {current_user.name}",
            f"{v.label} for {v.contract.reference} on "
            f"{v.scheduled_date.strftime('%d %b %Y')} was rejected"
            f"{': ' + note if note else ''}. Please reassign.",
            link=url_for("admin.visit", visit_id=v.id),
        )
        flash(f"{v.label} rejected — ops team notified to reassign.", "warning")

    return redirect(url_for("admin.day_plan"))


# =========================================================================== #
# Wave 11 — Renewal pipeline & one-click clone/renew
# =========================================================================== #
@admin_bp.route("/renewals")
@login_required
@manager_required
def renewals():
    """Contracts approaching expiry (90/60/30) or expired, not yet renewed."""
    from ..reminders import renewal_reminders
    items = renewal_reminders()
    return render_template("admin/renewals.html", items=items)


def _clone_contract_for_renewal(src, quote=True):
    """Create a new PENDING contract copying the site/plan/equipment/contact of
    `src`, linked back via renewed_from_id. Optionally auto-create an AMC
    ServiceQuotation (as the public apply flow does). Returns the new Contract."""
    plan = src.plan
    nc = Contract(
        plan_id=src.plan_id,
        customer_id=src.customer_id,
        status="pending",
        site_name=src.site_name,
        site_address=src.site_address,
        area=src.area,
        applicant_name=(src.customer.name if src.customer else src.applicant_name),
        applicant_phone=(src.customer.phone if src.customer else src.applicant_phone),
        applicant_email=(src.customer.email if src.customer else src.applicant_email),
        property_type=src.property_type,
        total_visits=src.total_visits,
        price=(plan.price if plan else src.price),
        payment_mode=src.payment_mode,
        renewed_from_id=src.id,
        application_notes=f"Renewal of {src.reference}",
    )
    db.session.add(nc)
    db.session.flush()

    # Copy equipment register forward (fresh refill schedule kept as-is)
    for e in src.equipment:
        db.session.add(Equipment(
            contract_id=nc.id, name=e.name, equip_type=e.equip_type,
            location=e.location, serial_no=e.serial_no,
            install_date=e.install_date, last_refill_date=e.last_refill_date,
            refill_interval_months=e.refill_interval_months,
            next_refill_date=e.next_refill_date))

    sq = None
    if quote:
        price_val = float(plan.price) if plan else float(src.price or 15000)
        sq = ServiceQuotation(
            service_type="amc",
            customer_name=nc.applicant_name,
            customer_phone=nc.applicant_phone,
            customer_email=nc.applicant_email,
            project_name=nc.site_name,
            customer_address=nc.site_address,
            status="sent", sent_at=datetime.utcnow(),
            contract_id=nc.id, customer_id=nc.customer_id,
            gst_percent=18.0, valid_days=15,
            notes=f"Annual renewal quotation for {src.reference}.",
        )
        sq.generate_number()
        db.session.add(sq)
        db.session.flush()
        detail = (f"{plan.visits_per_year} maintenance visits/year | {plan.response_time} response time"
                  if plan else f"{nc.total_visits or 4} maintenance visits/year")
        plan_name = plan.name if plan else "Comprehensive Fire Safety AMC"
        db.session.add(ServiceQuotationItem(
            quotation_id=sq.id, category="AMC Services",
            description=f"{plan_name} — AMC Renewal ({src.reference})\n{detail}",
            unit="Year", quantity=1.0, rate=price_val, sort_order=1))
    db.session.commit()
    return nc, sq


@admin_bp.route("/contract/<int:contract_id>/renew", methods=["POST"])
@login_required
@manager_required
def renew_contract(contract_id):
    src = db.session.get(Contract, contract_id) or abort(404)
    nc, sq = _clone_contract_for_renewal(src, quote=True)
    if nc.customer_id:
        db.session.add(CustomerJourneyEvent(
            customer_id=nc.customer_id, event_type="quote_sent",
            description=f"Renewal quotation raised for {src.reference} → {nc.reference}",
            ref_type="service_quotation", ref_id=(sq.id if sq else None),
            created_by_id=current_user.id if (current_user and current_user.is_authenticated) else None))
        db.session.commit()
        notify(nc.customer_id, "Your AMC renewal is ready",
               f"We've prepared a renewal quote for {src.reference}. "
               f"Review and accept it to continue your cover.",
               link=(url_for("portal.service_quotation", sq_id=sq.id) if sq
                     else url_for("portal.contract", contract_id=nc.id)))
    flash(f"Renewal {nc.reference} created from {src.reference}"
          + (f" with quote {sq.reference} — share it with the client below." if sq else "."),
          "success_chime")
    # Straight to the shareable quote page (copy-link / WhatsApp / QR) so staff
    # can send it to the client in the same click, instead of an extra hop
    # through the contract page first.
    if sq:
        return redirect(url_for("sq.detail_quotation", sq_id=sq.id))
    return redirect(url_for("admin.contract", contract_id=nc.id))


# =========================================================================== #
# Wave 11 — Visit check-in / check-out (proof of visit)
# =========================================================================== #
@admin_bp.route("/visit/<int:visit_id>/checkin", methods=["POST"])
@login_required
@staff_required
def visit_checkin(visit_id):
    v = db.session.get(Visit, visit_id) or abort(404)
    # #6 — geofence: if the site has a stored GPS location, the technician must be
    # within 100 m to check in. Sites without coordinates are not blocked.
    lat = (request.form.get("lat") or "").strip()
    lng = (request.form.get("lng") or "").strip()
    c = v.contract
    note = (request.form.get("checkin_note", "") or "").strip()
    if c and c.latitude and c.longitude and lat and lng:
        from ..utils import meters_between
        dist = meters_between(lat, lng, c.latitude, c.longitude)
        if dist is not None and dist > 100:
            flash(f"You appear to be about {int(dist)} m from the site. You must be "
                  f"within 100 m of the site to check in.", "warning")
            return redirect(url_for("admin.visit", visit_id=v.id))
        if dist is not None:
            note = (note + " " if note else "") + f"[GPS {lat},{lng} · {int(dist)}m from site]"
    elif lat and lng:
        note = (note + " " if note else "") + f"[GPS {lat},{lng}]"
    v.checkin_at = datetime.utcnow()
    v.checkin_note = note or None
    if v.status == "scheduled":
        v.status = "in_progress"
    db.session.commit()
    if v.contract and v.contract.customer_id:
        notify(v.contract.customer_id, "Your technician has arrived",
               f"{v.technician.name if v.technician else 'Your technician'} checked in "
               f"for {v.label} at {v.contract.reference} at {v.checkin_at:%H:%M}.",
               link=url_for("portal.contract", contract_id=v.contract_id))
    flash(f"Checked in for {v.label} at {v.checkin_at:%H:%M}.", "success")
    return redirect(url_for("admin.visit", visit_id=v.id))


@admin_bp.route("/visit/<int:visit_id>/checkout", methods=["POST"])
@login_required
@staff_required
def visit_checkout(visit_id):
    v = db.session.get(Visit, visit_id) or abort(404)
    # Step 10 note: Checkout requires service report (scan/upload/checklist/work done) to be attached
    has_report = bool(v.service_report_path or (v.checklist_items and v.checklist_items.count() > 0) or v.work_done or (v.photos and v.photos.count() > 0))
    if not has_report:
        flash("Checkout cannot be completed yet: please attach or scan the service report, or complete the online checklist report so it can be shared with the client.", "warning")
        return redirect(url_for("admin.visit", visit_id=v.id))

    if not v.checkin_at:
        v.checkin_at = datetime.utcnow()
    v.checkout_at = datetime.utcnow()
    db.session.commit()
    if v.contract and v.contract.customer_id:
        notify(v.contract.customer_id, "Your technician has completed site work & checked out",
               f"{v.technician.name if v.technician else 'Your technician'} checked out "
               f"after {v.label} at {v.contract.reference} — on site "
               f"{v.onsite_duration_label or '0m'} ({v.checkin_at:%H:%M}–{v.checkout_at:%H:%M}). "
               f"Your service report is ready for your review.",
               link=url_for("portal.visit", visit_id=v.id))
    flash(f"Checked out — on site {v.onsite_duration_label or '0m'}. Report shared with client.", "success")
    return redirect(url_for("admin.visit", visit_id=v.id))


# =========================================================================== #
# Wave 11 — Photo-based defect reports
# =========================================================================== #
@admin_bp.route("/tech/leaving/<kind>/<int:target_id>", methods=["POST"])
@login_required
@staff_required
def tech_leaving(kind, target_id):
    """Technician marks that they are leaving now for a visit/inspection; notifies the customer."""
    tech_name = current_user.name or "Your technician"
    customer_id = None
    title = None
    body = None
    link = None
    label = "visit"

    def _find_customer_id(cid=None, phone=None):
        if cid:
            return cid
        if phone:
            u = User.query.filter_by(phone=phone).first()
            if u:
                return u.id
        return None

    if kind == "visit":
        v = db.session.get(Visit, target_id) or abort(404)
        c = v.contract
        label = f"{v.label} ({c.reference})" if c else v.label
        customer_id = _find_customer_id(c.customer_id if c else None, c.applicant_phone if c else None)
        title = f"Technician is on the way — {v.label}"
        body = f"{tech_name} is leaving now for your {v.label} at {c.reference if c else 'your site'}."
        link = url_for("portal.contract", contract_id=c.id) if c else url_for("portal.dashboard")
    elif kind == "enquiry":
        e = db.session.get(Enquiry, target_id) or abort(404)
        label = f"Site Inspection ({e.ref_code})"
        customer_id = _find_customer_id(e.customer_id, e.phone)
        title = f"Technician is on the way — {e.ref_code}"
        body = f"{tech_name} is leaving now for your site inspection ({e.ref_code})."
        link = url_for("portal.enquiry_detail", enq_id=e.id)
        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action="Technician Leaving for Site Inspection",
            actor_id=current_user.id,
            actor_name=tech_name,
            details=f"{tech_name} marked that they are leaving for the site inspection.",
        ))
        db.session.commit()
    elif kind == "lead":
        c = db.session.get(Contract, target_id) or abort(404)
        label = f"AMC Inspection ({c.reference})"
        customer_id = _find_customer_id(c.customer_id, c.applicant_phone)
        title = f"Technician is on the way — {c.reference}"
        body = f"{tech_name} is leaving now for your AMC site inspection at {c.site_name or c.applicant_name or c.reference}."
        link = url_for("portal.contract", contract_id=c.id)
    elif kind == "repair_visit":
        ev = db.session.get(EnquiryVisit, target_id) or abort(404)
        e = ev.inquiry
        label = f"Repair Visit #{ev.visit_number}" + (f" ({e.ref_code})" if e else "")
        customer_id = _find_customer_id(e.customer_id if e else None, e.phone if e else None)
        title = f"Technician is on the way — Repair Visit #{ev.visit_number}" + (f" ({e.ref_code})" if e else "")
        body = f"{tech_name} is leaving now for Repair Visit #{ev.visit_number}" + (f" ({e.ref_code})." if e else ".")
        link = url_for("portal.enquiry_detail", enq_id=e.id) if e else url_for("portal.dashboard")
        if e:
            db.session.add(InquiryHistory(
                inquiry_id=e.id,
                action=f"Technician Leaving for Repair Visit #{ev.visit_number}",
                actor_id=current_user.id,
                actor_name=tech_name,
                details=f"{tech_name} marked that they are leaving for Repair Visit #{ev.visit_number}.",
            ))
            db.session.commit()
    else:
        abort(404)

    if customer_id:
        notify(customer_id, title=title, body=body, link=link)
        flash(f"Customer notified that you are leaving for {label}.", "success")
    else:
        flash(f"Marked as leaving for {label}. (No linked customer portal account found to notify.)", "info")

    return redirect(request.referrer or url_for("admin.day_plan"))


@admin_bp.route("/visit/<int:visit_id>/defect", methods=["POST"])
@login_required
@staff_required
def visit_defect_add(visit_id):
    v = db.session.get(Visit, visit_id) or abort(404)
    f = request.form
    name = (f.get("equipment_name") or "").strip()
    if not name:
        flash("Name the faulty equipment to log a defect.", "warning")
        return redirect(url_for("admin.visit", visit_id=v.id))
    photo = save_upload(request.files.get("defect_photo"),
                        f"defects/visit{v.id}", {"png", "jpg", "jpeg", "webp"})
    d = VisitDefect(
        visit_id=v.id, contract_id=v.contract_id,
        equipment_name=name, location=f.get("location", "").strip() or None,
        severity=f.get("severity", "medium"),
        description=f.get("description", "").strip() or None,
        photo_path=photo, reported_by_id=current_user.id, status="open")
    db.session.add(d)
    db.session.commit()
    if v.contract and v.contract.customer_id:
        notify(v.contract.customer_id, "A fault was found during your visit",
               f"{d.severity_label} severity: {d.equipment_name}. "
               f"Please review the defect report in your portal.",
               link=url_for("portal.contract", contract_id=v.contract_id))
    flash(f"Defect {d.reference} logged.", "success")
    return redirect(url_for("admin.visit", visit_id=v.id))


@admin_bp.route("/defect/<int:defect_id>/status", methods=["POST"])
@login_required
@staff_required
def defect_status(defect_id):
    d = db.session.get(VisitDefect, defect_id) or abort(404)
    d.status = request.form.get("status", d.status)
    db.session.commit()
    flash(f"Defect {d.reference} marked {d.status}.", "success")
    return redirect(request.referrer or url_for("admin.visit", visit_id=d.visit_id))


# =========================================================================== #
# Wave 11 — Bulk WhatsApp broadcast
# =========================================================================== #
def _broadcast_recipients(audience, value):
    """Resolve (name, phone) tuples for a broadcast audience."""
    seen, out = set(), []

    def _add(name, phone):
        p = (phone or "").strip()
        if p and p not in seen:
            seen.add(p)
            out.append((name or "Customer", p))

    if audience == "all":
        for u in User.query.filter_by(role="customer").all():
            _add(u.name, u.phone)
    elif audience == "active":
        for c in Contract.query.filter_by(status="active").all():
            _add((c.customer.name if c.customer else c.applicant_name),
                 (c.customer.phone if c.customer else c.applicant_phone))
    elif audience == "expiring":
        for c in Contract.query.filter_by(status="active").all():
            if c.renewal_window:
                _add((c.customer.name if c.customer else c.applicant_name),
                     (c.customer.phone if c.customer else c.applicant_phone))
    elif audience == "area" and value:
        for c in Contract.query.filter(Contract.area.ilike(f"%{value}%")).all():
            _add((c.customer.name if c.customer else c.applicant_name),
                 (c.customer.phone if c.customer else c.applicant_phone))
    elif audience == "plan" and value:
        for c in Contract.query.filter_by(plan_id=int(value)).all():
            _add((c.customer.name if c.customer else c.applicant_name),
                 (c.customer.phone if c.customer else c.applicant_phone))
    return out


@admin_bp.route("/broadcasts")
@login_required
@admin_required
def broadcasts():
    items = Broadcast.query.order_by(Broadcast.created_at.desc()).limit(50).all()
    areas = [a[0] for a in db.session.query(Contract.area).distinct().all() if a[0]]
    plans = AMCPlan.query.filter_by(active=True).all()
    return render_template("admin/broadcasts.html", items=items,
                           areas=sorted(areas), plans=plans)


@admin_bp.route("/broadcast/new", methods=["POST"])
@login_required
@admin_required
def broadcast_new():
    f = request.form
    message = (f.get("message") or "").strip()
    if not message:
        flash("Write a message to broadcast.", "warning")
        return redirect(url_for("admin.broadcasts"))
    audience = f.get("audience", "all")
    value = (f.get("audience_value") or "").strip() or None
    recips = _broadcast_recipients(audience, value)
    b = Broadcast(title=f.get("title", "").strip() or None, message=message,
                  audience=audience, audience_value=value,
                  recipient_count=len(recips), created_by_id=current_user.id)
    db.session.add(b)
    db.session.commit()
    flash(f"Broadcast saved — {len(recips)} recipients ready to send.", "success")
    return redirect(url_for("admin.broadcast_send", broadcast_id=b.id))


@admin_bp.route("/broadcast/<int:broadcast_id>/send")
@login_required
@admin_required
def broadcast_send(broadcast_id):
    """Show one wa.me 'Send' link per recipient — the staffer taps each (free, no API)."""
    b = db.session.get(Broadcast, broadcast_id) or abort(404)
    recips = _broadcast_recipients(b.audience, b.audience_value)
    rows = [{"name": n, "phone": p,
             "wa": whatsapp_url(p, b.message.replace("{name}", n))}
            for n, p in recips]
    return render_template("admin/broadcast_send.html", b=b, rows=rows)


# =========================================================================== #
# Wave 11 — Instalment / EMI schedule
# =========================================================================== #
@admin_bp.route("/contract/<int:contract_id>/installments", methods=["POST"])
@login_required
@manager_required
def contract_installments(contract_id):
    _ensure_tech_tables()
    c = db.session.get(Contract, contract_id) or abort(404)
    f = request.form
    n = max(1, min(12, int(f.get("count") or 4)))
    start = (datetime.strptime(f.get("first_due"), "%Y-%m-%d").date()
             if f.get("first_due") else date.today())
    freq_days = {"monthly": 30, "quarterly": 91, "half": 182}.get(
        f.get("frequency", "quarterly"), 91)
    total = int(c.price or 0)
    if total <= 0:
        flash("Set the contract price before creating an instalment plan.", "warning")
        return redirect(url_for("admin.contract", contract_id=c.id))
    # Clear any existing schedule and rebuild
    Installment.query.filter_by(contract_id=c.id).delete()
    per = total // n
    for i in range(n):
        amt = per if i < n - 1 else total - per * (n - 1)   # last picks up rounding
        due = start + timedelta(days=freq_days * i)
        db.session.add(Installment(
            contract_id=c.id, sequence=i + 1, label=f"Instalment {i + 1}",
            amount=amt, due_date=due))
    db.session.commit()
    flash(f"{n}-part instalment plan created for {c.reference}.", "success")
    return redirect(url_for("admin.contract", contract_id=c.id))


@admin_bp.route("/installment/<int:inst_id>/pay", methods=["POST"])
@login_required
@manager_required
def installment_pay(inst_id):
    it = db.session.get(Installment, inst_id) or abort(404)
    it.paid = not it.paid
    it.paid_date = date.today() if it.paid else None
    it.payment_mode = request.form.get("payment_mode", "cash")
    db.session.commit()
    # If all instalments paid, mark contract fee paid
    c = it.contract
    if c and all(x.paid for x in c.installments):
        c.payment_status = "paid"
        if not c.payment_date:
            c.payment_date = date.today()
        db.session.commit()
    flash(f"{it.label} marked {'paid' if it.paid else 'unpaid'}.", "success")
    return redirect(request.referrer or url_for("admin.contract", contract_id=it.contract_id))


# =========================================================================== #
# Wave 11 — Insights / BI dashboard (safety scores, health, forecast, areas)
# =========================================================================== #
@admin_bp.route("/insights")
@login_required
@staff_required
def insights():
    from sqlalchemy import func
    active = Contract.query.filter_by(status="active").all()

    # Property safety scores (lowest first — these need attention)
    safety = sorted(
        [{"c": c, "score": c.safety_score, "grade": c.safety_grade}
         for c in active],
        key=lambda r: r["score"])

    # Customer health scores
    customers = User.query.filter_by(role="customer").all()
    health = []
    for u in customers:
        hs = u.health_score
        if hs is not None:
            health.append({"u": u, "score": hs, "band": u.health_band})
    health.sort(key=lambda r: r["score"])

    # Revenue forecast — confirmed (active fees) vs pipeline (sent/accepted quotes)
    confirmed = sum(int(c.price or 0) for c in active)
    pipeline_quotes = ServiceQuotation.query.filter(
        ServiceQuotation.status.in_(["sent", "viewed", "negotiation_requested", "accepted"])
    ).all()
    pipeline = sum(int(q.grand_total or 0) for q in pipeline_quotes)
    renewals_value = sum(int(c.price or 0) for c in active if c.renewal_window)

    # Area-wise distribution (heat map table)
    area_rows = {}
    for c in active:
        key = (c.area or "Unspecified").strip().title()
        r = area_rows.setdefault(key, {"area": key, "count": 0, "value": 0})
        r["count"] += 1
        r["value"] += int(c.price or 0)
    areas = sorted(area_rows.values(), key=lambda r: r["count"], reverse=True)
    max_area = max((r["count"] for r in areas), default=1)

    return render_template("admin/insights.html",
                           safety=safety, health=health,
                           confirmed=confirmed, pipeline=pipeline,
                           renewals_value=renewals_value,
                           areas=areas, max_area=max_area)

# ─────────────────────────────────────────────────────────────────────────────
# Note E & Notes C/D: On-site cash collection & 45-day delayed payment tracking
# ─────────────────────────────────────────────────────────────────────────────

@admin_bp.route("/visit/<int:visit_id>/collect-cash", methods=["POST"])
@login_required
@staff_required
def visit_collect_cash(visit_id):
    """Technician records cash received on-site (Note E).
    Sets cash_collection_status = 'pending_approval' so manager can confirm 'CASH RECEIVED'."""
    v = db.session.get(Visit, visit_id) or abort(404)
    amount_str = (request.form.get("amount") or "").strip()
    target_type = request.form.get("target_type", "contract")
    quotation_id = request.form.get("quotation_id")
    notes = (request.form.get("notes") or "").strip()

    try:
        amount = float(amount_str)
        if amount <= 0:
            raise ValueError()
    except (ValueError, TypeError):
        flash("Please enter a valid cash amount.", "warning")
        return redirect(url_for("admin.visit", visit_id=v.id))

    if target_type == "quotation" and quotation_id:
        q = db.session.get(Quotation, quotation_id) or abort(404)
        q.cash_collected_amount = amount
        q.cash_collected_by_id = current_user.id
        q.cash_collected_at = datetime.utcnow()
        q.cash_collected_notes = notes
        q.cash_collection_status = "pending_approval"
        target_name = f"Material Quote {q.reference}"
    else:
        c = v.contract
        c.cash_collected_amount = amount
        c.cash_collected_by_id = current_user.id
        c.cash_collected_at = datetime.utcnow()
        c.cash_collected_notes = notes
        c.cash_collection_status = "pending_approval"
        target_name = f"AMC Contract {c.reference}"

    db.session.commit()

    cid = v.contract.customer_id
    if cid:
        db.session.add(CustomerJourneyEvent(
            customer_id=cid,
            event_type="cash_collected_onsite",
            description=f"Technician {current_user.name} recorded ₹{amount:,.0f} cash collected on-site for {target_name}. Pending manager confirmation.",
            ref_type="contract",
            ref_id=v.contract_id,
            created_by_id=current_user.id
        ))
        db.session.commit()

    notify_managers(
        f"Cash Collected on Site: ₹{amount:,.0f}",
        f"Technician {current_user.name} collected ₹{amount:,.0f} cash on-site for {target_name}. Confirm 'CASH RECEIVED' to unlock client portal.",
        link=url_for("admin.contract", contract_id=v.contract_id)
    )

    flash(f"Cash collection of ₹{amount:,.0f} recorded. Manager will confirm 'CASH RECEIVED' in Ops Console.", "success")
    return redirect(url_for("admin.visit", visit_id=v.id))


@admin_bp.route("/contract/<int:contract_id>/confirm-cash-received", methods=["POST"])
@login_required
@manager_required
def confirm_cash_received(contract_id):
    """Manager confirms 'CASH RECEIVED' for on-site cash collected by technician (Note E).
    Marks contract paid, activates contract, unlocks client portal, and cascades to linked quote."""
    if getattr(current_user, "role", "") not in ("manager", "admin"):
        flash("Only a manager or admin can confirm cash receipt.", "danger")
        return redirect(url_for("admin.contract", contract_id=contract_id))

    _ensure_tech_tables()
    c = db.session.get(Contract, contract_id) or abort(404)
    amount = c.cash_collected_amount or c.price or 0
    c.cash_collection_status = "confirmed"
    c.payment_status = "paid"
    c.payment_mode = "cash"
    c.payment_date = date.today()
    if c.status == "pending":
        c.status = "active"

    # Cascade to linked service quotation or material quotation
    if hasattr(c, "amc_quote") and c.amc_quote:
        c.amc_quote.payment_status = "paid"
        c.amc_quote.payment_method = "cash"
        c.amc_quote.payment_marked_at = datetime.utcnow()
        if c.amc_quote.status in ("sent", "viewed", "negotiation_requested"):
            c.amc_quote.status = "accepted"

    for sq in getattr(c, "service_quotations", []):
        if sq.payment_status != "paid":
            sq.payment_status = "paid"
            sq.payment_method = "cash"
            sq.payment_marked_at = datetime.utcnow()
            if sq.status in ("sent", "viewed", "negotiation_requested"):
                sq.status = "accepted"

    # Ensure customer account exists and has access
    if not c.customer_id and c.applicant_phone:
        u = User.query.filter_by(phone=c.applicant_phone).first()
        if not u:
            u = User(role="customer", name=c.applicant_name or "Customer",
                     phone=c.applicant_phone, email=c.applicant_email or None,
                     address=c.site_address)
            db.session.add(u)
            db.session.flush()
        c.customer_id = u.id

    if c.customer_id:
        db.session.add(CustomerJourneyEvent(
            customer_id=c.customer_id,
            event_type="payment_received",
            description=f"Cash payment of ₹{amount:,.0f} confirmed as CASH RECEIVED by Manager {current_user.name}. Portal fully unlocked.",
            ref_type="contract",
            ref_id=c.id,
            created_by_id=current_user.id
        ))
        notify(c.customer_id, "Cash Payment Confirmed",
               f"We've confirmed receipt of ₹{amount:,.0f} cash. Your Northern Star AMC portal is now active.",
               link=url_for("portal.dashboard"))

    db.session.commit()
    flash(f"Cash payment of ₹{amount:,.0f} marked as CASH RECEIVED. Contract {c.reference} is active and customer portal unlocked.", "success")
    return redirect(url_for("admin.contract", contract_id=c.id))


@admin_bp.route("/quotation/<int:quote_id>/confirm-cash-received", methods=["POST"])
@login_required
@manager_required
def quotation_confirm_cash_received(quote_id):
    if getattr(current_user, "role", "") not in ("manager", "admin"):
        flash("Only a manager or admin can confirm cash receipt.", "danger")
        return redirect(request.referrer or url_for("admin.dashboard"))

    q = db.session.get(Quotation, quote_id) or abort(404)
    amount = q.cash_collected_amount or q.total or 0
    q.cash_collection_status = "confirmed"
    q.payment_status = "paid"
    q.payment_mode = "cash"
    q.payment_date = date.today()
    if q.status == "pending":
        q.status = "approved"

    if q.contract and q.contract.customer_id:
        db.session.add(CustomerJourneyEvent(
            customer_id=q.contract.customer_id,
            event_type="payment_received",
            description=f"Cash payment of ₹{amount:,.0f} for {q.reference} confirmed as CASH RECEIVED by {current_user.name}.",
            ref_type="contract",
            ref_id=q.contract_id,
            created_by_id=current_user.id
        ))
        notify(q.contract.customer_id, "Payment confirmed — thank you!",
               f"Cash payment of ₹{amount:,.0f} for material quotation {q.reference} has been confirmed.",
               link=url_for("portal.dashboard"))
        try:
            from ..email_service import send_payment_confirmation
            send_payment_confirmation(q.contract, int(amount), "cash")
        except Exception:
            pass
    db.session.commit()
    flash(f"Cash payment of ₹{amount:,.0f} confirmed as CASH RECEIVED for quotation {q.reference}.", "success")
    return redirect(request.referrer or url_for("admin.visit", visit_id=q.visit_id))


@admin_bp.route("/contract/<int:contract_id>/send-payment-reminder", methods=["POST"])
@login_required
@manager_required
def send_payment_reminder(contract_id):
    """Delayed payment reminder (Notes C & D): Auto-reminders after visit 1 is completed."""
    _ensure_tech_tables()
    c = db.session.get(Contract, contract_id) or abort(404)
    info = c.post_visit_payment_info
    v_num = info.get("visit_number") or 1
    amount = c.price or 0

    if c.customer_id:
        notify(
            c.customer_id,
            "Payment Reminder: AMC Fee Due",
            f"Maintenance visit #{v_num} has been completed for {c.site_name or c.reference}. Please complete the outstanding AMC fee payment of ₹{amount:,.0f}.",
            link=url_for("portal.agreement", contract_id=c.id) if not c.agreement_accepted else url_for("portal.dashboard")
        )
        status_note = "OVERDUE (45-day window expired)" if info.get("is_overdue") else f"Within 45-day window ({info.get('days_remaining')} days left)"
        db.session.add(CustomerJourneyEvent(
            customer_id=c.customer_id,
            event_type="payment_reminder",
            description=f"Payment reminder sent for AMC contract {c.reference} (₹{amount:,.0f}) — {status_note}.",
            ref_type="contract",
            ref_id=c.id,
            created_by_id=current_user.id
        ))
        db.session.commit()

    flash(f"Payment reminder sent to {c.applicant_name or 'customer'}.", "success")
    return redirect(url_for("admin.contract", contract_id=c.id))
