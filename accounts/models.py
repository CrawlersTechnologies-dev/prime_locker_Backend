from django.db import models
from django.contrib.auth.models import AbstractUser, BaseUserManager

class Role(models.TextChoices):
    SUPER_ADMIN = 'SUPER_ADMIN', 'Super Admin'
    SUPER_DISTRIBUTOR = 'SUPER_DISTRIBUTOR', 'Super Distributor / Super Seller'
    DISTRIBUTOR = 'DISTRIBUTOR', 'Distributor'
    SUB_DISTRIBUTOR = 'SUB_DISTRIBUTOR', 'Sub Distributor'
    RETAILER = 'RETAILER', 'Retailer'
    CUSTOMER = 'CUSTOMER', 'Customer'
    STAFF_OPERATIONS = 'STAFF_OPERATIONS', 'Staff - Operations'
    STAFF_COLLECTIONS = 'STAFF_COLLECTIONS', 'Staff - Collections'
    STAFF_SUPPORT = 'STAFF_SUPPORT', 'Staff - Technical Support'
    STAFF_VIEWER = 'STAFF_VIEWER', 'Staff - Auditor / Viewer'

class UserManager(BaseUserManager):
    def create_user(self, username, email, password=None, **extra_fields):
        if not email:
            raise ValueError('Email is required')
        email = self.normalize_email(email)
        user = self.model(username=username, email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, username, email, password=None, **extra_fields):
        extra_fields.setdefault('is_staff', True)
        extra_fields.setdefault('is_superuser', True)
        extra_fields.setdefault('role', Role.SUPER_ADMIN)
        return self.create_user(username, email, password, **extra_fields)

