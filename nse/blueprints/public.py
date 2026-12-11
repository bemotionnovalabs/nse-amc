from datetime import datetime, timedelta

from flask import (Blueprint, render_template, request, redirect, url_for,
                   flash, current_app)
from flask_login import current_user, login_user

from ..extensions import db
from ..models import (AMCPlan, Contract, ServiceRequest, Enquiry, User,
                      RefillOrder, RefillItem, FormAttachment, VisitFeedback,
                      CustomerJourneyEvent, ServiceQuotation, InquiryHistory, InquiryPhoto)
from ..utils import notify, notify_staff, notify_managers, notify_team_leaders, save_upload, upi_qr_data_uri

public_bp = Blueprint("public", __name__)


def _save_attachments(files, ref_type, ref_id, att_type="photo"):
    """Save a list of FileStorage objects as FormAttachment rows. Accepts both
    images, short video clips, and audio notes — setting appropriate attachment_type."""
    image_ext = {"png", "jpg", "jpeg", "gif", "webp"}
    video_ext = {"mp4", "mov", "webm", "m4v", "avi"}
    audio_ext = {"wav", "mp3", "ogg", "m4a", "aac"}
    for f in files:
        if not f or not f.filename:
            continue
        ext = f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
        if ext in audio_ext or (f.mimetype and f.mimetype.startswith("audio/")):
            kind = "audio"
        elif ext in video_ext:
            kind = "video"
        else:
            kind = att_type
        path = save_upload(f, f"form/{ref_type}/{ref_id}",
                           image_ext | video_ext | audio_ext | {"pdf"})
        if path:
            db.session.add(FormAttachment(
                ref_type=ref_type, ref_id=ref_id,
                file_path=path, attachment_type=kind))


_PLAN_CACHE = {"ts": 0.0, "plans": None}


@public_bp.route("/")
def home():
    import time as _t
    now = _t.time()
    if _PLAN_CACHE["plans"] is not None and (now - _PLAN_CACHE["ts"]) < 300:
        plans = _PLAN_CACHE["plans"]
    else:
        plans = AMCPlan.query.filter_by(active=True).order_by(AMCPlan.price).all()
        for _p in plans:
            try:
                db.session.expunge(_p)
            except Exception:
                pass
        _PLAN_CACHE["plans"] = plans
        _PLAN_CACHE["ts"] = now

    # Hero dashboard card personalisation:
    #   • logged-in customer WITH a contract → show their real data
    #   • logged-in customer with NO contract (new) → hide the card
    #   • anonymous visitor / staff → show the marketing demo card (default)
    hero_contract = None
    hero_hide = False
    if current_user.is_authenticated and getattr(current_user, "role", None) == "customer":
        # Prefer an active contract linked by customer_id
        active = Contract.query.filter_by(
            customer_id=current_user.id, status="active").order_by(
            Contract.created_at.desc()).first()
        # Fall back to any contract linked by customer_id
        by_id = (Contract.query
                 .filter_by(customer_id=current_user.id)
                 .order_by(Contract.created_at.desc())
                 .first())
        hero_contract = active or by_id
        # Also look for pending contracts matched only by phone (applied before
        # the customer account existed — applicant_phone set but customer_id not)
        if not hero_contract and current_user.phone:
            by_phone = (Contract.query
                        .filter_by(applicant_phone=current_user.phone)
                        .filter(Contract.customer_id.is_(None))
                        .order_by(Contract.created_at.desc())
                        .first())
            hero_contract = by_phone
        if not hero_contract:
            hero_hide = True

    hero_ctx = {}
    if hero_contract:
        c = hero_contract
        total = c.total_visits or 0
        done = c.completed_visits
        compliance = int(round(done / total * 100)) if total else 100
        cid = c.customer_id or (current_user.id if current_user.is_authenticated else None)
        open_reqs = (ServiceRequest.query.filter(
            ServiceRequest.customer_id == cid,
            ServiceRequest.status.notin_(["completed", "cancelled"])).count()
            if cid else 0)
        last_done = max(
            (v for v in c.visits if v.status == "completed" and v.completed_date),
            key=lambda v: v.completed_date, default=None)
        hero_ctx = {
            "title": c.site_name or c.applicant_name or "Your site",
            "subtitle": (c.plan.name if c.plan else "Annual Maintenance Contract")
                        + (f" · {c.start_date.year}" if c.start_date else ""),
            "status": c.status,
            "compliance": compliance,
            "done": done, "total": total,
            "next_visit": c.next_visit,
            "equipment_count": len(c.equipment),
            "last_report": last_done,
            "open_requests": open_reqs,
        }

    return render_template("site/home.html", plans=plans,
                           hero_contract=hero_contract, hero_hide=hero_hide,
                           hero=hero_ctx)


@public_bp.route("/plans")
def plans():
    residential = AMCPlan.query.filter_by(active=True, category="residential").order_by(AMCPlan.price).all()
    commercial = AMCPlan.query.filter_by(active=True, category="commercial").order_by(AMCPlan.price).all()
    return render_template("site/plans.html", residential=residential, commercial=commercial)


