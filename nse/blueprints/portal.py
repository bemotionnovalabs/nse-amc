from datetime import datetime, timedelta, date

import io

from flask import (Blueprint, render_template, request, redirect, url_for,
                   flash, abort, send_from_directory, send_file, current_app)
from flask_login import login_required, current_user
from sqlalchemy import or_
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy.exc import SQLAlchemyError

from ..extensions import db
from ..models import (Contract, Visit, Quotation, ServiceRequest, Payment,
                      Notification, RefillOrder, ServiceQuotation,
                      ServiceQuotationItem, CustomerJourneyEvent, VisitFeedback,
                      Equipment, HealthCheckReport, Referral, SupportTicket,
                      TicketAttachment, AMCPlan, VisitDefect, Enquiry, User)
from ..utils import (customer_required, notify, notify_staff, WAIVER_TEXT,
                     AMC_AGREEMENT_CLAUSES, AMC_AGREEMENT_VERSION, save_upload)
from ..email_service import (send_quote_accepted_alert, send_negotiation_alert)
from ..pdf_generator import (generate_quotation_pdf, generate_health_report_pdf,
                            generate_service_report_pdf, generate_amc_certificate_pdf,
                            generate_material_quotation_pdf)

portal_bp = Blueprint("portal", __name__, url_prefix="/portal")


# Note: Profile completion is guided via banner and new-user onboarding,
# without forcefully bouncing existing customers away from the dashboard.



def _own_contract(contract_id):
    c = db.session.get(Contract, contract_id)
    if not c or c.customer_id != current_user.id:
        abort(404)
    return c


@portal_bp.route("/")
@login_required
@customer_required
def dashboard():
    phone_digits = "".join(filter(str.isdigit, current_user.phone or ""))
    phone_last10 = phone_digits[-10:] if len(phone_digits) >= 10 else phone_digits

    contract_filters = [Contract.customer_id == current_user.id]
    if current_user.phone:
        contract_filters.append(Contract.applicant_phone == current_user.phone)
        if phone_last10:
            contract_filters.append(Contract.applicant_phone.ilike(f"%{phone_last10}%"))
    contracts = Contract.query.options(
        joinedload(Contract.customer),
        selectinload(Contract.visits),
        selectinload(Contract.service_quotations),
    ).filter(or_(*contract_filters)).order_by(Contract.created_at.desc()).all()

    requests_ = ServiceRequest.query.filter_by(customer_id=current_user.id)\
        .order_by(ServiceRequest.created_at.desc()).all()

    # Service quotations (sales proposals) needing the customer's attention.
    # Match by customer_id OR phone so pre-login applications are always found.
    quote_filters = [ServiceQuotation.customer_id == current_user.id]
    if current_user.phone:
        quote_filters.append(ServiceQuotation.customer_phone == current_user.phone)
        if phone_last10:
            quote_filters.append(ServiceQuotation.customer_phone.ilike(f"%{phone_last10}%"))
    all_customer_quotes = ServiceQuotation.query.options(
        joinedload(ServiceQuotation.items)
    ).filter(
        or_(*quote_filters),
        ServiceQuotation.status != "draft",
    ).order_by(ServiceQuotation.created_at.desc()).all()

    all_quotes = [
        q for q in all_customer_quotes
        if q.status in ("sent", "viewed", "negotiation_requested")
    ]

    tickets = SupportTicket.query.filter_by(customer_id=current_user.id)\
        .order_by(SupportTicket.created_at.desc()).all()

    # Separate into negotiation replied, negotiation in progress, and regular pending
    negotiation_replied_quotes = [
        q for q in all_quotes
        if q.staff_response and q.status in ("sent", "viewed", "negotiation_requested")
    ]
    negotiation_in_progress_quotes = [
        q for q in all_quotes
        if q.status == "negotiation_requested" and not q.staff_response
    ]
    pending_quotes = [
        q for q in all_quotes
        if q.status in ("sent", "viewed") and not q.staff_response
    ]

    refills = RefillOrder.query.filter_by(customer_id=current_user.id)\
        .order_by(RefillOrder.created_at.desc()).all()

    inquiry_filters = [Enquiry.customer_id == current_user.id]
    if current_user.phone:
        inquiry_filters.append(Enquiry.phone == current_user.phone)
        if phone_last10:
            inquiry_filters.append(Enquiry.phone.ilike(f"%{phone_last10}%"))
    inquiries = Enquiry.query.filter(or_(*inquiry_filters)).order_by(Enquiry.created_at.desc()).all()

    # Scheduled inspections & inspections waiting for quotation
    scheduled_inspections = []
    inspections_waiting_for_quote = []

    # Batch-fetch completed HealthCheckReports to avoid N+1 queries per contract
    pending_contract_ids = [c.id for c in contracts if c.status not in ("active", "completed", "cancelled", "expired")]
    completed_hr_contract_ids = set()
    if pending_contract_ids:
        completed_hr_contract_ids = {
            row[0] for row in db.session.query(HealthCheckReport.contract_id).filter(
                HealthCheckReport.contract_id.in_(pending_contract_ids),
                HealthCheckReport.status == "completed"
            ).all()
        }

    for c in contracts:
        if c.status in ("active", "completed", "cancelled", "expired"):
            continue

        hr_completed = c.id in completed_hr_contract_ids
        insp_done = hr_completed or c.lead_stage in ("inspection_done", "needs_quote", "audit_only", "rework")
        has_quote = len(c.service_quotations) > 0

        if insp_done and not has_quote:
            inspections_waiting_for_quote.append({
                "id": c.id,
                "type": "amc_request",
                "reference": c.reference,
                "service_name": "Fire Safety Site Inspection & Survey",
                "site_name": c.site_name or c.applicant_name or f"AMC Application #{c.reference}",
                "scheduled_date": c.inspection_scheduled_date,
                "technician": c.inspection_technician,
                "technician_name": c.inspection_technician.name if c.inspection_technician else "Certified Engineer",
                "technician_phone": c.inspection_technician.phone if c.inspection_technician else None,
                "address": c.site_address or c.area or "On-Site",
                "link": url_for("portal.inspections"),
                "badge": "Inspection Done · Waiting for Quotation",
            })
        elif c.inspection_scheduled_date and not insp_done and not has_quote:
            scheduled_inspections.append({
                "id": c.id,
                "type": "amc_request",
                "reference": c.reference,
                "service_name": "Fire Safety Site Inspection & Survey",
                "site_name": c.site_name or c.applicant_name or f"AMC Application #{c.reference}",
                "scheduled_date": c.inspection_scheduled_date,
                "time_slot": "Standard Hours (10:00 AM – 06:00 PM)",
                "technician": c.inspection_technician,
                "technician_name": c.inspection_technician.name if c.inspection_technician else "Technician Assigned",
                "technician_phone": c.inspection_technician.phone if c.inspection_technician else None,
                "address": c.site_address or c.area or "On-Site",
                "link": url_for("portal.inspections"),
                "badge": "Inspection Scheduled",
            })

    for inq in inquiries:
        inq_done = bool(inq.visit_completed_at or inq.status in ("checklist_submitted", "quotation_generated", "closed"))
        inq_has_quote = bool(inq.quotation_id or inq.status in ("quotation_generated", "closed"))

        if inq_done and not inq_has_quote:
            inspections_waiting_for_quote.append({
                "id": inq.id,
                "type": "enquiry",
                "reference": inq.ref_code,
                "service_name": inq.service_requirement or "On-Site Fire Safety Inspection",
                "site_name": inq.name or f"Enquiry #{inq.ref_code}",
                "scheduled_date": inq.visit_completed_at.date() if inq.visit_completed_at else inq.visit_scheduled_date,
                "technician": inq.assigned_to,
                "technician_name": inq.assigned_to.name if inq.assigned_to else "Certified Engineer",
                "technician_phone": inq.assigned_to.phone if inq.assigned_to else None,
                "address": inq.address or inq.city or "On-Site",
                "link": url_for("portal.inspections"),
                "badge": "Inspection Done · Waiting for Quotation",
            })
        elif inq.visit_scheduled_date and inq.status in ("site_visit_scheduled", "assigned") and not inq_done and not inq_has_quote:
            scheduled_inspections.append({
                "id": inq.id,
                "type": "enquiry",
                "reference": inq.ref_code,
                "service_name": inq.service_requirement or "On-Site Fire Safety Inspection",
                "site_name": inq.name or f"Enquiry #{inq.ref_code}",
                "scheduled_date": inq.visit_scheduled_date,
                "time_slot": inq.visit_time_slot or "Standard Hours (10:00 AM – 06:00 PM)",
                "technician": inq.assigned_to,
                "technician_name": inq.assigned_to.name if inq.assigned_to else "Technician Assigned",
                "technician_phone": inq.assigned_to.phone if inq.assigned_to else None,
                "address": inq.address or inq.city or "On-Site",
                "link": url_for("portal.inspections"),
                "badge": "Site Visit Scheduled",
            })

    scheduled_inspections.sort(key=lambda x: x["scheduled_date"])

    # Contracts where AMC agreement is generated but not yet signed by customer
    unsigned_agreements = []
    for c in contracts:
        if not c.agreement_accepted and c.status not in ("cancelled", "rejected", "expired"):
            has_accepted_sq = any(sq.status == "accepted" for sq in getattr(c, "service_quotations", []))
            if (
                c.status == "active"
                or c.payment_status == "paid"
                or c.free_amc
                or c.lead_stage in ("pending_agreement", "agreement_pending", "agreement_ready", "quote_accepted")
                or (c.price and c.price > 0)
                or has_accepted_sq
            ):
                unsigned_agreements.append(c)

    # Only surface action buttons for services the customer actually uses.
    has_emergencies = any(r.request_type == "emergency" for r in requests_)
    has_refills = bool(refills)
    has_finalised_contract = any(
        c.status in ("active", "completed") or (c.agreement_accepted and c.payment_status == "paid")
        for c in contracts
    )
    return render_template("portal/dashboard.html", contracts=contracts,
                           requests=requests_, pending_quotes=pending_quotes,
                           all_customer_quotes=all_customer_quotes,
                           negotiation_replied_quotes=negotiation_replied_quotes,
                           negotiation_in_progress_quotes=negotiation_in_progress_quotes,
                           scheduled_inspections=scheduled_inspections,
                           inspections_waiting_for_quote=inspections_waiting_for_quote,
                           unsigned_agreements=unsigned_agreements,
                           refills=refills, inquiries=inquiries, tickets=tickets,
                           has_emergencies=has_emergencies, has_refills=has_refills,
                           has_finalised_contract=has_finalised_contract)


