import os
import urllib.parse
from decimal import Decimal
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from accounts.models import AuditLog, is_company_user
from accounts.views import get_client_ip
from .models import (
    Invoice,
    InvoiceAuditLog,
    InvoiceCreditNote,
    InvoicePayment,
    InvoicePaymentStatus,
    InvoiceStatus,
)
from .serializers import (
    InvoiceCreditNoteSerializer,
    InvoicePaymentSerializer,
    InvoiceSerializer,
)
from .services import (
    confirm_and_generate_invoice_pdf,
    generate_sequential_credit_note_number,
    render_invoice_pdf_bytes,
)


class InvoiceAccessPermission(permissions.BasePermission):
    """
    - Super Admin & Staff Operations: full invoice creation, draft editing, confirmation, cancellation.
    - Staff Collections: view & record payments.
    - Staff Viewer: read-only access to all invoices.
    - Distributors / Super Distributors / Retailers / Customers: read-only access to their own invoices.
    """
    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        role = getattr(request.user, 'role', '')
        action_name = getattr(view, 'action', '')

        if request.method in permissions.SAFE_METHODS:
            return True
        if action_name in ('record_payment',):
            return role in ('SUPER_ADMIN', 'STAFF_OPERATIONS', 'STAFF_COLLECTIONS')
        return role in ('SUPER_ADMIN', 'STAFF_OPERATIONS')