@public_bp.route("/apply", methods=["GET", "POST"])
def apply():
    """Customer 'Send Enquiry' entry point (the '+ New AMC' button). This is
    always Flow 1 (customer-initiated) — no plan is picked here; a technician
    inspects the site first and a quotation follows only after that. Project
    handovers (Flow 2) are staff-only and created from admin.leads instead."""
    cu = db.session.get(User, current_user.id) if (current_user.is_authenticated and getattr(current_user, "role", None) == "customer") else None
    my_sites = (Contract.query.filter_by(customer_id=cu.id)
                .order_by(Contract.created_at.desc()).all()) if cu else []
    if cu:
        try:
            from ..models import SavedProperty
            SavedProperty.__table__.create(db.engine, checkfirst=True)
            saved_props = SavedProperty.query.filter_by(customer_id=cu.id).order_by(SavedProperty.created_at.desc()).all()
            my_sites = list(saved_props) + list(my_sites)
        except Exception:
            pass

    if request.method == "POST":
        f = request.form
        voice = (f.get("voice_note") or "").strip()
        lat = (f.get("latitude") or "").strip()
        lng = (f.get("longitude") or "").strip()

        raw_site_id = f.get("existing_site_id")
        try:
            related_id = int(raw_site_id) if raw_site_id else None
        except (ValueError, TypeError):
            related_id = None
        related = db.session.get(Contract, related_id) if related_id else None
        if related and cu and related.customer_id == cu.id:
            site_name = (f.get("site_name") or "").strip() or related.site_name
            site_address = (f.get("site_address") or "").strip() or related.site_address
            area = (f.get("area") or "").strip() or related.area
        else:
            related = None
            site_name = (f.get("site_name") or "").strip()
            site_address = (f.get("site_address") or "").strip()
            area = (f.get("area") or "").strip()

        name = (f.get("name") or "").strip() or (cu.name if cu else "")
        phone = (f.get("phone") or "").strip() or (cu.phone if cu else "")
        email = (f.get("email") or "").strip() or (cu.email if cu else "")

        # Save / persist contact details for logged-in customer
        if cu:
            if name and cu.name != name:
                cu.name = name
            if email and cu.email != email:
                dup = User.query.filter(User.email == email, User.id != cu.id).first()
                if not dup:
                    cu.email = email
            if site_address and not cu.address:
                cu.address = site_address
            if area and not cu.area:
                cu.area = area

        contract = Contract(
            status="pending", lead_stage="new", project_type="new",
            site_name=site_name, site_address=site_address, area=area,
            applicant_name=name, applicant_phone=phone, applicant_email=email,
            property_type=f.get("property_type"),
            problem_description=(f.get("problem_description") or "").strip() or None,
            voice_note=voice or None,
            payment_mode=f.get("payment_mode", "cash"),
            latitude=lat or None, longitude=lng or None,
            related_contract_id=related.id if related else None,
            customer_id=cu.id if cu else None,
        )
        if not contract.customer_id and phone:
            existing = User.query.filter_by(phone=phone, role="customer").first()
            if existing:
                contract.customer_id = existing.id
        db.session.add(contract)
        db.session.commit()

        # Save actual recorded voice note audio (if recorded by client)
        try:
            voice_file = request.files.get("voice_audio")
            if voice_file and voice_file.filename:
                audio_path = save_upload(voice_file, f"form/contract/{contract.id}",
                                         {"webm", "wav", "mp3", "ogg", "m4a", "aac", "mp4"})
                if audio_path:
                    contract.voice_note = audio_path
                    db.session.add(FormAttachment(
                        ref_type="contract", ref_id=contract.id,
                        file_path=audio_path, attachment_type="audio",
                        caption="Customer Recorded Voice Note"
                    ))
                    db.session.commit()
        except Exception as e:
            current_app.logger.warning("Failed saving contract voice note: %s", e)

        # Save uploaded site photos/videos
        try:
            _save_attachments(request.files.getlist("site_photos"), "contract", contract.id, "photo")
            db.session.commit()
        except Exception as e:
            current_app.logger.warning("Failed saving contract photos: %s", e)

        if contract.customer_id:
            try:
                db.session.add(CustomerJourneyEvent(
                    customer_id=contract.customer_id,
                    event_type="enquiry_submitted",
                    description=f"Enquiry submitted for {contract.site_name or contract.area or 'new site'} via website.",
                    ref_type="contract",
                    ref_id=contract.id
                ))
                db.session.commit()
            except Exception as e:
                current_app.logger.warning("Failed logging customer journey event: %s", e)

        try:
            notify_managers(
                f"New enquiry — {contract.reference}",
                f"{name} · {site_name or area or 'site not named'}"
                + (f" — \"{contract.problem_description[:80]}\"" if contract.problem_description else ""),
                link=url_for("admin.lead_detail", lead_id=contract.id))
        except Exception as e:
            current_app.logger.warning("Failed notifying managers: %s", e)

        msg = ("Thank you — your enquiry has been sent. Our technician will visit, "
               "inspect your site, and share a quotation — no payment now.")
        return render_template("site/submitted.html",
                               kind="Enquiry", reference=contract.reference,
                               sq_ref=None, message=msg)

    return render_template("site/apply.html", my_sites=my_sites)