@portal_bp.route("/contract/<int:contract_id>")
@login_required
@customer_required
def contract(contract_id):
    SupportTicket.ensure_project_columns()
    c = _own_contract(contract_id)
    health_reports = HealthCheckReport.query.filter_by(
        contract_id=c.id, status="completed").order_by(
        HealthCheckReport.report_date.desc()).all()
    return render_template("portal/contract.html", c=c,
                           health_reports=health_reports)


# ─────────────────────────────────────────────────────────────────
# AMC maintenance agreement (click-through T&C, view-only)
# ─────────────────────────────────────────────────────────────────

@portal_bp.route("/contract/<int:contract_id>/agreement")
@login_required
@customer_required
def agreement(contract_id):
    c = _own_contract(contract_id)
    return render_template("portal/agreement.html", c=c,
                           clauses=AMC_AGREEMENT_CLAUSES,
                           version=AMC_AGREEMENT_VERSION)


@portal_bp.route("/contract/<int:contract_id>/agreement/accept", methods=["POST"])
@login_required
@customer_required
def agreement_accept(contract_id):
    c = _own_contract(contract_id)
    if c.agreement_accepted:
        flash("You have already accepted this agreement.", "info")
        return redirect(url_for("portal.contract", contract_id=c.id))
    if request.form.get("agree") not in ("1", "on", "true") and request.form.get("accepted") not in ("1", "on", "true"):
        flash("Please tick the box to confirm you have read and agree.", "warning")
        return redirect(url_for("portal.agreement", contract_id=c.id))
    c.agreement_accepted = True
    c.agreement_accepted_at = datetime.utcnow()
    c.agreement_version = AMC_AGREEMENT_VERSION

    # If the contract is paid or complimentary, activate it and schedule quarterly maintenance visits!
    if c.payment_status == "paid" or c.free_amc or c.price == 0:
        c.status = "active"
        c.lead_stage = "agreement_signed"
        if not c.start_date:
            from datetime import date
            c.start_date = date.today()
            c.end_date = c.start_date + timedelta(days=365)
        if not c.visits:
            n_visits = c.total_visits or 4
            interval = max(1, 365 // n_visits)
            for i in range(n_visits):
                db.session.add(Visit(
                    contract_id=c.id, visit_number=i + 1,
                    scheduled_date=c.start_date + timedelta(days=interval * i),
                    status="scheduled"
                ))
        db.session.add(CustomerJourneyEvent(
            customer_id=current_user.id, event_type="contract_activated",
            description=f"AMC contract {c.reference} is now live and active after agreement signed.",
            ref_type="contract", ref_id=c.id
        ))

    db.session.add(CustomerJourneyEvent(
        customer_id=current_user.id, event_type="agreement_accepted",
        description=f"Customer accepted and signed the AMC agreement (v{AMC_AGREEMENT_VERSION}) for {c.reference}",
        ref_type="contract", ref_id=c.id))
    db.session.commit()
    notify_staff(f"AMC agreement signed — {c.reference}",
                 f"{current_user.name} signed the maintenance agreement for {c.reference}.",
                 link=url_for("admin.contract", contract_id=c.id) + "?chime=1")
    flash("Thank you — your AMC agreement is confirmed.", "success_chime")
    return redirect(url_for("portal.contract", contract_id=c.id))


@portal_bp.route("/visit/<int:visit_id>")
@login_required
@customer_required
def visit(visit_id):
    v = db.session.get(Visit, visit_id)
    if not v or v.contract.customer_id != current_user.id:
        abort(404)
    return render_template("portal/visit.html", v=v)


@portal_bp.route("/report/<int:visit_id>")
@login_required
@customer_required
def report(visit_id):
    v = db.session.get(Visit, visit_id)
    if not v or v.contract.customer_id != current_user.id or not v.service_report_path:
        abort(404)
    path = v.service_report_path
    # On Vercel the report lives in Blob storage (absolute URL) — redirect there.
    if path.startswith(("http://", "https://")):
        return redirect(path)
    # Otherwise it's relative to the local static folder (dev).
    return send_from_directory(current_app.static_folder, path, as_attachment=True)


@portal_bp.route("/visit/<int:visit_id>/service-report.pdf")
@login_required
@customer_required
def service_report_pdf(visit_id):
    """NSE service report generated from the visit record. Pass ?view=1 to open
    inline in the browser (preview) instead of forcing a download."""
    v = db.session.get(Visit, visit_id)
    if not v or v.contract.customer_id != current_user.id:
        abort(404)
    pdf = generate_service_report_pdf(v)
    if not pdf:
        abort(500)
    inline = request.args.get("view") == "1"
    return send_file(io.BytesIO(pdf), mimetype="application/pdf",
                     as_attachment=not inline,
                     download_name=f"{v.contract.reference}-{v.label.replace(' ','')}.pdf")


@portal_bp.route("/visit/<int:visit_id>/approve", methods=["POST"])
@login_required
@customer_required
def visit_approve(visit_id):
    """Customer signs off a completed visit and submits the mandatory rating."""
    v = db.session.get(Visit, visit_id)
    if not v or v.contract.customer_id != current_user.id:
        abort(404)
    if v.status != "completed":
        flash("You can rate a visit once it is completed.", "warning")
        return redirect(url_for("portal.visit", visit_id=v.id))

    def _r(field):
        try:
            n = int(request.form.get(field, 0))
            return n if 1 <= n <= 5 else None
        except (ValueError, TypeError):
            return None

    overall = _r("rating_overall")
    if overall is None:
        flash("Please rate the visit before approving.", "warning")
        return redirect(url_for("portal.visit", visit_id=v.id))

    fb = VisitFeedback.query.filter_by(visit_id=v.id).first()
    if not fb:
        fb = VisitFeedback(visit_id=v.id, customer_id=current_user.id,
                           technician_id=v.technician_id)
        db.session.add(fb)
    fb.technician_id = v.technician_id
    fb.rating_behaviour = _r("rating_behaviour")
    fb.rating_quality = _r("rating_quality")
    fb.rating_punctuality = _r("rating_punctuality")
    fb.rating_communication = _r("rating_communication")
    fb.rating_overall = overall
    fb.comment = request.form.get("comment", "").strip() or None

    v.customer_approved = True
    v.approved_at = datetime.utcnow()
    db.session.add(CustomerJourneyEvent(
        customer_id=current_user.id, event_type="feedback_given",
        description=f"Customer rated {v.label} of {v.contract.reference} {overall}/5",
        ref_type="visit", ref_id=v.id))
    db.session.commit()

    # Notify the technician + ops console of the rating
    if v.technician_id:
        notify(v.technician_id, f"{overall}/5 — {v.label} rated",
               f"{current_user.name} rated {v.label} of {v.contract.reference} {overall}/5.",
               link=url_for("admin.visit", visit_id=v.id))
    notify_staff(f"Feedback received — {v.contract.reference} {v.label}",
                 f"{current_user.name} rated {overall}/5"
                 + (f": {fb.comment[:80]}" if fb.comment else "."),
                 link=url_for("admin.visit", visit_id=v.id))
    flash("Thank you! Your feedback has been shared with our team.", "success")

    # Check if review/referral prompt should appear
    if overall >= 4:
        good_ratings = VisitFeedback.query.filter(
            VisitFeedback.customer_id == current_user.id,
            VisitFeedback.rating_overall >= 4,
            VisitFeedback.rating_overall.isnot(None),
        ).count()
        existing_referral = Referral.query.filter_by(
            contract_id=v.contract_id,
            submitted_by_id=current_user.id,
        ).first()
        is_referral_target = (good_ratings >= 2 and not existing_referral)
        return redirect(url_for("portal.visit", visit_id=v.id,
                                prompt_review=1,
                                prompt_referral=1 if is_referral_target else 0))
    return redirect(url_for("portal.visit", visit_id=v.id))


@portal_bp.route("/quotation/<int:quote_id>")
@login_required
@customer_required
def quotation(quote_id):
    q = db.session.get(Quotation, quote_id)
    if not q or q.contract.customer_id != current_user.id:
        abort(404)
    return render_template("portal/quotation.html", q=q, waiver_text=WAIVER_TEXT)


@portal_bp.route("/quotation/<int:quote_id>/decide", methods=["POST"])
@login_required
@customer_required
def quotation_decide(quote_id):
    q = db.session.get(Quotation, quote_id)
    if not q or q.contract.customer_id != current_user.id:
        abort(404)
    if q.status != "pending":
        flash("This quotation has already been decided.", "warning")
        return redirect(url_for("portal.quotation", quote_id=q.id))

    decision = request.form.get("decision")
    if decision == "approve":
        q.status = "approved"
        q.payment_mode = request.form.get("payment_mode", "cash")
        q.decided_at = datetime.utcnow()
        db.session.add(Payment(customer_id=current_user.id, contract_id=q.contract_id,
                               quotation_id=q.id, amount=q.total,
                               mode=q.payment_mode, status="pending",
                               reference=q.reference))
        db.session.add(CustomerJourneyEvent(
            customer_id=current_user.id, event_type="quote_accepted",
            description=f"Customer approved material quotation {q.reference} (₹{q.total:,.0f})",
            ref_type="contract", ref_id=q.contract_id))
        db.session.commit()
        notify_staff(f"Quotation {q.reference} APPROVED",
                     f"{current_user.name} approved ₹{q.total:,.0f} of materials.",
                     link=url_for("admin.visit", visit_id=q.visit_id) if q.visit_id
                          else url_for("admin.contract", contract_id=q.contract_id))
        # chime flash → base.html plays the success chime on the next page
        flash("Quotation approved. Our team will schedule the replacement.", "success_chime")
        return redirect(url_for("portal.contract", contract_id=q.contract_id))
    elif decision == "reject":
        # Rejecting a recommended replacement requires accepting the liability
        # waiver. The portal shows it as a modal and posts waiver_accepted=1.
        if request.form.get("waiver_accepted") != "1":
            flash("Please confirm the liability waiver to decline the replacement.", "warning")
            return redirect(url_for("portal.quotation", quote_id=q.id))
        q.status = "rejected"
        q.decided_at = datetime.utcnow()
        q.rejection_acknowledged = True
        q.waiver_text = WAIVER_TEXT
        db.session.add(CustomerJourneyEvent(
            customer_id=current_user.id, event_type="quote_rejected",
            description=f"Customer declined {q.reference} and accepted the liability waiver",
            ref_type="contract", ref_id=q.contract_id))
        db.session.commit()
        notify_staff(f"Quotation {q.reference} DECLINED (waiver accepted)",
                     f"{current_user.name} declined the replacement. Next visit proceeds as scheduled.",
                     link=url_for("admin.visit", visit_id=q.visit_id) if q.visit_id
                          else url_for("admin.contract", contract_id=q.contract_id))
        flash("Recorded. The next visit will proceed as scheduled.", "info")
        return redirect(url_for("portal.contract", contract_id=q.contract_id))
    return redirect(url_for("portal.contract", contract_id=q.contract_id))


@portal_bp.route("/quotation/<int:quote_id>/reopen", methods=["POST"])
@login_required
@customer_required
def quotation_reopen(quote_id):
    """Client re-opens a rejected material quotation to negotiate / re-quote."""
    q = db.session.get(Quotation, quote_id)
    if not q or q.contract.customer_id != current_user.id:
        abort(404)
    if q.status != "rejected":
        flash("Only a rejected quotation can be re-opened.", "warning")
        return redirect(url_for("portal.quotation", quote_id=q.id))
    note = request.form.get("negotiation_note", "").strip()
    q.status = "pending"
    q.negotiation_note = note or None
    q.decided_at = None
    q.rejection_acknowledged = False
    q.waiver_text = None
    db.session.commit()
    notify_staff(
        f"Re-quote requested — {q.reference}",
        f"{current_user.name} wants to revisit quotation {q.reference}"
        + (f": {note[:100]}" if note else "."),
        link=url_for("admin.visit", visit_id=q.visit_id) if q.visit_id
             else url_for("admin.contract", contract_id=q.contract_id))
    flash("Your request has been sent. Our team will review and update the quotation shortly.", "success")
    return redirect(url_for("portal.quotation", quote_id=q.id))


@portal_bp.route("/quotation/<int:quote_id>/pdf")
@login_required
@customer_required
def quotation_pdf(quote_id):
    """Client-side PDF download for a visit-linked material quotation."""
    q = db.session.get(Quotation, quote_id)
    if not q or q.contract.customer_id != current_user.id:
        abort(404)
    pdf, filename = generate_material_quotation_pdf(q)
    if not pdf:
        abort(500)
    return send_file(io.BytesIO(pdf), mimetype="application/pdf",
                     as_attachment=True, download_name=filename)


@portal_bp.route("/health-report/<int:report_id>/pdf")
@login_required
@customer_required
def health_report_pdf(report_id):
    """Client download of a fire health checkup report (ownership-checked)."""
    r = db.session.get(HealthCheckReport, report_id)
    if not r or not r.contract_id:
        abort(404)
    contract = db.session.get(Contract, r.contract_id)
    if not contract or contract.customer_id != current_user.id:
        abort(404)
    pdf = generate_health_report_pdf(r)
    if not pdf:
        abort(500)
    inline = request.args.get("view") == "1"
    return send_file(io.BytesIO(pdf), mimetype="application/pdf",
                     as_attachment=not inline, download_name=f"{r.reference}.pdf")


@portal_bp.route("/requests")
@login_required
@customer_required
def requests_list():
    rs = ServiceRequest.query.filter_by(customer_id=current_user.id)\
        .order_by(ServiceRequest.created_at.desc()).all()
    refills = RefillOrder.query.filter_by(customer_id=current_user.id)\
        .order_by(RefillOrder.created_at.desc()).all()
    return render_template("portal/requests.html", requests=rs, refills=refills)


@portal_bp.route("/notifications/read")
@login_required
def mark_read():
    Notification.query.filter_by(user_id=current_user.id, read=False)\
        .update({"read": True})
    db.session.commit()
    return redirect(request.referrer or url_for("portal.dashboard"))


@portal_bp.route("/notifications")
@login_required
@customer_required
def notifications():
    notes = Notification.query.filter_by(user_id=current_user.id)\
        .order_by(Notification.created_at.desc()).limit(100).all()
    return render_template("portal/notifications.html", notes=notes)


@portal_bp.route("/notification/<int:notif_id>/open")
@login_required
def open_notification(notif_id):
    """Mark a notification read and immediately follow its link to the destination."""
    n = db.session.get(Notification, notif_id)
    if n and n.user_id == current_user.id:
        n.read = True
        db.session.commit()
        if n.link:
            return redirect(n.link)
    if getattr(current_user, "is_customer", False):
        return redirect(url_for("portal.notifications"))
    return redirect(url_for("admin.notifications"))


# ─────────────────────────────────────────────────────────────────
# Service Quotations (sales proposals)
# ─────────────────────────────────────────────────────────────────

@portal_bp.route("/service-quotations")
@login_required
@customer_required
def service_quotations():
    phone_digits = "".join(filter(str.isdigit, current_user.phone or ""))
    phone_last10 = phone_digits[-10:] if len(phone_digits) >= 10 else phone_digits
    
    # Match ServiceQuotation by customer_id or phone
    filter_cond = (ServiceQuotation.customer_id == current_user.id)
    if phone_last10:
        filter_cond = or_(filter_cond, ServiceQuotation.customer_phone.ilike(f"%{phone_last10}%"))
    
    sq_query = ServiceQuotation.query.filter(filter_cond)\
        .order_by(ServiceQuotation.created_at.desc()).all()
    
    # Also fetch visit-linked material quotations across customer contracts
    my_contracts = Contract.query.filter_by(customer_id=current_user.id).all()
    contract_ids = [c.id for c in my_contracts]
    mat_quotes = []
    if contract_ids:
        mat_quotes = Quotation.query.filter(Quotation.contract_id.in_(contract_ids))\
            .order_by(Quotation.created_at.desc()).all()
            
    # Segregation:
    # 1. New Enquiries & AMC:
    enquiry_quotes = [q for q in sq_query if q.service_type in ("amc", "audit") or q.inquiry_id]
    
    # 2. Material & Spares:
    material_quotes = [q for q in sq_query if q.service_type == "material"] + mat_quotes
    material_quotes.sort(key=lambda x: x.created_at, reverse=True)
    
    # 3. Visits & Service quotes:
    visit_quotes = [q for q in sq_query if q.service_type in ("repair", "emergency", "refilling") or (q.contract_id and q.service_type != "amc")]
    
    tab = request.args.get("tab", "all").strip().lower()
    if tab == "enquiries":
        display_items = [("sq", q) for q in enquiry_quotes]
    elif tab == "material":
        display_items = [("mat" if isinstance(q, Quotation) else "sq", q) for q in material_quotes]
    elif tab == "visits":
        display_items = [("sq", q) for q in visit_quotes]
    else:
        all_items = [("sq", q) for q in sq_query] + [("mat", q) for q in mat_quotes]
        all_items.sort(key=lambda x: x[1].created_at, reverse=True)
        display_items = all_items

    return render_template(
        "portal/sq_list.html",
        display_items=display_items,
        active_tab=tab,
        total_count=len(sq_query) + len(mat_quotes),
        enquiry_count=len(enquiry_quotes),
        material_count=len(material_quotes),
        visit_count=len(visit_quotes),
        quotations=sq_query,
    )


@portal_bp.route("/service-quotation/<int:sq_id>")
@login_required
@customer_required
def service_quotation(sq_id):
    sq = db.session.get(ServiceQuotation, sq_id)
    if not sq:
        abort(404)
    phone_digits = "".join(filter(str.isdigit, current_user.phone or ""))
    phone_last10 = phone_digits[-10:] if len(phone_digits) >= 10 else phone_digits
    sq_phone_digits = "".join(filter(str.isdigit, sq.customer_phone or ""))
    sq_phone_last10 = sq_phone_digits[-10:] if len(sq_phone_digits) >= 10 else sq_phone_digits
    is_owner = (sq.customer_id == current_user.id) or (phone_last10 and sq_phone_last10 and phone_last10 == sq_phone_last10)
    if not is_owner:
        abort(404)
    # Automatically associate customer_id if missing
    if not sq.customer_id:
        sq.customer_id = current_user.id
        db.session.commit()
    # Mark as viewed
    if sq.status == "sent":
        sq.status = "viewed"
        sq.viewed_at = datetime.utcnow()
        db.session.add(CustomerJourneyEvent(
            customer_id=current_user.id,
            event_type="quote_viewed",
            description=f"Quotation {sq.reference} viewed by customer",
            ref_type="service_quotation", ref_id=sq.id,
        ))
        db.session.commit()
    sales_phone = current_app.config.get("SALES_MANAGER_PHONE", "+919687266625")
    return render_template("portal/sq_detail.html", sq=sq, sales_phone=sales_phone)


@portal_bp.route("/service-quotation/<int:sq_id>/pdf")
@login_required
def service_quotation_pdf(sq_id):
    sq = db.session.get(ServiceQuotation, sq_id) or abort(404)
    phone_digits = "".join(filter(str.isdigit, current_user.phone or ""))
    phone_last10 = phone_digits[-10:] if len(phone_digits) >= 10 else phone_digits
    sq_phone_digits = "".join(filter(str.isdigit, sq.customer_phone or ""))
    sq_phone_last10 = sq_phone_digits[-10:] if len(sq_phone_digits) >= 10 else sq_phone_digits
    is_owner = (sq.customer_id == current_user.id) or (phone_last10 and sq_phone_last10 and phone_last10 == sq_phone_last10)
    if not (current_user.is_staff or is_owner):
        abort(403)
    pdf = generate_quotation_pdf(sq)
    if not pdf:
        abort(500)
    return send_file(io.BytesIO(pdf), mimetype="application/pdf",
                     as_attachment=True, download_name=f"{sq.reference}.pdf")


@portal_bp.route("/service-quotation/<int:sq_id>/accept", methods=["POST"])
@login_required
@customer_required
def service_quotation_accept(sq_id):
    phone_digits = "".join(filter(str.isdigit, current_user.phone or ""))
    phone_last10 = phone_digits[-10:] if len(phone_digits) >= 10 else phone_digits
    sq = db.session.get(ServiceQuotation, sq_id)
    if not sq:
        abort(404)
    user_match = (
        sq.customer_id == current_user.id
        or (current_user.phone and sq.customer_phone == current_user.phone)
        or (phone_last10 and sq.customer_phone and phone_last10 in sq.customer_phone)
    )
    if not user_match:
        abort(404)
    if not sq.customer_id:
        sq.customer_id = current_user.id

    if sq.status not in ("sent", "viewed", "negotiation_requested"):
        flash("This quotation cannot be accepted at its current stage.", "warning")
        return redirect(url_for("portal.service_quotation", sq_id=sq_id))

    sq.status = "accepted"
    sq.responded_at = datetime.utcnow()
    start_amc = request.form.get("start_amc") == "1"
    decline_amc_reason = (request.form.get("decline_amc_reason") or "").strip()
    decline_amc_notes = (request.form.get("decline_amc_notes") or "").strip()

    from ..models import InquiryHistory, ServiceQuotationItem
    enq = Enquiry.query.filter_by(quotation_id=sq.id).first()
    if not enq and getattr(sq, "inquiry_id", None):
        enq = db.session.get(Enquiry, sq.inquiry_id)

    # If accepting an enquiry quotation and opting into AMC, create the AMC Contract.
    # If accepting WITHOUT AMC (Accept Quotation Only), remove any AMC line items so
    # the payment total excludes AMC, and record the customer's reason for declining AMC.
    created_contract = None
    if not sq.contract_id and start_amc:
        created_contract = Contract(
            status="pending",
            lead_stage="pending_agreement",
            project_type="new",
            customer_id=current_user.id,
            applicant_name=sq.customer_name or current_user.name,
            applicant_phone=sq.customer_phone or current_user.phone,
            applicant_email=sq.customer_email or current_user.email,
            site_name=sq.project_name or (enq.subject if enq else "AMC Site"),
            site_address=sq.customer_address or (enq.address if enq else current_user.address),
            area=(enq.area if enq else current_user.area),
            latitude=(enq.latitude if enq else None),
            longitude=(enq.longitude if enq else None),
            price=sq.grand_total,
            total_visits=4,
            payment_status="unpaid",
        )
        db.session.add(created_contract)
        db.session.flush()
        sq.contract_id = created_contract.id
        if enq:
            enq.status = "closed"
            db.session.add(InquiryHistory(
                inquiry_id=enq.id,
                action="Converted to AMC",
                actor_id=current_user.id,
                actor_name=current_user.name,
                details=f"Client accepted quotation {sq.reference} and initiated AMC contract {created_contract.reference}."
            ))
        db.session.add(CustomerJourneyEvent(
            customer_id=current_user.id,
            event_type="amc_started",
            description=f"Started AMC {created_contract.reference} from quotation {sq.reference}",
            ref_type="contract", ref_id=created_contract.id,
        ))
    elif not sq.contract_id and not start_amc:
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
                rate=4500.0,
                sort_order=0,
            ))
            db.session.flush()
        reason_text = decline_amc_reason or "Customer opted for one-time work without AMC"
        if decline_amc_notes:
            reason_text += f" — {decline_amc_notes}"
        if enq:
            db.session.add(InquiryHistory(
                inquiry_id=enq.id,
                action="Quotation Accepted (Without AMC)",
                actor_id=current_user.id,
                actor_name=current_user.name,
                details=f"Client accepted {sq.reference} for ₹{sq.grand_total:,.0f} without AMC. Reason for declining AMC: {reason_text}"
            ))

    db.session.add(CustomerJourneyEvent(
        customer_id=current_user.id,
        event_type="quote_accepted",
        description=f"Customer accepted {sq.reference} (₹{sq.grand_total:,.0f})"
                    + (f" without AMC ({decline_amc_reason})" if (not start_amc and not created_contract and decline_amc_reason) else ""),
        ref_type="service_quotation", ref_id=sq.id,
    ))
    db.session.commit()
    send_quote_accepted_alert(sq)
    staff_msg = f"{sq.customer_name} accepted ₹{sq.grand_total:,.0f}. "
    if sq.contract:
        staff_msg += f"AMC {sq.contract.reference} started — ready for agreement & activation."
    elif decline_amc_reason:
        staff_msg += f"Accepted WITHOUT AMC (Reason: {decline_amc_reason})."
    notify_staff(
        f"Quotation {sq.reference} ACCEPTED",
        staff_msg.strip(),
        link=url_for("sq.detail_quotation", sq_id=sq.id) + "?chime=1")
    if created_contract:
        flash(f"Quotation accepted & AMC {created_contract.reference} started! Please complete payment and sign your AMC agreement below.", "success_chime")
    else:
        flash("Quotation accepted (without AMC)! Please complete payment below.", "success_chime")
    return redirect(url_for("portal.service_quotation", sq_id=sq_id))


