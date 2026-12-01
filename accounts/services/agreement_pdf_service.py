import io
import os
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    HRFlowable,
    Image as ReportLabImage,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from accounts.models import AuditLog, CustomerAgreement, PlatformSettings


DEFAULT_AGREEMENT_CLAUSES = [
    "1. I/We hereby confirm that I/We have purchased the mobile device on EMI from the Retailer.",
    "2. I/We agree to pay the EMI installments on time. In case of failure to pay, the Retailer has the right to lock the device.",
    "3. I/We acknowledge that the device remains the property of the Retailer until the full payment is made.",
    "4. I/We agree to use the device as per the manufacturer's guidelines and instructions.",
    "5. I/We agree that the Retailer has the right to terminate the EMI agreement and repossess the device in case of late payments or unlawful use.",
    "6. I/We acknowledge that the device may be locked by the manufacturer or service provider for various reasons including non-payment.",
    "7. I/We agree to indemnify the Retailer against any claims arising from misuse of the device.",
    "8. I/We agree that the Retailer may change the terms and conditions at any time without prior notice.",
]


def generate_unique_agreement_number():
    """Generates a sequential, non-duplicate Agreement ID like PLP-AGR-2026-00001."""
    year = timezone.localdate().year
    prefix = f"PLP-AGR-{year}-"
    with transaction.atomic():
        latest = (
            CustomerAgreement.objects.select_for_update()
            .filter(agreement_number__startswith=prefix)
            .order_by('-id')
            .first()
        )
        next_seq = 1
        if latest:
            tail = str(latest.agreement_number).rsplit('-', 1)[-1]
            if tail.isdigit():
                next_seq = int(tail) + 1
        candidate = f"{prefix}{next_seq:05d}"
        while CustomerAgreement.objects.filter(agreement_number=candidate).exists():
            next_seq += 1
            candidate = f"{prefix}{next_seq:05d}"
        return candidate


