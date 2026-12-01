from rest_framework import serializers
from django.contrib.auth import get_user_model
from django.utils import timezone
from decimal import Decimal
import math

from .models import (
    EMIPlanTemplate,
    CustomerEMIContract,
    EMIInstallment,
    InstallmentStatus,
    PaymentMode,
    EMIContractStatus,
    add_months
)

User = get_user_model()


class EMIPlanTemplateSerializer(serializers.ModelSerializer):
    """
    Serializer for Master EMI Plans (Screen A-19).
    Created & managed exclusively by Super-Admin.
    """
    created_by_name = serializers.SerializerMethodField(read_only=True)
    active_contracts_count = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = EMIPlanTemplate
        fields = [
            'id',
            'name',
            'description',
            'device_type',
            'tenure_months',
            'min_down_payment_percentage',
            'processing_fee',
            'interest_rate_percentage',
            'grace_period_days',
            'is_active',
            'created_by',
            'created_by_name',
            'active_contracts_count',
            'created_at',
            'updated_at'
        ]
        read_only_fields = ['id', 'created_by', 'created_at', 'updated_at']

    def get_created_by_name(self, obj):
        if obj.created_by:
            name = f"{obj.created_by.first_name} {obj.created_by.last_name}".strip()
            return name or obj.created_by.username
        return None

    def get_active_contracts_count(self, obj):
        return obj.contracts.filter(status=EMIContractStatus.ACTIVE).count()


class EMIInstallmentSerializer(serializers.ModelSerializer):
    """
    Serializer for individual installment schedule rows (Screen A-21).
    """
    collected_by_name = serializers.SerializerMethodField(read_only=True)
    days_overdue = serializers.ReadOnlyField()
    late_fee = serializers.ReadOnlyField()
    total_due = serializers.ReadOnlyField()

    class Meta:
        model = EMIInstallment
        fields = [
            'id',
            'contract',
            'installment_number',
            'due_date',
            'amount',
            'paid_amount',
            'status',
            'collected_by',
            'collected_by_name',
            'payment_mode',
            'collection_date',
            'transaction_ref',
            'notes',
            'admin_commission',
            'retailer_share',
            'days_overdue',
            'late_fee',
            'total_due'
        ]
        read_only_fields = [
            'id', 'contract', 'installment_number', 'due_date', 'amount',
            'paid_amount', 'status', 'collected_by', 'collection_date',
            'admin_commission', 'retailer_share',
            'days_overdue', 'late_fee', 'total_due'
        ]

    def get_collected_by_name(self, obj):
        if obj.collected_by:
            name = f"{obj.collected_by.first_name} {obj.collected_by.last_name}".strip()
            return name or obj.collected_by.username
        return None