@portal_bp.route("/service-quotation/<int:sq_id>/reject", methods=["POST"])
@login_required
@customer_required
def service_quotation_reject(sq_id):
    phone_digits = "".join(filter(str.isdigit, current_user.phone or ""))
    phone_last10 = phone_digits[-10:] if len(phone_digits) >= 10 else phone_digits
    sq = db.session.get(ServiceQuotation, sq_id)
    if not sq:
        abort(404)
    user_match = (
        sq.customer_id == current_user.id
        or (current_user.phone and sq.customer_phone == current_user.phone)
        or (phone_last10 and sq.customer_phone and phone_last10 in sq.customer_phone)
    )
    if not user_match:
        abort(404)
    if not sq.customer_id:
        sq.customer_id = current_user.id

    if sq.status not in ("sent", "viewed", "negotiation_requested"):
        flash("This quotation cannot be declined at its current stage.", "warning")
        return redirect(url_for("portal.service_quotation", sq_id=sq_id))

    reason = request.form.get("rejection_reason", "").strip()
    sq.status = "rejected"
    sq.responded_at = datetime.utcnow()
    desc = f"Customer declined quotation {sq.reference}" + (f": {reason[:100]}" if reason else "")
    db.session.add(CustomerJourneyEvent(
        customer_id=current_user.id,
        event_type="quote_rejected",
        description=desc,
        ref_type="service_quotation", ref_id=sq.id,
    ))
    db.session.commit()
    notify_staff(
        f"Quotation {sq.reference} DECLINED",
        f"{sq.customer_name} declined quotation of ₹{sq.grand_total:,.0f}." + (f" Reason: {reason}" if reason else ""),
        link=url_for("sq.detail_quotation", sq_id=sq.id))
    flash("Quotation declined. You can contact our team anytime if your requirements change.", "info")
    return redirect(url_for("portal.service_quotation", sq_id=sq_id))


