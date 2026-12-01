from decimal import Decimal
from django.contrib.auth import get_user_model
from django.db import models
from django.utils import timezone

User = get_user_model()


class InvoiceType(models.TextChoices):
    TAX_INVOICE = 'TAX_INVOICE', 'With GST (Tax Invoice)'
    NON_GST = 'NON_GST', 'Without GST (Bill of Supply)'


class InvoiceStatus(models.TextChoices):
    DRAFT = 'DRAFT', 'Draft'
    CONFIRMED = 'CONFIRMED', 'Confirmed / Finalized'
    CANCELLED = 'CANCELLED', 'Cancelled'


class InvoicePaymentStatus(models.TextChoices):
    PAID = 'PAID', 'Paid'
    UNPAID = 'UNPAID', 'Unpaid'
    PARTIALLY_PAID = 'PARTIALLY_PAID', 'Partially Paid'
    OVERDUE = 'OVERDUE', 'Overdue'
    CANCELLED = 'CANCELLED', 'Cancelled'


class GSTType(models.TextChoices):
    NONE = 'NONE', 'No GST (Non-GST)'
    INTRA_STATE = 'INTRA_STATE', 'Intra-State (CGST + SGST)'
    INTER_STATE = 'INTER_STATE', 'Inter-State (IGST)'


class ProductCategory(models.TextChoices):
    DLC_KEYS = 'DLC_KEYS', 'Google DLC Locker Keys'
    ANDROID_KEYS = 'ANDROID_KEYS', 'Android Locker Keys'
    IOS_KEYS = 'IOS_KEYS', 'iOS Locker Keys'
    SERVICE = 'SERVICE', 'Service / Platform Fee'
    OTHER = 'OTHER', 'Other Product / Service'


class Invoice(models.Model):
    """
    Prime Locker Pro GST & Non-GST Invoice stored permanently with sequential
    numbers (e.g. PLP/2026-27/0001), immutable once CONFIRMED.
    """
    invoice_number = models.CharField(max_length=40, unique=True, db_index=True)
    invoice_date = models.DateField(default=timezone.localdate, db_index=True)
    due_date = models.DateField(null=True, blank=True)

    # Supplier Details (PRIME LOCKER PRO)
    supplier_name = models.CharField(max_length=150, default='PRIME LOCKER PRO')
    supplier_gstin = models.CharField(max_length=50, blank=True, default='')
    supplier_address = models.TextField(blank=True, default='')
    supplier_state = models.CharField(max_length=100, blank=True, default='Karnataka')

    # Recipient Details (Distributor, Super Distributor, Retailer, Customer)
    recipient = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='received_invoices',
    )
    recipient_role = models.CharField(max_length=40, blank=True, default='')
    recipient_name = models.CharField(max_length=200)
    recipient_business_name = models.CharField(max_length=255, blank=True, default='')
    recipient_billing_address = models.TextField(blank=True, default='')
    recipient_mobile = models.CharField(max_length=20, blank=True, default='')
    recipient_gstin = models.CharField(max_length=50, blank=True, default='')
    recipient_state = models.CharField(max_length=100, blank=True, default='')

    # GST vs Without GST Mode
    is_gst_applicable = models.BooleanField(default=True, db_index=True)
    invoice_type = models.CharField(
        max_length=20,
        choices=InvoiceType.choices,
        default=InvoiceType.TAX_INVOICE,
    )
    gst_type = models.CharField(
        max_length=20,
        choices=GSTType.choices,
        default=GSTType.INTRA_STATE,
    )

    # Monetary Totals
    subtotal = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    discount_total = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    taxable_amount = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    cgst_total = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    sgst_total = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    igst_total = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    total_tax = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    grand_total = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    amount_in_words = models.CharField(max_length=500, blank=True, default='')

    # Lifecycle & Payment Status
    status = models.CharField(
        max_length=20,
        choices=InvoiceStatus.choices,
        default=InvoiceStatus.DRAFT,
        db_index=True,
    )
    payment_status = models.CharField(
        max_length=20,
        choices=InvoicePaymentStatus.choices,
        default=InvoicePaymentStatus.UNPAID,
        db_index=True,
    )
    paid_amount = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    payment_date = models.DateTimeField(null=True, blank=True)
    transaction_ref = models.CharField(max_length=120, blank=True, default='')

    # Stored PDF & Share Metadata
    pdf_file = models.FileField(upload_to='invoices/', null=True, blank=True)
    notes = models.TextField(blank=True, default='')
    whatsapp_shared_at = models.DateTimeField(null=True, blank=True)
    whatsapp_share_count = models.PositiveIntegerField(default=0)

    # Cancellation & Attribution
    cancellation_reason = models.TextField(blank=True, default='')
    cancelled_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='cancelled_invoices',
    )
    cancelled_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_invoices',
    )
    confirmed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='confirmed_invoices',
    )
    confirmed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-invoice_date', '-id']

    def __str__(self):
        return f"{self.invoice_number} - {self.recipient_name} - ₹{self.grand_total} ({self.status})"

    @property
    def outstanding_amount(self):
        if self.status == InvoiceStatus.CANCELLED:
            return Decimal('0.00')
        return max(Decimal('0.00'), (self.grand_total or Decimal('0.00')) - (self.paid_amount or Decimal('0.00')))


class InvoiceItem(models.Model):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name='items')
    product_category = models.CharField(
        max_length=30,
        choices=ProductCategory.choices,
        default=ProductCategory.ANDROID_KEYS,
    )
    description = models.CharField(max_length=255)
    hsn_sac_code = models.CharField(max_length=30, blank=True, default='998314')
    quantity = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('1.00'))
    rate = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    discount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))

    taxable_amount = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    gst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('18.00'))
    cgst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0.00'))
    cgst_amount = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    sgst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0.00'))
    sgst_amount = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    igst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0.00'))
    igst_amount = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    line_total = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))

    class Meta:
        ordering = ['id']

    def __str__(self):
        return f"{self.description} ({self.quantity} x {self.rate})"


class InvoicePayment(models.Model):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name='payments')
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    payment_mode = models.CharField(max_length=40, default='UPI')
    payment_date = models.DateTimeField(default=timezone.now)
    transaction_ref = models.CharField(max_length=120, blank=True, default='')
    notes = models.TextField(blank=True, default='')
    recorded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-payment_date', '-id']


class InvoiceCreditNote(models.Model):
    """Issued when a confirmed/finalized invoice is cancelled or amended."""
    credit_note_number = models.CharField(max_length=40, unique=True, db_index=True)
    invoice = models.OneToOneField(Invoice, on_delete=models.CASCADE, related_name='credit_note')
    reason = models.TextField()
    credited_amount = models.DecimalField(max_digits=14, decimal_places=2)
    tax_reversed = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    issued_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"{self.credit_note_number} -> {self.invoice.invoice_number}"


class InvoiceAuditLog(models.Model):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name='audit_logs')
    action = models.CharField(max_length=60)
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
