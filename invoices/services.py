import io
import os
from decimal import Decimal, ROUND_HALF_UP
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

from accounts.models import PlatformSettings
from .models import (
    GSTType,
    Invoice,
    InvoiceAuditLog,
    InvoiceCreditNote,
    InvoicePaymentStatus,
    InvoiceStatus,
    InvoiceType,
)


_ONES = [
    '', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight', 'Nine',
    'Ten', 'Eleven', 'Twelve', 'Thirteen', 'Fourteen', 'Fifteen', 'Sixteen',
    'Seventeen', 'Eighteen', 'Nineteen',
]
_TENS = ['', '', 'Twenty', 'Thirty', 'Forty', 'Fifty', 'Sixty', 'Seventy', 'Eighty', 'Ninety']


def _two_digits(n):
    if n < 20:
        return _ONES[n]
    return f"{_TENS[n // 10]} {_ONES[n % 10]}".strip()


def _int_to_indian_words(n):
    if n == 0:
        return 'Zero'
    parts = []
    crore, n = divmod(n, 10000000)
    if crore:
        parts.append(f"{_int_to_indian_words(crore)} Crore")
    lakh, n = divmod(n, 100000)
    if lakh:
        parts.append(f"{_two_digits(lakh)} Lakh")
    thousand, n = divmod(n, 1000)
    if thousand:
        parts.append(f"{_two_digits(thousand)} Thousand")
    hundred, n = divmod(n, 100)
    if hundred:
        parts.append(f"{_ONES[hundred]} Hundred")
    if n:
        parts.append(_two_digits(n))
    return ' '.join(p for p in parts if p).strip()