@portal_bp.route("/service-quotation/<int:sq_id>/negotiate", methods=["POST"])
@login_required
@customer_required
def service_quotation_negotiate(sq_id):
    phone_digits = "".join(filter(str.isdigit, current_user.phone or ""))
    phone_last10 = phone_digits[-10:] if len(phone_digits) >= 10 else phone_digits
    sq = db.session.get(ServiceQuotation, sq_id)
    if not sq:
        abort(404)
    user_match = (
        sq.customer_id == current_user.id
        or (current_user.phone and sq.customer_phone == current_user.phone)
        or (phone_last10 and sq.customer_phone and phone_last10 in sq.customer_phone)
    )
    if not user_match:
        abort(404)
    if not sq.customer_id:
        sq.customer_id = current_user.id

    if sq.status not in ("sent", "viewed") and not (sq.status == "negotiation_requested" and sq.staff_response):
        flash("Negotiation can only be requested on a pending quotation.", "warning")
        return redirect(url_for("portal.service_quotation", sq_id=sq_id))

    note = request.form.get("negotiation_note", "").strip()
    sq.status = "negotiation_requested"
    sq.negotiation_note = note
    sq.responded_at = datetime.utcnow()
    db.session.add(CustomerJourneyEvent(
        customer_id=current_user.id,
        event_type="negotiation_requested",
        description=f"Customer requested negotiation on {sq.reference}" + (f": {note[:80]}" if note else ""),
        ref_type="service_quotation", ref_id=sq.id,
    ))
    db.session.commit()
    send_negotiation_alert(sq)
    notify_staff(
        f"Negotiation requested on {sq.reference}",
        (f"{sq.customer_name}: {note[:120]}" if note else
         f"{sq.customer_name} wants to discuss the price / has a question."),
        link=url_for("sq.detail_quotation", sq_id=sq.id))
    flash("Your request has been sent. Our sales manager will call you shortly.", "info")
    return redirect(url_for("portal.service_quotation", sq_id=sq_id))


# ─────────────────────────────────────────────────────────────────
# Customer profile (extended fields: company, GST, photo)
# ─────────────────────────────────────────────────────────────────

