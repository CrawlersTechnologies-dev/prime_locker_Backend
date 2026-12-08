import json
import logging
import uuid
from decimal import Decimal
from datetime import timedelta
from django.db import transaction, models
from django.utils import timezone
from django.views import View
from django.shortcuts import get_object_or_404, render
from django.http import HttpResponse
from rest_framework import viewsets, permissions, status
from rest_framework.views import APIView
from rest_framework.decorators import action
from rest_framework.response import Response

from .models import (
    EMIPlanTemplate,
    CustomerEMIContract,
    EMIInstallment,
    InstallmentStatus,
    EMIContractStatus,
    PaymentMode
)
from .serializers import (
    EMIPlanTemplateSerializer,
    CustomerEMIContractSerializer,
    EMIInstallmentSerializer,
    RecordPaymentSerializer,
    VerifyOnlinePaymentSerializer,
    OverdueCustomerItemSerializer,
    PaymentItemSerializer,
    PaymentReceiptSerializer
)
from .services.cashfree_service import CashfreeService

from accounts.models import is_company_user, AuditLog
from accounts.views import get_client_ip

logger = logging.getLogger(__name__)


class IsSuperAdminOrReadOnly(permissions.BasePermission):
    """
    Super Admin or Staff Operations can perform any action.
    Other authenticated users have read-only access.
    """
    def has_permission(self, request, view):
        if not request.user.is_authenticated:
            return False
        if request.method in permissions.SAFE_METHODS:
            return True
        return request.user.role in ['SUPER_ADMIN', 'STAFF_OPERATIONS']


class EMIPlanTemplateViewSet(viewsets.ModelViewSet):
    """
    CRUD for Master EMI Plans (Screen A-19).
    Only Super Admin or Staff Operations can create, edit, deactivate plans.
    Retailers/Distributors can view active plans.
    """
    permission_classes = [IsSuperAdminOrReadOnly]
    serializer_class = EMIPlanTemplateSerializer

    def get_queryset(self):
        user = self.request.user
        if is_company_user(user):
            return EMIPlanTemplate.objects.all()
        # Non-superadmins only see active plans
        return EMIPlanTemplate.objects.filter(is_active=True)

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)

    def perform_update(self, serializer):
        instance = serializer.save()
        from accounts.models import AuditLog
        from accounts.views import get_client_ip
        AuditLog.objects.create(
            user=self.request.user,
            action="UPDATED_EMI_PLAN",
            ip_address=get_client_ip(self.request),
            details={"plan_id": instance.id, "plan_name": instance.name}
        )

    @action(detail=True, methods=['post'], url_path='toggle-status')
    def toggle_status(self, request, pk=None):
        """Toggle a plan between active and inactive"""
        if request.user.role not in ['SUPER_ADMIN', 'STAFF_OPERATIONS']:
            return Response(
                {"detail": "Only Super Admin or Operations Staff can activate or deactivate EMI plans."},
                status=status.HTTP_403_FORBIDDEN
            )
        plan = self.get_object()
        plan.is_active = not plan.is_active
        plan.save()
        return Response({
            "message": f"Plan '{plan.name}' is now {'active' if plan.is_active else 'inactive'}.",
            "is_active": plan.is_active
        })