def amount_to_indian_words(amount):
    val = Decimal(str(amount or '0')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    rupees = int(val)
    paise = int(((val - Decimal(rupees)) * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    text = f"Rupees {_int_to_indian_words(rupees)}"
    if paise > 0:
        text += f" and {_two_digits(paise)} Paise"
    return f"{text} Only"


def get_financial_year_label(ref_date=None):
    d = ref_date or timezone.localdate()
    start_year = d.year if d.month >= 4 else (d.year - 1)
    end_short = (start_year + 1) % 100
    return f"{start_year}-{end_short:02d}"


def generate_sequential_invoice_number(invoice_date=None):
    """Generates unique sequential invoice numbers like PLP/2026-27/0001."""
    fy = get_financial_year_label(invoice_date)
    prefix = f"PLP/{fy}/"
    with transaction.atomic():
        latest = (
            Invoice.objects.select_for_update()
            .filter(invoice_number__startswith=prefix)
            .order_by('-id')
            .first()
        )
        next_seq = 1
        if latest:
            tail = str(latest.invoice_number).rsplit('/', 1)[-1]
            if tail.isdigit():
                next_seq = int(tail) + 1
        candidate = f"{prefix}{next_seq:04d}"
        while Invoice.objects.filter(invoice_number=candidate).exists():
            next_seq += 1
            candidate = f"{prefix}{next_seq:04d}"
        return candidate


def generate_sequential_credit_note_number(invoice_date=None):
    fy = get_financial_year_label(invoice_date)
    prefix = f"PLP/CN/{fy}/"
    with transaction.atomic():
        latest = (
            InvoiceCreditNote.objects.select_for_update()
            .filter(credit_note_number__startswith=prefix)
            .order_by('-id')
            .first()
        )
        next_seq = 1
        if latest:
            tail = str(latest.credit_note_number).rsplit('/', 1)[-1]
            if tail.isdigit():
                next_seq = int(tail) + 1
        candidate = f"{prefix}{next_seq:04d}"
        while InvoiceCreditNote.objects.filter(credit_note_number=candidate).exists():
            next_seq += 1
            candidate = f"{prefix}{next_seq:04d}"
        return candidate


def determine_gst_type(is_gst_applicable, supplier_state, supplier_gstin, recipient_state, recipient_gstin):
    if not is_gst_applicable:
        return GSTType.NONE

    s_code = str(supplier_gstin or '').strip()[:2]
    r_code = str(recipient_gstin or '').strip()[:2]
    if s_code.isdigit() and r_code.isdigit():
        return GSTType.INTRA_STATE if s_code == r_code else GSTType.INTER_STATE

    s_state = str(supplier_state or '').strip().lower()
    r_state = str(recipient_state or '').strip().lower()
    if s_state and r_state:
        return GSTType.INTRA_STATE if s_state == r_state else GSTType.INTER_STATE

    return GSTType.INTRA_STATE


def recalculate_invoice_totals(invoice):
    """Recalculates all item-level and invoice-level totals for With GST / Without GST."""
    invoice.invoice_type = InvoiceType.TAX_INVOICE if invoice.is_gst_applicable else InvoiceType.NON_GST
    invoice.gst_type = determine_gst_type(
        invoice.is_gst_applicable,
        invoice.supplier_state,
        invoice.supplier_gstin,
        invoice.recipient_state,
        invoice.recipient_gstin,
    )

    subtotal = Decimal('0.00')
    discount_total = Decimal('0.00')
    taxable_total = Decimal('0.00')
    cgst_total = Decimal('0.00')
    sgst_total = Decimal('0.00')
    igst_total = Decimal('0.00')

    for item in invoice.items.all():
        qty = Decimal(str(item.quantity or 0))
        rate = Decimal(str(item.rate or 0))
        disc = Decimal(str(item.discount or 0))
        gross = (qty * rate).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        taxable = max(Decimal('0.00'), gross - disc).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

        if not invoice.is_gst_applicable:
            item.gst_rate = Decimal('0.00')
            item.cgst_rate = Decimal('0.00')
            item.cgst_amount = Decimal('0.00')
            item.sgst_rate = Decimal('0.00')
            item.sgst_amount = Decimal('0.00')
            item.igst_rate = Decimal('0.00')
            item.igst_amount = Decimal('0.00')
            item.line_total = taxable
        elif invoice.gst_type == GSTType.INTRA_STATE:
            half_rate = (Decimal(str(item.gst_rate or 0)) / Decimal('2')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            cgst = (taxable * half_rate / Decimal('100')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            sgst = (taxable * half_rate / Decimal('100')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            item.cgst_rate = half_rate
            item.cgst_amount = cgst
            item.sgst_rate = half_rate
            item.sgst_amount = sgst
            item.igst_rate = Decimal('0.00')
            item.igst_amount = Decimal('0.00')
            item.line_total = taxable + cgst + sgst
        else:
            igst_rate = Decimal(str(item.gst_rate or 0)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            igst = (taxable * igst_rate / Decimal('100')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            item.cgst_rate = Decimal('0.00')
            item.cgst_amount = Decimal('0.00')
            item.sgst_rate = Decimal('0.00')
            item.sgst_amount = Decimal('0.00')
            item.igst_rate = igst_rate
            item.igst_amount = igst
            item.line_total = taxable + igst

        item.taxable_amount = taxable
        item.save()

        subtotal += gross
        discount_total += disc
        taxable_total += taxable
        cgst_total += item.cgst_amount
        sgst_total += item.sgst_amount
        igst_total += item.igst_amount

    invoice.subtotal = subtotal.quantize(Decimal('0.01'))
    invoice.discount_total = discount_total.quantize(Decimal('0.01'))
    invoice.taxable_amount = taxable_total.quantize(Decimal('0.01'))
    invoice.cgst_total = cgst_total.quantize(Decimal('0.01'))
    invoice.sgst_total = sgst_total.quantize(Decimal('0.01'))
    invoice.igst_total = igst_total.quantize(Decimal('0.01'))
    invoice.total_tax = (cgst_total + sgst_total + igst_total).quantize(Decimal('0.01'))
    invoice.grand_total = (invoice.taxable_amount + invoice.total_tax).quantize(Decimal('0.01'))
    invoice.amount_in_words = amount_to_indian_words(invoice.grand_total)
    invoice.save()
    return invoice


def render_invoice_pdf_bytes(invoice):
    """Generates clean A4 Invoice PDF supporting both With GST and Without GST."""
    ps = PlatformSettings.get_settings()
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=14 * mm,
        leftMargin=14 * mm,
        topMargin=14 * mm,
        bottomMargin=14 * mm,
    )
    styles = getSampleStyleSheet()
    story = []

    title_style = ParagraphStyle('InvTitle', parent=styles['Heading1'], fontSize=16, textColor=colors.HexColor('#0f172a'), spaceAfter=2)
    normal = ParagraphStyle('InvNormal', parent=styles['Normal'], fontSize=9, leading=12.5, textColor=colors.HexColor('#1e293b'))
    small = ParagraphStyle('InvSmall', parent=styles['Normal'], fontSize=8, leading=11, textColor=colors.HexColor('#475569'))
    right_norm = ParagraphStyle('InvRight', parent=normal, alignment=2)

    logo_flow = Paragraph(f"<b>{invoice.supplier_name or 'PRIME LOCKER PRO'}</b>", title_style)
    if getattr(ps, 'logo', None) and getattr(ps.logo, 'path', None) and os.path.isfile(ps.logo.path):
        try:
            logo_flow = ReportLabImage(ps.logo.path, width=28 * mm, height=14 * mm, kind='proportional')
        except Exception:
            pass

    doc_banner = "TAX INVOICE (WITH GST)" if invoice.is_gst_applicable else "INVOICE / BILL OF SUPPLY (WITHOUT GST)"
    sup_gst_line = f"GSTIN: <b>{invoice.supplier_gstin}</b><br/>" if invoice.is_gst_applicable and invoice.supplier_gstin else ""
    sup_info = Paragraph(
        f"<b>{invoice.supplier_name or 'PRIME LOCKER PRO'}</b><br/>"
        f"{sup_gst_line}"
        f"{invoice.supplier_address or ps.company_address}<br/>"
        f"State: {invoice.supplier_state or 'Karnataka'} | Phone: {ps.support_phone}",
        normal,
    )
    meta_info = Paragraph(
        f"<b>{doc_banner}</b><br/>"
        f"Invoice No: <b>{invoice.invoice_number}</b><br/>"
        f"Invoice Date: {invoice.invoice_date}<br/>"
        f"Status: <b>{invoice.status}</b> | Payment: <b>{invoice.payment_status}</b>",
        right_norm,
    )

    hdr_tbl = Table([[logo_flow, meta_info], [sup_info, Paragraph("", normal)]], colWidths=[96 * mm, 86 * mm])
    hdr_tbl.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
    ]))
    story.append(hdr_tbl)
    story.append(HRFlowable(width="100%", thickness=1, color=colors.HexColor('#cbd5e1'), spaceAfter=6))

    rec_gst = f"<br/>GSTIN: <b>{invoice.recipient_gstin}</b>" if (invoice.is_gst_applicable and invoice.recipient_gstin) else ""
    bill_to = Paragraph(
        f"<b>Billed To ({invoice.recipient_role or 'Partner'}):</b><br/>"
        f"<b>{invoice.recipient_business_name or invoice.recipient_name}</b> ({invoice.recipient_name})<br/>"
        f"Mobile: {invoice.recipient_mobile or 'N/A'}<br/>"
        f"Address: {invoice.recipient_billing_address or 'N/A'} {invoice.recipient_state or ''}{rec_gst}",
        normal,
    )
    pay_meta = Paragraph(
        f"<b>Payment Reference:</b><br/>"
        f"Payment Status: <b>{invoice.payment_status}</b><br/>"
        f"Paid Amount: Rs. {invoice.paid_amount:.2f}<br/>"
        f"Payment Date: {invoice.payment_date.strftime('%Y-%m-%d %H:%M') if invoice.payment_date else '-'}<br/>"
        f"Txn Ref: {invoice.transaction_ref or '-'}",
        right_norm,
    )
    rec_tbl = Table([[bill_to, pay_meta]], colWidths=[106 * mm, 76 * mm])
    rec_tbl.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#f8fafc')),
        ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#cbd5e1')),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('LEFTPADDING', (0, 0), (-1, -1), 6),
        ('RIGHTPADDING', (0, 0), (-1, -1), 6),
    ]))
    story.append(rec_tbl)
    story.append(Spacer(1, 8))

    # Items Table
    items = list(invoice.items.all())
    if invoice.is_gst_applicable:
        if invoice.gst_type == GSTType.INTER_STATE:
            headers = ['#', 'Product / Description', 'HSN/SAC', 'Qty', 'Rate', 'Disc.', 'Taxable', 'IGST', 'Total']
            widths = [8 * mm, 54 * mm, 16 * mm, 12 * mm, 20 * mm, 16 * mm, 22 * mm, 16 * mm, 18 * mm]
        else:
            headers = ['#', 'Product / Description', 'HSN/SAC', 'Qty', 'Rate', 'Disc.', 'Taxable', 'CGST+SGST', 'Total']
            widths = [8 * mm, 50 * mm, 16 * mm, 12 * mm, 20 * mm, 14 * mm, 22 * mm, 22 * mm, 18 * mm]
    else:
        headers = ['#', 'Product / Description', 'HSN/SAC', 'Qty', 'Rate', 'Discount', 'Line Total']
        widths = [10 * mm, 76 * mm, 20 * mm, 16 * mm, 20 * mm, 18 * mm, 22 * mm]

    rows = [headers]
    for idx, it in enumerate(items, start=1):
        desc = f"{it.get_product_category_display()} - {it.description}"
        if invoice.is_gst_applicable:
            tax_txt = f"{it.igst_amount:.2f}" if invoice.gst_type == GSTType.INTER_STATE else f"{(it.cgst_amount + it.sgst_amount):.2f}"
            rows.append([
                str(idx),
                Paragraph(desc, small),
                it.hsn_sac_code or '-',
                f"{it.quantity:.0f}",
                f"{it.rate:.2f}",
                f"{it.discount:.2f}",
                f"{it.taxable_amount:.2f}",
                f"{tax_txt} ({it.gst_rate:.0f}%)",
                f"{it.line_total:.2f}",
            ])
        else:
            rows.append([
                str(idx),
                Paragraph(desc, small),
                it.hsn_sac_code or '-',
                f"{it.quantity:.0f}",
                f"{it.rate:.2f}",
                f"{it.discount:.2f}",
                f"{it.line_total:.2f}",
            ])

    item_tbl = Table(rows, colWidths=widths)
    item_tbl.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#0f172a')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, -1), 8),
        ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#cbd5e1')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('ALIGN', (3, 1), (-1, -1), 'RIGHT'),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    story.append(item_tbl)
    story.append(Spacer(1, 8))

    # Summary Totals
    tot_rows = [
        ['Subtotal:', f"Rs. {invoice.subtotal:.2f}"],
        ['Discount:', f"Rs. {invoice.discount_total:.2f}"],
    ]
    if invoice.is_gst_applicable:
        tot_rows.append(['Taxable Amount:', f"Rs. {invoice.taxable_amount:.2f}"])
        if invoice.gst_type == GSTType.INTER_STATE:
            tot_rows.append(['IGST:', f"Rs. {invoice.igst_total:.2f}"])
        else:
            tot_rows.append(['CGST:', f"Rs. {invoice.cgst_total:.2f}"])
            tot_rows.append(['SGST:', f"Rs. {invoice.sgst_total:.2f}"])
    else:
        tot_rows.append(['GST Applicable:', 'No (Without GST)'])

    tot_rows.append(['Grand Total:', f"Rs. {invoice.grand_total:.2f}"])

    sum_tbl = Table(tot_rows, colWidths=[45 * mm, 35 * mm])
    sum_tbl.setStyle(TableStyle([
        ('FONTSIZE', (0, 0), (-1, -1), 9),
        ('ALIGN', (1, 0), (1, -1), 'RIGHT'),
        ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#e2e8f0')),
        ('LINEABOVE', (0, -1), (-1, -1), 0.8, colors.HexColor('#0f172a')),
        ('TOPPADDING', (0, 0), (-1, -1), 3),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
    ]))
    words_box = Paragraph(
        f"<b>Amount in Words:</b><br/>{invoice.amount_in_words or amount_to_indian_words(invoice.grand_total)}<br/><br/>"
        f"<b>Notes:</b><br/>{invoice.notes or 'Computer-generated Prime Locker Pro Invoice.'}",
        normal,
    )
    outer_tot = Table([[words_box, sum_tbl]], colWidths=[102 * mm, 80 * mm])
    outer_tot.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ]))
    story.append(outer_tot)
    story.append(Spacer(1, 16))
    story.append(HRFlowable(width="100%", thickness=0.6, color=colors.HexColor('#cbd5e1'), spaceAfter=4))
    story.append(Paragraph(f"For {invoice.supplier_name or 'PRIME LOCKER PRO'} | Authorized Signatory | Support: {ps.support_phone}", small))

    doc.build(story)
    pdf_bytes = buffer.getvalue()
    buffer.close()
    return pdf_bytes


