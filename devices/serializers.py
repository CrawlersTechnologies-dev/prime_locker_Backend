from rest_framework import serializers
from django.contrib.auth import get_user_model
from django.utils import timezone
from .models import (
    Device,
    DeviceCommand,
    DeviceLocationLog,
    AppVersion,
    DeviceCategory,
    OSType,
    DeviceScannerState,
    DeviceLockStatus,
    CommandType,
    CommandStatus,
    AppType,
    InstallationVideo,
    VideoCategory,
    VideoSourceType,
    CodeReuseRequest,
)
from .imei_lookup import lookup_imei
from keys.models import DeviceKey, KeyStatus, KeyAction, KeyTransaction
from emi.models import CustomerEMIContract

User = get_user_model()


class DeviceSerializer(serializers.ModelSerializer):
    customer_details = serializers.SerializerMethodField(read_only=True)
    retailer_details = serializers.SerializerMethodField(read_only=True)
    distributor_details = serializers.SerializerMethodField(read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    enrollment_status = serializers.SerializerMethodField(read_only=True)
    enrollment_status_display = serializers.SerializerMethodField(read_only=True)
    lock_status = serializers.SerializerMethodField(read_only=True)
    is_locked = serializers.SerializerMethodField(read_only=True)
    lock_button_on = serializers.SerializerMethodField(read_only=True)
    emi_status = serializers.SerializerMethodField(read_only=True)
    emi_schedule_exists = serializers.SerializerMethodField(read_only=True)
    emi_schedule = serializers.SerializerMethodField(read_only=True)
    is_online = serializers.ReadOnlyField()
    connectivity_status = serializers.ReadOnlyField()
    indicator_color = serializers.ReadOnlyField()
    last_seen_at = serializers.DateTimeField(source='last_online_at', read_only=True)
    activation_key_string = serializers.CharField(write_only=True, required=False, allow_blank=True)
    emi_contract_id = serializers.IntegerField(write_only=True, required=False)
    qr_service_app = serializers.SerializerMethodField(read_only=True)
    qr_running_device = serializers.SerializerMethodField(read_only=True)
    qr_test_dpc = serializers.SerializerMethodField(read_only=True)
    sim_details = serializers.SerializerMethodField(read_only=True)
    imei2 = serializers.CharField(write_only=True, required=False, allow_blank=True, allow_null=True)

    class Meta:
        model = Device
        fields = [
            'id',
            'customer',
            'customer_details',
            'retailer',
            'retailer_details',
            'distributor_details',
            'device_category',
            'os_type',
            'device_state',
            'imei',
            'secondary_imei',
            'imei2',
            'serial_number',
            'brand',
            'model',
            'device_name',
            'activation_key',
            'activation_key_string',
            'emi_contract',
            'emi_contract_id',
            'emi_status',
            'emi_schedule_exists',
            'emi_schedule',
            'loan_provider',
            'loan_provider_other',
            'loan_account_number',
            'status',
            'status_display',
            'enrollment_status',
            'enrollment_status_display',
            'lock_status',
            'is_locked',
            'lock_button_on',
            'last_unlocked_at',
            'last_unlock_method',
            'last_unlock_status',
            'is_online',
            'connectivity_status',
            'indicator_color',
            'last_seen_at',
            'is_activated',
            'activated_at',
            'last_online_at',
            'ip_address',
            'app_version',
            'battery_level',
            # MDM Policy controls
            'block_factory_reset',
            'frp_protection_enabled',
            'camera_disabled',
            'social_media_disabled',
            'whatsapp_disabled',
            'instagram_disabled',
            'facebook_disabled',
            'wallpaper_locked',
            'custom_wallpaper',
            'custom_wallpaper_url',
            'previous_wallpaper_url',
            'wallpaper_history',
            'lock_message',
            'offline_unlock_code',
            'offline_code_expires_at',
            'offline_code_expiry_type',
            'phone_reset_detected',
            'phone_reset_detected_at',
            'phone_reset_approved',
            'phone_reset_approved_at',
            'lock_provider',
            'provider_device_id',
            'provider_status',
            'provider_error',
            'qr_code_url',
            'qr_codes',
            'qr_service_app',
            'qr_running_device',
            'qr_test_dpc',
            'hide_application',
            'calls_disabled',
            'wifi_disabled',
            'mobile_data_disabled',
            'usb_debugging_disabled',
            'streaming_blocked',
            'locked_packages',
            # Live GPS
            'current_latitude',
            'current_longitude',
            'current_address',
            'last_location_at',
            # Synced contacts & apps
            'synced_contacts',
            'installed_apps',
            'sim_operator',
            'sim_number',
            'sim_serial',
            'sim_operator_2',
            'sim_number_2',
            'sim_changed',
            'sim_change_detected_at',
            'sim_history',
            'sim_details',
            'created_at',
            'updated_at'
        ]
        read_only_fields = [
            'id', 'retailer', 'distributor_details', 'status_display', 'lock_status',
            'is_locked', 'lock_button_on', 'emi_status', 'emi_schedule_exists', 'emi_schedule',
            'activation_key', 'emi_contract', 'offline_unlock_code',
            'last_online_at', 'connectivity_status', 'indicator_color', 'last_seen_at',
            'last_unlocked_at', 'last_unlock_method', 'last_unlock_status',
            'previous_wallpaper_url', 'wallpaper_history',
            'ip_address', 'last_location_at',
            'sim_changed', 'sim_change_detected_at', 'sim_history', 'sim_details',
            'created_at', 'updated_at'
        ]

    def get_sim_details(self, obj):
        return obj.get_sim_details()

    def get_qr_service_app(self, obj):
        codes = getattr(obj, 'qr_codes', None) or {}
        return codes.get('qr_service_app') or obj.qr_code_url

    def get_qr_running_device(self, obj):
        codes = getattr(obj, 'qr_codes', None) or {}
        return codes.get('qr_running_device')

    def get_qr_test_dpc(self, obj):
        codes = getattr(obj, 'qr_codes', None) or {}
        return codes.get('qr_test_dpc')

    def get_customer_details(self, obj):
        if obj.customer:
            c = obj.customer
            name = f"{c.first_name} {c.last_name}".strip() or c.username
            request = self.context.get('request')
            photo_url = request.build_absolute_uri(c.customer_photo.url) if (request and c.customer_photo) else (c.customer_photo.url if c.customer_photo else None)
            sig_url = request.build_absolute_uri(c.customer_signature.url) if (request and c.customer_signature) else (c.customer_signature.url if c.customer_signature else None)
            from devices.models import DeviceLockStatus
            if obj.status == DeviceLockStatus.UNENROLLED or obj.provider_status == 'UNREGISTERED':
                c_status = "UNINSTALL"
            elif getattr(obj, 'is_activated', False) or obj.status in [DeviceLockStatus.ACTIVE, DeviceLockStatus.LOCKED]:
                c_status = "ACTIVE"
            else:
                c_status = "INACTIVE"

            raw_id = str(c.id_number).strip() if c.id_number else ""
            masked_id = (('X' * (len(raw_id) - 4)) + raw_id[-4:]) if len(raw_id) > 4 else (raw_id or None)

            return {
                'id': c.id,
                'customer_code': getattr(c, 'customer_code', None) or f"PR-{c.id:04d}",
                'name': name,
                'first_name': c.first_name or '',
                'last_name': c.last_name or '',
                'username': c.username,
                'email': c.email,
                'mobile_number': c.mobile_number,
                'alternate_mobile_number': c.alternate_mobile_number,
                'address': c.address,
                'city': c.city,
                'state': c.state,
                'pincode': c.pincode,
                'id_type': c.id_type,
                'id_number': c.id_number,
                'masked_id_number': masked_id,
                'customer_photo': photo_url,
                'customer_signature': sig_url,
                'status': c_status,
                'customer_status': c_status
            }
        return None

    def get_retailer_details(self, obj):
        if obj.retailer:
            r = obj.retailer
            name = f"{r.first_name} {r.last_name}".strip() or r.username
            return {
                'id': r.id,
                'name': name,
                'business_name': r.business_name,
                'mobile_number': r.mobile_number,
                'city': r.city
            }
        return None

    def get_distributor_details(self, obj):
        if obj.retailer and obj.retailer.parent:
            d = obj.retailer.parent
            name = f"{d.first_name} {d.last_name}".strip() or d.username
            return {
                'id': d.id,
                'name': name,
                'username': d.username,
                'role': d.role,
                'role_display': d.get_role_display(),
                'business_name': d.business_name or '',
                'mobile_number': d.mobile_number or '',
                'city': d.city or ''
            }
        return None

    def get_emi_status(self, obj):
        return obj.emi_contract.status if obj.emi_contract else None

    def get_enrollment_status(self, obj):
        if obj.status == DeviceLockStatus.UNENROLLED or obj.provider_status == 'UNREGISTERED':
            return 'UNENROLLED'
        if str(obj.provider_status or '').upper() == 'FAILED':
            return 'FAILED'
        if (
            getattr(obj, 'is_activated', False)
            or obj.status in [DeviceLockStatus.ACTIVE, DeviceLockStatus.LOCKED]
            or str(obj.provider_status or '').upper() in ['ENROLLED', 'ACTIVE', 'LOCKED', 'UNLOCKED']
        ):
            return 'ENROLLED'
        return 'PENDING_ENROLLMENT'

    def get_enrollment_status_display(self, obj):
        labels = {
            'ENROLLED': 'Enrolled',
            'PENDING_ENROLLMENT': 'Pending Enrollment',
            'FAILED': 'Enrollment Failed',
            'UNENROLLED': 'Unenrolled',
        }
        return labels.get(self.get_enrollment_status(obj), 'Pending Enrollment')

    def get_lock_status(self, obj):
        if obj.status == DeviceLockStatus.LOCKED:
            return 'LOCKED'
        if obj.status == DeviceLockStatus.ACTIVE:
            return 'UNLOCKED'
        return obj.status

    def get_is_locked(self, obj):
        return obj.status == DeviceLockStatus.LOCKED

    def get_lock_button_on(self, obj):
        return obj.status == DeviceLockStatus.LOCKED

    def get_emi_schedule_exists(self, obj):
        return bool(obj.emi_contract_id)

    def get_emi_schedule(self, obj):
        contract = obj.emi_contract
        if not contract:
            return None
        from emi.models import InstallmentStatus
        insts = list(contract.installments.all().order_by('installment_number'))
        paid_emis = sum(1 for i in insts if i.status == InstallmentStatus.PAID)
        pending_emis = sum(1 for i in insts if i.status != InstallmentStatus.PAID)
        upcoming = [i for i in insts if i.status != InstallmentStatus.PAID]
        next_due = upcoming[0].due_date.isoformat() if upcoming and upcoming[0].due_date else None
        return {
            "contract_id": contract.id,
            "status": contract.status,
            "total_loan_amount": str(contract.total_amount),
            "financed_amount": str(contract.financed_amount),
            "emi_amount": str(contract.monthly_emi_amount),
            "total_emis": len(insts) or contract.tenure_months,
            "paid_emis": paid_emis,
            "pending_emis": pending_emis,
            "next_emi_due_date": next_due,
            "payment_history": [
                {
                    "installment_number": i.installment_number,
                    "due_date": i.due_date.isoformat() if i.due_date else None,
                    "amount": str(i.amount),
                    "paid_amount": str(i.paid_amount),
                    "status": i.status,
                    "payment_mode": i.payment_mode,
                    "collection_date": i.collection_date.isoformat() if i.collection_date else None,
                }
                for i in insts
            ],
        }

    def validate(self, attrs):
        # 1. Handle imei2 alias (maps imei2 -> secondary_imei)
        if 'imei2' in attrs:
            imei2_val = attrs.pop('imei2')
            if imei2_val is not None:
                attrs['secondary_imei'] = imei2_val

        # 2. Block IMEI modification if device is already activated
        if self.instance is not None:
            new_imei = attrs.get('imei')
            new_imei2 = attrs.get('secondary_imei')
            is_imei_changed = bool(new_imei and new_imei != self.instance.imei)
            is_imei2_changed = bool(new_imei2 is not None and new_imei2 != self.instance.secondary_imei)

            if is_imei_changed or is_imei2_changed:
                is_active = (
                    getattr(self.instance, 'is_activated', False) or
                    self.instance.status in [DeviceLockStatus.ACTIVE, DeviceLockStatus.LOCKED]
                )
                if is_active:
                    raise serializers.ValidationError({
                        "imei": "Device IMEI cannot be modified once the device has been activated."
                    })

        imei = attrs.get('imei')
        # Check if model, brand, or device_name provided directly or via client aliases
        raw_model = (
            attrs.get('model') or
            (self.initial_data.get('model') if hasattr(self, 'initial_data') and isinstance(self.initial_data, dict) else None) or
            (self.initial_data.get('device_model') if hasattr(self, 'initial_data') and isinstance(self.initial_data, dict) else None) or
            (self.initial_data.get('phone_model') if hasattr(self, 'initial_data') and isinstance(self.initial_data, dict) else None) or
            (self.initial_data.get('model_name') if hasattr(self, 'initial_data') and isinstance(self.initial_data, dict) else None)
        )
        raw_brand = (
            attrs.get('brand') or
            (self.initial_data.get('brand') if hasattr(self, 'initial_data') and isinstance(self.initial_data, dict) else None) or
            (self.initial_data.get('device_brand') if hasattr(self, 'initial_data') and isinstance(self.initial_data, dict) else None) or
            (self.initial_data.get('phone_brand') if hasattr(self, 'initial_data') and isinstance(self.initial_data, dict) else None)
        )
        raw_name = (
            attrs.get('device_name') or
            (self.initial_data.get('device_name') if hasattr(self, 'initial_data') and isinstance(self.initial_data, dict) else None) or
            (self.initial_data.get('phone_name') if hasattr(self, 'initial_data') and isinstance(self.initial_data, dict) else None)
        )

        if raw_model and not attrs.get('model'):
            attrs['model'] = str(raw_model).strip()
        if raw_brand and not attrs.get('brand'):
            attrs['brand'] = str(raw_brand).strip()
        if raw_name and not attrs.get('device_name'):
            attrs['device_name'] = str(raw_name).strip()

        # Auto-detect brand & model ONLY if completely omitted
        if imei and (not attrs.get('brand') or not attrs.get('model')):
            detected = lookup_imei(imei)
            if detected.get('is_valid'):
                if not attrs.get('brand'):
                    attrs['brand'] = detected['brand']
                if not attrs.get('model') and detected.get('model'):
                    attrs['model'] = detected['model']
                if not attrs.get('device_category'):
                    attrs['device_category'] = detected['device_category']
                if not attrs.get('os_type'):
                    attrs['os_type'] = detected['os_type']

        if not attrs.get('device_name'):
            brand = attrs.get('brand', '')
            model = attrs.get('model', '')
            if brand or model:
                attrs['device_name'] = f"{brand} {model}".strip()
            elif imei:
                attrs['device_name'] = f"Device ({imei[-4:]})"
            else:
                attrs['device_name'] = "Device"

        return attrs

    def update(self, instance, validated_data):
        old_imei = instance.imei
        device = super().update(instance, validated_data)
        if 'imei' in validated_data and validated_data['imei'] != old_imei:
            if device.activation_key:
                device.activation_key.activated_on_device_id = device.imei
                device.activation_key.save(update_fields=['activated_on_device_id'])
            if not validated_data.get('device_name') and (validated_data.get('brand') or validated_data.get('model')):
                device.device_name = f"{device.brand or ''} {device.model or ''}".strip() or "Device"
                device.save(update_fields=['device_name'])
        return device

    def create(self, validated_data):
        key_string = validated_data.pop('activation_key_string', None)
        emi_id = validated_data.pop('emi_contract_id', None)
        request = self.context.get('request')

        # Link activation key if provided
        key_obj = None
        if key_string:
            clean_key = key_string.strip()
            key_obj = DeviceKey.objects.filter(key_string=clean_key).first()
            if not key_obj:
                raise serializers.ValidationError({"activation_key_string": f"Key '{clean_key}' is invalid."})
            if key_obj.status != KeyStatus.AVAILABLE:
                raise serializers.ValidationError({"activation_key_string": f"Key '{clean_key}' is already {key_obj.status}."})
            
            # Check ownership (unless Super Admin)
            if request and request.user.role != 'SUPER_ADMIN' and key_obj.current_owner != request.user:
                raise serializers.ValidationError({"activation_key_string": "You do not own this activation key."})

        # Link EMI contract if provided
        emi_obj = None
        if emi_id:
            emi_obj = CustomerEMIContract.objects.filter(id=emi_id).first()
            if not emi_obj:
                raise serializers.ValidationError({"emi_contract_id": f"EMI contract #{emi_id} not found."})

        device = Device.objects.create(
            activation_key=key_obj,
            emi_contract=emi_obj,
            **validated_data
        )

        # If key was supplied, activate it now
        if key_obj:
            key_obj.status = KeyStatus.ACTIVATED
            key_obj.activated_on_device_id = device.imei
            key_obj.activated_for_customer = device.customer
            key_obj.activated_at = timezone.now()
            key_obj.save()

            KeyTransaction.objects.create(
                key=key_obj,
                from_user=request.user if request else None,
                to_user=device.customer,
                action=KeyAction.ACTIVATED
            )

        return device


class DeviceCommandSerializer(serializers.ModelSerializer):
    issued_by_name = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = DeviceCommand
        fields = [
            'id',
            'device',
            'command_type',
            'parameters',
            'status',
            'issued_by',
            'issued_by_name',
            'created_at',
            'executed_at',
            'error_message'
        ]
        read_only_fields = ['id', 'status', 'issued_by', 'created_at', 'executed_at', 'error_message']

    def get_issued_by_name(self, obj):
        if obj.issued_by:
            name = f"{obj.issued_by.first_name} {obj.issued_by.last_name}".strip()
            return name or obj.issued_by.username
        return "System"


class DeviceLocationLogSerializer(serializers.ModelSerializer):
    class Meta:
        model = DeviceLocationLog
        fields = ['id', 'device', 'latitude', 'longitude', 'accuracy', 'address', 'recorded_at']
        read_only_fields = ['id', 'recorded_at']


class AppVersionSerializer(serializers.ModelSerializer):
    uploaded_by_name = serializers.SerializerMethodField(read_only=True)
    download_url = serializers.SerializerMethodField(read_only=True)
    public_link = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = AppVersion
        fields = [
            'id',
            'app_type',
            'version_name',
            'version_code',
            'apk_file',
            'download_url',
            'public_link',
            'external_download_url',
            'release_notes',
            'is_mandatory',
            'is_active',
            'uploaded_by',
            'uploaded_by_name',
            'created_at',
            'updated_at'
        ]
        read_only_fields = ['id', 'uploaded_by', 'created_at', 'updated_at']

    def get_uploaded_by_name(self, obj):
        if obj.uploaded_by:
            name = f"{obj.uploaded_by.first_name} {obj.uploaded_by.last_name}".strip()
            return name or obj.uploaded_by.username
        return None

    def get_public_link(self, obj):
        slug = 'customer'
        if obj.app_type == AppType.CUSTOMER_APP:
            slug = 'customer'
        elif obj.app_type == AppType.RETAILER_APP:
            slug = 'retailer'
        elif obj.app_type == AppType.ANDROID_LOCKER:
            slug = 'android-locker'
        elif obj.app_type == AppType.TV_LOCKER:
            slug = 'tv'
        path = f"/api/app-versions/download/{slug}/"
        request = self.context.get('request')
        if request:
            return request.build_absolute_uri(path)
        return path

    def get_download_url(self, obj):
        if obj.external_download_url:
            return obj.external_download_url
        return self.get_public_link(obj)


class DeviceHeartbeatSerializer(serializers.Serializer):
    """
    Heartbeat ping payload sent silently by the Android Locker APK or TV App.
    """
    imei = serializers.CharField(max_length=50, required=True)
    fcm_token = serializers.CharField(required=False, allow_blank=True)
    battery_level = serializers.IntegerField(required=False, min_value=0, max_value=100)
    app_version = serializers.CharField(max_length=50, required=False, allow_blank=True)
    latitude = serializers.FloatField(required=False, allow_null=True, min_value=-90.0, max_value=90.0)
    longitude = serializers.FloatField(required=False, allow_null=True, min_value=-180.0, max_value=180.0)
    lat = serializers.FloatField(required=False, allow_null=True, min_value=-90.0, max_value=90.0)
    lng = serializers.FloatField(required=False, allow_null=True, min_value=-180.0, max_value=180.0)
    lon = serializers.FloatField(required=False, allow_null=True, min_value=-180.0, max_value=180.0)
    current_latitude = serializers.FloatField(required=False, allow_null=True, min_value=-90.0, max_value=90.0)
    current_longitude = serializers.FloatField(required=False, allow_null=True, min_value=-180.0, max_value=180.0)
    accuracy = serializers.FloatField(required=False, allow_null=True)
    address = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    current_address = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    synced_contacts = serializers.ListField(required=False, child=serializers.DictField())
    sim_operator = serializers.CharField(max_length=100, required=False, allow_blank=True)
    sim_number = serializers.CharField(max_length=30, required=False, allow_blank=True)
    sim_serial = serializers.CharField(max_length=50, required=False, allow_blank=True)
    sim_operator_2 = serializers.CharField(max_length=100, required=False, allow_blank=True)
    sim_number_2 = serializers.CharField(max_length=30, required=False, allow_blank=True)
    brand = serializers.CharField(max_length=50, required=False, allow_blank=True)
    model = serializers.CharField(max_length=100, required=False, allow_blank=True)
    device_model = serializers.CharField(max_length=100, required=False, allow_blank=True)
    device_name = serializers.CharField(max_length=100, required=False, allow_blank=True)


class LockMessageTemplateSerializer(serializers.ModelSerializer):
    """
    Serializer for Screen A-40 Lock Message Templates.
    """
    class Meta:
        from .models import LockMessageTemplate
        model = LockMessageTemplate
        fields = ['id', 'title', 'text', 'is_default', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']


class ApprovedDeviceTACSerializer(serializers.ModelSerializer):
    """
    Serializer for approved phone models (TAC List).
    """
    class Meta:
        from .models import ApprovedDeviceTAC
        model = ApprovedDeviceTAC
        fields = [
            'id',
            'tac',
            'brand',
            'model_number',
            'marketing_name',
            'environment',
            'active',
            'created_at',
            'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


class InstallationVideoSerializer(serializers.ModelSerializer):
    """
    Serializer for installation and training videos.
    Supports both uploaded video files and external YouTube/CDN streaming URLs.
    """
    created_by_name = serializers.SerializerMethodField(read_only=True)
    stream_url = serializers.SerializerMethodField(read_only=True)
    thumbnail_url = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = InstallationVideo
        fields = [
            'id',
            'title',
            'description',
            'category',
            'source_type',
            'video_url',
            'video_file',
            'stream_url',
            'thumbnail',
            'thumbnail_url',
            'duration',
            'target_role',
            'display_order',
            'is_active',
            'created_by',
            'created_by_name',
            'created_at',
            'updated_at'
        ]
        read_only_fields = ['id', 'created_by', 'created_at', 'updated_at']

    def get_created_by_name(self, obj):
        if obj.created_by:
            name = f"{obj.created_by.first_name} {obj.created_by.last_name}".strip()
            return name or obj.created_by.username
        return None

    def get_stream_url(self, obj):
        request = self.context.get('request')
        url = obj.stream_url
        if url and url.startswith('/') and request:
            return request.build_absolute_uri(url)
        return url or None

    def get_thumbnail_url(self, obj):
        request = self.context.get('request')
        if obj.thumbnail:
            if request:
                return request.build_absolute_uri(obj.thumbnail.url)
            return obj.thumbnail.url
        return None

    def validate(self, attrs):
        source_type = attrs.get('source_type', getattr(self.instance, 'source_type', VideoSourceType.URL))
        video_url = attrs.get('video_url', getattr(self.instance, 'video_url', None))
        video_file = attrs.get('video_file', getattr(self.instance, 'video_file', None))

        if source_type == VideoSourceType.URL and not video_url:
            raise serializers.ValidationError({"video_url": "Video URL is required when source type is URL."})
        if source_type == VideoSourceType.FILE and not video_file and not (self.instance and self.instance.video_file):
            raise serializers.ValidationError({"video_file": "Video file is required when source type is FILE."})
        return attrs


class CodeReuseRequestSerializer(serializers.ModelSerializer):
    device_imei = serializers.CharField(source='device.imei', read_only=True)
    device_name = serializers.CharField(source='device.device_name', read_only=True)
    customer_name = serializers.SerializerMethodField(read_only=True)
    retailer_name = serializers.SerializerMethodField(read_only=True)
    resolved_by_name = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = CodeReuseRequest
        fields = [
            'id',
            'device',
            'device_imei',
            'device_name',
            'retailer',
            'retailer_name',
            'customer_name',
            'code',
            'reason',
            'status',
            'resolved_by',
            'resolved_by_name',
            'resolved_at',
            'rejection_reason',
            'created_at',
            'updated_at'
        ]
        read_only_fields = ['id', 'status', 'resolved_by', 'resolved_at', 'created_at', 'updated_at']

    def get_customer_name(self, obj):
        if obj.device and obj.device.customer:
            c = obj.device.customer
            name = f"{c.first_name} {c.last_name}".strip()
            return name or c.username
        return None

    def get_retailer_name(self, obj):
        if obj.retailer:
            name = f"{obj.retailer.first_name} {obj.retailer.last_name}".strip()
            return obj.retailer.business_name or name or obj.retailer.username
        return None

    def get_resolved_by_name(self, obj):
        if obj.resolved_by:
            name = f"{obj.resolved_by.first_name} {obj.resolved_by.last_name}".strip()
            return name or obj.resolved_by.username
        return None