class CustomerEMIContractViewSet(viewsets.ModelViewSet):
    """
    Manages EMI contracts (Screen A-20 Set up EMI).
    """
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = CustomerEMIContractSerializer

    ordering = ['-created_at']

    def get_queryset(self):
        user = self.request.user
        if is_company_user(user):
            qs = CustomerEMIContract.objects.all()
        elif user.role == 'RETAILER':
            qs = CustomerEMIContract.objects.filter(retailer=user)
        elif user.role == 'CUSTOMER':
            qs = CustomerEMIContract.objects.filter(customer=user)
        else:
            subordinates = user.get_all_subordinates()
            retailer_ids = [u.id for u in subordinates if u.role == 'RETAILER']
            qs = CustomerEMIContract.objects.filter(retailer_id__in=retailer_ids)

        # Optimize N+1 queries by selecting ForeignKey records and prefetching installments
        qs = qs.select_related(
            'customer', 'retailer', 'plan_template', 'lock_device'
        ).prefetch_related('installments')

        # Filters from query params (Item 4 from audit doc)
        customer_param = self.request.query_params.get('customer')
        if customer_param:
            if customer_param.isdigit():
                qs = qs.filter(customer_id=customer_param)
            else:
                qs = qs.filter(
                    models.Q(customer__username__icontains=customer_param) |
                    models.Q(customer__first_name__icontains=customer_param) |
                    models.Q(customer__mobile_number__icontains=customer_param)
                )

        retailer_param = self.request.query_params.get('retailer')
        if retailer_param:
            if retailer_param.isdigit():
                qs = qs.filter(retailer_id=retailer_param)
            else:
                qs = qs.filter(
                    models.Q(retailer__username__icontains=retailer_param) |
                    models.Q(retailer__business_name__icontains=retailer_param)
                )

        status_param = self.request.query_params.get('status')
        if status_param:
            qs = qs.filter(status=status_param.upper())

        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(
                models.Q(device_imei__icontains=search) |
                models.Q(device_name__icontains=search) |
                models.Q(customer__username__icontains=search) |
                models.Q(customer__first_name__icontains=search) |
                models.Q(customer__mobile_number__icontains=search) |
                models.Q(retailer__business_name__icontains=search)
            )

        ordering_param = self.request.query_params.get('ordering')
        if ordering_param:
            clean_field = ordering_param.lstrip('-')
            valid_fields = {f.name for f in CustomerEMIContract._meta.get_fields()}
            if clean_field in valid_fields:
                qs = qs.order_by(ordering_param)
            else:
                qs = qs.order_by('-created_at', '-id')
        else:
            qs = qs.order_by('-created_at', '-id')

        return qs

    def perform_create(self, serializer):
        # Default retailer to logged in user if user is Retailer
        if self.request.user.role == 'RETAILER':
            contract = serializer.save(retailer=self.request.user)
        else:
            # If Super Admin, let them pass or default to self
            retailer = serializer.validated_data.get('retailer', self.request.user)
            contract = serializer.save(retailer=retailer)
        from devices.models import Device
        dev = Device.objects.filter(emi_contract=contract).first() or Device.objects.filter(imei=contract.device_imei).first()
        if dev:
            try:
                from devices.services.realtime_sync import publish_device_sync_event
                publish_device_sync_event(dev, event_type="EMI_SCHEDULE_CREATED", extra={"emi_schedule_exists": True, "contract_id": contract.id})
            except Exception:
                pass

    def perform_destroy(self, instance):
        from devices.models import Device
        affected_devices = list(Device.objects.filter(models.Q(emi_contract=instance) | models.Q(imei=instance.device_imei)))
        Device.objects.filter(emi_contract=instance).update(emi_contract=None)
        instance.delete()
        for dev in affected_devices:
            try:
                from devices.services.realtime_sync import publish_device_sync_event
                publish_device_sync_event(dev, event_type="EMI_SCHEDULE_DELETED", extra={"emi_schedule_exists": False})
            except Exception:
                pass

    @action(detail=False, methods=['get'], url_path='customer-schedule')
    def customer_schedule(self, request):
        """
        Conditional EMI Schedule Endpoint (Item 7):
        GET /api/emi-contracts/customer-schedule/?imei=...
        Returns emi_schedule_exists=False and emi_schedule=None if retailer has not created an EMI schedule.
        """
        from devices.models import Device
        imei = (request.query_params.get('imei') or '').strip()
        customer_id = request.query_params.get('customer_id')

        device = None
        if imei:
            device = Device.objects.filter(imei=imei).select_related('emi_contract').first()
        elif customer_id:
            device = Device.objects.filter(customer_id=customer_id).select_related('emi_contract').first()
        elif request.user.role == 'CUSTOMER':
            device = Device.objects.filter(customer=request.user).select_related('emi_contract').first()

        contract = device.emi_contract if (device and device.emi_contract) else None
        if not contract and (customer_id or request.user.role == 'CUSTOMER'):
            cid = customer_id or request.user.id
            contract = CustomerEMIContract.objects.filter(customer_id=cid).first()

        if not contract:
            return Response({
                "emi_schedule_exists": False,
                "hide_emi_section": True,
                "emi_schedule": None,
            })

        installments = list(contract.installments.all().order_by('installment_number'))
        today = timezone.localdate()
        for inst in installments:
            if inst.status in [InstallmentStatus.UPCOMING, InstallmentStatus.DUE] and today > inst.due_date:
                inst.status = InstallmentStatus.OVERDUE
                inst.save(update_fields=['status'])

        next_inst = next((i for i in installments if i.status != InstallmentStatus.PAID), None)
        return Response({
            "emi_schedule_exists": True,
            "hide_emi_section": False,
            "emi_schedule": {
                "contract_id": contract.id,
                "status": contract.status,
                "total_loan_amount": str(contract.total_amount),
                "financed_amount": str(contract.financed_amount),
                "emi_amount": str(contract.monthly_emi_amount),
                "total_emis": len(installments) or contract.tenure_months,
                "paid_emis": sum(1 for i in installments if i.status == InstallmentStatus.PAID),
                "pending_emis": sum(1 for i in installments if i.status != InstallmentStatus.PAID),
                "next_emi_due_date": next_inst.due_date.isoformat() if next_inst else None,
                "payment_history": EMIInstallmentSerializer(installments, many=True).data,
            },
        })

    @action(detail=True, methods=['get'])
    def schedule(self, request, pk=None):
        """
        Returns full EMI Schedule for Screen A-21:
        Summary Header (Total, Paid, Remaining, Installments count) + Installment rows.
        """
        contract = self.get_object()
        installments = contract.installments.all().order_by('installment_number')
        
        # Check and update overdue status dynamically
        today = timezone.localdate()
        for inst in installments:
            if inst.status in [InstallmentStatus.UPCOMING, InstallmentStatus.DUE]:
                if today > inst.due_date:
                    inst.status = InstallmentStatus.OVERDUE
                    inst.save(update_fields=['status'])

        serializer = EMIInstallmentSerializer(installments, many=True)
        return Response({
            "contract_id": contract.id,
            "customer_name": f"{contract.customer.first_name} {contract.customer.last_name}".strip() or contract.customer.username,
            "device_name": contract.device_name,
            "device_imei": contract.device_imei,
            "contract_status": contract.status,
            "summary": {
                "total_amount": contract.total_amount,
                "financed_amount": contract.financed_amount,
                "total_paid": contract.total_paid,
                "total_remaining": contract.total_remaining,
                "paid_installments_count": contract.paid_installments_count,
                "remaining_installments_count": contract.remaining_installments_count,
            },
            "installments": serializer.data
        })

    @action(detail=True, methods=['post'])
    def lock(self, request, pk=None):
        """
        Manual device lock button.
        Accessible by all authorized users except Customers.
        """
        if request.user.role == 'CUSTOMER':
            return Response(
                {"detail": "Customers do not have permission to lock devices."},
                status=status.HTTP_403_FORBIDDEN
            )
        if request.user.role == 'STAFF_VIEWER':
            return Response(
                {"detail": "Viewer staff accounts have read-only access."},
                status=status.HTTP_403_FORBIDDEN
            )

        contract = self.get_object()
        contract.status = EMIContractStatus.LOCKED
        contract.save(update_fields=['status'])

        reason = request.data.get('reason', '').strip()

        from devices.models import Device, DeviceLockStatus, DeviceCommand, CommandType, CommandStatus, LockProvider
        from devices.services.rocketpay_service import RocketPayService
        from accounts.views import send_system_notification
        from accounts.models import NotificationType, AuditLog
        from accounts.views import get_client_ip

        device = contract.target_lock_device or Device.objects.filter(emi_contract=contract).first() or Device.objects.filter(imei=contract.device_imei).first()
        if device:
            device.status = DeviceLockStatus.LOCKED
            device.save(update_fields=['status'])
            DeviceCommand.objects.create(
                device=device,
                command_type=CommandType.LOCK,
                status=CommandStatus.PENDING,
                issued_by=request.user,
                parameters={"reason": reason or "Manual lock from EMI contract"}
            )
            if device.lock_provider == LockProvider.ROCKETPAY:
                RocketPayService.lock_device(
                    device=device,
                    reason=reason or "Manual lock from EMI contract",
                    user=request.user
                )
            elif device.lock_provider == LockProvider.PARTNER_MDM:
                from devices.services.partner_mdm_service import PartnerMDMService
                PartnerMDMService.lock_device(
                    device=device,
                    reason=reason or "Manual lock from EMI contract",
                    user=request.user
                )
            elif device.lock_provider == LockProvider.APPLE_MDM or getattr(device, 'os_type', None) == 'IOS':
                from devices.services.apple_mdm import AppleMDMService
                phone = getattr(device.retailer, 'mobile_number', '') if device.retailer else ''
                AppleMDMService.take_action(
                    device_reg_num=device.provider_device_id or device.serial_number or device.imei,
                    action="LOCK",
                    message=reason or device.lock_message or "Payment overdue. Please contact admin.",
                    phone_number=phone,
                    foot_note="Prime Locker Protection"
                )

            send_system_notification(
                recipient=contract.retailer,
                title="Device Locked",
                message=f"Device {device.imei} ({contract.customer.username}) was locked.",
                notification_type=NotificationType.DEVICE_LOCK,
                reference_id=device.id,
                sender=request.user
            )
            send_system_notification(
                recipient=contract.customer,
                title="Device Locked",
                message=f"Your device ({contract.device_imei}) has been locked.",
                notification_type=NotificationType.DEVICE_LOCK,
                reference_id=device.id,
                sender=request.user
            )

        AuditLog.objects.create(
            user=request.user,
            action="MANUAL_LOCK_DEVICE",
            ip_address=get_client_ip(request),
            details={
                "contract_id": contract.id,
                "device_imei": contract.device_imei,
                "locked_by": request.user.username,
                "role": request.user.role,
                "reason": reason
            }
        )

        return Response({
            "message": f"Device {contract.device_imei} has been locked manually by {request.user.role}.",
            "device_imei": contract.device_imei,
            "status": contract.status
        })

    @action(detail=True, methods=['post'])
    def unlock(self, request, pk=None):
        """
        Manual device unlock button.
        Accessible by all users EXCEPT Customers.
        """
        if request.user.role == 'CUSTOMER':
            return Response(
                {"detail": "Customers do not have permission to unlock devices."},
                status=status.HTTP_403_FORBIDDEN
            )
        if request.user.role == 'STAFF_VIEWER':
            return Response(
                {"detail": "Viewer staff accounts have read-only access."},
                status=status.HTTP_403_FORBIDDEN
            )

        contract = self.get_object()
        contract.status = EMIContractStatus.ACTIVE
        contract.save(update_fields=['status'])

        reason = request.data.get('reason', '').strip()

        from devices.models import Device, DeviceLockStatus, DeviceCommand, CommandType, CommandStatus, LockProvider
        from devices.services.rocketpay_service import RocketPayService
        from accounts.views import send_system_notification
        from accounts.models import NotificationType, AuditLog
        from accounts.views import get_client_ip

        device = contract.target_lock_device or Device.objects.filter(emi_contract=contract).first() or Device.objects.filter(imei=contract.device_imei).first()
        if device:
            device.status = DeviceLockStatus.ACTIVE
            device.save(update_fields=['status'])
            DeviceCommand.objects.create(
                device=device,
                command_type=CommandType.UNLOCK,
                status=CommandStatus.PENDING,
                issued_by=request.user,
                parameters={"reason": reason or "Manual unlock from EMI contract"}
            )
            if device.lock_provider == LockProvider.ROCKETPAY:
                RocketPayService.unlock_device(
                    device=device,
                    reason=reason or "Manual unlock from EMI contract",
                    user=request.user
                )
            elif device.lock_provider == LockProvider.PARTNER_MDM:
                from devices.services.partner_mdm_service import PartnerMDMService
                PartnerMDMService.unlock_device(
                    device=device,
                    reason=reason or "Manual unlock from EMI contract",
                    user=request.user
                )
            elif device.lock_provider == LockProvider.APPLE_MDM or getattr(device, 'os_type', None) == 'IOS':
                from devices.services.apple_mdm import AppleMDMService
                AppleMDMService.take_action(
                    device_reg_num=device.provider_device_id or device.serial_number or device.imei,
                    action="UNLOCK"
                )

            send_system_notification(
                recipient=contract.retailer,
                title="Device Unlocked",
                message=f"Device {device.imei} was unlocked.",
                notification_type=NotificationType.DEVICE_UNLOCK,
                reference_id=device.id,
                sender=request.user
            )
            send_system_notification(
                recipient=contract.customer,
                title="Device Unlocked",
                message=f"Your device ({contract.device_imei}) has been unlocked.",
                notification_type=NotificationType.DEVICE_UNLOCK,
                reference_id=device.id,
                sender=request.user
            )

        AuditLog.objects.create(
            user=request.user,
            action="MANUAL_UNLOCK_DEVICE",
            ip_address=get_client_ip(request),
            details={
                "contract_id": contract.id,
                "device_imei": contract.device_imei,
                "unlocked_by": request.user.username,
                "role": request.user.role,
                "reason": reason
            }
        )

        return Response({
            "message": f"Device {contract.device_imei} has been unlocked manually by {request.user.role}.",
            "device_imei": contract.device_imei,
            "status": contract.status
        })

    @action(detail=False, methods=['get'], url_path='mandate-options')
    def mandate_options(self, request):
        """
        Returns supported Autopay / e-Mandate options (UPI AutoPay and eNACH Bank Mandate)
        for customer EMI loan setup.
        """
        options = [
            {
                "code": "UPI",
                "name": "UPI AutoPay",
                "badge": "Recommended",
                "is_default": True,
                "description": "Instant recurring deduction via Google Pay, PhonePe, Paytm, or BHIM.",
                "max_limit": 15000.00,
                "approval_method": "Enter UPI PIN once (₹1 refundable authentication)",
                "turnaround_time": "Instant (10-15 seconds)",
                "supported_apps": ["Google Pay", "PhonePe", "Paytm", "BHIM", "CRED"]
            },
            {
                "code": "ENACH",
                "name": "eNACH Bank Mandate",
                "badge": "NetBanking / Debit Card",
                "is_default": False,
                "description": "Standing instruction directly from bank account via NetBanking or Debit Card.",
                "max_limit": 100000.00,
                "approval_method": "Authenticate via NetBanking login or Debit Card + OTP",
                "turnaround_time": "Instant to 2 hours",
                "supported_banks": ["SBI", "HDFC", "ICICI", "Axis", "Kotak", "Punjab National Bank", "Bank of Baroda", "All Major Indian Banks"]
            }
        ]
        return Response({
            "success": True,
            "supported_modes": options,
            "default_mode": "UPI",
            "instructions": "Pass 'auth_mode': 'UPI' or 'auth_mode': 'ENACH' in POST /api/emi/contracts/{id}/create-mandate/ to initiate recurring mandate."
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='create-mandate')
    def create_mandate(self, request, pk=None):
        """
        Create Cashfree UPI Auto-Pay or eNACH Bank Mandate for automatic monthly EMI deduction.
        Accessible by Customer of this contract, Retailer, or Admin.
        Accepts:
          - auth_mode: 'UPI' (default) or 'ENACH'
          - return_url: optional callback URL
        """
        contract = self.get_object()
        if request.user.role == 'CUSTOMER' and contract.customer != request.user:
            return Response({"detail": "You do not have permission to setup mandate for this contract."}, status=status.HTTP_403_FORBIDDEN)
        
        auth_mode = str(request.data.get('auth_mode') or 'UPI').upper().strip()
        if auth_mode not in ['UPI', 'ENACH', 'CARD']:
            return Response(
                {"detail": f"Invalid auth_mode '{auth_mode}'. Allowed choices are 'UPI', 'ENACH', or 'CARD'."},
                status=status.HTTP_400_BAD_REQUEST
            )

        return_url = request.data.get('return_url')
        res = CashfreeService.create_upi_mandate(contract, auth_mode=auth_mode, return_url=return_url)
        if not res.get('success'):
            return Response(res, status=status.HTTP_400_BAD_REQUEST)

        auth_url = res.get('mandate_auth_url')
        if auth_url and auth_url.startswith('/'):
            auth_url = request.build_absolute_uri(auth_url)
            if 'auth_mode=' not in auth_url:
                delim = '&' if '?' in auth_url else '?'
                auth_url = f"{auth_url}{delim}auth_mode={auth_mode}"
            res['mandate_auth_url'] = auth_url

        if not auth_url and res.get('mandate_id'):
            auth_url = request.build_absolute_uri(f"/api/emi/mandate/checkout/{res['mandate_id']}/?auth_mode={auth_mode}")
            res['mandate_auth_url'] = auth_url

        from .models import add_months
        now = timezone.now()
        contract.mandate_id = res['mandate_id']
        contract.mandate_status = res['mandate_status']
        contract.mandate_auth_url = auth_url
        contract.mandate_created_at = contract.mandate_created_at or now
        contract.mandate_start_date = contract.mandate_start_date or contract.first_emi_date or timezone.localdate()
        contract.mandate_end_date = contract.mandate_end_date or add_months(contract.mandate_start_date, contract.tenure_months)
        contract.max_mandate_amount = Decimal(str(res.get('max_amount') or contract.monthly_emi_amount))
        contract.mandate_frequency = res.get('frequency', 'MONTHLY')
        if request.data.get('upi_id'):
            contract.mandate_upi_id = str(request.data.get('upi_id')).strip()
        if request.data.get('bank_details'):
            contract.mandate_bank_details = str(request.data.get('bank_details')).strip()
        if res.get('mandate_umrn') and res['mandate_status'] == 'ACTIVE':
            contract.mandate_umrn = res.get('mandate_umrn')
            contract.mandate_approved_at = now
        contract.save(update_fields=[
            'mandate_id', 'mandate_status', 'mandate_auth_url', 'mandate_umrn',
            'mandate_created_at', 'mandate_start_date', 'mandate_end_date',
            'max_mandate_amount', 'mandate_frequency', 'mandate_upi_id',
            'mandate_bank_details', 'mandate_approved_at',
        ])

        AuditLog.objects.create(
            user=request.user,
            action=f"CREATE_{auth_mode}_MANDATE",
            ip_address=get_client_ip(request),
            details={"contract_id": contract.id, "mandate_id": res['mandate_id'], "auth_mode": auth_mode}
        )
        return Response(res, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['get', 'post'], url_path='mandate-status')
    def mandate_status(self, request, pk=None):
        """
        Point 10: Query or verify status of Cashfree UPI mandate for this contract.
        """
        contract = self.get_object()
        if not contract.mandate_id:
            return Response({"detail": "No mandate has been created for this contract yet."}, status=status.HTTP_404_NOT_FOUND)
        res = CashfreeService.get_mandate_status(contract.mandate_id)
        if res.get('status') == 'ACTIVE':
            contract.mandate_status = 'ACTIVE'
            if res.get('umrn'):
                contract.mandate_umrn = res['umrn']
            contract.save(update_fields=['mandate_status', 'mandate_umrn'])

        # Ensure contract has valid absolute mandate_auth_url for mobile app
        if not contract.mandate_auth_url or contract.mandate_auth_url.startswith('/'):
            sub_sess = res.get('subscription_session_id') or (res.get('data') or {}).get('subscription_session_id')
            qs = f"?session_id={sub_sess}" if sub_sess else ""
            checkout_path = f"/api/emi/mandate/checkout/{contract.mandate_id}/{qs}"
            contract.mandate_auth_url = request.build_absolute_uri(checkout_path)
            contract.save(update_fields=['mandate_auth_url'])

        return Response({
            "contract_id": contract.id,
            "mandate_id": contract.mandate_id,
            "mandate_status": contract.mandate_status,
            "mandate_umrn": contract.mandate_umrn,
            "mandate_auth_url": contract.mandate_auth_url,
            "details": res
        })

    @action(detail=True, methods=['post'], url_path='trigger-autopay')
    def trigger_autopay(self, request, pk=None):
        """
        Triggers a Cashfree UPI AutoPay / eNACH charge (POST /pg/subscriptions/pay)
        for an installment of this contract against its ACTIVE mandate.
        """
        if request.user.role == 'CUSTOMER' or request.user.role == 'STAFF_VIEWER':
            return Response({"detail": "Only Admin or authorized Retailer can trigger AutoPay debits."}, status=status.HTTP_403_FORBIDDEN)

        contract = self.get_object()
        installment_id = request.data.get('installment_id')
        if installment_id:
            installment = get_object_or_404(EMIInstallment, pk=installment_id, contract=contract)
        else:
            installment = contract.installments.exclude(status=InstallmentStatus.PAID).order_by('installment_number').first()
            if not installment:
                return Response({"detail": "All installments for this contract are already paid."}, status=status.HTTP_400_BAD_REQUEST)

        res = CashfreeService.raise_mandate_debit(
            contract=contract,
            installment=installment,
            amount=request.data.get('amount'),
            remarks=request.data.get('remarks'),
            schedule_date=request.data.get('schedule_date'),
            user=request.user,
        )
        if not res.get('success'):
            err_code = res.get('status_code') or 400
            http_status = status.HTTP_502_BAD_GATEWAY if err_code >= 500 else status.HTTP_400_BAD_REQUEST
            return Response({"detail": res.get('error'), "details": res.get('details')}, status=http_status)

        debit = res['debit']
        return Response({
            "message": res.get('message'),
            "contract_id": contract.id,
            "installment_id": installment.id,
            "installment_number": installment.installment_number,
            "debit_id": debit.id,
            "transaction_ref": debit.transaction_ref,
            "payment_id": debit.cf_order_id,
            "cf_payment_id": debit.cf_payment_id,
            "amount": float(debit.amount),
            "payment_status": res.get('payment_status') or debit.status,
            "simulation": bool(res.get('simulation')),
        }, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='swap-lock-device')
    def swap_lock_device(self, request, pk=None):
        """
        TV EMI Collateral Management (Item 13):
        Swaps the customer collateral phone securing this contract.
        Refuses iPhones as collateral.
        Allows one phone to secure multiple contracts.
        """
        if request.user.role == 'CUSTOMER':
            return Response({"detail": "Customers cannot swap collateral devices."}, status=status.HTTP_403_FORBIDDEN)
        if request.user.role == 'STAFF_VIEWER':
            return Response({"detail": "Viewer staff have read-only access."}, status=status.HTTP_403_FORBIDDEN)

        contract = self.get_object()
        new_imei = request.data.get('imei') or request.data.get('device_imei')
        new_device_id = request.data.get('device_id') or request.data.get('new_device_id')

        from devices.models import Device, OSType
        target_device = None
        if new_device_id:
            target_device = Device.objects.filter(id=new_device_id).first()
        elif new_imei:
            target_device = Device.objects.filter(imei=new_imei).first()

        if not target_device:
            return Response(
                {"error": "Target collateral device not found. Please provide a valid device_id or imei."},
                status=status.HTTP_404_NOT_FOUND
            )

        # Refuse iPhones as collateral
        if target_device.os_type == OSType.IOS or (target_device.brand and 'apple' in target_device.brand.lower()):
            return Response(
                {"error": "iPhones cannot be used as collateral for TV/Appliance EMI contracts. Only Android devices are supported."},
                status=status.HTTP_400_BAD_REQUEST
            )

        contract.lock_device = target_device
        contract.save(update_fields=['lock_device'])

        from accounts.models import AuditLog
        from accounts.views import get_client_ip
        AuditLog.objects.create(
            user=request.user,
            action="SWAPPED_COLLATERAL_DEVICE",
            ip_address=get_client_ip(request),
            details={
                "contract_id": contract.id,
                "new_lock_device_id": target_device.id,
                "new_lock_device_imei": target_device.imei
            }
        )

        return Response({
            "success": True,
            "message": f"Collateral device swapped to {target_device.brand} {target_device.model} ({target_device.imei}).",
            "contract_id": contract.id,
            "lock_device_id": target_device.id,
            "lock_device_imei": target_device.imei,
            "product_type": contract.product_type
        })

    @action(detail=True, methods=['get'], url_path='agreement')
    def agreement(self, request, pk=None):
        """
        Auto-generates the dynamic EMI Financing & Device Collateral Agreement.
        Populates retailer name, store details, customer name, date, financed item,
        IMEI, and customer's digital signature.
        Supports HTML view (browser/webview/print) or JSON format (?format=json).
        """
        contract = self.get_object()

        # Permission check: Retailer, Customer of this contract, or Staff/Admin
        if request.user.role == 'CUSTOMER' and contract.customer != request.user:
            return Response({"detail": "You do not have permission to view this agreement."}, status=status.HTTP_403_FORBIDDEN)
        if request.user.role == 'RETAILER' and contract.retailer != request.user:
            if not getattr(request.user, 'is_staff', False) and not getattr(request.user, 'is_superuser', False):
                return Response({"detail": "You do not have permission to view this agreement."}, status=status.HTTP_403_FORBIDDEN)

        customer = contract.customer
        retailer = contract.retailer

        customer_name = f"{customer.first_name} {customer.last_name}".strip() or customer.username
        retailer_name = f"{retailer.first_name} {retailer.last_name}".strip() or retailer.username

        # Resolve signature URL
        customer_signature_url = None
        if customer.customer_signature:
            try:
                sig_url = customer.customer_signature.url
                customer_signature_url = request.build_absolute_uri(sig_url) if sig_url.startswith('/') else sig_url
            except Exception:
                customer_signature_url = None

        agreement_date = contract.created_at.strftime('%d %b %Y') if contract.created_at else timezone.now().strftime('%d %b %Y')

        # PDF binary download support if requested via ?download=pdf
        if request.query_params.get('download') == 'pdf':
            from emi.services.agreement_service import generate_contract_pdf
            pdf_bytes = generate_contract_pdf(
                contract=contract,
                customer=customer,
                retailer=retailer,
                customer_name=customer_name,
                retailer_name=retailer_name,
                agreement_date=agreement_date
            )
            response = HttpResponse(pdf_bytes, content_type='application/pdf')
            filename = f"EMI_Agreement_PLP_AGR_{contract.id:05d}.pdf"
            response['Content-Disposition'] = f'inline; filename="{filename}"'
            return response

        # JSON response support if explicitly requested via ?format=json
        if request.query_params.get('format') == 'json':
            return Response({
                "agreement_number": f"PLP-AGR-{contract.id:05d}",
                "agreement_date": agreement_date,
                "contract_id": contract.id,
                "status": contract.status,
                "retailer": {
                    "id": retailer.id,
                    "name": retailer_name,
                    "business_name": retailer.business_name or retailer_name,
                    "mobile_number": retailer.mobile_number,
                    "store_phone": retailer.store_phone or retailer.mobile_number,
                    "gst_number": retailer.gst_number,
                    "address": retailer.address or retailer.city or ""
                },
                "customer": {
                    "id": customer.id,
                    "name": customer_name,
                    "mobile_number": customer.mobile_number,
                    "customer_code": customer.customer_code,
                    "id_type": customer.id_type,
                    "id_number": customer.id_number,
                    "address": customer.address or customer.city or "",
                    "signature_url": customer_signature_url,
                    "signed_flag": customer.signed_emi_agreement_flag
                },
                "financed_product": {
                    "product_type": contract.product_type,
                    "product_brand": contract.product_brand or contract.device_brand,
                    "product_model": contract.product_model or contract.device_model,
                    "product_serial_number": contract.product_serial_number,
                    "product_price": str(contract.total_amount)
                },
                "collateral_device": {
                    "device_brand": contract.device_brand,
                    "device_model": contract.device_model,
                    "device_imei": contract.device_imei,
                    "device_state": contract.device_state
                },
                "financial_terms": {
                    "total_amount": str(contract.total_amount),
                    "down_payment": str(contract.down_payment),
                    "processing_fee": str(contract.processing_fee),
                    "financed_amount": str(contract.financed_amount),
                    "tenure_months": contract.tenure_months,
                    "monthly_emi_amount": str(contract.monthly_emi_amount),
                    "first_emi_date": str(contract.first_emi_date),
                    "grace_period_days": contract.grace_period_days,
                    "mandate_id": contract.mandate_id,
                    "mandate_status": contract.mandate_status
                }
            })

        context = {
            'contract': contract,
            'customer': customer,
            'retailer': retailer,
            'customer_name': customer_name,
            'retailer_name': retailer_name,
            'customer_signature_url': customer_signature_url,
            'agreement_date': agreement_date,
        }
        return render(request, 'emi/customer_agreement.html', context)

    @action(detail=True, methods=['get'], url_path='agreement-pdf')
    def agreement_pdf(self, request, pk=None):
        """
        Direct PDF download endpoint for the EMI financing agreement.
        Accessible via GET /api/emi-contracts/{id}/agreement-pdf/
        """
        contract = self.get_object()

        # Permission check: Retailer, Customer of this contract, or Staff/Admin
        if request.user.role == 'CUSTOMER' and contract.customer != request.user:
            return Response({"detail": "You do not have permission to view this agreement."}, status=status.HTTP_403_FORBIDDEN)
        if request.user.role == 'RETAILER' and contract.retailer != request.user:
            if not getattr(request.user, 'is_staff', False) and not getattr(request.user, 'is_superuser', False):
                return Response({"detail": "You do not have permission to view this agreement."}, status=status.HTTP_403_FORBIDDEN)

        customer = contract.customer
        retailer = contract.retailer
        customer_name = f"{customer.first_name} {customer.last_name}".strip() or customer.username
        retailer_name = f"{retailer.first_name} {retailer.last_name}".strip() or retailer.username
        agreement_date = contract.created_at.strftime('%d %b %Y') if contract.created_at else timezone.now().strftime('%d %b %Y')

        from emi.services.agreement_service import generate_contract_pdf
        pdf_bytes = generate_contract_pdf(
            contract=contract,
            customer=customer,
            retailer=retailer,
            customer_name=customer_name,
            retailer_name=retailer_name,
            agreement_date=agreement_date
        )
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        filename = f"EMI_Agreement_PLP_AGR_{contract.id:05d}.pdf"
        response['Content-Disposition'] = f'inline; filename="{filename}"'
        return response



class EMIInstallmentViewSet(viewsets.GenericViewSet):
    """
    Handles payment recording on individual installments (Screen A-21 Record Payment).
    """
    permission_classes = [permissions.IsAuthenticated]
    queryset = EMIInstallment.objects.all().select_related('contract__customer', 'contract__retailer', 'collected_by')
    serializer_class = EMIInstallmentSerializer

    @action(detail=True, methods=['post'], url_path='record-payment')
    def record_payment(self, request, pk=None):
        installment = self.get_object()
        contract = installment.contract

        # Permission check: Retailer of this contract, Super Admin, or Staff Operations / Collections
        allowed_roles = ['SUPER_ADMIN', 'RETAILER', 'STAFF_OPERATIONS', 'STAFF_COLLECTIONS']
        if request.user.role not in allowed_roles:
            return Response({"detail": "You do not have permission to record payments."}, status=status.HTTP_403_FORBIDDEN)

        if installment.status == InstallmentStatus.PAID:
            return Response({"detail": "This installment has already been paid."}, status=status.HTTP_400_BAD_REQUEST)

        serializer = RecordPaymentSerializer(data=request.data)
        if serializer.is_valid():
            amount = serializer.validated_data['amount']
            payment_mode = serializer.validated_data['payment_mode']
            transaction_ref = serializer.validated_data.get('transaction_ref', '')
            collection_date = serializer.validated_data.get('collection_date') or timezone.now()
            notes = serializer.validated_data.get('notes', '')

            with transaction.atomic():
                installment.paid_amount = amount
                installment.status = InstallmentStatus.PAID
                installment.collected_by = request.user
                installment.payment_mode = payment_mode
                installment.collection_date = collection_date
                installment.transaction_ref = transaction_ref
                installment.notes = notes
                installment.save()

                # 98% / 2% Revenue Split (Scenario B: Offline Cash Payment)
                from .services.wallet_service import WalletService
                WalletService.process_offline_emi_split(
                    installment=installment,
                    gross_amount=amount,
                    user=request.user
                )

                from devices.models import Device, DeviceLockStatus, DeviceCommand, CommandType, CommandStatus, LockProvider
                from devices.services.rocketpay_service import RocketPayService
                from accounts.views import send_system_notification
                from accounts.models import NotificationType

                # Sync payment to Apple MDM if applicable
                apple_dev = contract.target_lock_device or Device.objects.filter(emi_contract=contract).first() or Device.objects.filter(imei=contract.device_imei).first()
                if apple_dev and (apple_dev.lock_provider == LockProvider.APPLE_MDM or getattr(apple_dev, 'os_type', None) == 'IOS'):
                    apple_reg = apple_dev.provider_device_id or apple_dev.serial_number or apple_dev.imei
                    if apple_reg:
                        try:
                            from devices.services.apple_mdm import AppleMDMService
                            AppleMDMService.pay_emi(
                                device_reg_num=apple_reg,
                                amount=float(installment.paid_amount or installment.amount),
                                payment_mode=str(installment.payment_mode or 'CASH'),
                                transaction_reference=str(installment.transaction_ref or ''),
                                remarks=f"Installment #{installment.installment_number} payment recorded in Prime Locker"
                            )
                        except Exception:
                            pass

                # Check if all installments are now paid
                unpaid_count = contract.installments.exclude(status=InstallmentStatus.PAID).count()
                overdue_count = contract.installments.filter(status=InstallmentStatus.OVERDUE).count()

                if unpaid_count == 0:
                    contract.status = EMIContractStatus.COMPLETED
                    contract.save(update_fields=['status'])

                    # RP10: If all contracts secured by this lock_device are COMPLETED, unregister RocketPay key (RBI requirement)
                    target_dev = contract.target_lock_device or Device.objects.filter(emi_contract=contract).first() or Device.objects.filter(imei=contract.device_imei).first()
                    if target_dev and (target_dev.lock_provider in [LockProvider.ROCKETPAY, LockProvider.PARTNER_MDM, LockProvider.APPLE_MDM] or getattr(target_dev, 'os_type', None) == 'IOS'):
                        other_active = CustomerEMIContract.objects.filter(
                            models.Q(lock_device=target_dev) | models.Q(device_imei=target_dev.imei)
                        ).exclude(id=contract.id).exclude(status=EMIContractStatus.COMPLETED).exists()
                        if not other_active:
                            target_dev_id = target_dev.id
                            def _trigger_on_commit_unregister():
                                from devices.models import Device, LockProvider
                                from devices.services.rocketpay_service import RocketPayService
                                from devices.services.partner_mdm_service import PartnerMDMService
                                d = Device.objects.filter(id=target_dev_id).first()
                                if d and d.provider_device_id:
                                    if d.lock_provider == LockProvider.ROCKETPAY:
                                        RocketPayService.unregister_key(d)
                                    elif d.lock_provider == LockProvider.PARTNER_MDM:
                                        PartnerMDMService.remove_device(d)
                                    elif d.lock_provider == LockProvider.APPLE_MDM or getattr(d, 'os_type', None) == 'IOS':
                                        from devices.services.apple_mdm import AppleMDMService
                                        AppleMDMService.uninstall_device(d.provider_device_id or d.serial_number or d.imei)
                            transaction.on_commit(_trigger_on_commit_unregister)
                elif overdue_count == 0 and contract.status == EMIContractStatus.LOCKED:
                    contract.status = EMIContractStatus.ACTIVE
                    contract.save(update_fields=['status'])

                # Bug B1 & Section B & Item 6: When no overdue installments remain, restore device to ACTIVE
                # and trigger RocketPay unlock via transaction.on_commit (prevents 10s timeout from holding payment transaction)
                if overdue_count == 0:
                    device = contract.target_lock_device or Device.objects.filter(emi_contract=contract).first() or Device.objects.filter(imei=contract.device_imei).first()
                    if device and device.status == DeviceLockStatus.LOCKED:
                        device.status = DeviceLockStatus.ACTIVE
                        device.save(update_fields=['status'])

                        DeviceCommand.objects.create(
                            device=device,
                            command_type=CommandType.UNLOCK,
                            status=CommandStatus.PENDING,
                            issued_by=request.user,
                            parameters={"reason": "EMI payment received - auto unlock"}
                        )

                        device_id = device.id
                        retailer_id = contract.retailer_id
                        customer_id = contract.customer_id
                        user_id = request.user.id

                        def _trigger_on_commit_unlock():
                            from devices.models import Device, LockProvider
                            from devices.services.rocketpay_service import RocketPayService
                            from accounts.views import send_system_notification
                            from accounts.models import NotificationType, User
                            dev = Device.objects.filter(id=device_id).first()
                            if not dev:
                                return
                            u = User.objects.filter(id=user_id).first()
                            if dev.lock_provider == LockProvider.ROCKETPAY and dev.provider_status != "UNREGISTERED":
                                RocketPayService.unlock_device(
                                    device=dev,
                                    reason="EMI payment received - auto unlock",
                                    user=u
                                )
                            elif dev.lock_provider == LockProvider.PARTNER_MDM and dev.provider_status != "UNREGISTERED":
                                from devices.services.partner_mdm_service import PartnerMDMService
                                PartnerMDMService.unlock_device(
                                    device=dev,
                                    reason="EMI payment received - auto unlock",
                                    user=u
                                )
                            elif dev.lock_provider == LockProvider.APPLE_MDM or getattr(dev, 'os_type', None) == 'IOS':
                                from devices.services.apple_mdm import AppleMDMService
                                AppleMDMService.take_action(
                                    device_reg_num=dev.provider_device_id or dev.serial_number or dev.imei,
                                    action="UNLOCK"
                                )
                            r = User.objects.filter(id=retailer_id).first()
                            c = User.objects.filter(id=customer_id).first()
                            if r:
                                send_system_notification(
                                    recipient=r,
                                    title="Device Auto-Unlocked",
                                    message=f"Device {dev.imei} was auto-unlocked after payment receipt.",
                                    notification_type=NotificationType.DEVICE_UNLOCK,
                                    reference_id=dev.id,
                                    sender=u
                                )
                            if c:
                                send_system_notification(
                                    recipient=c,
                                    title="Device Unlocked",
                                    message=f"Your device ({dev.imei}) has been unlocked. Thank you for your payment!",
                                    notification_type=NotificationType.DEVICE_UNLOCK,
                                    reference_id=dev.id,
                                    sender=u
                                )

                        transaction.on_commit(_trigger_on_commit_unlock)

                from accounts.models import AuditLog
                from accounts.views import get_client_ip
                AuditLog.objects.create(
                    user=request.user,
                    action="RECORDED_OFFLINE_PAYMENT",
                    ip_address=get_client_ip(request),
                    details={
                        "installment_id": installment.id,
                        "contract_id": contract.id,
                        "amount": str(amount),
                        "payment_mode": payment_mode,
                        "transaction_ref": transaction_ref
                    }
                )

                # Trigger WhatsApp confirmation to customer
                try:
                    from accounts.whatsapp import WhatsAppService
                    if contract.customer and contract.customer.mobile_number:
                        WhatsAppService.send_template(
                            phone_number=contract.customer.mobile_number,
                            template_name='payment_receipt_success',
                            parameters={
                                'customer_name': contract.customer.first_name or contract.customer.username,
                                'amount': str(amount),
                                'receipt_number': f"REC-{installment.id:06d}"
                            },
                            recipient_name=contract.customer.first_name
                        )
                except Exception:
                    pass

                # Trigger in-app notification to retailer
                try:
                    from accounts.views import send_system_notification
                    if contract.retailer:
                        send_system_notification(
                            recipient=contract.retailer,
                            title="EMI Payment Recorded",
                            message=f"Payment of ₹{amount} recorded for contract #{contract.id} ({contract.device_imei}).",
                            notification_type="PAYMENT_RECEIVED",
                            reference_id=installment.id
                        )
                except Exception:
                    pass

            return Response({
                "message": f"Payment of ₹{amount} successfully recorded for Installment #{installment.installment_number}.",
                "contract_status": contract.status,
                "installment_status": installment.status,
                "gross_amount": float(amount),
                "admin_fee": float(installment.admin_commission),
                "admin_fee_2pct": float(installment.admin_commission),
                "admin_fee_0pct": float(installment.admin_commission),
                "retailer_share": float(installment.retailer_share),
                "retailer_share_98pct": float(installment.retailer_share),
                "retailer_share_100pct": float(installment.retailer_share),
                "payment_channel": "OFFLINE_CASH" if installment.payment_mode != "ONLINE_GATEWAY" else "ONLINE_GATEWAY"
            })
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='create-payment-order')
    def create_payment_order(self, request, pk=None):
        """
        Creates a Cashfree Payment Order for online customer payment (Mobile app / Web checkout).
        Returns Cashfree payment_session_id, order_id, and order_amount.
        Operates in Simulation Mode if live gateway credentials are not yet configured and DEBUG=True.
        """
        installment = self.get_object()
        contract = installment.contract

        # Permission check: Customer of this contract, Retailer, Super Admin, or upline
        if request.user.role == 'CUSTOMER' and contract.customer != request.user:
            return Response({"detail": "You do not have permission to pay for this contract."}, status=status.HTTP_403_FORBIDDEN)

        if installment.status == InstallmentStatus.PAID:
            return Response({"detail": "This installment has already been paid."}, status=status.HTTP_400_BAD_REQUEST)

        return_url = request.data.get('return_url')
        order_data = CashfreeService.create_order(installment, return_url=return_url)

        if "error" in order_data:
            return Response(order_data, status=status.HTTP_400_BAD_REQUEST)

        return Response(order_data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='verify-online-payment')
    def verify_online_payment(self, request, pk=None):
        """
        Verifies Cashfree online payment order status and marks the installment as PAID.
        """
        installment = self.get_object()
        contract = installment.contract

        if request.user.role == 'CUSTOMER' and contract.customer != request.user:
            return Response({"detail": "You do not have permission to pay for this contract."}, status=status.HTTP_403_FORBIDDEN)

        if installment.status == InstallmentStatus.PAID:
            return Response({"detail": "This installment has already been paid."}, status=status.HTTP_400_BAD_REQUEST)

        serializer = VerifyOnlinePaymentSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        cf_order_id = serializer.validated_data.get('order_id') or serializer.validated_data.get('cashfree_order_id')
        status_res = CashfreeService.get_order_status(cf_order_id)
        if "error" in status_res:
            return Response(status_res, status=status.HTTP_400_BAD_REQUEST)

        order_status = status_res.get('order_status')
        if order_status not in ['PAID', 'SUCCESS']:
            return Response(
                {"detail": f"Cashfree order is not paid (current status: {order_status})"},
                status=status.HTTP_400_BAD_REQUEST
            )

        payment_id = status_res.get('payment_id') or str(status_res.get('cf_order_id') or cf_order_id)
        paid_amt = Decimal(str(status_res.get('order_amount', installment.total_due)))

        CashfreeService.mark_installment_paid(
            installment=installment,
            amount=paid_amt,
            payment_id=payment_id,
            notes=f"Online Payment Verified via Cashfree ({payment_id})",
            user=request.user
        )

        contract.refresh_from_db()
        installment.refresh_from_db()

        return Response({
            "message": f"Payment of ₹{installment.paid_amount} successfully verified via Cashfree and recorded for Installment #{installment.installment_number}.",
            "order_id": cf_order_id,
            "payment_id": payment_id,
            "contract_status": contract.status,
            "installment_status": installment.status,
            "gross_amount": float(installment.paid_amount),
            "admin_fee_2pct": float(installment.admin_commission),
            "retailer_share_98pct": float(installment.retailer_share)
        }, status=status.HTTP_200_OK)