def confirm_and_generate_invoice_pdf(invoice, actor=None):
    """Finalizes a draft invoice, generates permanent PDF, and logs audit history."""
    with transaction.atomic():
        recalculate_invoice_totals(invoice)
        invoice.status = InvoiceStatus.CONFIRMED
        invoice.confirmed_by = actor
        invoice.confirmed_at = invoice.confirmed_at or timezone.now()
        invoice.save(update_fields=['status', 'confirmed_by', 'confirmed_at'])

        pdf_bytes = render_invoice_pdf_bytes(invoice)
        safe_num = str(invoice.invoice_number).replace('/', '_')
        if invoice.pdf_file and getattr(invoice.pdf_file, 'path', None) and os.path.isfile(invoice.pdf_file.path):
            try:
                os.remove(invoice.pdf_file.path)
            except Exception:
                pass
        invoice.pdf_file.save(f"invoice_{safe_num}.pdf", ContentFile(pdf_bytes), save=True)

        InvoiceAuditLog.objects.create(
            invoice=invoice,
            action='CONFIRMED_AND_PDF_GENERATED',
            actor=actor,
            details={
                'invoice_number': invoice.invoice_number,
                'is_gst_applicable': invoice.is_gst_applicable,
                'grand_total': str(invoice.grand_total),
            },
        )
        return invoice