class User(AbstractUser):
    role = models.CharField(max_length=50, choices=Role.choices, default=Role.CUSTOMER, db_index=True)
    parent = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='children')
    mobile_number = models.CharField(max_length=15, db_index=True, null=True, blank=True)
    alternate_mobile_number = models.CharField(max_length=15, null=True, blank=True)
    
    # Common Business & Address Fields
    business_name = models.CharField(max_length=255, null=True, blank=True)
    logo = models.FileField(upload_to='partner_logos/', null=True, blank=True)
    pan_number = models.CharField(max_length=10, null=True, blank=True)
    gst_number = models.CharField(max_length=15, null=True, blank=True)
    state = models.CharField(max_length=100, null=True, blank=True)
    city = models.CharField(max_length=100, null=True, blank=True)
    pincode = models.CharField(max_length=10, null=True, blank=True)
    address = models.TextField(null=True, blank=True)
    
    # Documents and Settings
    kyc_document = models.FileField(upload_to='kyc_documents/', null=True, blank=True)
    customer_photo = models.FileField(upload_to='customer_photos/', null=True, blank=True)
    customer_signature = models.FileField(upload_to='customer_signatures/', null=True, blank=True)
    remarks = models.TextField(null=True, blank=True)
    can_reclaim_keys = models.BooleanField(default=False)

    # Partner Management Fields
    approval_step = models.CharField(
        max_length=20,
        default='ACTIVE',
        db_index=True,
        choices=[
            ('PENDING', 'Pending'),
            ('ACTIVE', 'Active'),
            ('REJECTED', 'Rejected'),
            ('SUSPENDED', 'Suspended')
        ]
    )
    suspend_reason = models.TextField(null=True, blank=True)
    can_add_partners = models.BooleanField(default=True)
    can_see_devices = models.BooleanField(default=True)
    can_see_customer_phones = models.BooleanField(default=True)

    # Retailer Specific Fields
    store_phone = models.CharField(max_length=20, null=True, blank=True)
    district = models.CharField(max_length=100, null=True, blank=True)
    allowed_devices = models.JSONField(default=list, blank=True)
    grace_period = models.PositiveIntegerField(default=3)
    max_devices = models.PositiveIntegerField(default=100)
    default_wallpaper = models.FileField(upload_to='retailer_wallpapers/', null=True, blank=True)
    default_wallpaper_url = models.URLField(max_length=500, null=True, blank=True)
    previous_wallpaper_url = models.URLField(max_length=500, null=True, blank=True)
    wallpaper_history = models.JSONField(default=list, blank=True)

    # App Language Theme Preference
    preferred_language = models.CharField(
        max_length=10,
        default='EN',
        choices=[
            ('EN', 'English'),
            ('KN', 'ಕನ್ನಡ (Kannada)'),
            ('HI', 'हिंदी (Hindi)'),
            ('TE', 'తెలుగు (Telugu)'),
            ('TA', 'தமிழ் (Tamil)'),
            ('UR', 'اردو (Urdu)'),
            ('MR', 'मराठी (Marathi)'),
            ('GU', 'ગુજરાતી (Gujarati)'),
        ],
    )

    # Customer Specific Fields
    customer_code = models.CharField(max_length=30, null=True, blank=True, unique=True, db_index=True)
    id_type = models.CharField(max_length=50, null=True, blank=True)
    id_number = models.CharField(max_length=50, null=True, blank=True)
    id_front_image = models.FileField(upload_to='kyc_documents/', null=True, blank=True)
    id_back_image = models.FileField(upload_to='kyc_documents/', null=True, blank=True)
    signed_emi_agreement_flag = models.BooleanField(default=False)
    draft_status = models.CharField(
        max_length=20,
        default='COMPLETED',
        choices=[('DRAFT', 'Draft'), ('COMPLETED', 'Completed')]
    )
    mpin_hash = models.CharField(max_length=128, null=True, blank=True)
    has_mpin = models.BooleanField(default=False)
    mpin_updated_at = models.DateTimeField(null=True, blank=True)

    def set_mpin(self, raw_mpin):
        from django.contrib.auth.hashers import make_password
        from django.utils import timezone
        self.mpin_hash = make_password(str(raw_mpin))
        self.has_mpin = True
        self.mpin_updated_at = timezone.now()

    def check_mpin(self, raw_mpin):
        from django.contrib.auth.hashers import check_password
        if not self.has_mpin or not self.mpin_hash or raw_mpin is None:
            return False
        return check_password(str(raw_mpin), self.mpin_hash)

    def clear_mpin(self):
        self.mpin_hash = None
        self.has_mpin = False
        self.mpin_updated_at = None

    objects = UserManager()

    class Meta(AbstractUser.Meta):
        indexes = [
            models.Index(fields=['role', 'is_active']),
        ]

    def get_all_subordinates(self):
        """Returns a flat list of all downstream subordinate users under this user."""
        if is_company_user(self):
            return list(User.objects.exclude(id=self.id))
        result = []
        current_level_ids = [self.id]
        while current_level_ids:
            next_level = list(User.objects.filter(parent_id__in=current_level_ids))
            if not next_level:
                break
            result.extend(next_level)
            current_level_ids = [u.id for u in next_level]
        return result

    def __str__(self):
        return f"{self.username} ({self.get_role_display()})"


def is_company_user(user):
    """
    Checks if a user is a company-internal user (Super Admin or any Staff role).
    Company users have company-wide visibility across all partners, customers, devices, and reports.
    """
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    role = getattr(user, 'role', '')
    return role == Role.SUPER_ADMIN or str(role).startswith('STAFF_')

class AuditLog(models.Model):
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    action = models.CharField(max_length=255)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)
    details = models.JSONField(null=True, blank=True)

    def __str__(self):
        return f"{self.action} by {self.user} at {self.timestamp}"

from django.utils import timezone