def render_customer_agreement_pdf_bytes(agreement):
    """
    Generates PDF matching the Prime Locker Pro Customer Enrollment Agreement format:
    - Agreement ID & Date
    - Retailer (Shop Name & Address)
    - Customer Name & Contact Number
    - 8 numbered Retailer-Customer Terms & Conditions + binding declaration
    - Clean 2-column Device Details (Model & OS, IMEI, Activated On) & Customer Signature image
    - Powered By + Support Contact footer
    """
    customer = agreement.customer
    retailer = agreement.retailer or getattr(customer, 'parent', None)
    device = agreement.device or customer.registered_devices.order_by('-created_at').first()
    ps = PlatformSettings.get_settings()

    retailer_shop = (
        getattr(retailer, 'business_name', None)
        or (retailer.get_full_name() if retailer else '')
        or (retailer.username if retailer else 'Authorized Retailer')
    )
    addr_parts = [
        getattr(retailer, 'address', None) or '',
        getattr(retailer, 'city', None) or '',
        getattr(retailer, 'state', None) or '',
        getattr(retailer, 'pincode', None) or '',
    ]
    retailer_address = ', '.join([str(p).strip() for p in addr_parts if str(p or '').strip()]) or 'Registered Retailer Location'

    customer_name = (f"{customer.first_name or ''} {customer.last_name or ''}").strip() or customer.username
    customer_phone = customer.mobile_number or 'N/A'

    model_str = 'Android Device'
    imei_str = 'Pending'
    activated_str = (agreement.created_at or timezone.now()).strftime('%Y-%m-%d')
    if device:
        brand_m = f"{device.brand or ''} {device.model or ''}".strip() or (device.device_name or 'Device')
        os_disp = 'Android' if str(device.os_type or '').upper() != 'IOS' else 'iOS'
        model_str = f"{brand_m} ({os_disp})"
        imei_str = device.imei or device.serial_number or 'N/A'
        act_dt = device.activated_at or device.created_at or agreement.created_at
        if act_dt:
            activated_str = timezone.localtime(act_dt).strftime('%Y-%m-%d') if timezone.is_aware(act_dt) else act_dt.strftime('%Y-%m-%d')

    powered_by = ps.company_name or 'PRIME LOCKER PRO'
    support_phone = ps.support_phone or '+91 8000-111-222'
    agr_date_str = timezone.localtime(agreement.created_at or timezone.now()).strftime('%d %b %Y')

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=18 * mm,
        leftMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
    )
    styles = getSampleStyleSheet()
    story = []

    story.append(HRFlowable(width="100%", thickness=1, color=colors.HexColor('#1e293b'), spaceAfter=8))

    meta_style = ParagraphStyle('MetaHeader', parent=styles['Normal'], fontSize=9.5, leading=13, textColor=colors.HexColor('#334155'))
    meta_right = ParagraphStyle('MetaRight', parent=meta_style, alignment=2)
    meta_tbl = Table(
        [[
            Paragraph(f"<b>CUSTOMER DEVICE AGREEMENT</b><br/>Agreement ID: <b>{agreement.agreement_number}</b>", meta_style),
            Paragraph(f"Date: <b>{agr_date_str}</b><br/>Status: <b>{agreement.status}</b>", meta_right),
        ]],
        colWidths=[105 * mm, 69 * mm],
    )
    meta_tbl.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 10),
    ]))
    story.append(meta_tbl)

    label_bold = ParagraphStyle('LblBold', parent=styles['Normal'], fontSize=10.5, leading=14, textColor=colors.HexColor('#0f172a'))
    body_style = ParagraphStyle('BodyTxt', parent=styles['Normal'], fontSize=10, leading=14, textColor=colors.HexColor('#1e293b'))
    clause_style = ParagraphStyle('ClauseTxt', parent=styles['Normal'], fontSize=9.5, leading=13.5, leftIndent=14, textColor=colors.HexColor('#1e293b'))

    story.append(Paragraph(f"<b>Retailer (Shop Name &amp; Address): {retailer_shop}</b>", label_bold))
    story.append(Paragraph(retailer_address, body_style))
    story.append(Spacer(1, 7))

    story.append(Paragraph(f"<b>Customer Name: {customer_name}</b>", label_bold))
    story.append(Spacer(1, 5))
    story.append(Paragraph(f"<b>Customer Contact Number: {customer_phone}</b>", label_bold))
    story.append(Spacer(1, 10))

    story.append(Paragraph("<b>These Terms &amp; Conditions are agreed upon by 2 parties Retailer and Customer:</b>", label_bold))
    story.append(Spacer(1, 5))
    for clause in DEFAULT_AGREEMENT_CLAUSES:
        story.append(Paragraph(clause, clause_style))
        story.append(Spacer(1, 2))

    story.append(Spacer(1, 8))
    story.append(Paragraph(
        "<b>By purchasing the Device on EMI, you agree to be bound by these terms and conditions.</b>",
        label_bold,
    ))
    story.append(Spacer(1, 12))

    # Signature image resolution
    sig_flowable = Paragraph("<i>Digital Consent Recorded</i>", body_style)
    sig_field = agreement.digital_signature or getattr(customer, 'customer_signature', None)
    if sig_field and getattr(sig_field, 'path', None) and os.path.isfile(sig_field.path):
        try:
            sig_flowable = ReportLabImage(sig_field.path, width=42 * mm, height=18 * mm, kind='proportional')
        except Exception:
            sig_flowable = Paragraph("<i>Digital Signature Attached</i>", body_style)

    details_left_1 = Paragraph(f"<b>Model &amp; OS:</b> &nbsp;&nbsp; {model_str}", body_style)
    details_right_1 = Paragraph(f"<b>Activated On:</b> &nbsp;&nbsp; {activated_str}", body_style)
    details_left_2 = Paragraph(f"<b>IMEI:</b> &nbsp;&nbsp; {imei_str}", body_style)
    details_right_2 = Paragraph("<b>Customer Signature:</b>", label_bold)
    powered_para = Paragraph(f"<b>Powered By:</b><br/><br/>{powered_by}", body_style)

    bottom_tbl = Table(
        [
            [details_left_1, details_right_1],
            [details_left_2, details_right_2],
            [powered_para, sig_flowable],
        ],
        colWidths=[96 * mm, 78 * mm],
    )
    bottom_tbl.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
    ]))
    story.append(bottom_tbl)

    story.append(Spacer(1, 14))
    support_style = ParagraphStyle('SupportCenter', parent=styles['Normal'], fontSize=9.5, leading=13, alignment=1, textColor=colors.HexColor('#334155'))
    consent_note = f"Consent Recorded: {timezone.localtime(agreement.consent_at).strftime('%Y-%m-%d %H:%M IST')}" if agreement.consent_at else ""
    story.append(Paragraph(f"For any queries or support kindly call: {support_phone}", support_style))
    if consent_note:
        small_center = ParagraphStyle('SmallCenter', parent=support_style, fontSize=8, textColor=colors.HexColor('#64748b'))
        story.append(Spacer(1, 3))
        story.append(Paragraph(f"{agreement.agreement_number} | {consent_note}", small_center))
    story.append(Spacer(1, 6))
    story.append(HRFlowable(width="100%", thickness=1, color=colors.HexColor('#1e293b')))

    doc.build(story)
    pdf_bytes = buffer.getvalue()
    buffer.close()
    return pdf_bytes