@public_bp.route("/emergency", methods=["GET", "POST"])
def emergency():
    if request.method == "POST":
        f = request.form
        sr = ServiceRequest(
            request_type="emergency",
            name=f.get("name"),
            phone=f.get("phone"),
            email=f.get("email"),
            area=f.get("area"),
            location=f.get("location"),
            description=f.get("description"),
            payment_mode=f.get("payment_mode", "cash"),
            status="new",
            # Wave 11 — emergency SLA: respond within 4 hours
            sla_due_at=datetime.utcnow() + timedelta(hours=4),
        )
        existing = User.query.filter_by(phone=f.get("phone"), role="customer").first()
        if existing:
            sr.customer_id = existing.id
        db.session.add(sr)
        db.session.commit()
        notify_staff(f"Emergency request {sr.reference}",
                     f"{sr.name} · {sr.area or sr.location or ''} — respond within 4h.",
                     link=url_for("admin.service_request", req_id=sr.id))
        return render_template("site/submitted.html",
                               kind="Emergency visit request", reference=sr.reference,
                               message="Our Fire Emergency Response team has been alerted. "
                                       "We will call you shortly with the team's ETA. For an "
                                       "immediate response, please also call our hotline.")
    return render_template("site/emergency.html")


@public_bp.route("/noc", methods=["GET", "POST"])
def noc():
    if request.method == "POST":
        f = request.form
        # Voice note merges into description
        voice = (f.get("voice_note") or "").strip()
        desc = (f.get("description") or "").strip()
        combined_desc = (f"[Voice note] {voice}\n\n{desc}".strip() if voice else desc) or None
        sr = ServiceRequest(
            request_type="noc",
            name=f.get("name"),
            phone=f.get("phone"),
            email=f.get("email"),
            area=f.get("area"),
            location=f.get("location"),
            description=combined_desc,
            voice_note=voice or None,
            payment_mode=f.get("payment_mode", "cash"),
            status="new",
        )
        db.session.add(sr)
        db.session.commit()
        # Save actual recorded voice note audio (if recorded by client)
        voice_file = request.files.get("voice_audio")
        if voice_file and voice_file.filename:
            audio_path = save_upload(voice_file, f"form/service_request/{sr.id}",
                                     {"webm", "wav", "mp3", "ogg", "m4a", "aac", "mp4"})
            if audio_path:
                sr.voice_note = audio_path
                db.session.add(FormAttachment(
                    ref_type="service_request", ref_id=sr.id,
                    file_path=audio_path, attachment_type="audio",
                    caption="Customer Recorded Voice Note"
                ))

        # Old NOC document upload
        noc_doc = request.files.get("noc_document")
        if noc_doc and noc_doc.filename:
            path = save_upload(noc_doc, f"form/service_request/{sr.id}",
                               {"pdf", "png", "jpg", "jpeg"})
            if path:
                sr.noc_document_path = path
        # Site photos
        _save_attachments(request.files.getlist("site_photos"),
                          "service_request", sr.id, "photo")
        db.session.commit()
        return render_template("site/submitted.html",
                               kind="NOC request", reference=sr.reference,
                               message="Our team will review your NOC requirement and get back "
                                       "to you with the documents and process needed.")
    return render_template("site/noc.html")


@public_bp.route("/refill", methods=["GET", "POST"])
def refill():
    if request.method == "POST":
        f = request.form
        order = RefillOrder(
            name=f.get("name"), phone=f.get("phone"), email=f.get("email"),
            area=f.get("area"), address=f.get("address"),
            service_mode=f.get("service_mode", "onsite"),
            payment_mode=f.get("payment_mode", "cash"),
            notes=f.get("notes"), status="new",
        )
        existing = User.query.filter_by(phone=f.get("phone"), role="customer").first()
        if existing:
            order.customer_id = existing.id
        types = f.getlist("item_type")
        caps = f.getlist("item_capacity")
        qtys = f.getlist("item_qty")
        for i, t in enumerate(types):
            t = (t or "").strip()
            if not t:
                continue
            cap = (caps[i].strip() if i < len(caps) else "")
            try:
                qty = int(qtys[i]) if i < len(qtys) and qtys[i] else 1
            except (ValueError, TypeError):
                qty = 1
            order.items.append(RefillItem(ext_type=t, capacity=cap, quantity=max(1, qty)))
        if not order.items:
            flash("Please add at least one extinguisher to refill.", "warning")
            return render_template("site/refill.html")
        db.session.add(order)
        db.session.commit()
        return render_template(
            "site/submitted.html", kind="Refill booking", reference=order.reference,
            message="Your extinguisher refill is booked. Our team will call to confirm "
                    "pickup/visit timing and the final amount after inspection.")
    return render_template("site/refill.html")