class PasswordResetOTP(models.Model):
    PURPOSE_CHOICES = [
        ('PASSWORD_RESET', 'Password Reset'),
        ('MPIN_RESET', 'MPIN Reset'),
        ('LOGIN_OTP', 'Login OTP'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    otp = models.CharField(max_length=6)
    purpose = models.CharField(max_length=20, choices=PURPOSE_CHOICES, default='PASSWORD_RESET')
    created_at = models.DateTimeField(auto_now_add=True)
    is_used = models.BooleanField(default=False)

    def is_valid(self):
        # OTP is valid for 5 minutes (300 seconds) to match approved Jio DLT template
        return not self.is_used and (timezone.now() - self.created_at).total_seconds() < 300

    def __str__(self):
        return f"{self.purpose} OTP for {self.user.username}"


class NotificationType(models.TextChoices):
    KEY_REQUEST = 'KEY_REQUEST', 'Key Request'
    KEY_REQUEST_APPROVED = 'KEY_REQUEST_APPROVED', 'Key Request Approved'
    KEY_REQUEST_REJECTED = 'KEY_REQUEST_REJECTED', 'Key Request Rejected'
    PARTNER_ADDED = 'PARTNER_ADDED', 'Partner Added'
    PAYMENT_RECEIVED = 'PAYMENT_RECEIVED', 'Payment Received'
    OVERDUE_ALERT = 'OVERDUE_ALERT', 'Overdue Alert'
    DEVICE_LOCK = 'DEVICE_LOCK', 'Device Lock'
    DEVICE_UNLOCK = 'DEVICE_UNLOCK', 'Device Unlock'
    SYSTEM = 'SYSTEM', 'System Alert'


class Notification(models.Model):
    recipient = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications')
    sender = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='sent_notifications')
    title = models.CharField(max_length=255)
    message = models.TextField()
    notification_type = models.CharField(max_length=50, choices=NotificationType.choices, default=NotificationType.SYSTEM)
    reference_id = models.CharField(max_length=100, null=True, blank=True)
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.title} for {self.recipient.username}"


class PlatformSettings(models.Model):
    company_name = models.CharField(max_length=255, default='Prime Locker')
    support_phone = models.CharField(max_length=50, default='+91 8000-111-222')
    support_phones = models.JSONField(
        default=list,
        blank=True,
        help_text="List of multiple support contact numbers or structured contact objects"
    )
    support_email = models.CharField(max_length=100, default='support@primelocker.pro')
    company_address = models.TextField(default='100 MG Road, Bengaluru, Karnataka 560001')
    gstin = models.CharField(max_length=50, null=True, blank=True, default='29AAAAA0000A1Z5')
    default_grace_period_days = models.PositiveIntegerField(default=3)
    auto_lock_enabled = models.BooleanField(default=True)
    late_fee_per_day = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    
    # Third-party integrations
    razorpay_key_id = models.CharField(max_length=100, null=True, blank=True)
    razorpay_key_secret = models.CharField(max_length=100, null=True, blank=True)
    whatsapp_provider = models.CharField(max_length=50, default='SIMULATION')
    whatsapp_api_key = models.CharField(max_length=255, null=True, blank=True)
    whatsapp_sender_id = models.CharField(max_length=50, null=True, blank=True)
    
    # RocketPay DLC integration
    rocketpay_api_key = models.TextField(null=True, blank=True)
    rocketpay_base_url = models.CharField(max_length=255, default='https://api.rocketpay.in')
    rocketpay_webhook_secret = models.TextField(null=True, blank=True)
    rocketpay_enabled = models.BooleanField(default=True)
    
    # EMI Commission & Revenue Settings (98% / 2% Model)
    emi_admin_fee_percentage = models.DecimalField(
        max_digits=5, decimal_places=2, default=2.00,
        help_text="Platform commission fee percentage on EMI payments (default 2.00%)"
    )
    key_price_mobile = models.DecimalField(
        max_digits=10, decimal_places=2, default=500.00,
        help_text="Default purchase price per mobile license key when bought via wallet"
    )
    key_price_tv = models.DecimalField(
        max_digits=10, decimal_places=2, default=700.00,
        help_text="Default purchase price per TV license key when bought via wallet"
    )

    # Retailer Agreement & Terms and Conditions
    retailer_terms_and_conditions = models.TextField(
        null=True,
        blank=True,
        default="Prime Locker Retailer Agreement: Terms & Conditions apply. Retailers must comply with RBI regulations on customer privacy, loan disclosures, and device unlocking policies upon EMI settlement."
    )
    
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def get_settings(cls):
        obj, _ = cls.objects.get_or_create(id=1)
        if not obj.support_phones and obj.support_phone:
            obj.clean_and_sync_support_phones()
            obj.save(update_fields=['support_phones', 'support_phone'])
        return obj

    def get_support_phones_list(self):
        """Returns a flat list of support phone number strings"""
        numbers = []
        if isinstance(self.support_phones, list):
            for item in self.support_phones:
                if isinstance(item, dict):
                    num = item.get('number') or item.get('phone')
                    if num and str(num).strip():
                        numbers.append(str(num).strip())
                elif isinstance(item, str) and item.strip():
                    numbers.append(item.strip())
        if self.support_phone and self.support_phone.strip() not in numbers:
            numbers.insert(0, self.support_phone.strip())
        return numbers

    def clean_and_sync_support_phones(self):
        """Ensures support_phone and support_phones remain consistent"""
        if not self.support_phones and self.support_phone:
            if ',' in self.support_phone:
                parts = [p.strip() for p in self.support_phone.split(',') if p.strip()]
                self.support_phones = [
                    {"number": p, "label": f"Support Line {i+1}", "is_primary": (i == 0), "type": "CALL"}
                    for i, p in enumerate(parts)
                ]
                self.support_phone = parts[0]
            else:
                self.support_phones = [
                    {"number": self.support_phone.strip(), "label": "Primary Support", "is_primary": True, "type": "CALL"}
                ]
        elif self.support_phones:
            first_num = None
            if isinstance(self.support_phones, list):
                for item in self.support_phones:
                    if isinstance(item, dict) and item.get('is_primary') and (item.get('number') or item.get('phone')):
                        first_num = item.get('number') or item.get('phone')
                        break
                if not first_num and len(self.support_phones) > 0:
                    first_item = self.support_phones[0]
                    first_num = (first_item.get('number') or first_item.get('phone')) if isinstance(first_item, dict) else str(first_item)
            if first_num:
                self.support_phone = str(first_num).strip()

    def save(self, *args, **kwargs):
        self.clean_and_sync_support_phones()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.company_name} Settings"