@portal_bp.route("/enquiry/<int:enq_id>/amc-respond", methods=["POST"])
@login_required
@customer_required
def enquiry_amc_respond(enq_id):
    """Customer directly accepts or rejects an admin AMC recommendation without refilling the form."""
    from ..models import InquiryHistory
    from ..utils import notify_staff, notify_managers
    e = db.session.get(Enquiry, enq_id) or abort(404)
    if e.customer_id != current_user.id and (not current_user.phone or e.phone != current_user.phone):
        abort(403)

    decision = (request.form.get("decision") or "").strip().lower()
    if decision == "accept":
        # Match suggested AMCPlan if mentioned in latest suggestion history (desc order)
        matched_plan = None
        sug_logs = [h for h in e.history_logs if h.action == "AMC Suggested to Customer"]
        if sug_logs:
            det = (sug_logs[0].details or "").lower()
            for p in AMCPlan.query.filter_by(active=True).all():
                if p.name and p.name.lower() in det:
                    matched_plan = p
                    break
        if not matched_plan:
            matched_plan = AMCPlan.query.filter_by(active=True).order_by(AMCPlan.price.asc()).first()

        c = Contract(
            status="pending",
            lead_stage="pending_agreement",
            project_type="new",
            customer_id=current_user.id,
            plan_id=matched_plan.id if matched_plan else None,
            applicant_name=e.name or current_user.name,
            applicant_phone=e.phone or current_user.phone,
            applicant_email=e.email or current_user.email,
            site_name=e.subject or e.service_requirement or f"Site ({e.ref_code})",
            site_address=e.address or current_user.address,
            area=e.area or current_user.area,
            application_notes=f"category:amc | Accepted from {e.ref_code}",
            latitude=e.latitude,
            longitude=e.longitude,
            price=matched_plan.price if matched_plan else 0,
            total_visits=matched_plan.visits_per_year if matched_plan else 4,
            payment_status="pending",
        )
        db.session.add(c)
        db.session.flush()

        # Create the linked ServiceQuotation (accepted) so the customer can pay
        # and the Admin can activate & generate/assign visits just like standard AMC requests.
        from ..models import ServiceQuotationItem
        plan_title = matched_plan.name if matched_plan else "Standard Annual AMC"
        sq = ServiceQuotation(
            service_type="amc",
            customer_name=c.applicant_name or "Customer",
            customer_phone=c.applicant_phone,
            customer_email=c.applicant_email,
            project_name=c.site_name,
            customer_address=c.site_address,
            contract_id=c.id,
            inquiry_id=e.id,
            customer_id=current_user.id,
            gst_percent=18.0,
            valid_days=30,
            status="accepted",
            payment_status="pending",
            responded_at=datetime.utcnow(),
            notes=f"Accepted from AMC recommendation on {e.ref_code}.",
        )
        sq.generate_number()
        sq.ensure_token()
        db.session.add(sq)
        db.session.flush()
        db.session.add(ServiceQuotationItem(
            quotation_id=sq.id,
            category="Annual Maintenance Contract",
            description=f"{plan_title} ({c.total_visits} scheduled visits/year)",
            unit="Year",
            quantity=1.0,
            rate=float(c.price or 0),
            sort_order=1,
        ))
        db.session.flush()
        c.price = int(round(sq.grand_total or c.price or 0))
        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action="AMC Recommendation Accepted",
            actor_id=current_user.id,
            actor_name=current_user.name,
            details=f"Customer accepted AMC recommendation directly from dashboard. Contract {c.reference} created.",
        ))
        db.session.add(CustomerJourneyEvent(
            customer_id=current_user.id,
            event_type="amc_started",
            description=f"Accepted recommended AMC ({c.reference}) from {e.ref_code}",
            ref_type="contract",
            ref_id=c.id,
        ))
        db.session.commit()
        try:
            notify_staff(
                f"AMC Accepted — {e.ref_code}",
                f"{current_user.name} accepted the recommended AMC ({c.reference}).",
                link=url_for("admin.contract", contract_id=c.id),
            )
        except Exception:
            pass
        flash(f"AMC created ({c.reference})! Please review and sign your agreement.", "success")
        return redirect(url_for("portal.contract", contract_id=c.id))

    # Reject flow
    reason = (request.form.get("reject_reason") or "").strip()
    want_negotiate = (request.form.get("want_negotiate") or "no").strip().lower()
    desired_price = (request.form.get("desired_price") or "").strip()
    reject_note = (request.form.get("reject_note") or "").strip()

    if reason == "price" and want_negotiate == "yes":
        price_lbl = f"₹{desired_price}" if desired_price else "custom price"
        details = f"Customer rejected AMC due to price and requested negotiation at {price_lbl}."
        if reject_note:
            details += f" Note: {reject_note}"
        db.session.add(InquiryHistory(
            inquiry_id=e.id,
            action="AMC Price Negotiation Requested",
            actor_id=current_user.id,
            actor_name=current_user.name,
            details=details,
        ))
        db.session.commit()
        try:
            notify_managers(
                f"AMC Price Negotiation — {e.ref_code}",
                f"{current_user.name} wants to negotiate AMC price to {price_lbl}.",
                link=url_for("admin.enquiry_detail", enq_id=e.id),
            )
        except Exception:
            pass
        flash("Your price negotiation request has been sent to our team!", "success")
    else:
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
            actor_id=current_user.id,
            actor_name=current_user.name,
            details=details,
        ))
        db.session.commit()
        flash("Thank you for your response.", "info")

    return redirect(url_for("portal.dashboard"))

@portal_bp.route("/profile", methods=["GET", "POST"])
@login_required
@customer_required
def profile():
    if request.method == "POST":
        f = request.form
        name = (f.get("name") or "").strip()
        new_email = (f.get("email") or "").strip() or None
        address = (f.get("address") or "").strip() or None
        area = (f.get("area") or "").strip() or None
        city = (f.get("city") or "").strip() or "Surat, Gujarat"

        # All details are MANDATORY except Company / Business Details
        if not name or not new_email or not address or not area or not city:
            flash("Full Name, Email, Area, City, and Address are mandatory.", "danger")
            return redirect(url_for("portal.profile"))

        if new_email and new_email != current_user.email:
            existing_email_user = User.query.filter(User.email == new_email, User.id != current_user.id).first()
            if existing_email_user:
                flash("That email address is already in use by another account.", "warning")
                return redirect(url_for("portal.profile"))
            current_user.email = new_email
        elif not new_email:
            flash("Email address is mandatory.", "danger")
            return redirect(url_for("portal.profile"))

        current_user.name         = name
        current_user.address      = address
        current_user.area         = area
        current_user.city         = city
        # Company / Business details are explicitly OPTIONAL
        current_user.company_name = (f.get("company_name") or "").strip() or None
        current_user.gst_number   = (f.get("gst_number") or "").strip() or None
        # Optional photo / ID card upload. A failed upload (e.g. read-only FS on
        # Vercel with no Blob token) must NOT block the rest of the profile from
        # saving — wrap it so the text details always persist.
        photo_warning = False
        photo_file = request.files.get("photo")
        if photo_file and photo_file.filename:
            try:
                path = save_upload(photo_file, f"profiles/user{current_user.id}",
                                   {"png", "jpg", "jpeg", "gif", "webp", "pdf"})
                if path:
                    current_user.photo_path = path
                else:
                    photo_warning = True
            except Exception:
                photo_warning = True
        try:
            db.session.commit()
        except SQLAlchemyError:
            # Almost always means the DB schema is missing a column this route
            # writes (company_name/gst_number/photo_path etc.) — e.g. a fresh
            # migration wasn't run against production Postgres yet. Without this
            # guard the whole request 500s and *nothing* on the page saves,
            # which looks like "the profile page just doesn't work."
            db.session.rollback()
            current_app.logger.exception("portal.profile: failed to save profile for user %s", current_user.id)
            flash("Sorry, we couldn't save your profile — please try again in a moment "
                  "or contact support if this keeps happening.", "danger")
            return redirect(url_for("portal.profile"))
        if photo_warning:
            flash("Your details were saved, but the photo could not be uploaded. "
                  "Please try a smaller image.", "warning")
        else:
            flash("Profile updated successfully. Welcome to your Northern Star portal!", "success")
        return redirect(url_for("portal.dashboard"))
    from ..reminders import payment_reminders
    from ..models import SavedProperty
    my_reminders = payment_reminders(customer_id=current_user.id)
    try:
        SavedProperty.__table__.create(db.engine, checkfirst=True)
        saved_properties = SavedProperty.query.filter_by(customer_id=current_user.id).order_by(SavedProperty.created_at.desc()).all()
    except Exception:
        saved_properties = []
    active_tab = request.args.get("tab", "details")
    return render_template("portal/profile.html", my_reminders=my_reminders, saved_properties=saved_properties, active_tab=active_tab)


@portal_bp.route("/properties/add", methods=["POST"], endpoint="property_add")
@login_required
@customer_required
def property_add():
    from ..models import SavedProperty
    SavedProperty.__table__.create(db.engine, checkfirst=True)
    f = request.form
    site_name = (f.get("site_name") or "").strip()
    site_address = (f.get("site_address") or "").strip()
    if not site_name or not site_address:
        flash("Property / Site Name and Full Address are required.", "danger")
        return redirect(url_for("portal.profile", tab="properties"))
    prop = SavedProperty(
        customer_id=current_user.id,
        site_name=site_name,
        site_address=site_address,
        area=(f.get("area") or "").strip(),
        city=(f.get("city") or "Surat, Gujarat").strip(),
        property_type=(f.get("property_type") or "Commercial").strip(),
    )
    db.session.add(prop)
    db.session.commit()
    flash(f"Saved property '{site_name}' to your profile.", "success")
    return redirect(url_for("portal.profile", tab="properties"))


@portal_bp.route("/properties/<int:prop_id>/delete", methods=["POST"], endpoint="property_delete")
@login_required
@customer_required
def property_delete(prop_id):
    from ..models import SavedProperty
    prop = db.session.get(SavedProperty, prop_id)
    if prop and prop.customer_id == current_user.id:
        db.session.delete(prop)
        db.session.commit()
        flash("Saved property removed.", "info")
    return redirect(url_for("portal.profile", tab="properties"))


# ─────────────────────────────────────────────────────────────────
# Referrals
# ─────────────────────────────────────────────────────────────────

@portal_bp.route("/contract/<int:contract_id>/refer", methods=["POST"])
@login_required
@customer_required
def submit_referral(contract_id):
    c = _own_contract(contract_id)
    f = request.form
    name = f.get("referee_name", "").strip()
    if not name:
        flash("Please enter the contact's name.", "warning")
        return redirect(url_for("portal.contract", contract_id=c.id))
    ref = Referral(
        contract_id=c.id,
        submitted_by_id=current_user.id,
        referee_name=name,
        referee_phone=f.get("referee_phone", "").strip() or None,
        referee_company=f.get("referee_company", "").strip() or None,
        referee_area=f.get("referee_area", "").strip() or None,
        notes=f.get("notes", "").strip() or None,
    )
    db.session.add(ref)
    db.session.add(CustomerJourneyEvent(
        customer_id=current_user.id, event_type="referral_submitted",
        description=f"Customer referred {name} for {c.reference}",
        ref_type="contract", ref_id=c.id))
    db.session.commit()
    notify_staff(
        f"New referral from {current_user.name}",
        f"{current_user.name} referred {name}"
        + (f" ({f.get('referee_phone','').strip()})" if f.get("referee_phone") else "")
        + f" against {c.reference}.",
        link=url_for("admin.contract", contract_id=c.id))
    flash("Thank you for the referral! Our team will reach out to them shortly.", "success_chime")
    return redirect(url_for("portal.contract", contract_id=c.id))