@public_bp.route("/enquiry", methods=["GET", "POST"], defaults={"lead_category": "enquiry"})
@public_bp.route("/site-inspection", methods=["GET", "POST"], endpoint="site_inspection", defaults={"lead_category": "inspection"})
def enquiry(lead_category="enquiry"):
    lead_cat = lead_category if lead_category in ("enquiry", "inspection") else "enquiry"
    cu = db.session.get(User, current_user.id) if (current_user.is_authenticated and getattr(current_user, "role", None) == "customer") else None
    my_sites = (Contract.query.filter_by(customer_id=cu.id).order_by(Contract.created_at.desc()).all()) if cu else []
    if cu:
        try:
            from ..models import SavedProperty
            SavedProperty.__table__.create(db.engine, checkfirst=True)
            saved_props = SavedProperty.query.filter_by(customer_id=cu.id).order_by(SavedProperty.created_at.desc()).all()
            my_sites = list(saved_props) + list(my_sites)
        except Exception:
            pass

    if request.method == "POST":
        f = request.form
        voice = (f.get("voice_note") or "").strip()
        lat = (f.get("latitude") or "").strip()
        lng = (f.get("longitude") or "").strip()

        raw_site_id = f.get("existing_site_id")
        try:
            related_id = int(raw_site_id) if raw_site_id else None
        except (ValueError, TypeError):
            related_id = None
        related = db.session.get(Contract, related_id) if related_id else None
        if related and cu and related.customer_id == cu.id:
            site_name = (f.get("site_name") or "").strip() or related.site_name
            site_address = (f.get("site_address") or f.get("address") or "").strip() or related.site_address
            area = (f.get("area") or "").strip() or related.area
        else:
            related = None
            site_name = (f.get("site_name") or "").strip()
            site_address = (f.get("site_address") or f.get("address") or "").strip()
            area = (f.get("area") or "").strip()

        name = (f.get("name") or "").strip() or (cu.name if cu else "")
        phone = (f.get("phone") or "").strip() or (cu.phone if cu else "")
        email = (f.get("email") or "").strip() or (cu.email if cu else "")
        service_requirement = f.get("service_requirement", "Fire Safety Inspection & AMC").strip()
        subject = f.get("subject", "").strip() or f"{service_requirement} Enquiry"
        if site_name:
            subject = f"{service_requirement} — {site_name}"
        if lead_cat == "inspection" and "inspection" not in subject.lower():
            subject = f"Site Inspection — {site_name or service_requirement}"
        message = (f.get("message") or f.get("problem_description") or "").strip()

        cu_id = None
        if cu:
            cu_id = cu.id
            if name and cu.name != name:
                cu.name = name
            if email and cu.email != email:
                dup = User.query.filter(User.email == email, User.id != cu.id).first()
                if not dup:
                    cu.email = email
            if site_address and not cu.address:
                cu.address = site_address
            if area and not cu.area:
                cu.area = area
        elif phone:
            existing = User.query.filter_by(phone=phone).first()
            if existing:
                cu_id = existing.id

        e = Enquiry(
            name=name, phone=phone, email=email,
            address=site_address, area=area, city=f.get("city", "Surat, Gujarat").strip(),
            latitude=lat or None, longitude=lng or None,
            service_requirement=service_requirement,
            subject=subject, message=message or "Site inspection & AMC enquiry submitted.",
            customer_id=cu_id,
            status="new"
        )
        db.session.add(e)
        db.session.flush()

        e.reference = f"ENQ-{e.id:04d}"

        # Save voice note if recorded
        try:
            voice_file = request.files.get("voice_audio")
            if voice_file and voice_file.filename:
                audio_path = save_upload(voice_file, f"form/enquiry/{e.id}",
                                         {"webm", "wav", "mp3", "ogg", "m4a", "aac", "mp4"})
                if audio_path:
                    db.session.add(FormAttachment(
                        ref_type="enquiry", ref_id=e.id,
                        file_path=audio_path, attachment_type="audio",
                        caption="Customer Recorded Voice Note"
                    ))
            elif voice:
                db.session.add(FormAttachment(
                    ref_type="enquiry", ref_id=e.id,
                    file_path=voice, attachment_type="audio",
                    caption="Customer Voice Note URL"
                ))
            db.session.commit()
        except Exception as ex:
            current_app.logger.warning("Failed saving enquiry voice note: %s", ex)

        # Save photos / videos
        try:
            _save_attachments(request.files.getlist("site_photos"), "enquiry", e.id, "photo")
            db.session.commit()
        except Exception as ex:
            current_app.logger.warning("Failed saving enquiry photos: %s", ex)

        # Log initial history
        try:
            history = InquiryHistory(
                inquiry_id=e.id,
                action="Enquiry Created",
                actor_name=name or "Customer",
                details=f"Enquiry generated via public portal. Service requirement: {service_requirement} at {site_name or area or 'Surat'}."
            )
            db.session.add(history)
            if cu_id:
                db.session.add(CustomerJourneyEvent(
                    customer_id=cu_id,
                    event_type="enquiry_submitted",
                    description=f"Enquiry {e.reference} submitted for {site_name or area or 'site'}.",
                    ref_type="enquiry",
                    ref_id=e.id
                ))
            db.session.commit()
        except Exception as ex:
            current_app.logger.warning("Failed logging enquiry history: %s", ex)

        # Notify Team Leader
        try:
            notify_team_leaders(
                title=f"New Enquiry — {e.reference}",
                body=f"{name} requested {service_requirement} at {site_name or area or 'Surat'}. Forwarded to Team Leader for technician assignment.",
                link=url_for("admin.enquiry_detail", enq_id=e.id)
            )
        except Exception:
            pass

        # Send auto-reply confirmation email if recipient is present
        try:
            from ..email_service import send_enquiry_confirmation
            send_enquiry_confirmation(e)
        except Exception:
            pass

        flash(f"Thank you, {name}! Your enquiry ({e.reference}) has been received and forwarded to our Team Leader. An engineer will be assigned for your site inspection.", "success")
        return redirect(url_for("portal.dashboard" if cu else "public.enquiry"))
    return render_template("site/enquiry.html", my_sites=my_sites, lead_category=lead_cat)