class InvoiceViewSet(viewsets.ModelViewSet):
    """
    Finance & Accounts -> Invoice Management:
    - Create Draft / Confirmed Invoice (With GST or Without GST)
    - Edit Draft Invoice only (Finalized invoices immutable; cancel + credit note required)
    - Confirm Invoice & Auto-Generate PDF
    - Download PDF & Print Invoice
    - Record Payment (PAID, UNPAID, PARTIALLY_PAID, OVERDUE, CANCELLED)
    - Share on WhatsApp
    - Cancel with Audit History & Credit Note
    - Dashboard & Sales Reports
    """
    serializer_class = InvoiceSerializer
    permission_classes = [InvoiceAccessPermission]

    def get_queryset(self):
        user = self.request.user
        qs = Invoice.objects.select_related(
            'recipient', 'recipient__parent', 'created_by', 'confirmed_by', 'cancelled_by'
        ).prefetch_related('items', 'payments', 'audit_logs')

        if not is_company_user(user):
            if user.role in ('SUPER_DISTRIBUTOR', 'DISTRIBUTOR'):
                sub_ids = [u.id for u in user.get_all_subordinates()]
                qs = qs.filter(Q(recipient=user) | Q(recipient_id__in=sub_ids))
            else:
                qs = qs.filter(recipient=user)

        params = self.request.query_params
        search = (params.get('search') or '').strip()
        if search:
            qs = qs.filter(
                Q(invoice_number__icontains=search)
                | Q(recipient_name__icontains=search)
                | Q(recipient_business_name__icontains=search)
                | Q(recipient_mobile__icontains=search)
                | Q(transaction_ref__icontains=search)
            )

        status_filter = (params.get('status') or '').strip().upper()
        if status_filter and status_filter != 'ALL':
            qs = qs.filter(status=status_filter)

        pay_status = (params.get('payment_status') or '').strip().upper()
        if pay_status and pay_status != 'ALL':
            qs = qs.filter(payment_status=pay_status)

        gst_filter = (params.get('is_gst_applicable') or '').strip().lower()
        if gst_filter in ('true', '1', 'yes'):
            qs = qs.filter(is_gst_applicable=True)
        elif gst_filter in ('false', '0', 'no'):
            qs = qs.filter(is_gst_applicable=False)

        date_from = params.get('date_from')
        date_to = params.get('date_to')
        if date_from:
            qs = qs.filter(invoice_date__gte=date_from)
        if date_to:
            qs = qs.filter(invoice_date__lte=date_to)

        retailer_id = params.get('retailer_id')
        if retailer_id:
            qs = qs.filter(recipient_id=retailer_id, recipient_role='RETAILER')

        distributor_id = params.get('distributor_id')
        if distributor_id:
            qs = qs.filter(
                Q(recipient_id=distributor_id)
                | Q(recipient__parent_id=distributor_id)
                | Q(recipient__parent__parent_id=distributor_id)
            )

        rec_role = (params.get('recipient_role') or '').strip().upper()
        if rec_role and rec_role != 'ALL':
            qs = qs.filter(recipient_role=rec_role)

        return qs

    def create(self, request, *args, **kwargs):
        confirm_now = request.data.get('confirm', False)
        if isinstance(confirm_now, str):
            confirm_now = confirm_now.lower() in ('true', '1', 'yes')

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            invoice = serializer.save(created_by=request.user)
            InvoiceAuditLog.objects.create(
                invoice=invoice,
                action='DRAFT_CREATED',
                actor=request.user,
                details={
                    'invoice_number': invoice.invoice_number,
                    'is_gst_applicable': invoice.is_gst_applicable,
                    'grand_total': str(invoice.grand_total),
                },
            )
            if confirm_now:
                confirm_and_generate_invoice_pdf(invoice, actor=request.user)

        AuditLog.objects.create(
            user=request.user,
            action='CREATED_INVOICE',
            ip_address=get_client_ip(request),
            details={'invoice_id': invoice.id, 'invoice_number': invoice.invoice_number, 'status': invoice.status},
        )
        out = self.get_serializer(invoice)
        return Response(out.data, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        instance = self.get_object()
        if instance.status != InvoiceStatus.DRAFT:
            return Response(
                {
                    "detail": f"Cannot edit a {instance.status} invoice. Finalized invoices are immutable; cancel it to issue a Credit Note.",
                    "status": instance.status,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        partial = kwargs.pop('partial', False)
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        invoice = serializer.save()
        InvoiceAuditLog.objects.create(
            invoice=invoice,
            action='DRAFT_UPDATED',
            actor=request.user,
            details={'invoice_number': invoice.invoice_number, 'grand_total': str(invoice.grand_total)},
        )
        return Response(self.get_serializer(invoice).data)

    def partial_update(self, request, *args, **kwargs):
        kwargs['partial'] = True
        return self.update(request, *args, **kwargs)

    @action(detail=True, methods=['post'], url_path='confirm')
    def confirm(self, request, pk=None):
        invoice = self.get_object()
        if invoice.status == InvoiceStatus.CANCELLED:
            return Response({"detail": "Cancelled invoices cannot be confirmed."}, status=status.HTTP_400_BAD_REQUEST)
        if invoice.status == InvoiceStatus.CONFIRMED:
            return Response({"message": "Invoice is already confirmed.", "invoice": self.get_serializer(invoice).data})

        confirm_and_generate_invoice_pdf(invoice, actor=request.user)
        AuditLog.objects.create(
            user=request.user,
            action='CONFIRMED_INVOICE',
            ip_address=get_client_ip(request),
            details={'invoice_id': invoice.id, 'invoice_number': invoice.invoice_number},
        )
        return Response({
            "success": True,
            "message": f"Invoice {invoice.invoice_number} confirmed and PDF generated.",
            "invoice": self.get_serializer(invoice).data,
        })

    @action(detail=True, methods=['get'], url_path='pdf')
    def download_pdf(self, request, pk=None):
        invoice = self.get_object()
        if invoice.pdf_file and getattr(invoice.pdf_file, 'path', None) and os.path.isfile(invoice.pdf_file.path):
            with open(invoice.pdf_file.path, 'rb') as f:
                pdf_bytes = f.read()
        else:
            pdf_bytes = render_invoice_pdf_bytes(invoice)

        safe_num = str(invoice.invoice_number).replace('/', '_')
        resp = HttpResponse(pdf_bytes, content_type='application/pdf')
        disposition = 'attachment' if str(request.query_params.get('download', '')).lower() in ('1', 'true', 'yes') else 'inline'
        resp['Content-Disposition'] = f'{disposition}; filename="Invoice_{safe_num}.pdf"'
        return resp

    @action(detail=True, methods=['get'], url_path='print')
    def print_view(self, request, pk=None):
        """Returns print-ready HTML invoice supporting With GST & Without GST."""
        invoice = self.get_object()
        items_html = ""
        for idx, it in enumerate(invoice.items.all(), start=1):
            gst_cols = (
                f"<td>Rs. {it.taxable_amount:.2f}</td>"
                f"<td>Rs. {(it.cgst_amount + it.sgst_amount + it.igst_amount):.2f} ({it.gst_rate:.0f}%)</td>"
                if invoice.is_gst_applicable else ""
            )
            items_html += (
                f"<tr><td>{idx}</td><td>{it.get_product_category_display()} - {it.description}</td>"
                f"<td>{it.quantity:.0f}</td><td>Rs. {it.rate:.2f}</td><td>Rs. {it.discount:.2f}</td>"
                f"{gst_cols}<td><strong>Rs. {it.line_total:.2f}</strong></td></tr>"
            )

        gst_th = "<th>Taxable</th><th>GST</th>" if invoice.is_gst_applicable else ""
        gst_meta = f"<p>Supplier GSTIN: {invoice.supplier_gstin} | Recipient GSTIN: {invoice.recipient_gstin or 'N/A'}</p>" if invoice.is_gst_applicable else "<p><em>Without GST (Non-GST Invoice)</em></p>"
        html = f"""<!DOCTYPE html><html><head><meta charset='utf-8'><title>{invoice.invoice_number}</title>
<style>body{{font-family:Arial,sans-serif;padding:24px;color:#0f172a}}table{{width:100%;border-collapse:collapse;margin-top:16px}}th,td{{border:1px solid #cbd5e1;padding:8px;text-align:left}}th{{background:#0f172a;color:#fff}}</style>
</head><body onload='window.print()'>
<h2>{invoice.supplier_name} — {'TAX INVOICE' if invoice.is_gst_applicable else 'INVOICE (WITHOUT GST)'}</h2>
<p><strong>Invoice #:</strong> {invoice.invoice_number} | <strong>Date:</strong> {invoice.invoice_date} | <strong>Payment Status:</strong> {invoice.payment_status}</p>
{gst_meta}
<p><strong>Billed To:</strong> {invoice.recipient_business_name or invoice.recipient_name} ({invoice.recipient_mobile})</p>
<table><thead><tr><th>#</th><th>Item</th><th>Qty</th><th>Rate</th><th>Discount</th>{gst_th}<th>Total</th></tr></thead><tbody>{items_html}</tbody></table>
<h3>Grand Total: Rs. {invoice.grand_total:.2f}</h3>
<p><strong>Amount in Words:</strong> {invoice.amount_in_words}</p>
</body></html>"""
        return HttpResponse(html, content_type='text/html; charset=utf-8')

    @action(detail=True, methods=['post'], url_path='record-payment')
    def record_payment(self, request, pk=None):
        invoice = self.get_object()
        if invoice.status == InvoiceStatus.CANCELLED:
            return Response({"detail": "Cannot record payment on a cancelled invoice."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            amt = Decimal(str(request.data.get('amount') or 0))
        except Exception:
            return Response({"detail": "Invalid payment amount."}, status=status.HTTP_400_BAD_REQUEST)
        if amt <= 0:
            return Response({"detail": "Payment amount must be greater than 0."}, status=status.HTTP_400_BAD_REQUEST)

        pay_mode = str(request.data.get('payment_mode') or 'UPI').strip().upper()
        txn_ref = str(request.data.get('transaction_ref') or '').strip()
        notes = str(request.data.get('notes') or '').strip()
        now = timezone.now()

        with transaction.atomic():
            payment = InvoicePayment.objects.create(
                invoice=invoice,
                amount=amt,
                payment_mode=pay_mode,
                payment_date=now,
                transaction_ref=txn_ref,
                notes=notes,
                recorded_by=request.user,
            )
            invoice.paid_amount = (invoice.paid_amount or Decimal('0.00')) + amt
            invoice.payment_date = now
            if txn_ref:
                invoice.transaction_ref = txn_ref

            if invoice.paid_amount >= invoice.grand_total:
                invoice.payment_status = InvoicePaymentStatus.PAID
            else:
                invoice.payment_status = InvoicePaymentStatus.PARTIALLY_PAID

            if invoice.status == InvoiceStatus.DRAFT:
                confirm_and_generate_invoice_pdf(invoice, actor=request.user)
            else:
                invoice.save(update_fields=['paid_amount', 'payment_date', 'transaction_ref', 'payment_status'])

            InvoiceAuditLog.objects.create(
                invoice=invoice,
                action='PAYMENT_RECORDED',
                actor=request.user,
                details={
                    'amount': str(amt),
                    'payment_status': invoice.payment_status,
                    'transaction_ref': txn_ref,
                },
            )

        return Response({
            "success": True,
            "message": f"Recorded payment of Rs. {amt:.2f}. Status: {invoice.payment_status}.",
            "payment": InvoicePaymentSerializer(payment).data,
            "invoice": self.get_serializer(invoice).data,
        })

    @action(detail=True, methods=['post'], url_path='share-whatsapp')
    def share_whatsapp(self, request, pk=None):
        invoice = self.get_object()
        phone = str(request.data.get('mobile_number') or invoice.recipient_mobile or '').strip()
        digits = ''.join(ch for ch in phone if ch.isdigit())
        wa_phone = f"91{digits[-10:]}" if len(digits) >= 10 else digits
        pdf_url = request.build_absolute_uri(f"/api/finance/invoices/{invoice.id}/pdf/")
        msg = (
            f"Hello {invoice.recipient_name}, your PRIME LOCKER PRO invoice {invoice.invoice_number} "
            f"dated {invoice.invoice_date} for Rs. {invoice.grand_total:.2f} "
            f"({'With GST' if invoice.is_gst_applicable else 'Without GST'}) is {invoice.payment_status}. "
            f"Download PDF: {pdf_url}"
        )
        wa_url = f"https://wa.me/{wa_phone}?text={urllib.parse.quote(msg)}" if wa_phone else f"https://wa.me/?text={urllib.parse.quote(msg)}"

        invoice.whatsapp_shared_at = timezone.now()
        invoice.whatsapp_share_count = (invoice.whatsapp_share_count or 0) + 1
        invoice.save(update_fields=['whatsapp_shared_at', 'whatsapp_share_count'])

        InvoiceAuditLog.objects.create(
            invoice=invoice,
            action='SHARED_ON_WHATSAPP',
            actor=request.user,
            details={'mobile': phone, 'share_count': invoice.whatsapp_share_count},
        )
        try:
            from accounts.whatsapp import WhatsAppService
            WhatsAppService.send_template(
                phone_number=phone,
                template_name='invoice_share',
                parameters={
                    'invoice_number': invoice.invoice_number,
                    'amount': f"{invoice.grand_total:.2f}",
                    'payment_status': invoice.payment_status,
                    'pdf_url': pdf_url,
                },
                recipient_name=invoice.recipient_name,
            )
        except Exception:
            pass
        return Response({
            "success": True,
            "whatsapp_url": wa_url,
            "message_preview": msg,
            "whatsapp_share_count": invoice.whatsapp_share_count,
        })

    @action(detail=True, methods=['post'], url_path='cancel')
    def cancel(self, request, pk=None):
        invoice = self.get_object()
        if invoice.status == InvoiceStatus.CANCELLED:
            return Response({"detail": "Invoice is already cancelled."}, status=status.HTTP_400_BAD_REQUEST)

        reason = str(request.data.get('reason') or request.data.get('cancellation_reason') or '').strip()
        if not reason:
            return Response({"detail": "Cancellation reason is required."}, status=status.HTTP_400_BAD_REQUEST)

        was_confirmed = (invoice.status == InvoiceStatus.CONFIRMED)
        now = timezone.now()
        credit_note = None

        with transaction.atomic():
            invoice.status = InvoiceStatus.CANCELLED
            invoice.payment_status = InvoicePaymentStatus.CANCELLED
            invoice.cancellation_reason = reason
            invoice.cancelled_by = request.user
            invoice.cancelled_at = now
            invoice.save(update_fields=[
                'status', 'payment_status', 'cancellation_reason', 'cancelled_by', 'cancelled_at'
            ])

            if was_confirmed and not hasattr(invoice, 'credit_note'):
                credit_note = InvoiceCreditNote.objects.create(
                    credit_note_number=generate_sequential_credit_note_number(invoice.invoice_date),
                    invoice=invoice,
                    reason=reason,
                    credited_amount=invoice.grand_total,
                    tax_reversed=invoice.total_tax,
                    issued_by=request.user,
                )

            InvoiceAuditLog.objects.create(
                invoice=invoice,
                action='CANCELLED_WITH_CREDIT_NOTE' if credit_note else 'DRAFT_CANCELLED',
                actor=request.user,
                details={
                    'reason': reason,
                    'credit_note_number': credit_note.credit_note_number if credit_note else None,
                },
            )

        return Response({
            "success": True,
            "message": f"Invoice {invoice.invoice_number} cancelled." + (
                f" Credit Note {credit_note.credit_note_number} issued." if credit_note else ""
            ),
            "credit_note": InvoiceCreditNoteSerializer(credit_note).data if credit_note else None,
            "invoice": self.get_serializer(invoice).data,
        })

    @action(detail=False, methods=['get'], url_path='dashboard')
    def dashboard(self, request):
        """
        Finance & Accounts -> Invoice Reports & Dashboard:
        Total Invoice Amount, Total Paid Amount, Total Outstanding, Today's Invoice,
        Monthly Invoice, Retailer-wise Sales, Distributor-wise Sales, With-GST vs Without-GST split.
        """
        today = timezone.localdate()
        month_param = int(request.query_params.get('month') or today.month)
        year_param = int(request.query_params.get('year') or today.year)

        qs = self.get_queryset().exclude(status=InvoiceStatus.CANCELLED)

        totals = qs.aggregate(
            total_invoice_amount=Sum('grand_total'),
            total_paid_amount=Sum('paid_amount'),
            total_gst_amount=Sum('total_tax'),
        )
        total_inv = totals['total_invoice_amount'] or Decimal('0.00')
        total_paid = totals['total_paid_amount'] or Decimal('0.00')
        total_out = max(Decimal('0.00'), total_inv - total_paid)

        today_qs = qs.filter(invoice_date=today)
        month_qs = qs.filter(invoice_date__year=year_param, invoice_date__month=month_param)

        retailer_sales = list(
            qs.filter(recipient_role='RETAILER')
            .values('recipient_id', 'recipient_name', 'recipient_business_name')
            .annotate(invoice_count=Count('id'), total_sales=Sum('grand_total'), total_paid=Sum('paid_amount'))
            .order_by('-total_sales')[:50]
        )
        distributor_sales = list(
            qs.filter(recipient_role__in=['DISTRIBUTOR', 'SUPER_DISTRIBUTOR', 'SUB_DISTRIBUTOR'])
            .values('recipient_id', 'recipient_name', 'recipient_business_name', 'recipient_role')
            .annotate(invoice_count=Count('id'), total_sales=Sum('grand_total'), total_paid=Sum('paid_amount'))
            .order_by('-total_sales')[:50]
        )

        with_gst_agg = qs.filter(is_gst_applicable=True).aggregate(count=Count('id'), amount=Sum('grand_total'), tax=Sum('total_tax'))
        without_gst_agg = qs.filter(is_gst_applicable=False).aggregate(count=Count('id'), amount=Sum('grand_total'))

        return Response({
            "date": str(today),
            "month": month_param,
            "year": year_param,
            "total_invoice_amount": float(total_inv),
            "total_paid_amount": float(total_paid),
            "total_outstanding": float(total_out),
            "total_gst_collected": float(totals['total_gst_amount'] or 0),
            "todays_invoice": {
                "count": today_qs.count(),
                "amount": float(today_qs.aggregate(a=Sum('grand_total'))['a'] or 0),
            },
            "monthly_invoice": {
                "count": month_qs.count(),
                "amount": float(month_qs.aggregate(a=Sum('grand_total'))['a'] or 0),
            },
            "gst_breakdown": {
                "with_gst": {
                    "count": with_gst_agg['count'] or 0,
                    "amount": float(with_gst_agg['amount'] or 0),
                    "total_tax": float(with_gst_agg['tax'] or 0),
                },
                "without_gst": {
                    "count": without_gst_agg['count'] or 0,
                    "amount": float(without_gst_agg['amount'] or 0),
                },
            },
            "retailer_wise_sales": [
                {
                    "retailer_id": r['recipient_id'],
                    "name": r['recipient_business_name'] or r['recipient_name'],
                    "invoice_count": r['invoice_count'],
                    "total_sales": float(r['total_sales'] or 0),
                    "total_paid": float(r['total_paid'] or 0),
                    "outstanding": float(max(Decimal('0.00'), (r['total_sales'] or Decimal('0.00')) - (r['total_paid'] or Decimal('0.00')))),
                }
                for r in retailer_sales
            ],
            "distributor_wise_sales": [
                {
                    "distributor_id": d['recipient_id'],
                    "name": d['recipient_business_name'] or d['recipient_name'],
                    "role": d['recipient_role'],
                    "invoice_count": d['invoice_count'],
                    "total_sales": float(d['total_sales'] or 0),
                    "total_paid": float(d['total_paid'] or 0),
                    "outstanding": float(max(Decimal('0.00'), (d['total_sales'] or Decimal('0.00')) - (d['total_paid'] or Decimal('0.00')))),
                }
                for d in distributor_sales
            ],
        })