# ─────────────────────────────────────────────────────────────────
# Customer journey timeline
# ─────────────────────────────────────────────────────────────────

@portal_bp.route("/enquiries", endpoint="enquiries")
@login_required
@customer_required
def enquiries():
    """Dedicated My Enquiries page for customer portal."""
    phone_digits = "".join(filter(str.isdigit, current_user.phone or ""))
    phone_last10 = phone_digits[-10:] if len(phone_digits) >= 10 else phone_digits
    inquiry_filters = [Enquiry.customer_id == current_user.id]
    if current_user.phone:
        inquiry_filters.append(Enquiry.phone == current_user.phone)
        if phone_last10:
            inquiry_filters.append(Enquiry.phone.ilike(f"%{phone_last10}%"))
    my_enquiries = (Enquiry.query
                    .filter(or_(*inquiry_filters))
                    .order_by(Enquiry.created_at.desc())
                    .all())
    return render_template("portal/enquiries.html", enquiries=my_enquiries)


@portal_bp.route("/enquiry/<int:enq_id>")
@login_required
@customer_required
def enquiry_detail(enq_id):
    """Customer Portal detail view for a single enquiry with live visits & history updates."""
    from ..models import FormAttachment
    SupportTicket.ensure_project_columns()
    e = db.session.get(Enquiry, enq_id) or abort(404)
    phone_digits = "".join(filter(str.isdigit, current_user.phone or ""))
    phone_last10 = phone_digits[-10:] if len(phone_digits) >= 10 else phone_digits
    owns = (
        e.customer_id == current_user.id
        or (current_user.phone and e.phone == current_user.phone)
        or (phone_last10 and e.phone and phone_last10 in e.phone)
    )
    if not owns:
        abort(404)
    attachments = FormAttachment.query.filter_by(
        ref_type="enquiry", ref_id=e.id
    ).order_by(FormAttachment.id.asc()).all()
    return render_template("portal/enquiry_detail.html", e=e, attachments=attachments)


@portal_bp.route("/enquiry/<int:enq_id>/rate", methods=["POST"], endpoint="enquiry_rate")
@login_required
@customer_required
def enquiry_rate(enq_id):
    """Customer submits a 1-5 star rating & review for an enquiry / completed visit; notifies Admin."""
    from ..models import InquiryHistory
    from ..utils import notify_managers, notify
    e = db.session.get(Enquiry, enq_id) or abort(404)
    phone_digits = "".join(filter(str.isdigit, current_user.phone or ""))
    phone_last10 = phone_digits[-10:] if len(phone_digits) >= 10 else phone_digits
    owns = (
        e.customer_id == current_user.id
        or (current_user.phone and e.phone == current_user.phone)
        or (phone_last10 and e.phone and phone_last10 in e.phone)
    )
    if not owns:
        abort(404)

    try:
        rating = int(request.form.get("rating") or 0)
    except (TypeError, ValueError):
        rating = 0
    if rating < 1 or rating > 5:
        flash("Please select a rating from 1 to 5 stars.", "warning")
        return redirect(request.referrer or url_for("portal.enquiry_detail", enq_id=e.id))

    review = (request.form.get("review") or "").strip()
    stars = "★" * rating + "☆" * (5 - rating)
    details = f"{stars} ({rating}/5)" + (f" — {review}" if review else "")

    db.session.add(InquiryHistory(
        inquiry_id=e.id,
        action="Customer Rating & Review",
        actor_id=current_user.id,
        actor_name=current_user.name,
        details=details,
    ))
    db.session.add(CustomerJourneyEvent(
        customer_id=current_user.id,
        event_type="visit_rated",
        description=f"Rated {e.ref_code} {rating}/5" + (f": {review[:80]}" if review else ""),
        ref_type="enquiry",
        ref_id=e.id,
    ))
    db.session.commit()

    try:
        notify_managers(
            title=f"Customer Review ({rating}/5 ★) — {e.ref_code}",
            body=f"{current_user.name} rated {e.ref_code} {rating}/5." + (f" \"{review[:120]}\"" if review else ""),
            link=url_for("admin.enquiry_detail", enq_id=e.id),
        )
        if e.assigned_to_id:
            notify(
                e.assigned_to_id,
                f"Customer Rating ({rating}/5 ★) — {e.ref_code}",
                f"{current_user.name} rated your visit {rating}/5." + (f" \"{review[:100]}\"" if review else ""),
                link=url_for("admin.enquiry_detail", enq_id=e.id),
            )
    except Exception:
        pass

    flash("Thank you! Your rating & review have been sent to our team.", "success")
    return redirect(request.referrer or url_for("portal.enquiry_detail", enq_id=e.id))