@public_bp.route("/faq")
def faq():
    return render_template("site/faq.html")


@public_bp.route("/about")
def about():
    return render_template("site/about.html")


@public_bp.route("/policy")
def policy():
    return render_template("site/policy.html")


@public_bp.route("/qr")
def qr():
    """Mobile QR code page — QR generated server-side (no CDN dependency)."""
    import socket, io, base64
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
        s.close()
    except Exception:
        local_ip = "127.0.0.1"
    from flask import current_app
    port = current_app.config.get("PORT", 5055)
    url  = f"http://{local_ip}:{port}"

    # Generate QR code as base64 PNG (qrcode is installed in .venv)
    qr_b64 = None
    try:
        import qrcode
        qr = qrcode.QRCode(version=2, box_size=10, border=3,
                           error_correction=qrcode.constants.ERROR_CORRECT_M)
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="#16235b", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        qr_b64 = base64.b64encode(buf.getvalue()).decode()
    except Exception:
        pass

    return render_template("site/qr.html", url=url, local_ip=local_ip,
                           port=port, qr_b64=qr_b64)


# ─────────────────────────────────────────────────────────────────
# Post-visit feedback (token-based, no login required)
# ─────────────────────────────────────────────────────────────────

@public_bp.route("/feedback/<token>", methods=["GET", "POST"])
def visit_feedback(token):
    fb = VisitFeedback.query.filter_by(token=token).first_or_404()

    if fb.is_submitted:
        return render_template("site/feedback_done.html", fb=fb)

    if request.method == "POST":
        f = request.form
        try:
            fb.rating_behaviour     = int(f.get("rating_behaviour", 0))
            fb.rating_quality       = int(f.get("rating_quality", 0))
            fb.rating_punctuality   = int(f.get("rating_punctuality", 0))
            fb.rating_communication = int(f.get("rating_communication", 0))
            fb.rating_overall       = int(f.get("rating_overall", 0))
            fb.comment = f.get("comment", "").strip()
        except (ValueError, TypeError):
            flash("Please rate all dimensions.", "danger")
            return redirect(url_for("public.visit_feedback", token=token))

        # Log journey event
        if fb.customer_id:
            db.session.add(CustomerJourneyEvent(
                customer_id=fb.customer_id,
                event_type="feedback_given",
                description=f"Feedback submitted for {fb.visit.label} — Overall: {fb.rating_overall}/5",
                ref_type="visit", ref_id=fb.visit_id,
            ))

        db.session.commit()

        # Notify technician and staff
        if fb.technician_id:
            notify(fb.technician_id, f"{fb.rating_overall}/5 — {fb.visit.label} rated",
                   f"Customer rated {fb.visit.label} of {fb.visit.contract.reference} {fb.rating_overall}/5.",
                   link=url_for("admin.visit", visit_id=fb.visit_id))
        notify_staff(f"Feedback received — {fb.visit.contract.reference} {fb.visit.label}",
                     f"Customer rated {fb.rating_overall}/5"
                     + (f": {fb.comment[:80]}" if fb.comment else "."),
                     link=url_for("admin.visit", visit_id=fb.visit_id))
        return render_template("site/feedback_done.html", fb=fb)

    return render_template("site/feedback_form.html", fb=fb)


# ─────────────────────────────────────────────────────────────────
# Custom / tailored AMC plan enquiry
# ─────────────────────────────────────────────────────────────────