def create_or_update_customer_agreement(
    customer,
    device=None,
    retailer=None,
    signature_file=None,
    consent_accepted=True,
    ip_address=None,
    actor=None,
):
    """
    Creates (or updates) CustomerAgreement for a customer & device, generates the PDF,
    saves it permanently in Customer Documents (CustomerAgreement.agreement_pdf),
    and returns the saved CustomerAgreement instance.
    """
    now = timezone.now()
    with transaction.atomic():
        agreement = CustomerAgreement.objects.filter(customer=customer).order_by('-created_at').first()
        if not agreement:
            agreement = CustomerAgreement.objects.create(
                agreement_number=generate_unique_agreement_number(),
                customer=customer,
                retailer=retailer or customer.parent,
                device=device or customer.registered_devices.order_by('-created_at').first(),
                consent_accepted=bool(consent_accepted),
                consent_at=now if consent_accepted else None,
                consent_ip=ip_address,
                status='SIGNED' if (consent_accepted and (signature_file or customer.customer_signature)) else 'GENERATED',
            )
        else:
            if device and not agreement.device_id:
                agreement.device = device
            if retailer and not agreement.retailer_id:
                agreement.retailer = retailer
            if consent_accepted:
                agreement.consent_accepted = True
                agreement.consent_at = agreement.consent_at or now
                if ip_address:
                    agreement.consent_ip = ip_address

        if signature_file:
            agreement.digital_signature = signature_file
            agreement.status = 'SIGNED'
        elif customer.customer_signature and not agreement.digital_signature:
            agreement.status = 'SIGNED' if agreement.consent_accepted else agreement.status

        agreement.save()

        pdf_bytes = render_customer_agreement_pdf_bytes(agreement)
        pdf_name = f"agreement_{agreement.agreement_number}.pdf"
        if agreement.agreement_pdf and getattr(agreement.agreement_pdf, 'path', None):
            try:
                if os.path.isfile(agreement.agreement_pdf.path):
                    os.remove(agreement.agreement_pdf.path)
            except Exception:
                pass
        agreement.agreement_pdf.save(pdf_name, ContentFile(pdf_bytes), save=True)

        if consent_accepted and not customer.signed_emi_agreement_flag:
            customer.signed_emi_agreement_flag = True
            customer.save(update_fields=['signed_emi_agreement_flag'])

        AuditLog.objects.create(
            user=actor or retailer or customer,
            action="CUSTOMER_AGREEMENT_GENERATED",
            ip_address=ip_address,
            details={
                "agreement_id": agreement.id,
                "agreement_number": agreement.agreement_number,
                "customer_id": customer.id,
                "device_id": agreement.device_id,
                "consent_accepted": agreement.consent_accepted,
                "status": agreement.status,
            },
        )
        return agreement