class CustomerEMIContractSerializer(serializers.ModelSerializer):
    """
    Serializer for setting up and managing an EMI contract (Screen A-20).
    """
    customer_details = serializers.SerializerMethodField(read_only=True)
    retailer_details = serializers.SerializerMethodField(read_only=True)
    plan_template_name = serializers.ReadOnlyField(source='plan_template.name')
    lock_device_imei = serializers.ReadOnlyField(source='lock_device.imei')
    total_paid = serializers.ReadOnlyField()
    total_remaining = serializers.ReadOnlyField()
    paid_installments_count = serializers.ReadOnlyField()
    remaining_installments_count = serializers.ReadOnlyField()
    mandate_auth_url = serializers.SerializerMethodField(read_only=True)
    agreement_url = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = CustomerEMIContract
        fields = [
            'id',
            'customer',
            'customer_details',
            'retailer',
            'retailer_details',
            'plan_template',
            'plan_template_name',
            'device_imei',
            'device_name',
            'device_type',
            'device_state',
            'device_brand',
            'device_model',
            'lock_device',
            'lock_device_imei',
            'product_type',
            'product_brand',
            'product_model',
            'product_serial_number',
            'product_price',
            'loan_provider',
            'loan_provider_other',
            'loan_account_number',
            'total_amount',
            'down_payment',
            'processing_fee',
            'financed_amount',
            'tenure_months',
            'monthly_emi_amount',
            'first_emi_date',
            'auto_lock_after_grace',
            'grace_period_days',
            'whatsapp_reminders',
            'status',
            'mandate_id',
            'mandate_status',
            'mandate_umrn',
            'mandate_auth_url',
            'agreement_url',
            'total_paid',
            'total_remaining',
            'paid_installments_count',
            'remaining_installments_count',
            'created_at',
            'updated_at'
        ]
        read_only_fields = ['id', 'retailer', 'financed_amount', 'monthly_emi_amount', 'mandate_id', 'mandate_status', 'mandate_umrn', 'mandate_auth_url', 'agreement_url', 'created_at', 'updated_at']

    def get_customer_details(self, obj):
        c = obj.customer
        name = f"{c.first_name} {c.last_name}".strip() or c.username
        return {
            'id': c.id,
            'name': name,
            'mobile_number': c.mobile_number,
            'alternate_mobile_number': c.alternate_mobile_number,
            'email': c.email
        }

    def get_retailer_details(self, obj):
        r = obj.retailer
        name = f"{r.first_name} {r.last_name}".strip() or r.username
        return {
            'id': r.id,
            'name': name,
            'business_name': r.business_name,
            'mobile_number': r.mobile_number
        }

    def get_mandate_auth_url(self, obj):
        url = obj.mandate_auth_url
        request = self.context.get('request') if hasattr(self, 'context') else None
        if not url:
            if obj.mandate_id and obj.mandate_status not in ('ACTIVE', 'COMPLETED', 'CANCELLED'):
                checkout_path = f"/api/emi/mandate/checkout/{obj.mandate_id}/"
                if request:
                    return request.build_absolute_uri(checkout_path)
                return checkout_path
            return None
        if url.startswith('/') and request:
            return request.build_absolute_uri(url)
        return url

    def get_agreement_url(self, obj):
        request = self.context.get('request') if hasattr(self, 'context') else None
        path = f"/api/emi/contracts/{obj.id}/agreement/"
        if request:
            return request.build_absolute_uri(path)
        return path

    def validate(self, attrs):
        total_amount = attrs.get('total_amount')
        down_payment = attrs.get('down_payment', Decimal('0.00'))
        processing_fee = attrs.get('processing_fee', Decimal('0.00'))
        tenure_months = attrs.get('tenure_months', 12)
        plan_template = attrs.get('plan_template')

        if down_payment > total_amount:
            raise serializers.ValidationError({"down_payment": "Down payment cannot exceed total device price."})

        # Calculate financed amount
        # Principal = Total - Down Payment + Processing Fee + (Optional Interest Markup)
        principal = total_amount - down_payment + processing_fee
        interest_pct = Decimal('0.00')
        if plan_template and plan_template.interest_rate_percentage:
            interest_pct = plan_template.interest_rate_percentage

        interest_amount = (principal * interest_pct) / Decimal('100.00')
        financed_amount = principal + interest_amount

        if tenure_months <= 0:
            raise serializers.ValidationError({"tenure_months": "Tenure must be at least 1 month."})

        monthly_emi = financed_amount / Decimal(tenure_months)

        attrs['financed_amount'] = round(financed_amount, 2)
        attrs['monthly_emi_amount'] = round(monthly_emi, 2)
        return attrs

    def create(self, validated_data):
        contract = CustomerEMIContract.objects.create(**validated_data)
        
        # Automatically generate the schedule installments
        tenure = contract.tenure_months
        first_date = contract.first_emi_date
        monthly_amount = contract.monthly_emi_amount
        
        installments = []
        for i in range(1, tenure + 1):
            due_date = add_months(first_date, i - 1)
            # Check if this first installment is already due
            init_status = InstallmentStatus.UPCOMING
            if due_date <= timezone.localdate():
                init_status = InstallmentStatus.DUE
                
            installments.append(
                EMIInstallment(
                    contract=contract,
                    installment_number=i,
                    due_date=due_date,
                    amount=monthly_amount,
                    status=init_status
                )
            )
        EMIInstallment.objects.bulk_create(installments)

        from devices.models import Device, LockProvider
        device = Device.objects.filter(imei=contract.device_imei).first()
        if device:
            device.emi_contract = contract
            device.save(update_fields=['emi_contract'])

            # Automatically forward EMI loan schedule details to Apple MDM if applicable
            if device.lock_provider == LockProvider.APPLE_MDM or getattr(device, 'os_type', None) == 'IOS':
                dev_reg = device.provider_device_id or device.serial_number or device.imei
                if dev_reg:
                    try:
                        from devices.services.apple_mdm import AppleMDMService
                        AppleMDMService.add_emi_details(
                            device_reg_num=dev_reg,
                            loan_no=contract.loan_account_number or f"LOAN-{contract.id}",
                            finance_type_bank=contract.loan_provider or "Prime Locker",
                            product_price=float(contract.product_price or contract.financed_amount),
                            down_payment=float(contract.down_payment or 0),
                            balance_amount=float(contract.financed_amount),
                            tenure=int(contract.tenure_months),
                            per_month_emi=float(contract.monthly_emi_amount),
                            due_date=str(contract.first_emi_date),
                            tenure_type="MONTHLY"
                        )
                    except Exception:
                        pass

        return contract