class OverdueEMIsViewSet(viewsets.ViewSet):
    """
    KPI Cards and Overdue Customers list (Screen A-22).
    """
    permission_classes = [permissions.IsAuthenticated]

    def list(self, request):
        user = request.user
        today = timezone.localdate()

        # Update overdue flags on past-due installments
        EMIInstallment.objects.filter(
            status__in=[InstallmentStatus.UPCOMING, InstallmentStatus.DUE],
            due_date__lt=today
        ).update(status=InstallmentStatus.OVERDUE)

        # Base queryset of overdue installments
        overdue_qs = EMIInstallment.objects.filter(status=InstallmentStatus.OVERDUE).select_related('contract', 'contract__customer', 'contract__retailer')

        # Filter by hierarchy
        if user.role == 'RETAILER':
            overdue_qs = overdue_qs.filter(contract__retailer=user)
        elif not is_company_user(user):
            retailer_ids = [u.id for u in user.get_all_subordinates() if u.role == 'RETAILER']
            overdue_qs = overdue_qs.filter(contract__retailer_id__in=retailer_ids)

        # Calculate Ageing Buckets for Top KPI Cards (Screen A-22)
        total_overdue = 0
        bucket_1_7 = 0
        bucket_8_15 = 0
        bucket_16_30 = 0
        bucket_30_plus = 0

        table_rows = []
        for inst in overdue_qs:
            days = (today - inst.due_date).days
            total_overdue += 1
            if 1 <= days <= 7:
                bucket_1_7 += 1
            elif 8 <= days <= 15:
                bucket_8_15 += 1
            elif 16 <= days <= 30:
                bucket_16_30 += 1
            elif days > 30:
                bucket_30_plus += 1

            c = inst.contract.customer
            r = inst.contract.retailer
            customer_name = f"{c.first_name} {c.last_name}".strip() or c.username
            retailer_name = f"{r.first_name} {r.last_name}".strip() or r.username

            table_rows.append({
                "contract_id": inst.contract.id,
                "installment_id": inst.id,
                "customer_name": customer_name,
                "customer_phone": c.mobile_number,
                "device_name": inst.contract.device_name or "Mobile Device",
                "device_imei": inst.contract.device_imei,
                "device_status": inst.contract.status,
                "retailer_name": retailer_name,
                "retailer_store": r.business_name,
                "due_date": inst.due_date,
                "overdue_amount": inst.amount,
                "late_fee": inst.late_fee,
                "total_due": inst.total_due,
                "days_overdue": days,
            })

        # Check for optional bucket query filter (e.g. ?bucket=1-7 or ?bucket=8-15)
        bucket_filter = request.query_params.get('bucket')
        if bucket_filter == '1-7':
            table_rows = [r for r in table_rows if 1 <= r['days_overdue'] <= 7]
        elif bucket_filter == '8-15':
            table_rows = [r for r in table_rows if 8 <= r['days_overdue'] <= 15]
        elif bucket_filter == '16-30':
            table_rows = [r for r in table_rows if 16 <= r['days_overdue'] <= 30]
        elif bucket_filter == '30+':
            table_rows = [r for r in table_rows if r['days_overdue'] > 30]

        return Response({
            "kpis": {
                "total_overdue": total_overdue,
                "bucket_1_7_days": bucket_1_7,
                "bucket_8_15_days": bucket_8_15,
                "bucket_16_30_days": bucket_16_30,
                "bucket_30_plus_days": bucket_30_plus
            },
            "overdue_customers": table_rows
        })