@public_bp.route("/custom-plan", methods=["GET", "POST"])
def custom_plan():
    """Enquiry form for clients who need a plan beyond the standard tiers."""
    if request.method == "POST":
        f = request.form
        name     = f.get("name", "").strip()
        phone    = f.get("phone", "").strip()
        email    = f.get("email", "").strip()
        services = ", ".join(f.getlist("services")) or "Not specified"
        msg_parts = [
            f"Name: {name}",
            f"Phone: {phone}",
            f"Email: {email}" if email else None,
            f"Property type: {f.get('property_type', '')}",
            f"Floors: {f.get('floors', '')}",
            f"Area (sq ft): {f.get('area_sqft', '')}",
            f"Extinguishers on site: {f.get('extinguishers', '')}",
            f"Services required: {services}",
            f"Additional notes: {f.get('requirements', '')}" if f.get('requirements', '').strip() else None,
        ]
        message = "\n".join(p for p in msg_parts if p)
        e = Enquiry(name=name, phone=phone, email=email,
                    subject="Custom AMC Plan Enquiry",
                    message=message, status="new")
        db.session.add(e)
        db.session.flush()
        e.reference = f"ENQ-{e.id:04d}"
        db.session.commit()
        notify_managers(
            title=f"New Custom Plan Enquiry — {e.reference}",
            body=f"{name} submitted custom AMC enquiry. Tap to review lead.",
            link=url_for("admin.enquiry_detail", enq_id=e.id)
        )
        flash("Thank you! Our team will contact you within 24 hours with a tailored plan.", "success")
        return redirect(url_for("public.custom_plan"))
    return render_template("site/custom_plan.html")


# ─────────────────────────────────────────────────────────────────
# No-login public quotation link  (/q/<token>)
# The engineer WhatsApps this link; the client opens it with NO login,
# NO OTP, NO app download — sees the quote and pays. Designed for
# non-tech-savvy / elderly users: big text, 2-3 buttons, one task per screen.
# ─────────────────────────────────────────────────────────────────

def _ensure_customer_account(sq):
    """Silently create (or link) the customer's account from quote details.

    Returns the User or None. Mobile number is the login key; email is optional.
    Never overwrites an existing account — links to it by phone, then email.
    """
    if sq.customer_id:
        user = sq.customer
        if user and not current_user.is_authenticated:
            login_user(user, remember=True)
        return user
    user = None
    phone = (sq.customer_phone or "").strip()
    email = (sq.customer_email or "").strip()
    if phone:
        user = User.query.filter_by(phone=phone).first()
    if not user and email:
        user = User.query.filter_by(email=email).first()
    if not user and phone:
        user = User(
            role="customer",
            name=sq.customer_name or "Customer",
            phone=phone,
            email=email or None,
            company_name=(sq.project_name or None),
            address=(sq.customer_address or None),
        )
        db.session.add(user)
        db.session.flush()
    if user and not sq.customer_id:
        sq.customer_id = user.id
    if user and not current_user.is_authenticated:
        # Seamless for non-tech-savvy customers: they just paid/accepted via a
        # WhatsApp link, so log them straight into their portal account instead
        # of also making them do an OTP round-trip to see the same contract.
        login_user(user, remember=True)
    return user


def _get_sq_by_token(token):
    sq = ServiceQuotation.query.filter_by(public_token=token).first()
    if not sq:
        from flask import abort
        abort(404)
    return sq


@public_bp.route("/q/<token>")
def public_quote(token):
    """Senior-friendly, no-login view of a quotation."""
    sq = _get_sq_by_token(token)
    # Mark viewed (first open) — does not require a customer account.
    if sq.status == "sent":
        sq.status = "viewed"
        sq.viewed_at = datetime.utcnow()
        db.session.commit()
    upi_configured = bool(current_app.config.get("COMPANY_UPI_ID"))
    return render_template("site/quote_public.html", sq=sq,
                           upi_configured=upi_configured)


@public_bp.route("/q/<token>/pay", methods=["POST"])
def public_quote_pay(token):
    """Client picked a payment method. Accept the quote + auto-create account."""
    sq = _get_sq_by_token(token)
    method = request.form.get("method", "")
    if method not in ("upi", "cash", "cheque"):
        flash("Please choose a payment option.", "warning")
        return redirect(url_for("public.public_quote", token=token))

    _ensure_customer_account(sq)

    # Choosing to pay = accepting the quotation.
    if sq.status in ("draft", "sent", "viewed", "negotiation_requested"):
        sq.status = "accepted"
        sq.responded_at = datetime.utcnow()
        if sq.customer_id:
            db.session.add(CustomerJourneyEvent(
                customer_id=sq.customer_id,
                event_type="quote_accepted",
                description=f"Accepted {sq.reference} (₹{sq.grand_total:,.0f}) via public link",
                ref_type="service_quotation", ref_id=sq.id,
            ))
    sq.payment_method = method
    db.session.commit()

    notify_staff(
        f"Quotation {sq.reference} accepted (pay by {sq.payment_method_label})",
        f"{sq.customer_name} chose to pay ₹{sq.grand_total:,.0f} by {sq.payment_method_label}. "
        f"{'Confirm payment once received.' if method != 'upi' else 'Verify the UPI payment.'}",
        link=url_for("sq.detail_quotation", sq_id=sq.id) + "?chime=1")

    if method == "upi":
        return redirect(url_for("public.public_quote_upi", token=token))
    return redirect(url_for("public.public_quote_thanks", token=token, m=method))