class RecordPaymentSerializer(serializers.Serializer):
    """
    Serializer for collecting payment on an installment (Screen A-21 Record Payment).
    Supports optional collection_date for recording payments back-dated (e.g. yesterday).
    """
    amount = serializers.DecimalField(max_digits=10, decimal_places=2, required=True)
    payment_mode = serializers.ChoiceField(choices=PaymentMode.choices, default=PaymentMode.CASH)
    transaction_ref = serializers.CharField(max_length=100, required=False, allow_blank=True)
    collection_date = serializers.DateTimeField(required=False, allow_null=True)
    notes = serializers.CharField(required=False, allow_blank=True)


class VerifyOnlinePaymentSerializer(serializers.Serializer):
    """
    Serializer for verifying Cashfree payment response from mobile or web app.
    """
    order_id = serializers.CharField(max_length=150, required=False, allow_blank=True)
    cashfree_order_id = serializers.CharField(max_length=150, required=False, allow_blank=True)

    def validate(self, attrs):
        order_id = attrs.get('order_id') or attrs.get('cashfree_order_id')
        if not order_id:
            raise serializers.ValidationError("Either 'order_id' or 'cashfree_order_id' must be provided.")
        return attrs


class OverdueCustomerItemSerializer(serializers.ModelSerializer):
    """
    Serializer for Overdue Customers list (Screen A-22).
    """
    customer_name = serializers.SerializerMethodField()
    customer_phone = serializers.CharField(source='customer.mobile_number', read_only=True)
    retailer_name = serializers.SerializerMethodField()
    retailer_store = serializers.CharField(source='retailer.business_name', read_only=True)
    overdue_installment_id = serializers.IntegerField(read_only=True)
    due_date = serializers.DateField(read_only=True)
    overdue_amount = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    days_overdue = serializers.IntegerField(read_only=True)
    device_status = serializers.CharField(source='status', read_only=True)

    class Meta:
        model = CustomerEMIContract
        fields = [
            'id',
            'customer_name',
            'customer_phone',
            'device_name',
            'device_imei',
            'device_status',
            'retailer_name',
            'retailer_store',
            'overdue_installment_id',
            'due_date',
            'overdue_amount',
            'days_overdue'
        ]

    def get_customer_name(self, obj):
        c = obj.customer
        name = f"{c.first_name} {c.last_name}".strip()
        return name or c.username

    def get_retailer_name(self, obj):
        r = obj.retailer
        name = f"{r.first_name} {r.last_name}".strip()
        return name or r.username