class Banner(models.Model):
    """
    Screen A-42 Banners Management.
    Promotional / Informational banners displayed on the mobile apps & web panels.
    """
    TARGET_ROLES = [
        ('ALL', 'All Users'),
        ('RETAILER', 'Retailers Only'),
        ('CUSTOMER', 'Customers Only'),
        ('SUPER_DISTRIBUTOR', 'Super Distributors'),
        ('DISTRIBUTOR', 'Distributors'),
        ('SUB_DISTRIBUTOR', 'Sub Distributors'),
    ]

    title = models.CharField(max_length=200)
    image = models.FileField(upload_to='banners/')
    link = models.URLField(blank=True, null=True)
    target_role = models.CharField(max_length=50, choices=TARGET_ROLES, default='ALL')
    is_active = models.BooleanField(default=True)
    is_popup = models.BooleanField(default=False)
    order = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='created_banners')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['order', '-created_at']

    def __str__(self):
        return f"{self.title} ({self.target_role}) - {'Active' if self.is_active else 'Inactive'}"


class WhatsAppMessageLog(models.Model):
    recipient_phone = models.CharField(max_length=20)
    recipient_name = models.CharField(max_length=150, null=True, blank=True)
    template_name = models.CharField(max_length=100)
    parameters = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=20, default='SENT') # 'SENT', 'FAILED', 'SIMULATED'
    provider = models.CharField(max_length=50, default='SIMULATION')
    response_payload = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.template_name} to {self.recipient_phone} ({self.status})"


class BankVerificationStatus(models.TextChoices):
    PENDING = 'PENDING', 'Pending'
    VERIFIED = 'VERIFIED', 'Verified'
    FAILED = 'FAILED', 'Failed'


class MandateStatus(models.TextChoices):
    PENDING = 'PENDING', 'Pending'
    COMPLETED = 'COMPLETED', 'Completed'
    FAILED = 'FAILED', 'Failed'


class MandateTransactionStatus(models.TextChoices):
    NONE = 'NONE', 'No Transaction'
    PENDING = 'PENDING', 'Pending'
    SUCCESS = 'SUCCESS', 'Success'
    FAILED = 'FAILED', 'Failed'