@portal_bp.route("/journey", endpoint="journey")
@login_required
@customer_required
def journey():
    """Customer journey timeline — all milestones, quotes, visits, payments, complaints."""
    # Ensure any tickets filed by this customer have a corresponding journey event
    tickets = SupportTicket.query.filter_by(customer_id=current_user.id).all()
    created_any = False
    for tkt in tickets:
        exists = CustomerJourneyEvent.query.filter_by(
            customer_id=current_user.id,
            ref_type="ticket",
            ref_id=tkt.id,
        ).first()
        if not exists:
            db.session.add(CustomerJourneyEvent(
                customer_id=current_user.id,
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

    events = (CustomerJourneyEvent.query
              .filter_by(customer_id=current_user.id)
              .order_by(CustomerJourneyEvent.created_at.desc())
              .all())
    return render_template("portal/journey.html", events=events)


@portal_bp.route("/amc-requests", endpoint="amc_requests")
@login_required
@customer_required
def amc_requests():
    """My AMC Requests page - tracks in-progress applications, site surveys, and quotes."""
    phone_digits = "".join(filter(str.isdigit, current_user.phone or ""))
    phone_last10 = phone_digits[-10:] if len(phone_digits) >= 10 else phone_digits
    contract_filters = [Contract.customer_id == current_user.id]
    if current_user.phone:
        contract_filters.append(Contract.applicant_phone == current_user.phone)
        if phone_last10:
            contract_filters.append(Contract.applicant_phone.ilike(f"%{phone_last10}%"))
    contracts = (Contract.query
                 .filter(or_(*contract_filters))
                 .order_by(Contract.created_at.desc())
                 .all())
    pending_requests = [
        c for c in contracts
        if c.status == "pending"
        or not c.agreement_accepted
        or (c.lead_stage and c.lead_stage in ("inquiry", "inspection_scheduled", "inspection_done", "quote_sent", "pending_agreement", "agreement_pending"))
    ]
    active_contracts = [
        c for c in contracts 
        if c.status in ("active", "completed")
    ]
    events = (CustomerJourneyEvent.query
              .filter_by(customer_id=current_user.id)
              .order_by(CustomerJourneyEvent.created_at.desc())
              .all())

    inq_filters = [Enquiry.customer_id == current_user.id]
    if current_user.phone:
        inq_filters.append(Enquiry.phone == current_user.phone)
        if phone_last10:
            inq_filters.append(Enquiry.phone.ilike(f"%{phone_last10}%"))
    customer_enqs = Enquiry.query.filter(or_(*inq_filters)).order_by(Enquiry.created_at.desc()).all()
    amc_suggestions = []
    for eq in customer_enqs:
        logs = eq.history_logs or []
        sugs = [h for h in logs if h.action == "AMC Suggested to Customer"]
        if sugs:
            resps = [h for h in logs if h.action in ("AMC Recommendation Accepted", "AMC Recommendation Declined", "AMC Price Negotiation Requested")]
            amc_suggestions.append({
                "enquiry": eq,
                "suggestion": sugs[0],
                "response": resps[0] if resps else None,
            })

    return render_template("portal/amc_requests.html",
                           pending_requests=pending_requests,
                           active_contracts=active_contracts,
                           all_contracts=contracts,
                           events=events,
                           amc_suggestions=amc_suggestions)


# ─────────────────────────────────────────────────────────────────
# Customer Site Inspections & Audits
# ─────────────────────────────────────────────────────────────────

@portal_bp.route("/inspections", endpoint="inspections")
@login_required
@customer_required
def inspections():
    """Dedicated Site Inspections & Surveys page for customer portal."""
    phone_digits = "".join(filter(str.isdigit, current_user.phone or ""))
    phone_last10 = phone_digits[-10:] if len(phone_digits) >= 10 else phone_digits

    contract_filters = [Contract.customer_id == current_user.id]
    if current_user.phone:
        contract_filters.append(Contract.applicant_phone == current_user.phone)
        if phone_last10:
            contract_filters.append(Contract.applicant_phone.ilike(f"%{phone_last10}%"))
    contracts = Contract.query.options(
        joinedload(Contract.customer),
        selectinload(Contract.visits),
        selectinload(Contract.service_quotations),
    ).filter(or_(*contract_filters)).order_by(Contract.created_at.desc()).all()

    inquiry_filters = [Enquiry.customer_id == current_user.id]
    if current_user.phone:
        inquiry_filters.append(Enquiry.phone == current_user.phone)
        if phone_last10:
            inquiry_filters.append(Enquiry.phone.ilike(f"%{phone_last10}%"))
    inquiries = Enquiry.query.filter(or_(*inquiry_filters)).order_by(Enquiry.created_at.desc()).all()

    scheduled_inspections = []
    completed_inspections = []

    for c in contracts:
        if c.inspection_scheduled_date:
            hr_completed = HealthCheckReport.query.filter_by(contract_id=c.id, status="completed").first() is not None
            insp_done = hr_completed or c.lead_stage in ("inspection_done", "needs_quote", "audit_only", "rework")
            has_quote = len(c.service_quotations) > 0
            badge = "Inspection Completed · Quotation Shared" if has_quote else "Inspection Done · Waiting for Quotation" if insp_done else "Inspection Scheduled"

            insp_data = {
                "id": c.id,
                "type": "amc_request",
                "reference": c.reference,
                "service_name": "Fire Safety Site Inspection & Survey",
                "site_name": c.site_name or c.applicant_name or f"AMC Application #{c.reference}",
                "scheduled_date": c.inspection_scheduled_date,
                "time_slot": "Standard Hours (10:00 AM – 06:00 PM)",
                "technician": c.inspection_technician,
                "technician_name": c.inspection_technician.name if c.inspection_technician else "Technician Assigned",
                "technician_phone": c.inspection_technician.phone if c.inspection_technician else None,
                "address": c.site_address or c.area or "On-Site",
                "status": "completed" if insp_done else (c.lead_stage or "inspection_scheduled"),
                "badge": badge,
                "has_quote": has_quote,
                "contract_id": c.id,
                "health_reports": HealthCheckReport.query.filter_by(contract_id=c.id).all(),
            }
            if insp_done:
                completed_inspections.append(insp_data)
            elif c.status not in ("cancelled", "rejected", "expired") and not has_quote:
                scheduled_inspections.append(insp_data)

    for inq in inquiries:
        if inq.visit_scheduled_date:
            is_done = bool(inq.visit_completed_at or inq.status in ("checklist_submitted", "quotation_generated", "closed"))
            has_quote = bool(inq.quotation_id or inq.status in ("quotation_generated", "closed"))
            badge = "Inspection Completed · Quotation Shared" if has_quote else "Inspection Done · Waiting for Quotation" if is_done else "Site Visit Scheduled"

            insp_data = {
                "id": inq.id,
                "type": "enquiry",
                "reference": inq.ref_code,
                "service_name": inq.service_requirement or "On-Site Fire Safety Inspection",
                "site_name": inq.name or f"Enquiry #{inq.ref_code}",
                "scheduled_date": inq.visit_scheduled_date,
                "completed_date": inq.visit_completed_at,
                "time_slot": inq.visit_time_slot or "Standard Hours (10:00 AM – 06:00 PM)",
                "technician": inq.assigned_to,
                "technician_name": inq.assigned_to.name if inq.assigned_to else "Technician Assigned",
                "technician_phone": inq.assigned_to.phone if inq.assigned_to else None,
                "address": inq.address or inq.city or "On-Site",
                "status": "completed" if is_done else inq.status,
                "badge": badge,
                "has_quote": has_quote,
                "quotation_id": inq.quotation_id,
            }
            if is_done:
                completed_inspections.append(insp_data)
            elif not has_quote:
                scheduled_inspections.append(insp_data)

    scheduled_inspections.sort(key=lambda x: x["scheduled_date"])

    return render_template("portal/inspections.html",
                           scheduled_inspections=scheduled_inspections,
                           completed_inspections=completed_inspections)


# ─────────────────────────────────────────────────────────────────
# Wave 2 — Equipment list & detail pages
# ─────────────────────────────────────────────────────────────────

@portal_bp.route("/equipment")
@login_required
@customer_required
def equipment_list():
    """All fire safety equipment and devices across customer's contracts."""
    contracts = Contract.query.filter_by(customer_id=current_user.id).all()
    contract_ids = [c.id for c in contracts]
    equipments = (Equipment.query.filter(Equipment.contract_id.in_(contract_ids))
                  .order_by(Equipment.next_refill_date.asc().nullslast(), Equipment.name.asc())
                  .all()) if contract_ids else []
    
    overdue_count = sum(1 for eq in equipments if eq.refill_status == "overdue")
    due_soon_count = sum(1 for eq in equipments if eq.refill_status == "due_soon")
    ok_count = sum(1 for eq in equipments if eq.refill_status == "ok")

    return render_template("portal/equipment_list.html",
                           contracts=contracts, equipments=equipments,
                           overdue_count=overdue_count,
                           due_soon_count=due_soon_count,
                           ok_count=ok_count)


@portal_bp.route("/equipment/<int:equipment_id>")
@login_required
@customer_required
def equipment_detail(equipment_id):
    """Full history for one piece of equipment: refills, visits, status."""
    eq = db.session.get(Equipment, equipment_id)
    if not eq:
        abort(404)
    # Ownership check via contract
    contract = db.session.get(Contract, eq.contract_id)
    if not contract or contract.customer_id != current_user.id:
        abort(404)
    # Visits where this contract was serviced (proxy for equipment serviced)
    visits = (Visit.query
              .filter_by(contract_id=eq.contract_id)
              .filter(Visit.status == "completed")
              .order_by(Visit.completed_date.desc())
              .all())
    return render_template("portal/equipment_detail.html",
                           eq=eq, contract=contract, visits=visits)


# ─────────────────────────────────────────────────────────────────
# AMC Fire Safety Certificate (issued after 4th completed visit)
# ─────────────────────────────────────────────────────────────────

@portal_bp.route("/contract/<int:contract_id>/certificate")
@login_required
@customer_required
def amc_certificate(contract_id):
    """View (inline) or download the AMC Fire Safety Certificate PDF."""
    c = db.session.get(Contract, contract_id)
    if not c or c.customer_id != current_user.id:
        abort(404)
    if request.args.get("celebrate") == "1":
        return redirect(url_for("portal.contract", contract_id=c.id, celebrate="1", chime="1"))
    if not c.certificate_issued:
        flash("Your certificate will be available after your 4th completed visit.", "info")
        return redirect(url_for("portal.contract", contract_id=c.id))
    pdf = generate_amc_certificate_pdf(c)
    if not pdf:
        abort(500)
    as_attachment = request.args.get("view") != "1"
    return send_file(
        io.BytesIO(pdf),
        mimetype="application/pdf",
        as_attachment=as_attachment,
        download_name=f"NSE-Certificate-{c.reference}.pdf",
    )


# --------------------------------------------------------------------------- #
# Support Tickets / Complaints
# --------------------------------------------------------------------------- #

@portal_bp.route("/tickets")
@login_required
@customer_required
def tickets():
    """List all support tickets raised by this customer."""
    SupportTicket.ensure_project_columns()
    my_tickets = SupportTicket.query.filter_by(customer_id=current_user.id)\
        .order_by(SupportTicket.created_at.desc()).all()
    # Contracts & Enquiries for the "raise complaint" dropdown
    my_contracts = Contract.query.filter_by(customer_id=current_user.id)\
        .filter(Contract.status.in_(["active", "pending"])).all()
    my_enquiries = Enquiry.query.filter(
        or_(Enquiry.customer_id == current_user.id, Enquiry.phone == current_user.phone)
    ).order_by(Enquiry.created_at.desc()).all()
    return render_template("portal/tickets.html",
                           tickets=my_tickets, contracts=my_contracts, enquiries=my_enquiries)


@portal_bp.route("/tickets/raise", methods=["POST"])
@login_required
@customer_required
def raise_ticket():
    """Create a new support ticket (called from a modal form on any portal page)."""
    SupportTicket.ensure_project_columns()
    title       = request.form.get("title", "").strip()
    description = request.form.get("description", "").strip()
    voice_note  = request.form.get("voice_note", "").strip()
    contract_id = request.form.get("contract_id") or None
    enquiry_id  = request.form.get("enquiry_id") or None
    visit_id    = request.form.get("visit_id") or None
    priority    = request.form.get("priority", "normal")
    complaint_scope   = (request.form.get("complaint_scope") or "").strip() or None
    complaint_against = (request.form.get("complaint_against") or "").strip() or None
    complaint_reason  = (request.form.get("complaint_reason") or "").strip() or None
    if complaint_reason == "Other" and request.form.get("complaint_reason_other", "").strip():
        complaint_reason = request.form.get("complaint_reason_other", "").strip()

    # Support combined project selector value like "contract:12" or "enquiry:5"
    project_ref = (request.form.get("project_ref") or "").strip()
    if project_ref.startswith("contract:") and not contract_id:
        contract_id = project_ref.split(":", 1)[1]
    elif project_ref.startswith("enquiry:") and not enquiry_id:
        enquiry_id = project_ref.split(":", 1)[1]

    if not title or not description:
        flash("Please fill in the title and description.", "warning")
        return redirect(request.referrer or url_for("portal.tickets"))

    site_name = None
    # Ownership check
    if contract_id:
        try:
            c = db.session.get(Contract, int(contract_id))
            if not c or c.customer_id != current_user.id:
                contract_id = None
            else:
                site_name = c.site_name or c.reference
        except (ValueError, TypeError):
            contract_id = None
    if enquiry_id:
        try:
            enq = db.session.get(Enquiry, int(enquiry_id))
            if not enq or (enq.customer_id != current_user.id and enq.phone != current_user.phone):
                enquiry_id = None
            elif not site_name:
                site_name = enq.subject or enq.address or enq.ref_code
        except (ValueError, TypeError):
            enquiry_id = None
    visit_label = None
    if visit_id and complaint_scope in (None, "", "visit"):
        raw_vid = str(visit_id).strip()
        if raw_vid == "enq_site_visit":
            visit_label = "Site Inspection Visit"
            visit_id = None
        elif raw_vid.startswith("rv_"):
            try:
                from ..models import EnquiryVisit
                rv = db.session.get(EnquiryVisit, int(raw_vid.split("_", 1)[1]))
                if rv:
                    d_str = rv.scheduled_date.strftime("%d %b %Y") if rv.scheduled_date else ""
                    visit_label = f"Service Visit #{rv.visit_number}" + (f" ({d_str})" if d_str else "")
            except (ValueError, TypeError):
                pass
            visit_id = None
        else:
            try:
                v = db.session.get(Visit, int(raw_vid))
                if not v or (v.contract and v.contract.customer_id != current_user.id):
                    visit_id = None
                else:
                    visit_label = v.label
                    if not contract_id and v.contract_id:
                        contract_id = v.contract_id
            except (ValueError, TypeError):
                visit_id = None
    elif complaint_scope == "whole_project":
        visit_id = None

    is_project = bool(contract_id or enquiry_id or complaint_scope)
    ticket = SupportTicket(
        customer_id=current_user.id,
        contract_id=int(contract_id) if contract_id else None,
        enquiry_id=int(enquiry_id) if enquiry_id else None,
        visit_id=int(visit_id) if visit_id else None,
        visit_label=visit_label,
        title=title,
        description=description,
        voice_note=voice_note or None,
        priority=priority,
        category="project_complaint" if is_project else "complaint",
        site_name=site_name,
        complaint_scope=complaint_scope,
        complaint_against=complaint_against,
        complaint_reason=complaint_reason,
    )
    db.session.add(ticket)
    db.session.flush()   # get ticket.id for attachments

    # Actual voice note audio upload (if recorded)
    voice_file = request.files.get("voice_audio")
    if voice_file and voice_file.filename:
        vpath = save_upload(voice_file, subdir="tickets")
        if vpath:
            ticket.voice_note = vpath

    # Photo / video attachments
    files = request.files.getlist("attachments")
    for f in files:
        if f and f.filename:
            ext = f.filename.rsplit(".", 1)[-1].lower()
            atype = "video" if ext in ("mp4", "mov", "avi", "webm") else "photo"
            path = save_upload(f, subdir="tickets")
            db.session.add(TicketAttachment(
                ticket_id=ticket.id, file_path=path, attachment_type=atype))

    db.session.add(CustomerJourneyEvent(
        customer_id=current_user.id,
        event_type="complaint_filed",
        description=f"Complaint filed: {ticket.reference} — {ticket.title}",
        ref_type="ticket",
        ref_id=ticket.id,
        created_at=ticket.created_at,
    ))

    db.session.commit()

    # Notify managers only for project-specific complaints; general tickets notify staff
    _notify_fn = notify_managers if is_project else notify_staff
    _notify_fn(
        f"New complaint: {ticket.reference}",
        f"{current_user.name} raised '{title}'.",
        link=url_for("admin.ticket_detail", ticket_id=ticket.id),
    )

    flash(f"Complaint {ticket.reference} submitted. Our team will respond within 24 hours.", "success")
    return redirect(url_for("portal.ticket_detail", ticket_id=ticket.id))


@portal_bp.route("/tickets/<int:ticket_id>")
@login_required
@customer_required
def ticket_detail(ticket_id):
    t = SupportTicket.query.filter_by(id=ticket_id,
                                      customer_id=current_user.id).first_or_404()
    return render_template("portal/ticket_detail.html", ticket=t)


@portal_bp.route("/tickets/<int:ticket_id>/retrigger", methods=["POST"])
@login_required
@customer_required
def retrigger_ticket(ticket_id):
    """Re-trigger an unresolved ticket as a reminder to staff (>24h no reply)."""
    t = SupportTicket.query.filter_by(id=ticket_id,
                                      customer_id=current_user.id).first_or_404()
    if not t.can_retrigger:
        flash("Ticket cannot be re-triggered yet — please wait 24 hours or until staff reply.", "info")
        return redirect(url_for("portal.ticket_detail", ticket_id=t.id))

    from datetime import datetime, timedelta, date
    t.retrigger_count = (t.retrigger_count or 0) + 1
    t.retriggered_at = datetime.utcnow()
    db.session.commit()

    notify_staff(
        f"Complaint reminder: {t.reference}",
        f"{current_user.name} re-triggered '{t.title}' — still awaiting acknowledgement.",
        link=url_for("admin.ticket_detail", ticket_id=t.id),
    )
    flash("Reminder sent to the team. We will respond shortly.", "success_chime")
    return redirect(url_for("portal.ticket_detail", ticket_id=t.id))


# =========================================================================== #
# Wave 11 — customer-initiated renewal, plan upgrade, defect acknowledgement
# =========================================================================== #
@portal_bp.route("/contract/<int:contract_id>/renew", methods=["POST"])
@login_required
@customer_required
def request_renewal(contract_id):
    """Customer asks to renew — notifies staff to raise a renewal quote."""
    c = _own_contract(contract_id)
    db.session.add(CustomerJourneyEvent(
        customer_id=current_user.id, event_type="quote_requested",
        description=f"Requested renewal of {c.reference}",
        ref_type="contract", ref_id=c.id))
    db.session.commit()
    notify_staff(f"Renewal requested — {c.reference}",
                 f"{current_user.name} wants to renew {c.reference}. Raise a renewal quote.",
                 link=url_for("admin.contract", contract_id=c.id))
    flash("Thanks! We'll prepare your renewal quotation and share it here shortly.",
          "success_chime")
    return redirect(url_for("portal.contract", contract_id=c.id))


@portal_bp.route("/contract/<int:contract_id>/upgrade", methods=["GET", "POST"])
@login_required
@customer_required
def upgrade_plan(contract_id):
    """Mid-contract plan upgrade — auto-creates a prorated ServiceQuotation for
    the difference between the current and the chosen higher plan."""
    c = _own_contract(contract_id)
    plans = AMCPlan.query.filter_by(active=True).order_by(AMCPlan.price).all()
    current_price = (c.plan.price if c.plan else c.price or 0)
    higher = [p for p in plans if p.price > current_price]

    if request.method == "POST":
        target = db.session.get(AMCPlan, int(request.form.get("plan_id"))) if request.form.get("plan_id") else None
        if not target or target.price <= current_price:
            flash("Choose a higher plan to upgrade to.", "warning")
            return redirect(url_for("portal.upgrade_plan", contract_id=c.id))
        # Prorate the difference over the remaining contract months.
        remaining_days = max(0, (c.end_date - datetime.utcnow().date()).days) if c.end_date else 365
        frac = min(1.0, max(0.0, remaining_days / 365.0))
        diff = int(round((target.price - current_price) * frac))
        sq = ServiceQuotation(
            service_type="amc", customer_name=current_user.name,
            customer_phone=current_user.phone, customer_email=current_user.email,
            project_name=c.site_name, customer_address=c.site_address,
            status="sent", sent_at=datetime.utcnow(),
            contract_id=c.id, customer_id=current_user.id,
            gst_percent=18.0, valid_days=15,
            notes=f"Mid-term upgrade of {c.reference}: "
                  f"{(c.plan.name if c.plan else 'current plan')} → {target.name}. "
                  f"Prorated for {remaining_days} days remaining.")
        sq.generate_number()
        db.session.add(sq)
        db.session.flush()
        db.session.add(ServiceQuotationItem(
            quotation_id=sq.id, category="AMC Upgrade",
            description=f"Upgrade to {target.name} (prorated difference, "
                        f"{remaining_days} days remaining)",
            unit="Job", quantity=1.0, rate=float(diff), sort_order=1))
        db.session.add(CustomerJourneyEvent(
            customer_id=current_user.id, event_type="quote_sent",
            description=f"Upgrade quote {sq.quotation_number} raised: {target.name}",
            ref_type="service_quotation", ref_id=sq.id))
        db.session.commit()
        notify_staff(f"Upgrade requested — {c.reference}",
                     f"{current_user.name} wants to upgrade to {target.name} "
                     f"(prorated ₹{diff:,.0f}).",
                     link=url_for("sq.detail_quotation", sq_id=sq.id))
        flash(f"Upgrade quote {sq.reference} prepared — review and accept it below.",
              "success_chime")
        return redirect(url_for("portal.service_quotation", sq_id=sq.id))

    return render_template("portal/upgrade.html", c=c, higher=higher,
                           current_price=current_price)


@portal_bp.route("/defect/<int:defect_id>/acknowledge", methods=["POST"])
@login_required
@customer_required
def acknowledge_defect(defect_id):
    d = db.session.get(VisitDefect, defect_id) or abort(404)
    if not d.contract or d.contract.customer_id != current_user.id:
        abort(404)
    if d.status == "open":
        d.status = "acknowledged"
        d.acknowledged_at = datetime.utcnow()
        db.session.commit()
        notify_staff(f"Defect {d.reference} acknowledged",
                     f"{current_user.name} acknowledged: {d.equipment_name}.",
                     link=url_for("admin.contract", contract_id=d.contract_id))
    flash("Thank you — we've noted your acknowledgement of this fault.", "success")
    return redirect(url_for("portal.contract", contract_id=d.contract_id))


@portal_bp.route("/service-quotation/<int:sq_id>/pay-online")
@login_required
@customer_required
def service_quotation_pay_online(sq_id):
    """Logged-in customer pays a quotation online via Razorpay (if configured)."""
    from .. import payments
    sq = db.session.get(ServiceQuotation, sq_id) or abort(404)
    if sq.customer_id != current_user.id and sq.customer_phone != current_user.phone:
        abort(404)
    if not payments.enabled():
        flash("Online payment is not enabled yet — please use UPI or contact us.", "info")
        return redirect(url_for("portal.service_quotation", sq_id=sq.id))
    order = payments.create_order(sq.grand_total, receipt=sq.reference,
                                  notes={"quotation": sq.reference})
    if not order:
        flash("Online payment is temporarily unavailable.", "warning")
        return redirect(url_for("portal.service_quotation", sq_id=sq.id))
    sq.gateway_order_id = order["id"]
    db.session.commit()
    return render_template("portal/checkout.html", sq=sq, order=order,
                           key_id=payments.key_id())


@portal_bp.route("/service-quotation/<int:sq_id>/pay-online/verify", methods=["POST"])
@login_required
@customer_required
def service_quotation_pay_online_verify(sq_id):
    from .. import payments
    sq = db.session.get(ServiceQuotation, sq_id) or abort(404)
    if sq.customer_id != current_user.id and sq.customer_phone != current_user.phone:
        abort(404)
    order_id = request.form.get("razorpay_order_id")
    payment_id = request.form.get("razorpay_payment_id")
    signature = request.form.get("razorpay_signature")
    if payments.verify_payment_signature(order_id, payment_id, signature):
        payments.mark_quote_paid(sq, payment_id=payment_id, method="online")
        notify_staff(f"Online payment received — {sq.reference}",
                     f"{sq.customer_name} paid ₹{sq.grand_total:,.0f} online.",
                     link=url_for("sq.detail_quotation", sq_id=sq.id))
        flash("Payment successful — thank you!", "success_chime")
    else:
        flash("We could not verify the payment. If money was deducted it will be reconciled.",
              "warning")
    return redirect(url_for("portal.service_quotation", sq_id=sq.id))