class PaymentItemSerializer(serializers.ModelSerializer):
    """
    Serializer for Payments Screen (Screen A-23).
    Displays all collected installments with full context.
    """
    receipt_number = serializers.SerializerMethodField()
    customer = serializers.SerializerMethodField()
    retailer = serializers.SerializerMethodField()
    device = serializers.SerializerMethodField()
    collected_by_name = serializers.SerializerMethodField()

    class Meta:
        model = EMIInstallment
        fields = [
            'id',
            'receipt_number',
            'installment_number',
            'paid_amount',
            'amount',
            'payment_mode',
            'collection_date',
            'transaction_ref',
            'notes',
            'admin_commission',
            'retailer_share',
            'collected_by',
            'collected_by_name',
            'customer',
            'retailer',
            'device'
        ]

    def get_receipt_number(self, obj):
        return f"REC-{obj.id:06d}"

    def get_customer(self, obj):
        c = obj.contract.customer
        name = f"{c.first_name} {c.last_name}".strip() or c.username
        return {
            "id": c.id,
            "name": name,
            "mobile_number": c.mobile_number,
            "email": c.email
        }

    def get_retailer(self, obj):
        r = obj.contract.retailer
        name = f"{r.first_name} {r.last_name}".strip() or r.username
        return {
            "id": r.id,
            "name": name,
            "store_name": r.business_name or name,
            "mobile_number": r.mobile_number
        }

    def get_device(self, obj):
        return {
            "imei": obj.contract.device_imei,
            "device_name": obj.contract.device_name,
            "brand": obj.contract.device_brand,
            "model": obj.contract.device_model
        }

    def get_collected_by_name(self, obj):
        if obj.collected_by:
            name = f"{obj.collected_by.first_name} {obj.collected_by.last_name}".strip()
            return name or obj.collected_by.username
        return "System"


class PaymentReceiptSerializer(PaymentItemSerializer):
    """
    Serializer for Payment Receipt (Screen A-25).
    Includes complete financial contract breakdown and customer/store addresses.
    """
    contract_summary = serializers.SerializerMethodField()
    customer_address = serializers.SerializerMethodField()
    retailer_address = serializers.SerializerMethodField()

    class Meta(PaymentItemSerializer.Meta):
        fields = PaymentItemSerializer.Meta.fields + [
            'contract_summary',
            'customer_address',
            'retailer_address'
        ]

    def get_contract_summary(self, obj):
        con = obj.contract
        return {
            "contract_id": con.id,
            "device_imei": con.device_imei,
            "device_name": con.device_name,
            "total_device_price": con.total_amount,
            "down_payment": con.down_payment,
            "financed_amount": con.financed_amount,
            "tenure_months": con.tenure_months,
            "monthly_emi_amount": con.monthly_emi_amount,
            "total_paid": con.total_paid,
            "total_remaining": con.total_remaining,
            "paid_installments_count": con.paid_installments_count,
            "remaining_installments_count": con.remaining_installments_count,
            "status": con.status
        }

    def get_customer_address(self, obj):
        c = obj.contract.customer
        return {
            "address": c.address or "",
            "city": c.city or "",
            "state": c.state or "",
            "pincode": c.pincode or ""
        }

    def get_retailer_address(self, obj):
        r = obj.contract.retailer
        return {
            "business_name": r.business_name or "",
            "address": r.address or "",
            "city": r.city or "",
            "state": r.state or "",
            "pincode": r.pincode or ""
        }


# -------------------------------------------------------------
# Retailer Digital Wallet & Payout Serializers (98% / 2% Model)
# -------------------------------------------------------------
from .models import (
    RetailerWallet,
    WalletTransaction,
    PayoutRequest,
    PayoutStatus,
    PayoutMethod
)


class WalletTransactionSerializer(serializers.ModelSerializer):
    """
    Itemized Ledger Receipt for Wallet Transactions.
    """
    transaction_type_display = serializers.CharField(source='get_transaction_type_display', read_only=True)

    class Meta:
        model = WalletTransaction
        fields = [
            'id',
            'transaction_type',
            'transaction_type_display',
            'amount',
            'gross_amount',
            'admin_fee',
            'balance_after',
            'installment',
            'reference_id',
            'description',
            'created_at'
        ]
        read_only_fields = fields