@public_bp.route("/q/<token>/upi")
def public_quote_upi(token):
    """Show the UPI QR + amount so the client can scan & pay with GPay etc."""
    sq = _get_sq_by_token(token)
    vpa  = current_app.config.get("COMPANY_UPI_ID", "")
    name = current_app.config.get("COMPANY_UPI_NAME") or current_app.config["COMPANY_NAME"]
    upi_link_str, qr_uri = (None, None)
    if vpa:
        upi_link_str, qr_uri = upi_qr_data_uri(
            vpa, name, sq.grand_total, note=f"{sq.reference}")
    return render_template("site/quote_upi.html", sq=sq, vpa=vpa,
                           upi_link=upi_link_str, qr_uri=qr_uri)


@public_bp.route("/q/<token>/paid-claim", methods=["POST"])
def public_quote_paid_claim(token):
    """Client taps 'I have paid'. We don't auto-confirm (no gateway yet) — we
    flag it for staff to verify and thank the client."""
    sq = _get_sq_by_token(token)
    utr = (request.form.get("utr_number") or request.form.get("payment_reference") or "").strip()
    if utr:
        sq.payment_reference = f"Customer reported UPI reference / UTR: {utr}"
    elif not sq.payment_reference:
        sq.payment_reference = "Customer marked as paid via UPI — awaiting staff verification"
    db.session.commit()
    ref_label = f" (Ref: {utr})" if utr else ""
    notify_staff(
        f"UPI payment to verify — {sq.reference}",
        f"{sq.customer_name} says they paid ₹{sq.grand_total:,.0f} by UPI{ref_label}. Please verify and confirm.",
        link=url_for("sq.detail_quotation", sq_id=sq.id))
    return redirect(url_for("public.public_quote_thanks", token=token, m="upi"))


@public_bp.route("/q/<token>/thanks")
def public_quote_thanks(token):
    """Friendly confirmation screen after a payment choice."""
    sq = _get_sq_by_token(token)
    method = request.args.get("m", sq.payment_method or "")
    return render_template("site/quote_thanks.html", sq=sq, method=method)


# --------------------------------------------------------------------------- #
# Wave 11 — Razorpay online payment (gateway-ready; degrades to manual flow)
# --------------------------------------------------------------------------- #
@public_bp.route("/q/<token>/pay-online")
def public_quote_pay_online(token):
    """Open Razorpay Checkout for a public quotation (no login). Falls back to
    the UPI page when the gateway is not configured or in case of technical glitches (Note B)."""
    from .. import payments
    sq = _get_sq_by_token(token)
    if not payments.enabled():
        return redirect(url_for("public.public_quote_upi", token=token))
    try:
        order = payments.create_order(sq.grand_total, receipt=sq.reference,
                                      notes={"quotation": sq.reference})
        if not order:
            flash("Online payment gateway is temporarily unavailable — please use UPI QR code, cash or cheque.",
                  "warning")
            return redirect(url_for("public.public_quote_upi", token=token))
        sq.gateway_order_id = order["id"]
        _ensure_customer_account(sq)
        db.session.commit()
        return render_template("site/quote_checkout.html", sq=sq, order=order,
                               key_id=payments.key_id())
    except Exception as exc:
        current_app.logger.warning(f"Payment gateway glitch on quote {sq.reference}: {exc}")
        flash("Technical glitch initiating online payment. You can easily complete payment via UPI QR code, cash or cheque.",
              "warning")
        return redirect(url_for("public.public_quote_upi", token=token))


@public_bp.route("/q/<token>/pay-online/verify", methods=["POST"])
def public_quote_pay_online_verify(token):
    """Razorpay Checkout success handler posts the payment id + signature here."""
    from .. import payments
    sq = _get_sq_by_token(token)
    order_id = request.form.get("razorpay_order_id")
    payment_id = request.form.get("razorpay_payment_id")
    signature = request.form.get("razorpay_signature")
    if payments.verify_payment_signature(order_id, payment_id, signature):
        payments.mark_quote_paid(sq, payment_id=payment_id, method="online")
        notify_staff(f"Online payment received — {sq.reference}",
                     f"{sq.customer_name} paid ₹{sq.grand_total:,.0f} online (Razorpay).",
                     link=url_for("sq.detail_quotation", sq_id=sq.id))
        return redirect(url_for("public.public_quote_thanks", token=token, m="online"))
    flash("We could not verify the payment. If money was deducted it will be "
          "reconciled — please contact us.", "warning")
    return redirect(url_for("public.public_quote", token=token))


