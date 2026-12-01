from rest_framework import serializers
from accounts.models import PlatformSettings, User
from .models import (
    Invoice,
    InvoiceAuditLog,
    InvoiceCreditNote,
    InvoiceItem,
    InvoicePayment,
)


class InvoiceItemSerializer(serializers.ModelSerializer):
    category_display = serializers.CharField(source='get_product_category_display', read_only=True)

    class Meta:
        model = InvoiceItem
        fields = [
            'id',
            'product_category',
            'category_display',
            'description',
            'hsn_sac_code',
            'quantity',
            'rate',
            'discount',
            'taxable_amount',
            'gst_rate',
            'cgst_rate',
            'cgst_amount',
            'sgst_rate',
            'sgst_amount',
            'igst_rate',
            'igst_amount',
            'line_total',
        ]
        read_only_fields = [
            'id', 'taxable_amount', 'cgst_rate', 'cgst_amount',
            'sgst_rate', 'sgst_amount', 'igst_rate', 'igst_amount', 'line_total',
        ]


class InvoicePaymentSerializer(serializers.ModelSerializer):
    recorded_by_name = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = InvoicePayment
        fields = [
            'id', 'amount', 'payment_mode', 'payment_date',
            'transaction_ref', 'notes', 'recorded_by', 'recorded_by_name', 'created_at',
        ]

    def get_recorded_by_name(self, obj):
        if not obj.recorded_by:
            return None
        return obj.recorded_by.get_full_name() or obj.recorded_by.username


class InvoiceCreditNoteSerializer(serializers.ModelSerializer):
    issued_by_name = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = InvoiceCreditNote
        fields = [
            'id', 'credit_note_number', 'reason', 'credited_amount',
            'tax_reversed', 'issued_by', 'issued_by_name', 'created_at',
        ]

    def get_issued_by_name(self, obj):
        if not obj.issued_by:
            return None
        return obj.issued_by.get_full_name() or obj.issued_by.username


class InvoiceAuditLogSerializer(serializers.ModelSerializer):
    actor_name = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = InvoiceAuditLog
        fields = ['id', 'action', 'actor', 'actor_name', 'details', 'created_at']

    def get_actor_name(self, obj):
        if not obj.actor:
            return 'System'
        return obj.actor.get_full_name() or obj.actor.username


class InvoiceSerializer(serializers.ModelSerializer):
    items = InvoiceItemSerializer(many=True, required=False)
    payments = InvoicePaymentSerializer(many=True, read_only=True)
    credit_note = InvoiceCreditNoteSerializer(read_only=True)
    audit_logs = InvoiceAuditLogSerializer(many=True, read_only=True)
    outstanding_amount = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    pdf_url = serializers.SerializerMethodField(read_only=True)
    print_url = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = Invoice
        fields = [
            'id',
            'invoice_number',
            'invoice_date',
            'due_date',
            'supplier_name',
            'supplier_gstin',
            'supplier_address',
            'supplier_state',
            'recipient',
            'recipient_role',
            'recipient_name',
            'recipient_business_name',
            'recipient_billing_address',
            'recipient_mobile',
            'recipient_gstin',
            'recipient_state',
            'is_gst_applicable',
            'invoice_type',
            'gst_type',
            'subtotal',
            'discount_total',
            'taxable_amount',
            'cgst_total',
            'sgst_total',
            'igst_total',
            'total_tax',
            'grand_total',
            'amount_in_words',
            'status',
            'payment_status',
            'paid_amount',
            'outstanding_amount',
            'payment_date',
            'transaction_ref',
            'pdf_url',
            'print_url',
            'notes',
            'whatsapp_shared_at',
            'whatsapp_share_count',
            'cancellation_reason',
            'cancelled_at',
            'confirmed_at',
            'items',
            'payments',
            'credit_note',
            'audit_logs',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id', 'invoice_number', 'invoice_type', 'gst_type',
            'subtotal', 'discount_total', 'taxable_amount',
            'cgst_total', 'sgst_total', 'igst_total', 'total_tax',
            'grand_total', 'amount_in_words', 'status',
            'paid_amount', 'payment_date', 'whatsapp_shared_at',
            'whatsapp_share_count', 'cancellation_reason', 'cancelled_at',
            'confirmed_at', 'created_at', 'updated_at',
        ]
        extra_kwargs = {
            'recipient_name': {'required': False, 'allow_blank': True},
        }

    def get_pdf_url(self, obj):
        request = self.context.get('request')
        path = f"/api/finance/invoices/{obj.id}/pdf/"
        return request.build_absolute_uri(path) if request else path

    def get_print_url(self, obj):
        request = self.context.get('request')
        path = f"/api/finance/invoices/{obj.id}/print/"
        return request.build_absolute_uri(path) if request else path

    def validate_recipient(self, value):
        if value.role not in ('DISTRIBUTOR', 'SUPER_DISTRIBUTOR', 'SUB_DISTRIBUTOR', 'RETAILER', 'CUSTOMER'):
            raise serializers.ValidationError("Invoices can only be issued to Distributors, Super Distributors, Retailers, or Customers.")
        return value

    def create(self, validated_data):
        from .services import generate_sequential_invoice_number, recalculate_invoice_totals

        items_data = validated_data.pop('items', [])
        if not items_data:
            raise serializers.ValidationError({"items": "At least one product or key line item is required."})

        recipient = validated_data['recipient']
        ps = PlatformSettings.get_settings()

        validated_data.setdefault('supplier_name', 'PRIME LOCKER PRO')
        validated_data.setdefault('supplier_gstin', ps.gstin or '')
        validated_data.setdefault('supplier_address', ps.company_address or '')
        validated_data.setdefault('recipient_role', recipient.role)
        validated_data.setdefault(
            'recipient_name',
            f"{recipient.first_name or ''} {recipient.last_name or ''}".strip() or recipient.username,
        )
        validated_data.setdefault('recipient_business_name', recipient.business_name or '')
        validated_data.setdefault('recipient_billing_address', recipient.address or recipient.city or '')
        validated_data.setdefault('recipient_mobile', recipient.mobile_number or '')
        validated_data.setdefault('recipient_gstin', recipient.gst_number or '')
        validated_data.setdefault('recipient_state', recipient.state or '')

        validated_data['invoice_number'] = generate_sequential_invoice_number(validated_data.get('invoice_date'))
        invoice = Invoice.objects.create(**validated_data)

        for item_row in items_data:
            InvoiceItem.objects.create(invoice=invoice, **item_row)

        recalculate_invoice_totals(invoice)
        return invoice

    def update(self, instance, validated_data):
        from .services import recalculate_invoice_totals

        items_data = validated_data.pop('items', None)
        recipient = validated_data.get('recipient')
        if recipient and recipient != instance.recipient:
            validated_data['recipient_role'] = recipient.role
            validated_data.setdefault(
                'recipient_name',
                f"{recipient.first_name or ''} {recipient.last_name or ''}".strip() or recipient.username,
            )
            validated_data.setdefault('recipient_business_name', recipient.business_name or '')
            validated_data.setdefault('recipient_mobile', recipient.mobile_number or '')
            validated_data.setdefault('recipient_gstin', recipient.gst_number or '')
            validated_data.setdefault('recipient_state', recipient.state or '')

        for attr, val in validated_data.items():
            setattr(instance, attr, val)
        instance.save()

        if items_data is not None:
            if not items_data:
                raise serializers.ValidationError({"items": "Invoice must contain at least one item."})
            instance.items.all().delete()
            for item_row in items_data:
                InvoiceItem.objects.create(invoice=instance, **item_row)

        recalculate_invoice_totals(instance)
        return instance