class RetailerWalletSerializer(serializers.ModelSerializer):
    """
    Retailer Wallet Summary Dashboard Serializer.
    """
    retailer_name = serializers.SerializerMethodField()
    retailer_business_name = serializers.CharField(source='retailer.business_name', read_only=True)
    bank_account = serializers.SerializerMethodField()
    recent_transactions = serializers.SerializerMethodField()

    class Meta:
        model = RetailerWallet
        fields = [
            'id',
            'retailer',
            'retailer_name',
            'retailer_business_name',
            'balance',
            'total_collected',
            'total_withdrawn',
            'total_admin_fee_paid',
            'bank_account',
            'recent_transactions',
            'created_at',
            'updated_at'
        ]
        read_only_fields = fields

    def get_retailer_name(self, obj):
        return obj.retailer.get_full_name() or obj.retailer.username

    def get_bank_account(self, obj):
        acc = getattr(obj.retailer, 'bank_account', None)
        if not acc:
            return None
        return {
            "bank_name": acc.bank_name,
            "account_holder_name": acc.account_holder_name,
            "masked_account_number": acc.masked_account_number,
            "ifsc_code": acc.ifsc_code,
            "upi_id": acc.upi_id,
            "verification_status": acc.verification_status
        }

    def get_recent_transactions(self, obj):
        txs = obj.transactions.all()[:10]
        return WalletTransactionSerializer(txs, many=True).data


class WalletWithdrawSerializer(serializers.Serializer):
    """
    Payload for Retailer Withdrawal Request.
    """
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal('1.00'))
    payout_method = serializers.ChoiceField(choices=['BANK_TRANSFER', 'UPI'], default='BANK_TRANSFER')
    bank_name = serializers.CharField(required=False, allow_blank=True)
    account_number = serializers.CharField(required=False, allow_blank=True)
    ifsc_code = serializers.CharField(required=False, allow_blank=True)
    upi_id = serializers.CharField(required=False, allow_blank=True)


class WalletBuyKeysSerializer(serializers.Serializer):
    """
    Payload for Purchasing Keys with In-App Wallet Balance.
    """
    device_type = serializers.ChoiceField(
        choices=['MOBILE', 'TV', 'ANDROID', 'IOS', 'DLC'], default='MOBILE'
    )
    os_type = serializers.ChoiceField(
        choices=['ANDROID', 'IOS'], default='ANDROID', required=False
    )
    quantity = serializers.IntegerField(min_value=1, default=1)