class CashfreeWebhookView(APIView):
    """
    Cashfree asynchronous webhook handler (POST /api/emi/webhook/cashfree/).
    Verifies HMAC-SHA256 signature using headers 'x-webhook-signature' and 'x-webhook-timestamp'.
    Processes PAYMENT_SUCCESS_WEBHOOK and ORDER_PAID_SUCCESS events.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request, *args, **kwargs):
        signature = request.headers.get('x-webhook-signature', '')
        timestamp = request.headers.get('x-webhook-timestamp', '')
        raw_body = request.body

        # Verify Cashfree signature
        if not CashfreeService.verify_webhook_signature(raw_body, timestamp, signature):
            logger.warning("Cashfree Webhook: Invalid Signature rejected.")
            return Response({"detail": "Invalid webhook signature"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            payload = json.loads(raw_body.decode('utf-8'))
        except (ValueError, UnicodeDecodeError) as e:
            logger.error(f"Cashfree Webhook JSON decode error: {e}")
            return Response({"detail": "Invalid JSON body"}, status=status.HTTP_400_BAD_REQUEST)

        event_type = payload.get('type') or payload.get('event') or 'UNKNOWN'
        logger.info(f"Cashfree Webhook received event: {event_type}")

        # Duplicate webhook protection via CashfreeWebhookEvent idempotency key
        import hashlib
        from .models import CashfreeWebhookEvent, EMIDebitTransaction, EMIDebitTransactionStatus
        raw_hash = hashlib.sha256(raw_body).hexdigest()[:32]
        explicit_event_id = payload.get('event_id') or payload.get('idempotency_key')
        data = payload.get('data') or {}
        cf_order_id = (data.get('order') or {}).get('order_id') or payload.get('order_id', '')
        cf_payment_id = (data.get('payment') or {}).get('cf_payment_id') or ''
        cf_sub_id = (data.get('subscription') or {}).get('subscription_id') or payload.get('subscription_id') or payload.get('mandate_id') or ''
        cf_settlement_id = (data.get('settlement') or {}).get('settlement_id') or payload.get('settlement_id') or ''
        event_key = str(explicit_event_id or f"{event_type}:{cf_order_id}:{cf_payment_id}:{cf_sub_id}:{cf_settlement_id}:{raw_hash}")[:250]

        if CashfreeWebhookEvent.objects.filter(event_key=event_key, processed_successfully=True).exists():
            logger.info("Cashfree Webhook duplicate ignored: %s", event_key)
            return Response({"status": "duplicate_ignored", "event_key": event_key}, status=status.HTTP_200_OK)

        wh_log, _ = CashfreeWebhookEvent.objects.get_or_create(
            event_key=event_key,
            defaults={"event_type": event_type, "payload": payload, "processed_successfully": True},
        )

        if event_type in ['PAYMENT_SUCCESS_WEBHOOK', 'ORDER_PAID_SUCCESS', 'PAYMENT_SUCCESS']:
            order_info = data.get('order', {})
            payment_info = data.get('payment', {})

            order_id = order_info.get('order_id') or payload.get('order_id', '')
            cf_payment_id = payment_info.get('cf_payment_id') or order_info.get('cf_order_id') or order_id
            amount = payment_info.get('payment_amount') or order_info.get('order_amount') or 0
            utr = payment_info.get('bank_reference') or payment_info.get('utr') or ''

            installment_id = None
            if order_id.startswith('cf_inst_'):
                parts = order_id.split('_')
                if len(parts) >= 3 and parts[2].isdigit():
                    installment_id = int(parts[2])

            if installment_id:
                try:
                    installment = EMIInstallment.objects.get(id=installment_id)
                    if installment.status != InstallmentStatus.PAID:
                        paid_amt = Decimal(str(amount)) if amount else installment.total_due
                        CashfreeService.mark_installment_paid(
                            installment=installment,
                            amount=paid_amt,
                            payment_id=str(cf_payment_id),
                            notes=f"Cashfree Webhook Event: {event_type} ({cf_payment_id})"
                        )
                        if utr:
                            EMIDebitTransaction.objects.filter(installment=installment, cf_payment_id=str(cf_payment_id)).update(bank_utr=utr)
                        logger.info(f"Cashfree Webhook: Installment #{installment_id} marked as PAID.")
                except EMIInstallment.DoesNotExist:
                    logger.warning(f"Cashfree Webhook: Installment #{installment_id} not found.")

        elif event_type in ['PAYMENT_FAILED_WEBHOOK', 'ORDER_FAILED', 'PAYMENT_FAILED']:
            order_info = data.get('order', {})
            payment_info = data.get('payment', {})
            order_id = order_info.get('order_id') or payload.get('order_id', '')
            order_tags = order_info.get('order_tags') or {}
            cf_payment_id = payment_info.get('cf_payment_id') or ''
            fail_reason = payment_info.get('payment_message') or payment_info.get('error_details', {}).get('error_description', '') or 'Payment failed at gateway.'

            installment = None
            inst_tag = order_tags.get('installment_id') or data.get('installment_id')
            if inst_tag and str(inst_tag).isdigit():
                installment = EMIInstallment.objects.filter(id=int(inst_tag)).first()
            elif order_id.startswith('cf_inst_'):
                parts = order_id.split('_')
                if len(parts) >= 3 and parts[2].isdigit():
                    installment = EMIInstallment.objects.filter(id=int(parts[2])).first()

            contract = installment.contract if installment else None
            if not contract:
                c_tag = order_tags.get('contract_id') or data.get('contract_id')
                if c_tag and str(c_tag).isdigit():
                    contract = CustomerEMIContract.objects.filter(id=int(c_tag)).first()

            CashfreeService.mark_debit_failed(
                contract=contract,
                installment=installment,
                order_id=order_id,
                payment_id=cf_payment_id,
                failure_reason=fail_reason,
                raw_payload=payload,
            )

        elif event_type in ['REFUND_STATUS_WEBHOOK', 'PAYMENT_REFUNDED']:
            refund_info = data.get('refund', {})
            payment_info = data.get('payment', {})
            pid = str(refund_info.get('cf_payment_id') or payment_info.get('cf_payment_id') or cf_payment_id or '')
            if pid:
                EMIDebitTransaction.objects.filter(cf_payment_id=pid).update(
                    status=EMIDebitTransactionStatus.REFUNDED,
                    failure_reason=str(refund_info.get('refund_note') or 'Payment refunded via Cashfree webhook'),
                )

        elif event_type in ['SETTLEMENT_SUCCESS', 'SETTLEMENT_PROCESSED', 'SETTLEMENT_FAILED', 'SETTLEMENT_INITIATED']:
            sett_info = data.get('settlement', {}) or data
            s_id = sett_info.get('settlement_id') or payload.get('settlement_id') or f"CF-SET-{uuid.uuid4().hex[:8].upper()}"
            s_amt = sett_info.get('settlement_amount') or sett_info.get('amount_settled') or 0
            s_utr = sett_info.get('settlement_utr') or sett_info.get('utr') or ''
            s_status = 'SETTLED' if event_type in ('SETTLEMENT_SUCCESS', 'SETTLEMENT_PROCESSED') else ('FAILED' if event_type == 'SETTLEMENT_FAILED' else 'PENDING')
            CashfreeService.record_settlement_event(
                settlement_id=s_id,
                settlement_amount=s_amt,
                settlement_utr=s_utr,
                status=s_status,
                gross_collection=sett_info.get('gross_collection') or s_amt,
                refund_amount=sett_info.get('refund_amount') or 0,
                applicable_fees=sett_info.get('service_charge') or sett_info.get('applicable_fees') or 0,
                gst_on_fees=sett_info.get('service_tax') or sett_info.get('gst_on_fees') or 0,
                net_settlement_amount=sett_info.get('net_settlement_amount') or s_amt,
                settlement_bank_masked=sett_info.get('bank_account_masked') or '',
                payment_ids=sett_info.get('related_payment_ids') or [],
                notes=f"Cashfree Settlement Webhook: {event_type}",
            )

        elif event_type in [
            'MANDATE_CREATED', 'MANDATE_SUCCESS', 'SUBSCRIPTION_ACTIVATED', 'MANDATE_REGISTERED',
            'SUBSCRIPTION_AUTHENTICATED', 'MANDATE_PAUSED', 'MANDATE_FAILED', 'SUBSCRIPTION_FAILED',
            'SUBSCRIPTION_CANCELLED', 'MANDATE_REVOKED', 'MANDATE_EXPIRED', 'SUBSCRIPTION_STATUS_CHANGED',
            'SUBSCRIPTION_DEBIT_SUCCESS', 'SUBSCRIPTION_PAYMENT_SUCCESS',
            'SUBSCRIPTION_DEBIT_FAILED', 'SUBSCRIPTION_PAYMENT_FAILED',
        ]:
            sub_info = data.get('subscription') or data.get('subscription_details') or {}
            payment_info = data.get('payment') or data.get('payment_details') or {}
            sub_id = sub_info.get('subscription_id') or data.get('subscription_id') or payload.get('subscription_id') or payload.get('mandate_id')
            umrn = sub_info.get('umrn') or data.get('umrn') or (data.get('authorization_details') or {}).get('authorization_reference')
            raw_sub_status = str(sub_info.get('subscription_status') or data.get('subscription_status') or data.get('status') or '').strip().upper()
            upi_vpa = sub_info.get('upi_id') or data.get('upi_id') or ''
            if sub_id:
                now = timezone.now()
                is_success_event = (
                    event_type in (
                        'MANDATE_SUCCESS', 'SUBSCRIPTION_ACTIVATED', 'MANDATE_REGISTERED',
                        'SUBSCRIPTION_AUTHENTICATED', 'SUBSCRIPTION_DEBIT_SUCCESS', 'SUBSCRIPTION_PAYMENT_SUCCESS',
                    )
                    or (event_type == 'SUBSCRIPTION_STATUS_CHANGED' and raw_sub_status in ('ACTIVE', 'AUTHENTICATED', 'AUTHORIZED'))
                )
                is_fail_event = (
                    event_type in (
                        'MANDATE_FAILED', 'SUBSCRIPTION_FAILED', 'SUBSCRIPTION_CANCELLED',
                        'MANDATE_REVOKED', 'MANDATE_EXPIRED', 'SUBSCRIPTION_DEBIT_FAILED', 'SUBSCRIPTION_PAYMENT_FAILED',
                    )
                    or (event_type == 'SUBSCRIPTION_STATUS_CHANGED' and raw_sub_status in ('FAILED', 'CANCELLED', 'CUSTOMER_CANCELLED', 'REVOKED', 'EXPIRED'))
                )

                contracts = CustomerEMIContract.objects.filter(mandate_id=sub_id)
                for c in contracts:
                    if event_type in ('SUBSCRIPTION_DEBIT_SUCCESS', 'SUBSCRIPTION_PAYMENT_SUCCESS'):
                        inst_id = data.get('installment_id') or sub_info.get('installment_id')
                        merchant_pay_id = str(payment_info.get('payment_id') or data.get('payment_id') or '').strip()
                        gateway_pay_id = str(payment_info.get('cf_payment_id') or data.get('cf_payment_id') or '').strip()
                        target_inst = None
                        if inst_id:
                            target_inst = c.installments.filter(id=inst_id).first()
                        if not target_inst and (merchant_pay_id or gateway_pay_id):
                            q_tx = models.Q()
                            if merchant_pay_id:
                                q_tx |= models.Q(cf_order_id=merchant_pay_id)
                            if gateway_pay_id:
                                q_tx |= models.Q(cf_payment_id=gateway_pay_id)
                            matched_tx = EMIDebitTransaction.objects.filter(contract=c).filter(q_tx).order_by('-initiated_at').first()
                            if matched_tx and matched_tx.installment:
                                target_inst = matched_tx.installment
                        if not target_inst:
                            target_inst = c.installments.exclude(status=InstallmentStatus.PAID).order_by('installment_number').first()
                        if target_inst and target_inst.status != InstallmentStatus.PAID:
                            paid_amt = payment_info.get('payment_amount') or data.get('payment_amount') or target_inst.total_due
                            pid = gateway_pay_id or merchant_pay_id or f"cf_sub_{uuid.uuid4().hex[:8]}"
                            CashfreeService.mark_installment_paid(target_inst, paid_amt, pid, notes=f"Cashfree Auto-Debit ({event_type})")
                    elif event_type in ('SUBSCRIPTION_DEBIT_FAILED', 'SUBSCRIPTION_PAYMENT_FAILED'):
                        inst_id = data.get('installment_id') or sub_info.get('installment_id')
                        merchant_pay_id = str(payment_info.get('payment_id') or data.get('payment_id') or '').strip()
                        gateway_pay_id = str(payment_info.get('cf_payment_id') or data.get('cf_payment_id') or '').strip()
                        target_inst = c.installments.filter(id=inst_id).first() if inst_id else None
                        if not target_inst and (merchant_pay_id or gateway_pay_id):
                            q_tx = models.Q()
                            if merchant_pay_id:
                                q_tx |= models.Q(cf_order_id=merchant_pay_id)
                            if gateway_pay_id:
                                q_tx |= models.Q(cf_payment_id=gateway_pay_id)
                            matched_tx = EMIDebitTransaction.objects.filter(contract=c).filter(q_tx).order_by('-initiated_at').first()
                            if matched_tx and matched_tx.installment:
                                target_inst = matched_tx.installment
                        if not target_inst:
                            target_inst = c.installments.exclude(status=InstallmentStatus.PAID).order_by('installment_number').first()
                        fail_msg = payment_info.get('payment_message') or data.get('failure_reason') or 'AutoPay subscription debit failed.'
                        CashfreeService.mark_debit_failed(c, installment=target_inst, order_id=merchant_pay_id or None, payment_id=gateway_pay_id or None, failure_reason=fail_msg, raw_payload=payload)
                    elif is_success_event:
                        c.mandate_status = 'ACTIVE'
                        c.mandate_umrn = umrn or c.mandate_umrn or f"UMRN{uuid.uuid4().hex[:10].upper()}"
                        if not c.mandate_approved_at:
                            c.mandate_approved_at = now
                        if upi_vpa:
                            c.mandate_upi_id = upi_vpa
                        c.save()
                    elif event_type == 'MANDATE_PAUSED' or (event_type == 'SUBSCRIPTION_STATUS_CHANGED' and raw_sub_status == 'PAUSED'):
                        c.mandate_status = 'PAUSED'
                        c.save(update_fields=['mandate_status'])
                    elif event_type in ('SUBSCRIPTION_CANCELLED', 'MANDATE_REVOKED') or (event_type == 'SUBSCRIPTION_STATUS_CHANGED' and raw_sub_status in ('CANCELLED', 'CUSTOMER_CANCELLED', 'REVOKED')):
                        c.mandate_status = 'REVOKED'
                        c.mandate_cancelled_at = now
                        c.save(update_fields=['mandate_status', 'mandate_cancelled_at'])
                    elif event_type == 'MANDATE_EXPIRED' or (event_type == 'SUBSCRIPTION_STATUS_CHANGED' and raw_sub_status == 'EXPIRED'):
                        c.mandate_status = 'EXPIRED'
                        c.save(update_fields=['mandate_status'])
                    elif event_type in ('MANDATE_FAILED', 'SUBSCRIPTION_FAILED') or (event_type == 'SUBSCRIPTION_STATUS_CHANGED' and raw_sub_status == 'FAILED'):
                        c.mandate_status = 'FAILED'
                        c.save(update_fields=['mandate_status'])
                    elif event_type == 'MANDATE_CREATED':
                        c.mandate_status = 'CREATED'
                        c.mandate_created_at = c.mandate_created_at or now
                        c.save(update_fields=['mandate_status', 'mandate_created_at'])
                    elif event_type == 'SUBSCRIPTION_STATUS_CHANGED' and raw_sub_status:
                        c.mandate_status = raw_sub_status
                        c.save(update_fields=['mandate_status'])

                # Sync Retailer Bank Account & e-Mandate History if matching retailer mandate
                from accounts.models import (
                    RetailerBankAccount, RetailerMandateHistory,
                    MandateStatus, MandateTransactionStatus,
                )
                bank_acct = RetailerBankAccount.objects.filter(
                    models.Q(mandate_id=sub_id) | models.Q(mandate_reference_id=sub_id)
                ).first()
                if bank_acct:
                    if is_success_event:
                        bank_acct.mandate_status = MandateStatus.COMPLETED
                        bank_acct.last_transaction_status = MandateTransactionStatus.SUCCESS
                    elif is_fail_event:
                        if event_type in ('MANDATE_FAILED', 'SUBSCRIPTION_FAILED', 'SUBSCRIPTION_CANCELLED', 'MANDATE_REVOKED'):
                            bank_acct.mandate_status = MandateStatus.FAILED
                        bank_acct.last_transaction_status = MandateTransactionStatus.FAILED
                    else:
                        mapped = CashfreeService.normalize_mandate_status(raw_sub_status)
                        bank_acct.mandate_status = mapped
                        bank_acct.last_transaction_status = (
                            MandateTransactionStatus.SUCCESS if mapped == 'COMPLETED'
                            else MandateTransactionStatus.FAILED if mapped == 'FAILED'
                            else MandateTransactionStatus.PENDING
                        )

                    if umrn:
                        bank_acct.mandate_reference_id = umrn
                    if bank_acct.mandate_status == MandateStatus.COMPLETED and not bank_acct.mandate_registered_at:
                        bank_acct.mandate_registered_at = now
                    bank_acct.last_transaction_at = now
                    bank_acct.save()

                    tx_ref = str(payment_info.get('cf_payment_id') or data.get('transaction_id') or sub_id)
                    tx_amt = payment_info.get('payment_amount') or data.get('amount')
                    RetailerMandateHistory.objects.create(
                        bank_account=bank_acct,
                        retailer=bank_acct.retailer,
                        event_type=event_type,
                        status=bank_acct.mandate_status,
                        mandate_reference_id=bank_acct.mandate_reference_id,
                        transaction_ref=tx_ref,
                        amount=Decimal(str(tx_amt)) if tx_amt is not None else None,
                        notes=f"Cashfree Webhook: {event_type}",
                        raw_payload=payload,
                    )
                    logger.info(f"Cashfree Webhook: Retailer mandate {sub_id} synced to {bank_acct.mandate_status}")

        return Response({"status": "ok", "event_key": event_key}, status=status.HTTP_200_OK)


class CashfreeMandateCheckoutView(View):
    """
    Hosted checkout page for Cashfree Subscriptions / UPI AutoPay mandates.
    Renders Cashfree JS SDK v3 initialized with subscriptionSessionId.
    Accessible without authentication so customers can approve via mobile browser / UPI app.
    """
    def get(self, request, mandate_id):
        return self._handle(request, mandate_id)

    def post(self, request, mandate_id):
        return self._handle(request, mandate_id)

    def _handle(self, request, mandate_id):
        mandate_id = str(mandate_id).strip()
        contract = CustomerEMIContract.objects.filter(mandate_id=mandate_id).first()
        from accounts.models import RetailerBankAccount
        bank_acct = RetailerBankAccount.objects.filter(mandate_id=mandate_id).first() if not contract else None

        is_sim = CashfreeService.is_simulation() or mandate_id.startswith(('sub_sim_', 'ret_sub_sim_'))
        simulate_approve = request.GET.get('simulate_approve') == '1' or request.POST.get('simulate_approve') == '1'

        if simulate_approve and is_sim:
            sim_umrn = f"UMRN{uuid.uuid4().hex[:10].upper()}"
            if contract:
                contract.mandate_status = 'ACTIVE'
                contract.mandate_umrn = contract.mandate_umrn or sim_umrn
                contract.save(update_fields=['mandate_status', 'mandate_umrn'])
            elif bank_acct:
                bank_acct.mandate_status = 'COMPLETED'
                bank_acct.mandate_reference_id = bank_acct.mandate_reference_id or sim_umrn
                bank_acct.save(update_fields=['mandate_status', 'mandate_reference_id'])

        is_already_active = False
        umrn = ''
        if contract and contract.mandate_status == 'ACTIVE':
            is_already_active = True
            umrn = contract.mandate_umrn or ''
        elif bank_acct and bank_acct.mandate_status in ('ACTIVE', 'COMPLETED'):
            is_already_active = True
            umrn = bank_acct.mandate_reference_id or ''

        session_id = request.GET.get('session_id') or request.POST.get('session_id')
        if not session_id and not is_already_active and not is_sim:
            res = CashfreeService.get_mandate_status(mandate_id)
            if res.get('status') == 'ACTIVE':
                is_already_active = True
                umrn = res.get('umrn') or ''
                if contract:
                    contract.mandate_status = 'ACTIVE'
                    contract.mandate_umrn = umrn
                    contract.save(update_fields=['mandate_status', 'mandate_umrn'])
                elif bank_acct:
                    bank_acct.mandate_status = 'COMPLETED'
                    bank_acct.mandate_reference_id = umrn
                    bank_acct.save(update_fields=['mandate_status', 'mandate_reference_id'])
            else:
                session_id = res.get('subscription_session_id') or (res.get('data') or {}).get('subscription_session_id')

        customer_name = "Prime Locker Customer"
        amount = "0.00"
        if contract:
            c = contract.customer
            customer_name = f"{c.first_name} {c.last_name}".strip() or c.username
            amount = str(contract.monthly_emi_amount)
        elif bank_acct:
            customer_name = bank_acct.account_holder_name or bank_acct.retailer.username
            amount = "50000.00"

        config = CashfreeService.get_config()
        cf_mode = 'production' if str(config.get('ENV') or '').strip().upper() in ('PROD', 'PRODUCTION', 'LIVE') else 'sandbox'
        auth_mode = (request.GET.get('auth_mode') or request.POST.get('auth_mode') or 'UPI').upper()

        context = {
            'mandate_id': mandate_id,
            'session_id': session_id or '',
            'customer_name': customer_name,
            'amount': amount,
            'is_already_active': is_already_active,
            'umrn': umrn,
            'is_simulation': is_sim,
            'cf_mode': cf_mode,
            'auth_mode': auth_mode,
        }
        return render(request, 'emi/cashfree_checkout.html', context)


class PaymentViewSet(viewsets.ReadOnlyModelViewSet):
    """
    P1 Endpoint: Screen A-23 Payments Screen & Screen A-25 Payment Receipt.
    Supports list with filters (date, mode, retailer, search) and ?export=csv.
    Supports retrieve for formatted receipt.
    """
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = PaymentItemSerializer

    def get_serializer_class(self):
        if self.action == 'retrieve':
            return PaymentReceiptSerializer
        return PaymentItemSerializer

    def get_queryset(self):
        user = self.request.user
        qs = EMIInstallment.objects.filter(status=InstallmentStatus.PAID).select_related(
            'contract', 'contract__customer', 'contract__retailer', 'collected_by'
        )

        # Hierarchy scoping
        if is_company_user(user):
            pass
        elif user.role == 'RETAILER':
            qs = qs.filter(contract__retailer=user)
        elif user.role == 'CUSTOMER':
            qs = qs.filter(contract__customer=user)
        else:
            subordinates = user.get_all_subordinates()
            retailer_ids = [u.id for u in subordinates if u.role == 'RETAILER']
            qs = qs.filter(contract__retailer_id__in=retailer_ids)

        # Filters
        date_param = self.request.query_params.get('date')
        if date_param:
            qs = qs.filter(collection_date__date=date_param)

        start_date = self.request.query_params.get('start_date')
        if start_date:
            qs = qs.filter(collection_date__date__gte=start_date)

        end_date = self.request.query_params.get('end_date')
        if end_date:
            qs = qs.filter(collection_date__date__lte=end_date)

        mode_param = self.request.query_params.get('mode')
        if mode_param:
            qs = qs.filter(payment_mode__iexact=mode_param)

        retailer_param = self.request.query_params.get('retailer')
        if retailer_param:
            if retailer_param.isdigit():
                qs = qs.filter(contract__retailer_id=retailer_param)
            else:
                qs = qs.filter(
                    models.Q(contract__retailer__username__icontains=retailer_param) |
                    models.Q(contract__retailer__business_name__icontains=retailer_param)
                )

        search = self.request.query_params.get('search')
        if search:
            rec_id = None
            if search.upper().startswith('REC-'):
                digits = search.upper().replace('REC-', '').lstrip('0')
                if digits.isdigit():
                    rec_id = int(digits)

            search_filter = (
                models.Q(transaction_ref__icontains=search) |
                models.Q(contract__device_imei__icontains=search) |
                models.Q(contract__customer__username__icontains=search) |
                models.Q(contract__customer__first_name__icontains=search) |
                models.Q(contract__customer__mobile_number__icontains=search) |
                models.Q(contract__retailer__business_name__icontains=search)
            )
            if rec_id:
                search_filter |= models.Q(id=rec_id)
            qs = qs.filter(search_filter)

        ordering_param = self.request.query_params.get('ordering')
        if ordering_param:
            alias_map = {
                'created_at': 'collection_date',
                '-created_at': '-collection_date',
                'date': 'collection_date',
                '-date': '-collection_date',
            }
            target_field = alias_map.get(ordering_param, ordering_param)
            clean_field = target_field.lstrip('-')
            valid_fields = {f.name for f in EMIInstallment._meta.get_fields()}
            if clean_field in valid_fields:
                qs = qs.order_by(target_field)
            else:
                qs = qs.order_by('-collection_date', '-id')
        else:
            qs = qs.order_by('-collection_date', '-id')

        return qs

    def list(self, request, *args, **kwargs):
        if request.query_params.get('export') == 'csv':
            from reports.utils import generate_csv_response
            qs = self.filter_queryset(self.get_queryset())
            headers = [
                "Receipt No", "Date", "Customer Name", "Customer Phone",
                "Device IMEI", "Device Name", "Retailer Store", "Amount Paid",
                "Payment Mode", "Transaction Ref", "Collected By"
            ]
            rows = []
            for item in qs[:5000]:
                c = item.contract.customer
                r = item.contract.retailer
                c_name = f"{c.first_name} {c.last_name}".strip() or c.username
                r_name = r.business_name or f"{r.first_name} {r.last_name}".strip() or r.username
                col_name = f"{item.collected_by.first_name} {item.collected_by.last_name}".strip() if item.collected_by else "System"
                date_str = item.collection_date.strftime('%Y-%m-%d %H:%M') if item.collection_date else "N/A"
                rows.append([
                    f"REC-{item.id:06d}",
                    date_str,
                    c_name,
                    c.mobile_number or "N/A",
                    item.contract.device_imei,
                    item.contract.device_name or "Phone",
                    r_name,
                    str(item.paid_amount),
                    item.payment_mode or "CASH",
                    item.transaction_ref or "N/A",
                    col_name
                ])
            return generate_csv_response("payments_report.csv", headers, rows)

        return super().list(request, *args, **kwargs)


# -------------------------------------------------------------
# Retailer Digital Wallet & 98% / 2% Revenue ViewSets
# -------------------------------------------------------------
from .models import (
    RetailerWallet,
    WalletTransaction,
    PayoutRequest,
    PayoutStatus,
    PayoutMethod
)
from .serializers import (
    RetailerWalletSerializer,
    WalletTransactionSerializer,
    WalletWithdrawSerializer,
    WalletBuyKeysSerializer,
    PayoutRequestSerializer,
    PayoutApproveSerializer,
    PayoutRejectSerializer
)
from django.core.exceptions import ValidationError


class RetailerWalletViewSet(viewsets.ViewSet):
    """
    Retailer Digital Wallet & Ledger Controller (98% / 2% Revenue Model).

    Endpoints:
      - GET /api/wallet/ : Live wallet summary (balance, collections, withdrawals, bank details, recent transactions)
      - GET /api/wallet/statement/ : Itemized transaction history ledger with filters and CSV export
      - POST /api/wallet/withdraw/ : Request funds payout to registered Bank or UPI
      - POST /api/wallet/buy-keys/ : Buy device license keys directly with wallet balance
    """
    permission_classes = [permissions.IsAuthenticated]

    def list(self, request):
        user = request.user
        if user.role == 'RETAILER':
            target_user = user
        elif is_company_user(user):
            retailer_id = request.query_params.get('retailer_id')
            if retailer_id:
                from accounts.models import User
                target_user = User.objects.filter(id=retailer_id, role='RETAILER').first()
                if not target_user:
                    return Response({"detail": "Retailer not found."}, status=status.HTTP_404_NOT_FOUND)
            else:
                target_user = user
        else:
            target_user = user

        wallet = RetailerWallet.get_or_create_wallet(target_user)
        serializer = RetailerWalletSerializer(wallet)
        return Response(serializer.data)

    @action(detail=False, methods=['get'], url_path='my-wallet')
    def my_wallet(self, request):
        wallet = RetailerWallet.get_or_create_wallet(request.user)
        serializer = RetailerWalletSerializer(wallet)
        return Response(serializer.data)

    @action(detail=False, methods=['get'], url_path='statement')
    def statement(self, request):
        """
        Itemized Statement / Transaction Ledger (Scenario A & B credits/debits).
        Supports filters: ?type=... & ?start_date=... & ?end_date=... & ?search=... & ?export=csv
        """
        user = request.user
        if user.role == 'RETAILER':
            target_user = user
        elif is_company_user(user):
            retailer_id = request.query_params.get('retailer_id')
            if retailer_id:
                from accounts.models import User
                target_user = User.objects.filter(id=retailer_id, role='RETAILER').first()
                if not target_user:
                    return Response({"detail": "Retailer not found."}, status=status.HTTP_404_NOT_FOUND)
            else:
                target_user = user
        else:
            target_user = user

        wallet = RetailerWallet.get_or_create_wallet(target_user)
        qs = wallet.transactions.all()

        tx_type = request.query_params.get('type')
        if tx_type:
            qs = qs.filter(transaction_type=tx_type.upper())

        start_date = request.query_params.get('start_date')
        if start_date:
            qs = qs.filter(created_at__date__gte=start_date)

        end_date = request.query_params.get('end_date')
        if end_date:
            qs = qs.filter(created_at__date__lte=end_date)

        search = request.query_params.get('search')
        if search:
            qs = qs.filter(
                models.Q(description__icontains=search) |
                models.Q(reference_id__icontains=search)
            )

        if request.query_params.get('export') == 'csv':
            from reports.utils import generate_csv_response
            headers = [
                "Transaction ID", "Date", "Type", "Gross Amount", "Admin Fee (2%)",
                "Net Amount", "Balance After", "Reference ID", "Description"
            ]
            rows = []
            for tx in qs[:5000]:
                rows.append([
                    f"TXN-{tx.id:06d}",
                    tx.created_at.strftime('%Y-%m-%d %H:%M'),
                    tx.get_transaction_type_display(),
                    str(tx.gross_amount),
                    str(tx.admin_fee),
                    str(tx.amount),
                    str(tx.balance_after),
                    tx.reference_id or "N/A",
                    tx.description
                ])
            return generate_csv_response("wallet_statement.csv", headers, rows)

        from rest_framework.pagination import PageNumberPagination
        paginator = PageNumberPagination()
        paginator.page_size = 20
        page = paginator.paginate_queryset(qs, request)
        serializer = WalletTransactionSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    @action(detail=False, methods=['post'], url_path='withdraw')
    def withdraw(self, request):
        """
        Retailer submits a payout withdrawal request to transfer wallet funds to Bank or UPI.
        """
        if request.user.role not in ['RETAILER', 'SUPER_ADMIN']:
            return Response({"detail": "Only retailers can request wallet withdrawals."}, status=status.HTTP_403_FORBIDDEN)

        serializer = WalletWithdrawSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        amount = serializer.validated_data['amount']
        payout_method = serializer.validated_data['payout_method']
        bank_data = {
            'bank_name': serializer.validated_data.get('bank_name'),
            'account_number': serializer.validated_data.get('account_number'),
            'ifsc_code': serializer.validated_data.get('ifsc_code'),
            'upi_id': serializer.validated_data.get('upi_id'),
        }

        try:
            from .services.wallet_service import WalletService
            payout = WalletService.request_payout(
                retailer=request.user,
                amount=amount,
                payout_method=payout_method,
                bank_data=bank_data
            )
            return Response({
                "message": f"Withdrawal request for ₹{amount:,.2f} submitted successfully. Funds will be transferred once approved by Admin.",
                "payout": PayoutRequestSerializer(payout).data,
                "remaining_wallet_balance": float(request.user.wallet.balance)
            }, status=status.HTTP_201_CREATED)
        except ValidationError as e:
            msg = e.messages[0] if hasattr(e, 'messages') else str(e)
            return Response({"detail": msg}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['post'], url_path='buy-keys')
    def buy_keys(self, request):
        """
        Retailer buys device license keys directly with their in-app wallet balance without spending cash.
        """
        if request.user.role not in ['RETAILER', 'SUPER_ADMIN']:
            return Response({"detail": "Only retailers can purchase keys with wallet balance."}, status=status.HTTP_403_FORBIDDEN)

        serializer = WalletBuyKeysSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        device_type = serializer.validated_data['device_type']
        quantity = serializer.validated_data['quantity']
        os_type = serializer.validated_data.get('os_type', 'ANDROID')

        try:
            from .services.wallet_service import WalletService
            keys, total_cost, new_balance = WalletService.buy_keys_with_wallet(
                retailer=request.user,
                device_type=device_type,
                quantity=quantity,
                os_type=os_type
            )
            key_codes = [k.key_string for k in keys]
            return Response({
                "message": f"Successfully purchased {quantity} {device_type} key(s) using wallet balance.",
                "total_deducted": float(total_cost),
                "remaining_wallet_balance": float(new_balance),
                "keys_count": len(key_codes),
                "keys": key_codes
            }, status=status.HTTP_201_CREATED)
        except ValidationError as e:
            msg = e.messages[0] if hasattr(e, 'messages') else str(e)
            return Response({"detail": msg}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['post'], url_path='admin-send-payout')
    def admin_send_payout(self, request):
        """
        POST /api/wallet/admin-send-payout/
        Super Admin or Operations Staff manually clicks and sends money / commission to a retailer.
        Payload:
        {
            "retailer_id": 12,
            "amount": 5000.00,
            "payout_method": "BANK_TRANSFER", // or "UPI", "CASH"
            "utr_number": "UTR12345678",
            "admin_notes": "Monthly commission settlement",
            "deduct_wallet": true
        }
        """
        if not is_company_user(request.user):
            return Response(
                {"detail": "Only Super Admin or Company Operations Staff can send direct payouts to retailers."},
                status=status.HTTP_403_FORBIDDEN
            )

        from .serializers import AdminSendPayoutSerializer, PayoutRequestSerializer
        serializer = AdminSendPayoutSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        ret_id = serializer.validated_data['retailer_id']
        amount = serializer.validated_data['amount']
        method = serializer.validated_data.get('payout_method', 'BANK_TRANSFER')
        utr = serializer.validated_data.get('utr_number', '')
        notes = serializer.validated_data.get('admin_notes', '')
        deduct = serializer.validated_data.get('deduct_wallet', True)

        from accounts.models import User
        retailer = User.objects.filter(id=ret_id, role='RETAILER').first()
        if not retailer:
            return Response({"detail": f"Retailer with ID {ret_id} not found."}, status=status.HTTP_404_NOT_FOUND)

        bank_data = {
            'bank_name': serializer.validated_data.get('bank_name', ''),
            'account_number': serializer.validated_data.get('account_number', ''),
            'ifsc_code': serializer.validated_data.get('ifsc_code', ''),
            'upi_id': serializer.validated_data.get('upi_id', '')
        }

        try:
            from .services.wallet_service import WalletService
            payout, wallet = WalletService.admin_direct_payout(
                retailer=retailer,
                amount=amount,
                payout_method=method,
                bank_data=bank_data,
                utr_number=utr,
                notes=notes,
                admin_user=request.user,
                deduct_wallet=deduct
            )
            return Response({
                "message": f"Successfully sent ₹{amount:,.2f} commission to {retailer.get_full_name() or retailer.username}.",
                "payout": PayoutRequestSerializer(payout).data,
                "wallet_balance": float(wallet.balance),
                "total_withdrawn": float(wallet.total_withdrawn)
            }, status=status.HTTP_200_OK)
        except ValidationError as e:
            msg = e.messages[0] if hasattr(e, 'messages') else str(e)
            return Response({"detail": msg}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['get'], url_path='retailers-summary')
    def retailers_summary(self, request):
        """
        GET /api/wallet/retailers-summary/
        Admin view: returns summary of all retailers with their wallet balance,
        total collected, total withdrawn, bank/UPI details.
        Sorted by highest wallet balance first.
        """
        if not is_company_user(request.user):
            return Response(
                {"detail": "Only Super Admin or Company Staff can view retailers wallet summary."},
                status=status.HTTP_403_FORBIDDEN
            )

        from accounts.models import User
        retailers_qs = User.objects.filter(role='RETAILER', is_active=True).select_related('wallet')

        search = request.query_params.get('search')
        if search:
            retailers_qs = retailers_qs.filter(
                models.Q(username__icontains=search) |
                models.Q(first_name__icontains=search) |
                models.Q(last_name__icontains=search) |
                models.Q(business_name__icontains=search) |
                models.Q(mobile_number__icontains=search)
            )

        min_balance = request.query_params.get('min_balance')
        if min_balance:
            try:
                retailers_qs = retailers_qs.filter(wallet__balance__gte=Decimal(min_balance))
            except Exception:
                pass

        retailers_qs = retailers_qs.order_by('-wallet__balance')

        data = []
        for r in retailers_qs[:200]:
            w = getattr(r, 'wallet', None) or RetailerWallet.get_or_create_wallet(r)
            b = getattr(r, 'bank_account', None)
            data.append({
                "retailer_id": r.id,
                "retailer_name": r.get_full_name() or r.username,
                "username": r.username,
                "business_name": r.business_name or '',
                "mobile_number": r.mobile_number or '',
                "wallet_balance": float(w.balance),
                "total_collected": float(w.total_collected),
                "total_withdrawn": float(w.total_withdrawn),
                "bank_name": b.bank_name if b else '',
                "account_number": b.account_number if b else '',
                "ifsc_code": b.ifsc_code if b else '',
                "upi_id": getattr(b, 'upi_id', '') if b else ''
            })

        return Response(data, status=status.HTTP_200_OK)


class PayoutRequestViewSet(viewsets.ModelViewSet):
    """
    Payout Management for Admin & Retailer (Screen: Payout Requests).
    Retailers view their own payout history.
    Admins can view, approve (with UTR), or reject (with refund) requests.
    """
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = PayoutRequestSerializer

    def get_queryset(self):
        user = self.request.user
        qs = PayoutRequest.objects.all().select_related('retailer', 'processed_by')

        if user.role == 'RETAILER':
            qs = qs.filter(retailer=user)
        elif not is_company_user(user):
            retailer_ids = [u.id for u in user.get_all_subordinates() if u.role == 'RETAILER']
            qs = qs.filter(retailer_id__in=retailer_ids)

        # Filters
        status_param = self.request.query_params.get('status')
        if status_param:
            qs = qs.filter(status=status_param.upper())

        method_param = self.request.query_params.get('method')
        if method_param:
            qs = qs.filter(payout_method=method_param.upper())

        retailer_id = self.request.query_params.get('retailer_id')
        if retailer_id and is_company_user(user):
            qs = qs.filter(retailer_id=retailer_id)

        start_date = self.request.query_params.get('start_date')
        if start_date:
            qs = qs.filter(created_at__date__gte=start_date)

        end_date = self.request.query_params.get('end_date')
        if end_date:
            qs = qs.filter(created_at__date__lte=end_date)

        return qs

    @action(detail=True, methods=['post'], url_path='approve')
    def approve(self, request, pk=None):
        if not is_company_user(request.user):
            return Response({"detail": "Only Super Admin or Operations Staff can approve payouts."}, status=status.HTTP_403_FORBIDDEN)

        payout = self.get_object()
        serializer = PayoutApproveSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        utr = serializer.validated_data.get('utr_number')
        notes = serializer.validated_data.get('admin_notes', '')

        try:
            from .services.wallet_service import WalletService
            payout = WalletService.approve_payout(payout, admin_user=request.user, utr_number=utr, notes=notes)
            return Response({
                "message": f"Payout #{payout.id} approved and marked PROCESSED.",
                "payout": PayoutRequestSerializer(payout).data
            }, status=status.HTTP_200_OK)
        except ValidationError as e:
            msg = e.messages[0] if hasattr(e, 'messages') else str(e)
            return Response({"detail": msg}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='reject')
    def reject(self, request, pk=None):
        if not is_company_user(request.user):
            return Response({"detail": "Only Super Admin or Operations Staff can reject payouts."}, status=status.HTTP_403_FORBIDDEN)

        payout = self.get_object()
        serializer = PayoutRejectSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        reason = serializer.validated_data['reason']

        try:
            from .services.wallet_service import WalletService
            payout = WalletService.reject_payout(payout, admin_user=request.user, reason=reason)
            return Response({
                "message": f"Payout #{payout.id} rejected. ₹{payout.amount:,.2f} has been refunded to retailer's wallet.",
                "payout": PayoutRequestSerializer(payout).data
            }, status=status.HTTP_200_OK)
        except ValidationError as e:
            msg = e.messages[0] if hasattr(e, 'messages') else str(e)
            return Response({"detail": msg}, status=status.HTTP_400_BAD_REQUEST)


class RevenueDashboardViewSet(viewsets.ViewSet):
    """
    Admin Revenue & 98%/2% Commission Analytics Dashboard.
    GET /api/revenue/ : Summary of all-time, daily, monthly 2% platform revenue & splits.
    """
    permission_classes = [permissions.IsAuthenticated]

    def list(self, request):
        if not is_company_user(request.user):
            return Response({"detail": "Only Super Admin or Company Staff can view the revenue dashboard."}, status=status.HTTP_403_FORBIDDEN)

        from .services.wallet_service import WalletService
        data = WalletService.get_revenue_dashboard_stats()
        return Response(data, status=status.HTTP_200_OK)