class RetailerBankAccount(models.Model):
    """
    Stores Retailer bank account details and Cashfree UPI e-Mandate state.
    Shared directly between the Retailer Application and Admin Panel.
    """
    retailer = models.OneToOneField(User, on_delete=models.CASCADE, related_name='bank_account')
    account_holder_name = models.CharField(max_length=150)
    bank_name = models.CharField(max_length=150)
    account_number = models.CharField(max_length=34)
    ifsc_code = models.CharField(max_length=11)
    upi_id = models.CharField(max_length=100, null=True, blank=True)
    mobile_number = models.CharField(max_length=15)

    verification_status = models.CharField(
        max_length=20,
        choices=BankVerificationStatus.choices,
        default=BankVerificationStatus.PENDING,
        db_index=True,
    )
    verified_at = models.DateTimeField(null=True, blank=True)
    verified_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='verified_retailer_bank_accounts',
    )
    verification_ref = models.CharField(max_length=100, null=True, blank=True)
    verification_remarks = models.TextField(null=True, blank=True)

    mandate_status = models.CharField(
        max_length=20,
        choices=MandateStatus.choices,
        default=MandateStatus.PENDING,
        db_index=True,
    )
    mandate_id = models.CharField(max_length=150, null=True, blank=True, db_index=True)
    mandate_reference_id = models.CharField(max_length=150, null=True, blank=True)
    mandate_auth_url = models.URLField(max_length=500, null=True, blank=True)
    mandate_registered_at = models.DateTimeField(null=True, blank=True)

    last_transaction_status = models.CharField(
        max_length=20,
        choices=MandateTransactionStatus.choices,
        default=MandateTransactionStatus.NONE,
    )
    last_transaction_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def masked_account_number(self):
        raw = (self.account_number or '').strip()
        if not raw:
            return None
        if len(raw) <= 4:
            return '*' * len(raw)
        return ('X' * (len(raw) - 4)) + raw[-4:]

    @property
    def masked_upi_id(self):
        raw = (self.upi_id or '').strip()
        if not raw:
            return None
        if '@' not in raw:
            return ('X' * max(len(raw) - 4, 0)) + raw[-4:]
        local, domain = raw.split('@', 1)
        if len(local) <= 2:
            masked_local = '*' * len(local)
        else:
            masked_local = local[:2] + ('*' * max(len(local) - 2, 2))
        return f"{masked_local}@{domain}"

    def __str__(self):
        return f"{self.retailer.username} - {self.bank_name} ({self.masked_account_number})"


class RetailerMandateHistory(models.Model):
    """Audit/event history for retailer bank verification and UPI e-Mandate lifecycle."""
    bank_account = models.ForeignKey(RetailerBankAccount, on_delete=models.CASCADE, related_name='mandate_history')
    retailer = models.ForeignKey(User, on_delete=models.CASCADE, related_name='mandate_history')
    event_type = models.CharField(max_length=60)
    status = models.CharField(max_length=20, default='PENDING')
    mandate_reference_id = models.CharField(max_length=150, null=True, blank=True)
    transaction_ref = models.CharField(max_length=150, null=True, blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    notes = models.TextField(null=True, blank=True)
    raw_payload = models.JSONField(null=True, blank=True)
    performed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='performed_retailer_mandate_events',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"{self.retailer.username} - {self.event_type} ({self.status})"


class CustomerAgreement(models.Model):
    """
    Stores the auto-generated Customer Enrollment Agreement PDF, unique Agreement ID,
    customer consent timestamp/IP, and digital signature in Customer Documents.
    """
    agreement_number = models.CharField(max_length=40, unique=True, db_index=True)
    customer = models.ForeignKey(User, on_delete=models.CASCADE, related_name='agreements')
    retailer = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='retailer_agreements')
    device = models.ForeignKey('devices.Device', on_delete=models.SET_NULL, null=True, blank=True, related_name='agreements')

    consent_accepted = models.BooleanField(default=True)
    consent_at = models.DateTimeField(null=True, blank=True)
    consent_ip = models.GenericIPAddressField(null=True, blank=True)
    digital_signature = models.FileField(upload_to='agreement_signatures/', null=True, blank=True)
    agreement_pdf = models.FileField(upload_to='customer_agreements/', null=True, blank=True)

    status = models.CharField(
        max_length=20,
        default='GENERATED',
        choices=[('GENERATED', 'Generated'), ('SIGNED', 'Signed & Executed')],
        db_index=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"{self.agreement_number} - {self.customer.username} ({self.status})"