class PayoutRequestSerializer(serializers.ModelSerializer):
    """
    Payout Request ModelSerializer for Retailer & Admin Views.
    """
    retailer_name = serializers.SerializerMethodField()
    retailer_business_name = serializers.CharField(source='retailer.business_name', read_only=True)
    processed_by_name = serializers.SerializerMethodField()
    payout_method_display = serializers.CharField(source='get_payout_method_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = PayoutRequest
        fields = [
            'id',
            'retailer',
            'retailer_name',
            'retailer_business_name',
            'amount',
            'payout_method',
            'payout_method_display',
            'account_holder_name',
            'bank_name',
            'account_number',
            'ifsc_code',
            'upi_id',
            'status',
            'status_display',
            'utr_number',
            'admin_notes',
            'rejection_reason',
            'processed_by',
            'processed_by_name',
            'processed_at',
            'created_at',
            'updated_at'
        ]
        read_only_fields = [
            'id', 'retailer', 'retailer_name', 'retailer_business_name',
            'status', 'status_display', 'payout_method_display', 'utr_number',
            'rejection_reason', 'processed_by', 'processed_by_name',
            'processed_at', 'created_at', 'updated_at'
        ]

    def get_retailer_name(self, obj):
        return obj.retailer.get_full_name() or obj.retailer.username

    def get_processed_by_name(self, obj):
        if not obj.processed_by:
            return None
        return obj.processed_by.get_full_name() or obj.processed_by.username


class PayoutApproveSerializer(serializers.Serializer):
    utr_number = serializers.CharField(required=False, allow_blank=True)
    admin_notes = serializers.CharField(required=False, allow_blank=True)


class PayoutRejectSerializer(serializers.Serializer):
    reason = serializers.CharField(required=True)


class AdminSendPayoutSerializer(serializers.Serializer):
    """
    Serializer for Admin directly sending money / commission payout to a retailer.
    """
    retailer_id = serializers.IntegerField(required=True)
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal('1.00'), required=True)
    payout_method = serializers.ChoiceField(choices=['BANK_TRANSFER', 'UPI', 'CASH'], default='BANK_TRANSFER')
    bank_name = serializers.CharField(required=False, allow_blank=True)
    account_number = serializers.CharField(required=False, allow_blank=True)
    ifsc_code = serializers.CharField(required=False, allow_blank=True)
    upi_id = serializers.CharField(required=False, allow_blank=True)
    utr_number = serializers.CharField(required=False, allow_blank=True)
    admin_notes = serializers.CharField(required=False, allow_blank=True)
    deduct_wallet = serializers.BooleanField(default=True)


class RetailerWalletSummarySerializer(serializers.ModelSerializer):
    retailer_id = serializers.IntegerField(source='retailer.id', read_only=True)
    retailer_name = serializers.SerializerMethodField(read_only=True)
    business_name = serializers.CharField(source='retailer.business_name', read_only=True)
    mobile_number = serializers.CharField(source='retailer.mobile_number', read_only=True)
    bank_name = serializers.SerializerMethodField(read_only=True)
    account_number = serializers.SerializerMethodField(read_only=True)
    ifsc_code = serializers.SerializerMethodField(read_only=True)
    upi_id = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = RetailerWallet
        fields = [
            'retailer_id',
            'retailer_name',
            'business_name',
            'mobile_number',
            'balance',
            'total_collected',
            'total_withdrawn',
            'total_admin_fee_paid',
            'bank_name',
            'account_number',
            'ifsc_code',
            'upi_id',
            'updated_at'
        ]

    def get_retailer_name(self, obj):
        return obj.retailer.get_full_name() or obj.retailer.username

    def _get_bank(self, obj):
        if not hasattr(obj, '_cached_bank'):
            from accounts.models import RetailerBankAccount
            obj._cached_bank = getattr(obj.retailer, 'bank_account', None) or RetailerBankAccount.objects.filter(retailer=obj.retailer).first()
        return obj._cached_bank

    def get_bank_name(self, obj):
        b = self._get_bank(obj)
        return b.bank_name if b else ''

    def get_account_number(self, obj):
        b = self._get_bank(obj)
        return b.account_number if b else ''

    def get_ifsc_code(self, obj):
        b = self._get_bank(obj)
        return b.ifsc_code if b else ''

    def get_upi_id(self, obj):
        b = self._get_bank(obj)
        return getattr(b, 'upi_id', '') if b else ''


from .models import EMIDebitTransaction, CashfreeSettlement