@public_bp.route("/pay/webhook", methods=["POST"])
def razorpay_webhook():
    """Razorpay webhook — auto-confirms payment by matching gateway_order_id."""
    from .. import payments
    raw = request.get_data()
    sig = request.headers.get("X-Razorpay-Signature", "")
    if not payments.verify_webhook_signature(raw, sig):
        return ("invalid signature", 400)
    payload = request.get_json(silent=True) or {}
    try:
        entity = payload["payload"]["payment"]["entity"]
        order_id = entity.get("order_id")
        payment_id = entity.get("id")
    except (KeyError, TypeError):
        return ("ignored", 200)
    if order_id:
        sq = ServiceQuotation.query.filter_by(gateway_order_id=order_id).first()
        if sq:
            payments.mark_quote_paid(sq, payment_id=payment_id, method="online")
    return ("ok", 200)



@public_bp.route("/health-report/<int:report_id>")
def public_health_report(report_id):
    """Client public view and download for their Fire System Health Checkup Report."""
    import io as _io
    from flask import send_file, abort
    from ..models import HealthCheckReport
    from ..pdf_generator import generate_health_report_pdf

    r = db.session.get(HealthCheckReport, report_id) or abort(404)
    token = request.args.get("token", "")
    is_authorized = False

    if token and r.verify_token(token):
        is_authorized = True
    elif current_user.is_authenticated:
        if getattr(current_user, "role", None) in ("admin", "technician"):
            is_authorized = True
        elif r.contract and r.contract.customer_id == current_user.id:
            is_authorized = True

    if not is_authorized:
        abort(403)

    pdf = generate_health_report_pdf(r)
    if not pdf:
        abort(500)
    as_att = request.args.get("download") == "1"
    return send_file(_io.BytesIO(pdf), mimetype="application/pdf",
                     as_attachment=as_att, download_name=f"{r.reference}.pdf")


@public_bp.route("/geo/reverse")
def geo_reverse():
    """Reliable server-side reverse geocoding (Nominatim with User-Agent + BigDataCloud fallback)."""
    import json
    import urllib.request
    import urllib.parse
    from flask import jsonify

    lat = (request.args.get("lat") or "").strip()
    lng = (request.args.get("lng") or "").strip()
    if not lat or not lng:
        return jsonify({"ok": False, "error": "Missing coordinates"}), 400

    # 1. Try OpenStreetMap Nominatim (requires User-Agent, which browsers cannot set)
    try:
        url = (
            "https://nominatim.openstreetmap.org/reverse?"
            + urllib.parse.urlencode({"format": "jsonv2", "lat": lat, "lon": lng, "addressdetails": 1})
        )
        req = urllib.request.Request(url, headers={"User-Agent": "NorthernStarEngineeringAMC/1.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if data and data.get("display_name"):
            addr = data.get("address") or {}
            area = (
                addr.get("suburb")
                or addr.get("neighbourhood")
                or addr.get("city_district")
                or addr.get("town")
                or addr.get("village")
                or addr.get("city")
                or ""
            )
            city = addr.get("city") or addr.get("town") or addr.get("state_district") or ""
            return jsonify({"ok": True, "address": data["display_name"], "area": area, "city": city})
    except Exception:
        pass

    # 2. Fallback to BigDataCloud reverse-geocode-client
    try:
        url = (
            "https://api.bigdatacloud.net/data/reverse-geocode-client?"
            + urllib.parse.urlencode({"latitude": lat, "longitude": lng, "localityLanguage": "en"})
        )
        req = urllib.request.Request(url, headers={"User-Agent": "NorthernStarEngineeringAMC/1.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            d = json.loads(resp.read().decode("utf-8"))
        parts = [
            d.get("locality"),
            d.get("city"),
            d.get("principalSubdivision"),
            d.get("postcode"),
            d.get("countryName"),
        ]
        clean = []
        for p in parts:
            if p and p not in clean:
                clean.append(p)
        if clean:
            return jsonify({
                "ok": True,
                "address": ", ".join(clean),
                "area": d.get("locality") or d.get("city") or "",
                "city": d.get("city") or "",
            })
    except Exception:
        pass

    return jsonify({"ok": False, "address": "", "area": "", "city": ""})


@public_bp.route("/geo/ip")
def geo_ip():
    """Approximate IP-based geolocation fallback when browser GPS is unavailable/blocked."""
    import json
    import urllib.request
    from flask import jsonify

    fwd = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    ip_arg = fwd if fwd and not fwd.startswith(("127.", "10.", "192.168.", "::1")) else ""

    for url in (
        f"https://ipwho.is/{ip_arg}" if ip_arg else "https://ipwho.is/",
        f"https://ipapi.co/{ip_arg}/json/" if ip_arg else "https://ipapi.co/json/",
    ):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "NorthernStarEngineeringAMC/1.0"})
            with urllib.request.urlopen(req, timeout=4) as resp:
                d = json.loads(resp.read().decode("utf-8"))
            lat = d.get("latitude")
            lng = d.get("longitude")
            if lat is not None and lng is not None:
                label = ", ".join(p for p in [d.get("city"), d.get("region"), d.get("country") or d.get("country_name")] if p)
                return jsonify({"ok": True, "lat": f"{float(lat):.6f}", "lng": f"{float(lng):.6f}", "label": label})
        except Exception:
            continue

    return jsonify({"ok": False}), 200