class EMIDebitTransactionSerializer(serializers.ModelSerializer):
    """Serializer for Cashfree Auto-Debit & EMI payment transactions."""
    customer_id = serializers.IntegerField(source='contract.customer_id', read_only=True)
    customer_name = serializers.SerializerMethodField(read_only=True)
    customer_mobile = serializers.CharField(source='contract.customer.mobile_number', read_only=True)
    loan_account_number = serializers.CharField(source='contract.loan_account_number', read_only=True)
    retailer_id = serializers.IntegerField(source='contract.retailer_id', read_only=True)
    retailer_name = serializers.SerializerMethodField(read_only=True)
    settlement_status = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = EMIDebitTransaction
        fields = [
            'id',
            'contract',
            'installment',
            'installment_number',
            'customer_id',
            'customer_name',
            'customer_mobile',
            'loan_account_number',
            'retailer_id',
            'retailer_name',
            'amount',
            'due_date',
            'cf_order_id',
            'cf_payment_id',
            'mandate_id',
            'transaction_ref',
            'bank_utr',
            'status',
            'failure_reason',
            'settlement_status',
            'initiated_at',
            'confirmed_at',
        ]

    def get_customer_name(self, obj):
        c = obj.contract.customer
        return (c.get_full_name() or c.username) if c else ''

    def get_retailer_name(self, obj):
        r = obj.contract.retailer
        return (r.business_name or r.get_full_name() or r.username) if r else ''

    def get_settlement_status(self, obj):
        settlement = obj.settlements.order_by('-settlement_date', '-id').first()
        if settlement:
            return settlement.status
        return 'UNSETTLED'


class CashfreeSettlementSerializer(serializers.ModelSerializer):
    """Serializer for Cashfree Settlements & Reconciliation."""
    reconciled_by_name = serializers.SerializerMethodField(read_only=True)
    linked_debits_count = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = CashfreeSettlement
        fields = [
            'id',
            'settlement_id',
            'settlement_amount',
            'settlement_date',
            'settlement_time',
            'settlement_utr',
            'status',
            'related_payment_ids',
            'linked_debits_count',
            'gross_collection',
            'refund_amount',
            'applicable_fees',
            'gst_on_fees',
            'net_settlement_amount',
            'settlement_bank_masked',
            'reconciliation_status',
            'reconciled_by',
            'reconciled_by_name',
            'reconciled_at',
            'notes',
            'created_at',
            'updated_at',
        ]

    def get_reconciled_by_name(self, obj):
        if not obj.reconciled_by:
            return None
        return obj.reconciled_by.get_full_name() or obj.reconciled_by.username

    def get_linked_debits_count(self, obj):
        return obj.related_debits.count()


class CustomerMandateDetailSerializer(serializers.ModelSerializer):
    """Detailed view of Cashfree UPI Mandate for Admin / Retailer monitoring."""
    customer_id = serializers.IntegerField(source='customer.id', read_only=True)
    customer_name = serializers.SerializerMethodField(read_only=True)
    customer_mobile = serializers.CharField(source='customer.mobile_number', read_only=True)
    retailer_id = serializers.IntegerField(source='retailer.id', read_only=True)
    retailer_name = serializers.SerializerMethodField(read_only=True)
    distributor_name = serializers.SerializerMethodField(read_only=True)
    paid_installments = serializers.SerializerMethodField(read_only=True)
    pending_installments = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = CustomerEMIContract
        fields = [
            'id',
            'loan_account_number',
            'customer_id',
            'customer_name',
            'customer_mobile',
            'retailer_id',
            'retailer_name',
            'distributor_name',
            'device_name',
            'device_imei',
            'mandate_id',
            'mandate_umrn',
            'mandate_status',
            'mandate_upi_id',
            'max_mandate_amount',
            'mandate_frequency',
            'mandate_bank_details',
            'mandate_created_at',
            'mandate_approved_at',
            'mandate_start_date',
            'mandate_end_date',
            'mandate_cancelled_at',
            'mandate_cancellation_reason',
            'monthly_emi_amount',
            'tenure_months',
            'paid_installments',
            'pending_installments',
            'status',
        ]

    def get_customer_name(self, obj):
        c = obj.customer
        return (c.get_full_name() or c.username) if c else ''

    def get_retailer_name(self, obj):
        r = obj.retailer
        return (r.business_name or r.get_full_name() or r.username) if r else ''

    def get_distributor_name(self, obj):
        d = obj.retailer.parent if obj.retailer else None
        return (d.business_name or d.get_full_name() or d.username) if d else ''

    def get_paid_installments(self, obj):
        return obj.installments.filter(status=InstallmentStatus.PAID).count()

    def get_pending_installments(self, obj):
        return obj.installments.exclude(status=InstallmentStatus.PAID).count()



