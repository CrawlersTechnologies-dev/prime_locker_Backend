import os
import mimetypes
from django.http import FileResponse, Http404
from django.conf import settings
from rest_framework import viewsets, permissions, status, serializers
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.views import TokenObtainPairView
from django.db import transaction, models
from django.utils import timezone
from django.contrib.auth import get_user_model
from .serializers import (
    CustomTokenObtainPairSerializer, 
    UserSerializer, 
    SuperDistributorSerializer,
    DistributorSerializer,
    SubDistributorSerializer,
    RetailerSerializer,
    CustomerSerializer,
    PasswordResetRequestSerializer,
    PasswordResetVerifyOTPSerializer,
    PasswordResetConfirmSerializer,
    MPINSetupSerializer,
    MPINLoginSerializer,
    MPINForgotSerializer,
    MPINResetSerializer,
    LoginOTPRequestSerializer,
    LoginOTPVerifySerializer,
    MPINVerifyOTPSerializer,
    build_auth_user_payload,
    build_login_response_data,
    build_unique_customer_username,
    AuditLogSerializer,
    build_retailer_bank_mandate_summary,
    RetailerBankAccountSubmitSerializer,
    RetailerBankAccountOwnSerializer,
    RetailerBankVerifyAdminSerializer,
    RetailerMandateHistorySerializer,
)
from .models import (
    Role,
    Notification,
    AuditLog,
    PasswordResetOTP,
    is_company_user,
    BankVerificationStatus,
    MandateStatus,
    MandateTransactionStatus,
    RetailerBankAccount,
    RetailerMandateHistory,
    NotificationType,
)
from .permissions import is_downstream_user, is_subordinate_of
import json
import logging
import random
import secrets
import urllib.request

logger = logging.getLogger(__name__)

User = get_user_model()

ALLOWED_PARENT_ROLES = {
    Role.CUSTOMER: [Role.RETAILER, Role.SUPER_ADMIN],
    Role.RETAILER: [Role.SUB_DISTRIBUTOR, Role.DISTRIBUTOR, Role.SUPER_DISTRIBUTOR, Role.SUPER_ADMIN],
    Role.SUB_DISTRIBUTOR: [Role.DISTRIBUTOR, Role.SUPER_DISTRIBUTOR, Role.SUPER_ADMIN],
    Role.DISTRIBUTOR: [Role.SUPER_DISTRIBUTOR, Role.SUPER_ADMIN],
    Role.SUPER_DISTRIBUTOR: [Role.SUPER_ADMIN],
}

def execute_parent_reassignment(target_user, new_parent_id, requesting_user, request=None, remarks="", reassign_devices=True):
    from accounts.models import is_company_user, Role, Notification, NotificationType
    from accounts.permissions import is_subordinate_of
    from devices.models import Device

    # 1. Permission check: Only Super Admin or Staff Operations
    if not (is_company_user(requesting_user) or requesting_user.role == Role.SUPER_ADMIN):
        return False, {"detail": "Only Super Admin or Staff Operations can reassign parents."}, status.HTTP_403_FORBIDDEN

    # 2. Target check: Cannot reassign Super Admin or Company Staff
    if target_user.role == Role.SUPER_ADMIN or is_company_user(target_user):
        return False, {"detail": "Company staff and Super Admin cannot have their parent reassigned."}, status.HTTP_400_BAD_REQUEST

    # 3. Resolve new_parent
    new_parent = None
    if new_parent_id not in (None, "", 0, "0", "null", "None"):
        try:
            new_parent = User.objects.get(id=new_parent_id)
        except (User.DoesNotExist, ValueError):
            return False, {"detail": f"Specified new_parent with id '{new_parent_id}' does not exist."}, status.HTTP_404_NOT_FOUND

        # Self-parent check
        if new_parent.id == target_user.id:
            return False, {"detail": "A user cannot be their own parent."}, status.HTTP_400_BAD_REQUEST

        # Circular hierarchy check
        if is_subordinate_of(target_user, new_parent):
            return False, {"detail": "Cannot assign a downstream subordinate as the new parent (circular hierarchy)."}, status.HTTP_400_BAD_REQUEST

        # Inactive check
        if not new_parent.is_active:
            return False, {"detail": "Cannot assign an inactive user as parent."}, status.HTTP_400_BAD_REQUEST

        # Role compatibility
        allowed_roles = ALLOWED_PARENT_ROLES.get(target_user.role, [])
        if new_parent.role not in allowed_roles:
            return False, {
                "detail": f"A '{target_user.role}' cannot have parent with role '{new_parent.role}'. Allowed parent roles: {', '.join(allowed_roles)}."
            }, status.HTTP_400_BAD_REQUEST
    else:
        # If None / root specified: Only Super Distributor or Retailer under Super Admin
        allowed_roles = ALLOWED_PARENT_ROLES.get(target_user.role, [])
        if Role.SUPER_ADMIN in allowed_roles and requesting_user.role == Role.SUPER_ADMIN:
            new_parent = requesting_user
        elif target_user.role == Role.SUPER_DISTRIBUTOR:
            new_parent = None
        else:
            return False, {
                "detail": f"A '{target_user.role}' must have an assigned parent. Please specify 'new_parent_id'."
            }, status.HTTP_400_BAD_REQUEST

    old_parent = target_user.parent
    target_user.parent = new_parent
    target_user.save(update_fields=['parent'])

    # Reassign customer devices if applicable
    devices_updated = 0
    if target_user.role == Role.CUSTOMER and reassign_devices and new_parent and new_parent.role == Role.RETAILER:
        devices_updated = Device.objects.filter(customer=target_user).update(retailer=new_parent)

    # Audit log
    ip = get_client_ip(request) if request else "127.0.0.1"
    AuditLog.objects.create(
        user=requesting_user,
        action="USER_PARENT_REASSIGNED",
        ip_address=ip,
        details={
            "target_user_id": target_user.id,
            "target_username": target_user.username,
            "target_role": target_user.role,
            "old_parent_id": old_parent.id if old_parent else None,
            "old_parent_username": old_parent.username if old_parent else None,
            "old_parent_role": old_parent.role if old_parent else None,
            "new_parent_id": new_parent.id if new_parent else None,
            "new_parent_username": new_parent.username if new_parent else None,
            "new_parent_role": new_parent.role if new_parent else None,
            "devices_updated": devices_updated,
            "remarks": str(remarks or "")
        }
    )

    # In-app notifications
    try:
        if new_parent:
            Notification.objects.create(
                recipient=new_parent,
                sender=requesting_user,
                title="New Downline Assigned",
                message=f"{target_user.get_role_display()} '{target_user.get_full_name() or target_user.username}' has been reassigned under your account.",
                notification_type=NotificationType.PARTNER_ADDED
            )
        if old_parent:
            Notification.objects.create(
                recipient=old_parent,
                sender=requesting_user,
                title="Downline Reassigned",
                message=f"{target_user.get_role_display()} '{target_user.get_full_name() or target_user.username}' has been reassigned to another upline.",
                notification_type=NotificationType.SYSTEM
            )
    except Exception:
        pass

    data = {
        "success": True,
        "message": f"Parent successfully reassigned for {target_user.get_role_display()} '{target_user.username}'.",
        "user": {
            "id": target_user.id,
            "username": target_user.username,
            "role": target_user.role,
            "name": f"{target_user.first_name} {target_user.last_name}".strip() or target_user.username
        },
        "old_parent": {
            "id": old_parent.id,
            "username": old_parent.username,
            "role": old_parent.role,
            "business_name": old_parent.business_name
        } if old_parent else None,
        "new_parent": {
            "id": new_parent.id,
            "username": new_parent.username,
            "role": new_parent.role,
            "business_name": new_parent.business_name
        } if new_parent else None,
        "affected_subordinates_count": len(target_user.get_all_subordinates()),
        "devices_updated": devices_updated
    }
    return True, data, status.HTTP_200_OK


def get_eligible_parents_for_user(target_user, search=None, role=None):
    from accounts.models import Role
    allowed_roles = list(ALLOWED_PARENT_ROLES.get(target_user.role, []))
    if not allowed_roles:
        return []

    if role:
        role_upper = str(role).strip().upper()
        if role_upper in allowed_roles:
            allowed_roles = [role_upper]
        else:
            return []

    # Get downstream subordinates to exclude
    subordinate_ids = set(u.id for u in target_user.get_all_subordinates())
    subordinate_ids.add(target_user.id)

    candidates = User.objects.filter(
        role__in=allowed_roles,
        is_active=True
    ).exclude(id__in=subordinate_ids)

    if search:
        from django.db.models import Q
        import re
        search_str = str(search).strip()
        search_q = (
            Q(username__icontains=search_str) |
            Q(first_name__icontains=search_str) |
            Q(last_name__icontains=search_str) |
            Q(business_name__icontains=search_str) |
            Q(mobile_number__icontains=search_str)
        )
        if search_str.isdigit():
            search_q |= Q(id=int(search_str))
        else:
            nums = re.findall(r'\d+', search_str)
            if nums:
                search_q |= Q(id=int(nums[0]))
        candidates = candidates.filter(search_q)

    candidates = candidates.order_by('role', 'username')

    result = []
    for c in candidates:
        result.append({
            "id": c.id,
            "username": c.username,
            "role": c.role,
            "role_display": c.get_role_display(),
            "name": f"{c.first_name} {c.last_name}".strip() or c.username,
            "business_name": c.business_name or "",
            "mobile_number": c.mobile_number or ""
        })
    return result

def execute_admin_password_reset(target_user, requesting_user, request=None, new_password=""):
    from accounts.models import is_company_user, Role, NotificationType
    from accounts.permissions import is_downstream_user

    # 1. Customers and Staff Viewers are completely forbidden
    if requesting_user.role == Role.CUSTOMER:
        return False, {"detail": "Customers do not have permission to reset passwords for other accounts."}, status.HTTP_403_FORBIDDEN
    if requesting_user.role == Role.STAFF_VIEWER:
        return False, {"detail": "Viewer staff accounts have read-only access."}, status.HTTP_403_FORBIDDEN

    # 2. Cannot reset Super Admin password via API
    if target_user.role == Role.SUPER_ADMIN:
        return False, {"detail": "Super Admin password cannot be reset via this endpoint."}, status.HTTP_400_BAD_REQUEST

    # 3. Cannot reset own password via admin reset (must use /api/auth/change-password/)
    if requesting_user.id == target_user.id:
        return False, {"detail": "To change your own password, please use the /api/auth/change-password/ endpoint."}, status.HTTP_400_BAD_REQUEST

    # 4. Staff accounts: Only Super Admin can reset staff passwords
    if target_user.role in (Role.STAFF_OPERATIONS, Role.STAFF_COLLECTIONS, Role.STAFF_SUPPORT, Role.STAFF_VIEWER):
        if requesting_user.role != Role.SUPER_ADMIN:
            return False, {"detail": "Only Super Admin can reset passwords for staff accounts."}, status.HTTP_403_FORBIDDEN

    # 5. Non-company users (Retailers, Distributors) can only reset their own downstream network
    if not is_company_user(requesting_user):
        if requesting_user.role == Role.RETAILER and target_user.role == Role.CUSTOMER:
            is_parent = (target_user.parent_id == requesting_user.id)
            has_contract = target_user.emi_contracts.filter(retailer=requesting_user).exists()
            from devices.models import Device
            has_device = Device.objects.filter(customer=target_user, retailer=requesting_user).exists()
            if not (is_parent or has_contract or has_device):
                return False, {"detail": "You do not have permission to reset the password for this customer (not registered under your store)."}, status.HTTP_403_FORBIDDEN
        else:
            if not (is_downstream_user(requesting_user, target_user) or target_user in requesting_user.get_all_subordinates()):
                return False, {"detail": f"You do not have permission to reset the password for this {target_user.role}."}, status.HTTP_403_FORBIDDEN

    # 6. Determine new password
    new_password = str(new_password or '').strip()
    if not new_password:
        mob = str(target_user.mobile_number or '').strip()
        if len(mob) >= 4:
            new_password = f"PL@{mob[-4:]}"
        else:
            import random
            new_password = f"PL@{random.randint(1000, 9999)}"
    else:
        if len(new_password) < 6:
            return False, {"detail": "Password must be at least 6 characters long."}, status.HTTP_400_BAD_REQUEST

    target_user.set_password(new_password)
    target_user.save(update_fields=['password'])

    ip = get_client_ip(request) if request else "127.0.0.1"
    AuditLog.objects.create(
        user=requesting_user,
        action=f"ADMIN_RESET_{target_user.role}_PASSWORD",
        ip_address=ip,
        details={
            "target_id": target_user.id,
            "target_username": target_user.username,
            "target_role": target_user.role,
            "target_mobile": target_user.mobile_number,
            "reset_by": requesting_user.username,
            "reset_by_role": requesting_user.role
        }
    )

    # Send in-app notification
    try:
        from accounts.views import send_system_notification
        send_system_notification(
            recipient=target_user,
            title="Password Reset by Admin",
            message=f"Your password has been reset by {requesting_user.username} ({requesting_user.get_role_display()}).",
            notification_type=NotificationType.SYSTEM,
            reference_id=target_user.id,
            sender=requesting_user
        )
    except Exception:
        pass

    # WhatsApp notification
    try:
        from accounts.whatsapp import WhatsAppService
        if target_user.mobile_number:
            WhatsAppService.send_template(
                phone_number=target_user.mobile_number,
                template_name='password_reset_by_store',
                parameters={
                    'customer_name': target_user.first_name or target_user.username,
                    'new_password': new_password
                },
                recipient_name=target_user.first_name
            )
    except Exception:
        pass

    return True, {
        "success": True,
        "message": f"Password for {target_user.get_role_display()} '{target_user.first_name or target_user.username}' has been successfully reset.",
        "user_id": target_user.id,
        "username": target_user.username,
        "role": target_user.role,
        "name": f"{target_user.first_name} {target_user.last_name}".strip() or target_user.username,
        "mobile_number": target_user.mobile_number,
        "temporary_password": new_password
    }, status.HTTP_200_OK

def get_client_ip(request):
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    if x_forwarded_for:
        return x_forwarded_for.split(',')[0]
    return request.META.get('REMOTE_ADDR')

class CustomTokenObtainPairView(TokenObtainPairView):
    serializer_class = CustomTokenObtainPairSerializer

    def post(self, request, *args, **kwargs):
        response = super().post(request, *args, **kwargs)
        if response.status_code == status.HTTP_200_OK:
            # Login successful, create audit log
            # The serializer valid method can be used to get the user, but we can also get it from username
            username = request.data.get('username')
            user = User.objects.filter(username=username).first() or \
                   User.objects.filter(email=username).first() or \
                   User.objects.filter(mobile_number=username).first()
            if user:
                AuditLog.objects.create(
                    user=user,
                    action="USER_LOGIN",
                    ip_address=get_client_ip(request),
                    details={"method": "password"}
                )
        return response

from .permissions import RoleHierarchyPermission

class BaseRoleViewSet(viewsets.ModelViewSet):
    """Base ViewSet to handle common logic for all role-based user management."""
    serializer_class = UserSerializer
    permission_classes = [permissions.IsAuthenticated, RoleHierarchyPermission]
    target_role = None  # To be overridden by subclasses
    ordering = ['-date_joined']

    def get_queryset(self):
        user = self.request.user
        queryset = User.objects.filter(role=self.target_role).select_related('parent')
        
        from .models import is_company_user
        if not is_company_user(user):
            downline_ids = [u.id for u in user.get_all_subordinates() if u.role == self.target_role]
            queryset = queryset.filter(id__in=downline_ids)

        parent_param = self.request.query_params.get('parent')
        if parent_param:
            queryset = queryset.filter(parent_id=parent_param)

        search = self.request.query_params.get('search')
        if search:
            from django.db.models import Q
            import re
            search_str = str(search).strip()
            search_q = (
                Q(username__icontains=search_str) |
                Q(first_name__icontains=search_str) |
                Q(last_name__icontains=search_str) |
                Q(email__icontains=search_str) |
                Q(mobile_number__icontains=search_str) |
                Q(business_name__icontains=search_str)
            )
            if search_str.isdigit():
                search_q |= Q(id=int(search_str))
            else:
                nums = re.findall(r'\d+', search_str)
                if nums:
                    search_q |= Q(id=int(nums[0]))
            queryset = queryset.filter(search_q)

        ordering_param = self.request.query_params.get('ordering')
        if ordering_param:
            queryset = queryset.order_by(ordering_param)
        else:
            queryset = queryset.order_by('-date_joined')

        return queryset

    def perform_create(self, serializer):
        user = self.request.user
        if user.role == 'STAFF_VIEWER':
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Viewer staff accounts have read-only access.")

        parent = self.request.data.get('parent')
        from .models import is_company_user, NotificationType
        parent_instance = None
        if is_company_user(user) and parent:
            parent_instance = User.objects.filter(id=parent).first()
            serializer.save(parent=parent_instance, role=self.target_role)
        else:
            parent_instance = user
            serializer.save(parent=user, role=self.target_role)

        created_user = serializer.instance
        if parent_instance:
            send_system_notification(
                recipient=parent_instance,
                title="New Partner Added",
                message=f"New {created_user.get_role_display()} '{created_user.username}' has been onboarded into your network.",
                notification_type=NotificationType.PARTNER_ADDED,
                reference_id=created_user.id,
                sender=user
            )
            
        AuditLog.objects.create(
            user=user,
            action=f"CREATED_{self.target_role}",
            ip_address=get_client_ip(self.request),
            details={"created_username": serializer.instance.username}
        )

    def perform_update(self, serializer):
        user = self.request.user
        instance = serializer.instance
        if 'parent' in self.request.data:
            from accounts.models import is_company_user
            if user.role == 'SUPER_ADMIN' or is_company_user(user):
                parent_val = self.request.data.get('parent')
                current_parent_id = instance.parent_id
                target_parent_id = getattr(parent_val, 'id', parent_val)
                if target_parent_id != current_parent_id:
                    success, res_data, _ = execute_parent_reassignment(
                        instance, target_parent_id, user, request=self.request
                    )
                    if not success:
                        raise serializers.ValidationError({"parent": res_data.get('detail', 'Invalid parent reassignment.')})
            else:
                # If not company user, ignore parent field
                pass

        serializer.save()
        AuditLog.objects.create(
            user=user,
            action=f"UPDATED_{self.target_role}",
            ip_address=get_client_ip(self.request),
            details={"updated_username": serializer.instance.username}
        )

    def destroy(self, request, *args, **kwargs):
        if request.user.role != 'SUPER_ADMIN':
            return Response(
                {"detail": "Only Super Admin can delete users."},
                status=status.HTTP_403_FORBIDDEN
            )
            
        instance = self.get_object()
        username = instance.username
        
        response = super().destroy(request, *args, **kwargs)
        
        AuditLog.objects.create(
            user=request.user,
            action=f"DELETED_{self.target_role}",
            ip_address=get_client_ip(self.request),
            details={"deleted_username": username}
        )
        return response

    @action(detail=True, methods=['post'], url_path='reset-password')
    def reset_password(self, request, pk=None):
        """
        Admin or Upline resets a partner's password (e.g. POST /api/retailers/{id}/reset-password/).
        """
        from rest_framework.generics import get_object_or_404
        partner = get_object_or_404(User.objects.filter(role=self.target_role), pk=pk)
        return self._do_partner_password_reset(partner, request)

    @action(detail=True, methods=['post'], url_path='transfer-role')
    def transfer_role(self, request, pk=None):
        """
        Admin or Upline transfers a partner between roles (e.g. POST /api/retailers/{id}/transfer-role/).
        Body: {
            "new_role": "SUB_DISTRIBUTOR", // required
            "new_parent_id": 5,             // optional
            "remarks": "Promoted to Sub Distributor" // optional
        }
        """
        from rest_framework.generics import get_object_or_404
        target_user = get_object_or_404(User.objects.filter(role=self.target_role), pk=pk)
        return self._do_partner_role_transfer(target_user, request)

    @action(detail=True, methods=['post'], url_path='reassign-parent')
    def reassign_parent(self, request, pk=None):
        """
        Admin reassigns the parent user for this user (e.g. POST /api/retailers/{id}/reassign-parent/).
        Body: {
            "new_parent_id": 5, // optional/required depending on role
            "remarks": "Transferred under Bengaluru Central Hub", // optional
            "reassign_customer_devices": true // optional (default true for customers)
        }
        """
        from rest_framework.generics import get_object_or_404
        target_user = get_object_or_404(User.objects.filter(role=self.target_role), pk=pk)
        new_parent_id = request.data.get('new_parent_id') or request.data.get('parent_id') or request.data.get('parent')
        remarks = request.data.get('remarks', '')
        reassign_devices = request.data.get('reassign_customer_devices', True)
        if isinstance(reassign_devices, str):
            reassign_devices = reassign_devices.lower() in ('true', '1', 'yes')

        success, data, status_code = execute_parent_reassignment(
            target_user, new_parent_id, request.user, request=request, remarks=remarks, reassign_devices=reassign_devices
        )
        return Response(data, status=status_code)

    @action(detail=True, methods=['get'], url_path='eligible-parents')
    def eligible_parents(self, request, pk=None):
        """
        Returns list of eligible parents for this user (e.g. GET /api/retailers/{id}/eligible-parents/).
        Supports ?search= and ?role= filtering.
        """
        from rest_framework.generics import get_object_or_404
        target_user = get_object_or_404(User.objects.filter(role=self.target_role), pk=pk)
        search = request.query_params.get('search') or request.query_params.get('q')
        role = request.query_params.get('role')
        parents = get_eligible_parents_for_user(target_user, search=search, role=role)
        parent_obj = target_user.parent
        parent_summary = {
            "id": parent_obj.id,
            "username": parent_obj.username,
            "name": f"{parent_obj.first_name} {parent_obj.last_name}".strip() or parent_obj.username,
            "role": parent_obj.role,
            "role_display": parent_obj.get_role_display(),
            "business_name": parent_obj.business_name or "",
            "mobile_number": parent_obj.mobile_number or ""
        } if parent_obj else None

        target_name = f"{target_user.first_name} {target_user.last_name}".strip() or target_user.username
        return Response({
            "target_user": {
                "id": target_user.id,
                "username": target_user.username,
                "role": target_user.role,
                "role_display": target_user.get_role_display(),
                "name": target_name,
                "business_name": target_user.business_name or "",
                "mobile_number": target_user.mobile_number or "",
                "current_parent": parent_summary,
                "current_distributor": parent_summary
            },
            "user_id": target_user.id,
            "username": target_user.username,
            "role": target_user.role,
            "current_parent": parent_summary,
            "current_distributor": parent_summary,
            "count": len(parents),
            "eligible_parents": parents
        })

    @action(detail=False, methods=['post'], url_path='reset-password')
    def reset_partner_password(self, request):
        """
        Admin or Upline resets partner password by user_id, mobile, or username.
        POST /api/retailers/reset-password/ (body: {"user_id": 12} or {"mobile_number": "..."} or {"username": "..."})
        """
        user_id = request.data.get('user_id') or request.data.get('id')
        mobile = request.data.get('mobile_number') or request.data.get('mobile')
        username = request.data.get('username')

        qs = User.objects.filter(role=self.target_role)
        target = None
        if user_id:
            target = qs.filter(id=user_id).first()
        elif mobile:
            target = qs.filter(mobile_number=str(mobile).strip()).first()
        elif username:
            target = qs.filter(username=str(username).strip()).first()

        if not target:
            return Response(
                {"detail": f"Target {self.target_role} not found. Please provide a valid 'user_id', 'mobile_number', or 'username'."},
                status=status.HTTP_404_NOT_FOUND
            )

        return self._do_partner_password_reset(target, request)

    def _do_partner_password_reset(self, partner, request):
        new_password = request.data.get('new_password', '')
        success, data, status_code = execute_admin_password_reset(
            partner, request.user, request=request, new_password=new_password
        )
        return Response(data, status=status_code)

    def _do_partner_role_transfer(self, target_user, request):
        user = request.user

        # 1. Permission check
        if getattr(user, 'role', '') in ('CUSTOMER', 'RETAILER', 'STAFF_VIEWER'):
            return Response(
                {"detail": "You do not have permission to transfer user roles."},
                status=status.HTTP_403_FORBIDDEN
            )

        from accounts.permissions import is_downstream_user
        from accounts.models import is_company_user, Role, NotificationType

        if not is_company_user(user):
            if not (is_downstream_user(user, target_user) or target_user in user.get_all_subordinates()):
                return Response(
                    {"detail": f"You do not have permission to transfer this {target_user.role}."},
                    status=status.HTTP_403_FORBIDDEN
                )

        if user.id == target_user.id:
            return Response(
                {"detail": "You cannot transfer your own role."},
                status=status.HTTP_400_BAD_REQUEST
            )

        if target_user.role == Role.SUPER_ADMIN or is_company_user(target_user):
            return Response(
                {"detail": "Company staff and Super Admin roles cannot be transferred via this endpoint."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # 2. Validate new_role
        new_role = request.data.get('new_role', '').strip().upper()
        valid_roles = [Role.SUPER_DISTRIBUTOR, Role.DISTRIBUTOR, Role.SUB_DISTRIBUTOR, Role.RETAILER]
        if not new_role or new_role not in valid_roles:
            return Response(
                {"detail": f"Invalid 'new_role'. Allowed transfer roles: {', '.join(valid_roles)}."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # 3. Resolve & validate parent
        new_parent_id = request.data.get('new_parent_id') or request.data.get('parent_id')
        new_parent = None

        allowed_parent_roles = {
            Role.RETAILER: [Role.SUB_DISTRIBUTOR, Role.DISTRIBUTOR, Role.SUPER_DISTRIBUTOR, Role.SUPER_ADMIN],
            Role.SUB_DISTRIBUTOR: [Role.DISTRIBUTOR, Role.SUPER_DISTRIBUTOR, Role.SUPER_ADMIN],
            Role.DISTRIBUTOR: [Role.SUPER_DISTRIBUTOR, Role.SUPER_ADMIN],
            Role.SUPER_DISTRIBUTOR: [Role.SUPER_ADMIN],
        }

        if new_parent_id:
            try:
                new_parent = User.objects.get(id=new_parent_id)
            except User.DoesNotExist:
                return Response(
                    {"detail": f"Specified new_parent with id '{new_parent_id}' does not exist."},
                    status=status.HTTP_404_NOT_FOUND
                )

            if new_parent.id == target_user.id:
                return Response(
                    {"detail": "A user cannot be their own parent."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Prevent circular hierarchy
            if is_downstream_user(target_user, new_parent):
                return Response(
                    {"detail": "Cannot assign a downstream subordinate as the new parent (circular hierarchy)."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            if new_parent.role not in allowed_parent_roles.get(new_role, []):
                return Response(
                    {"detail": f"A '{new_role}' cannot have parent with role '{new_parent.role}'. Allowed parent roles: {', '.join(allowed_parent_roles.get(new_role, []))}."},
                    status=status.HTTP_400_BAD_REQUEST
                )
        else:
            # Check existing parent compatibility
            current_parent = target_user.parent
            if current_parent and current_parent.role in allowed_parent_roles.get(new_role, []):
                new_parent = current_parent
            elif current_parent and current_parent.parent and current_parent.parent.role in allowed_parent_roles.get(new_role, []):
                # Auto-promote to grandparent if compatible
                new_parent = current_parent.parent
            elif is_company_user(user):
                # If admin is performing the transfer, assign to admin or root
                new_parent = user if user.role in allowed_parent_roles.get(new_role, []) else None
            else:
                return Response(
                    {"detail": f"The current parent '{getattr(current_parent, 'username', 'None')}' ({getattr(current_parent, 'role', 'None')}) is incompatible with new role '{new_role}'. Please specify 'new_parent_id'."},
                    status=status.HTTP_400_BAD_REQUEST
                )

        old_role = target_user.role
        old_parent = target_user.parent

        target_user.role = new_role
        target_user.parent = new_parent
        target_user.save(update_fields=['role', 'parent'])

        AuditLog.objects.create(
            user=user,
            action="USER_ROLE_TRANSFERRED",
            ip_address=get_client_ip(request),
            details={
                "target_id": target_user.id,
                "target_username": target_user.username,
                "old_role": old_role,
                "new_role": new_role,
                "old_parent_id": old_parent.id if old_parent else None,
                "old_parent_username": old_parent.username if old_parent else None,
                "new_parent_id": new_parent.id if new_parent else None,
                "new_parent_username": new_parent.username if new_parent else None,
                "remarks": request.data.get('remarks', '')
            }
        )

        try:
            from accounts.views import send_system_notification
            send_system_notification(
                recipient=target_user,
                title="Role Updated",
                message=f"Your Prime Locker account role has been transferred from {old_role} to {new_role}.",
                notification_type=NotificationType.SYSTEM,
                reference_id=target_user.id,
                sender=user
            )
        except Exception:
            pass

        return Response({
            "status": "success",
            "message": f"User '{target_user.username}' successfully transferred from {old_role} to {new_role}.",
            "user": {
                "id": target_user.id,
                "username": target_user.username,
                "name": f"{target_user.first_name} {target_user.last_name}".strip() or target_user.username,
                "business_name": target_user.business_name,
                "mobile_number": target_user.mobile_number,
                "old_role": old_role,
                "role": target_user.role,
                "parent": {
                    "id": new_parent.id,
                    "username": new_parent.username,
                    "role": new_parent.role,
                    "name": f"{new_parent.first_name} {new_parent.last_name}".strip() or new_parent.username
                } if new_parent else None
            }
        }, status=status.HTTP_200_OK)

class SuperDistributorViewSet(BaseRoleViewSet):
    target_role = 'SUPER_DISTRIBUTOR'
    serializer_class = SuperDistributorSerializer

class DistributorViewSet(BaseRoleViewSet):
    target_role = 'DISTRIBUTOR'
    serializer_class = DistributorSerializer

class SubDistributorViewSet(BaseRoleViewSet):
    target_role = 'SUB_DISTRIBUTOR'
    serializer_class = SubDistributorSerializer

def _require_admin_retailer_access(request, retailer, require_write=False):
    """Verify authorized admin/hierarchy access to a retailer's bank and mandate controls."""
    user = request.user
    if user.role in ('RETAILER', 'CUSTOMER'):
        return Response(
            {"detail": "Retailers and customers cannot access admin bank controls."},
            status=status.HTTP_403_FORBIDDEN,
        )
    if not (is_company_user(user) or is_downstream_user(user, retailer)):
        return Response(
            {"detail": "You are not authorized to access this retailer's bank details."},
            status=status.HTTP_403_FORBIDDEN,
        )
    if require_write and user.role == 'STAFF_VIEWER':
        return Response(
            {"detail": "Viewer staff accounts have read-only access."},
            status=status.HTTP_403_FORBIDDEN,
        )
    return None


def _apply_bank_verification_result(bank_account, result, actor=None, event_type='BANK_VERIFICATION', request=None):
    """Applies gateway or admin bank verification outcome and records audit + mandate history."""
    new_status = result.get('status') or BankVerificationStatus.PENDING
    if new_status not in (
        BankVerificationStatus.VERIFIED,
        BankVerificationStatus.PENDING,
        BankVerificationStatus.FAILED,
    ):
        new_status = BankVerificationStatus.PENDING

    now = timezone.now()
    bank_account.verification_status = new_status
    if new_status == BankVerificationStatus.VERIFIED:
        bank_account.verified_at = now
        bank_account.verified_by = actor
    elif new_status == BankVerificationStatus.FAILED:
        bank_account.verified_at = None
        bank_account.verified_by = actor
    else:
        bank_account.verified_at = None

    if result.get('reference_id'):
        bank_account.verification_ref = str(result['reference_id'])[:100]
    remarks = result.get('message') or result.get('remarks')
    if remarks:
        bank_account.verification_remarks = remarks
    bank_account.save()

    RetailerMandateHistory.objects.create(
        bank_account=bank_account,
        retailer=bank_account.retailer,
        event_type=event_type,
        status=new_status,
        mandate_reference_id=bank_account.mandate_reference_id,
        transaction_ref=bank_account.verification_ref,
        notes=remarks or f"Bank verification status updated to {new_status}.",
        raw_payload=result,
        performed_by=actor,
    )

    if actor:
        AuditLog.objects.create(
            user=actor,
            action=f"RETAILER_BANK_{new_status}",
            ip_address=get_client_ip(request) if request else None,
            details={
                "retailer_id": bank_account.retailer_id,
                "retailer_username": bank_account.retailer.username,
                "verification_status": new_status,
                "verification_ref": bank_account.verification_ref,
            },
        )

    if actor and actor.id != bank_account.retailer_id and new_status in (
        BankVerificationStatus.VERIFIED,
        BankVerificationStatus.FAILED,
    ):
        title = "Bank Details Verified" if new_status == BankVerificationStatus.VERIFIED else "Bank Verification Failed"
        default_msg = (
            f"Your bank account ({bank_account.masked_account_number}) has been verified."
            if new_status == BankVerificationStatus.VERIFIED
            else f"Your bank account verification failed: {remarks or 'Please check details and resubmit.'}"
        )
        send_system_notification(
            recipient=bank_account.retailer,
            title=title,
            message=default_msg,
            notification_type=NotificationType.SYSTEM,
            reference_id=bank_account.id,
            sender=actor,
        )
    return bank_account


def _sync_retailer_mandate_status(bank_account, actor=None, request=None):
    """Fetches live/simulated Cashfree UPI e-Mandate status and syncs DB + history."""
    from emi.services.cashfree_service import CashfreeService

    if not bank_account.mandate_id:
        return {
            "synced": False,
            "mandate_status": bank_account.mandate_status,
            "message": "No UPI e-Mandate has been registered for this retailer yet.",
            "bank_mandate_details": build_retailer_bank_mandate_summary(bank_account.retailer),
        }

    res = CashfreeService.get_mandate_status(bank_account.mandate_id)
    if not res.get('success'):
        return {
            "synced": False,
            "mandate_status": bank_account.mandate_status,
            "error": res.get('error') or "Failed to fetch mandate status from Cashfree.",
            "bank_mandate_details": build_retailer_bank_mandate_summary(bank_account.retailer),
        }

    gateway_status = res.get('status')
    normalized = CashfreeService.normalize_mandate_status(gateway_status)
    bank_account.mandate_status = normalized
    if res.get('umrn'):
        bank_account.mandate_reference_id = str(res['umrn'])[:150]
    elif not bank_account.mandate_reference_id:
        bank_account.mandate_reference_id = bank_account.mandate_id
    if normalized == MandateStatus.COMPLETED and not bank_account.mandate_registered_at:
        bank_account.mandate_registered_at = timezone.now()

    if request and (not bank_account.mandate_auth_url or bank_account.mandate_auth_url.startswith('/')):
        sub_sess = res.get('subscription_session_id') or (res.get('data') or {}).get('subscription_session_id')
        qs = f"?session_id={sub_sess}" if sub_sess else ""
        checkout_path = f"/api/emi/mandate/checkout/{bank_account.mandate_id}/{qs}"
        bank_account.mandate_auth_url = request.build_absolute_uri(checkout_path)

    bank_account.save()

    RetailerMandateHistory.objects.create(
        bank_account=bank_account,
        retailer=bank_account.retailer,
        event_type='MANDATE_STATUS_CHECKED',
        status=normalized,
        mandate_reference_id=bank_account.mandate_reference_id,
        notes=f"Synced UPI e-Mandate status ({gateway_status} -> {normalized}).",
        raw_payload=res,
        performed_by=actor,
    )

    if actor:
        AuditLog.objects.create(
            user=actor,
            action="CHECKED_RETAILER_MANDATE_STATUS",
            ip_address=get_client_ip(request) if request else None,
            details={
                "retailer_id": bank_account.retailer_id,
                "mandate_id": bank_account.mandate_id,
                "gateway_status": gateway_status,
                "mandate_status": normalized,
            },
        )

    return {
        "synced": True,
        "gateway_status": gateway_status,
        "mandate_status": normalized,
        "simulation": res.get('simulation', False),
        "bank_mandate_details": build_retailer_bank_mandate_summary(bank_account.retailer),
    }


class RetailerViewSet(BaseRoleViewSet):
    target_role = 'RETAILER'
    serializer_class = RetailerSerializer

    def get_queryset(self):
        queryset = super().get_queryset().select_related('bank_account', 'parent')
        mandate_status_param = (self.request.query_params.get('mandate_status') or '').strip().upper()
        if mandate_status_param and mandate_status_param != 'ALL':
            from django.db.models import Q
            from emi.services.cashfree_service import CashfreeService

            valid_statuses = {MandateStatus.COMPLETED, MandateStatus.PENDING, MandateStatus.FAILED}
            alias_statuses = {
                'ACTIVE', 'AUTHORIZED', 'AUTHENTICATED', 'SUCCESS', 'VERIFIED',
                'FAILED', 'CANCELLED', 'REJECTED', 'EXPIRED', 'BANK_APPROVAL_FAILED',
                'PENDING', 'PENDING_AUTH', 'INITIALIZED', 'INITIATED',
            }
            if mandate_status_param in valid_statuses:
                target_status = mandate_status_param
            elif mandate_status_param in alias_statuses:
                target_status = CashfreeService.normalize_mandate_status(mandate_status_param)
            else:
                return queryset.none()

            if target_status == MandateStatus.PENDING:
                queryset = queryset.filter(
                    Q(bank_account__mandate_status=MandateStatus.PENDING) | Q(bank_account__isnull=True)
                )
            else:
                queryset = queryset.filter(bank_account__mandate_status=target_status)

        bank_status_param = (self.request.query_params.get('bank_status') or '').strip().upper()
        if bank_status_param and bank_status_param != 'ALL':
            from django.db.models import Q

            if bank_status_param == BankVerificationStatus.PENDING:
                queryset = queryset.filter(
                    Q(bank_account__verification_status=BankVerificationStatus.PENDING) | Q(bank_account__isnull=True)
                )
            elif bank_status_param in (BankVerificationStatus.VERIFIED, BankVerificationStatus.FAILED):
                queryset = queryset.filter(bank_account__verification_status=bank_status_param)
            else:
                return queryset.none()

        status_param = (self.request.query_params.get('status') or '').strip().lower()
        if status_param == 'active':
            queryset = queryset.filter(is_active=True, approval_step='ACTIVE')
        elif status_param == 'inactive':
            from django.db.models import Q
            queryset = queryset.filter(Q(is_active=False) | ~Q(approval_step='ACTIVE'))
        elif status_param == 'blocked':
            from django.db.models import Q
            queryset = queryset.filter(Q(is_active=False) | Q(approval_step='SUSPENDED'))

        return queryset

    @action(detail=True, methods=['get'], url_path='bank-details')
    def bank_details(self, request, pk=None):
        """Authorized admin endpoint to view a retailer's synced bank details and UPI e-Mandate status."""
        retailer = self.get_object()
        denied = _require_admin_retailer_access(request, retailer, require_write=False)
        if denied:
            return denied

        include_unmasked = str(request.query_params.get('unmasked', '')).strip().lower() == 'true'
        if include_unmasked:
            if not is_company_user(request.user) or request.user.role == 'STAFF_VIEWER':
                return Response(
                    {"detail": "Only non-viewer company admins/staff can view unmasked bank details."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            AuditLog.objects.create(
                user=request.user,
                action="VIEWED_UNMASKED_RETAILER_BANK",
                ip_address=get_client_ip(request),
                details={"retailer_id": retailer.id, "retailer_username": retailer.username},
            )

        summary = build_retailer_bank_mandate_summary(retailer, include_unmasked=include_unmasked)
        recent_qs = RetailerMandateHistory.objects.filter(retailer=retailer).select_related('performed_by')[:10]
        summary['recent_history'] = RetailerMandateHistorySerializer(recent_qs, many=True).data
        return Response(summary, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='verify-bank')
    def verify_bank(self, request, pk=None):
        """Admin control to verify or reject a retailer's bank account details."""
        retailer = self.get_object()
        denied = _require_admin_retailer_access(request, retailer, require_write=True)
        if denied:
            return denied

        bank_account = getattr(retailer, 'bank_account', None)
        if not bank_account:
            return Response(
                {"detail": "Retailer has not submitted bank account details yet."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = RetailerBankVerifyAdminSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        action_val = serializer.validated_data['action']
        use_gateway = serializer.validated_data['use_gateway']
        remarks = (serializer.validated_data.get('remarks') or '').strip()

        result = None
        if use_gateway:
            from emi.services.cashfree_service import CashfreeService
            gw_res = CashfreeService.verify_bank_account(
                account_number=bank_account.account_number,
                ifsc_code=bank_account.ifsc_code,
                account_holder_name=bank_account.account_holder_name,
                mobile_number=bank_account.mobile_number,
            )
            if gw_res.get('status') in (BankVerificationStatus.VERIFIED, BankVerificationStatus.FAILED):
                result = gw_res
                if remarks:
                    result['message'] = remarks

        if result is None:
            target_status = (
                BankVerificationStatus.VERIFIED
                if action_val == 'VERIFY'
                else BankVerificationStatus.FAILED
            )
            default_msg = (
                "Bank account details verified by admin."
                if target_status == BankVerificationStatus.VERIFIED
                else "Bank account verification marked as failed by admin."
            )
            result = {
                "success": target_status == BankVerificationStatus.VERIFIED,
                "status": target_status,
                "reference_id": bank_account.verification_ref or f"ADM-{request.user.id}-{retailer.id}",
                "message": remarks or default_msg,
            }

        _apply_bank_verification_result(
            bank_account,
            result,
            actor=request.user,
            event_type='ADMIN_BANK_VERIFY',
            request=request,
        )
        return Response(
            {
                "message": result.get('message'),
                "bank_mandate_details": build_retailer_bank_mandate_summary(retailer),
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=['get', 'post'], url_path='check-mandate-status')
    def check_mandate_status(self, request, pk=None):
        """Admin control to check and sync the retailer's UPI e-Mandate status with Cashfree."""
        retailer = self.get_object()
        denied = _require_admin_retailer_access(request, retailer, require_write=False)
        if denied:
            return denied

        bank_account = getattr(retailer, 'bank_account', None)
        if not bank_account:
            return Response(
                {
                    "synced": False,
                    "mandate_status": MandateStatus.PENDING,
                    "message": "Retailer has not submitted bank account details yet.",
                    "bank_mandate_details": build_retailer_bank_mandate_summary(retailer),
                },
                status=status.HTTP_200_OK,
            )

        sync_data = _sync_retailer_mandate_status(bank_account, actor=request.user, request=request)
        return Response(sync_data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['get'], url_path='mandate-history')
    def mandate_history(self, request, pk=None):
        """Admin control to view bank verification and UPI e-Mandate history for a retailer."""
        retailer = self.get_object()
        denied = _require_admin_retailer_access(request, retailer, require_write=False)
        if denied:
            return denied

        history_qs = RetailerMandateHistory.objects.filter(retailer=retailer).select_related('performed_by')
        return Response(
            {
                "retailer_id": retailer.id,
                "retailer_code": f"RET-{retailer.id:04d}",
                "count": history_qs.count(),
                "history": RetailerMandateHistorySerializer(history_qs, many=True).data,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=['post'], url_path='send-money')
    def send_money(self, request, pk=None):
        """
        POST /api/retailers/{id}/send-money/
        Admin manually clicks and sends money / commission to a retailer.
        Payload:
        {
            "amount": 5000.00,
            "payout_method": "BANK_TRANSFER", // or "UPI", "CASH"
            "utr_number": "UTR12345678",
            "admin_notes": "Monthly commission payout",
            "deduct_wallet": true
        }
        """
        from accounts.models import is_company_user
        if not is_company_user(request.user):
            return Response(
                {"detail": "Only Super Admin or Operations Staff can send money to retailers."},
                status=status.HTTP_403_FORBIDDEN
            )

        retailer = self.get_object()
        amount_raw = request.data.get('amount')
        if not amount_raw:
            return Response({"detail": "Field 'amount' is required."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            from decimal import Decimal
            amount = Decimal(str(amount_raw))
        except Exception:
            return Response({"detail": "Invalid amount format."}, status=status.HTTP_400_BAD_REQUEST)

        method = request.data.get('payout_method', 'BANK_TRANSFER')
        utr = request.data.get('utr_number', '')
        notes = request.data.get('admin_notes', '') or request.data.get('notes', '')
        deduct = request.data.get('deduct_wallet', True)
        if isinstance(deduct, str):
            deduct = deduct.lower() in ('true', '1', 'yes')

        bank_data = {
            'bank_name': request.data.get('bank_name', ''),
            'account_number': request.data.get('account_number', ''),
            'ifsc_code': request.data.get('ifsc_code', ''),
            'upi_id': request.data.get('upi_id', '')
        }

        try:
            from emi.services.wallet_service import WalletService
            from emi.serializers import PayoutRequestSerializer
            from django.core.exceptions import ValidationError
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
                "message": f"Successfully sent ₹{amount:,.2f} to {retailer.get_full_name() or retailer.username}.",
                "payout": PayoutRequestSerializer(payout).data,
                "wallet_balance": float(wallet.balance),
                "total_withdrawn": float(wallet.total_withdrawn)
            }, status=status.HTTP_200_OK)
        except ValidationError as e:
            msg = e.messages[0] if hasattr(e, 'messages') else str(e)
            return Response({"detail": msg}, status=status.HTTP_400_BAD_REQUEST)

class CustomerViewSet(BaseRoleViewSet):
    target_role = 'CUSTOMER'
    serializer_class = CustomerSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        
        retailer_param = self.request.query_params.get('retailer')
        if retailer_param:
            if retailer_param.isdigit():
                queryset = queryset.filter(parent_id=retailer_param)
            else:
                from django.db.models import Q
                queryset = queryset.filter(
                    Q(parent__username__icontains=retailer_param) |
                    Q(parent__business_name__icontains=retailer_param)
                )

        emi_status = self.request.query_params.get('emi_status')
        if emi_status:
            emi_status = emi_status.lower()
            from emi.models import CustomerEMIContract, EMIContractStatus, EMIInstallment, InstallmentStatus
            from django.utils import timezone
            from django.db.models import Q
            today = timezone.localdate()

            if emi_status == 'no_emi':
                queryset = queryset.filter(emi_contracts__isnull=True)
            elif emi_status == 'completed':
                queryset = queryset.filter(emi_contracts__status=EMIContractStatus.COMPLETED).distinct()
            elif emi_status == 'overdue':
                overdue_cust_ids = EMIInstallment.objects.filter(
                    Q(status=InstallmentStatus.OVERDUE) |
                    Q(status__in=[InstallmentStatus.UPCOMING, InstallmentStatus.DUE], due_date__lt=today)
                ).values_list('contract__customer_id', flat=True)
                locked_cust_ids = CustomerEMIContract.objects.filter(
                    status=EMIContractStatus.LOCKED
                ).values_list('customer_id', flat=True)
                all_overdue_ids = set(overdue_cust_ids).union(set(locked_cust_ids))
                queryset = queryset.filter(id__in=all_overdue_ids)
            elif emi_status == 'on_emi':
                active_cust_ids = CustomerEMIContract.objects.filter(
                    status=EMIContractStatus.ACTIVE
                ).values_list('customer_id', flat=True)
                overdue_cust_ids = EMIInstallment.objects.filter(
                    Q(status=InstallmentStatus.OVERDUE) |
                    Q(status__in=[InstallmentStatus.UPCOMING, InstallmentStatus.DUE], due_date__lt=today)
                ).values_list('contract__customer_id', flat=True)
                clean_active_ids = set(active_cust_ids) - set(overdue_cust_ids)
                queryset = queryset.filter(id__in=clean_active_ids)

        status_param = self.request.query_params.get('status')
        if status_param:
            from devices.models import DeviceLockStatus
            s = status_param.lower()
            if s in ['uninstalled', 'uninstall']:
                queryset = queryset.filter(
                    models.Q(registered_devices__status=DeviceLockStatus.UNENROLLED) |
                    models.Q(registered_devices__provider_status='UNREGISTERED') |
                    models.Q(emi_contracts__status='COMPLETED')
                ).distinct()
            elif s == 'inactive':
                queryset = queryset.filter(
                    models.Q(registered_devices__status=DeviceLockStatus.INACTIVE) |
                    models.Q(registered_devices__isnull=True)
                ).exclude(
                    registered_devices__is_activated=True
                ).distinct()
            elif s == 'active':
                queryset = queryset.filter(
                    models.Q(registered_devices__is_activated=True) |
                    models.Q(registered_devices__status__in=[DeviceLockStatus.ACTIVE, DeviceLockStatus.LOCKED])
                ).distinct()

        # Optimize N+1 queries by prefetching customer's devices, agreements, and emi_contracts
        return queryset.select_related('parent').prefetch_related(
            'registered_devices',
            'agreements',
            'emi_contracts__installments'
        )

    def destroy(self, request, *args, **kwargs):
        """
        Delete Inactive Customer & Refund 1 Locker Key to Original Key Owner (Item 11):
        - Rejects deletion if customer has an active device enrollment or pending financial transaction.
        - Atomically locks customer and activated key (select_for_update) to prevent duplicate refunds.
        - Refunds exactly 1 key to the original key owner (not the logged-in admin unless admin originally owned it).
        - Maintains AuditLog with Admin ID, Customer ID, IMEI, timestamp, and Refund Transaction ID.
        - If refund fails, deletion rolls back atomically.
        """
        if request.user.role not in ('SUPER_ADMIN', 'STAFF_OPERATIONS'):
            return Response(
                {"detail": "Only Super Admin or Staff Operations can delete inactive customers."},
                status=status.HTTP_403_FORBIDDEN,
            )

        import uuid
        from django.db.models import Q
        from devices.models import Device, DeviceLockStatus
        from emi.models import CustomerEMIContract, EMIContractStatus, EMIDebitTransaction, EMIDebitTransactionStatus, EMIInstallment, InstallmentStatus
        from keys.models import DeviceKey, KeyAction, KeyStatus, KeyTransaction

        cust_pk = kwargs.get('pk') or self.kwargs.get('pk')
        with transaction.atomic():
            customer = User.objects.select_for_update().filter(pk=cust_pk, role='CUSTOMER').first()
            if not customer:
                return Response({"detail": "Inactive customer not found or already deleted."}, status=status.HTTP_404_NOT_FOUND)

            # 1. Block deletion if customer has any active physical device enrollment
            active_device = Device.objects.filter(customer=customer).filter(
                Q(is_activated=True) | Q(status__in=[DeviceLockStatus.ACTIVE, DeviceLockStatus.LOCKED])
            ).first()
            if active_device:
                return Response({
                    "detail": f"Cannot delete customer '{customer.username}' because device {active_device.imei} has an active enrollment ({active_device.status})."
                }, status=status.HTTP_400_BAD_REQUEST)

            # 2. Block deletion if customer has any pending financial transaction or active EMI contract
            pending_contract = CustomerEMIContract.objects.filter(customer=customer).exclude(
                status=EMIContractStatus.COMPLETED
            ).first()
            if pending_contract:
                return Response({
                    "detail": f"Cannot delete customer '{customer.username}' because EMI contract #{pending_contract.id} is still {pending_contract.status}."
                }, status=status.HTTP_400_BAD_REQUEST)

            pending_inst = EMIInstallment.objects.filter(
                contract__customer=customer
            ).exclude(status=InstallmentStatus.PAID).exists()
            pending_debit = EMIDebitTransaction.objects.filter(
                contract__customer=customer,
                status__in=[
                    EMIDebitTransactionStatus.SCHEDULED,
                    EMIDebitTransactionStatus.INITIATED,
                    EMIDebitTransactionStatus.PROCESSING,
                    EMIDebitTransactionStatus.PENDING,
                ],
            ).exists()
            if pending_inst or pending_debit:
                return Response({
                    "detail": f"Cannot delete customer '{customer.username}' due to pending financial transactions or unpaid EMI installments."
                }, status=status.HTTP_400_BAD_REQUEST)

            # 3. Locate the consumed locker key cleanly with row-level lock to stop double-click duplicate refunds
            device = Device.objects.select_for_update().filter(customer=customer).first()
            imei = device.imei if device else None

            key_qs = DeviceKey.objects.select_for_update().filter(status=KeyStatus.ACTIVATED)
            if device and device.activation_key_id:
                key_obj = key_qs.filter(id=device.activation_key_id).first()
            else:
                key_obj = key_qs.filter(
                    Q(activated_for_customer=customer) | (Q(activated_on_device_id=imei) if imei else Q(pk__in=[]))
                ).first()

            refund_txn_id = None
            original_owner = None
            refunded_key_string = None

            if key_obj:
                # Duplicate refund guard: confirm no REFUNDED tx already recorded for this customer deletion
                already_refunded = KeyTransaction.objects.filter(
                    key=key_obj,
                    from_user=customer,
                    action=KeyAction.REFUNDED,
                ).exists()
                if already_refunded:
                    raise serializers.ValidationError({"detail": "Key refund has already been processed for this customer."})

                # Identify ORIGINAL key owner (the retailer/owner who spent the key on activation, NOT logged-in admin)
                activation_tx = KeyTransaction.objects.filter(
                    key=key_obj,
                    action=KeyAction.ACTIVATED,
                ).order_by('-timestamp', '-id').first()

                original_owner = (
                    (activation_tx.from_user if activation_tx and activation_tx.from_user else None)
                    or (device.retailer if device and device.retailer else None)
                    or key_obj.current_owner
                )
                if not original_owner:
                    raise serializers.ValidationError({"detail": "Unable to identify original key owner for refund. Customer deletion aborted."})

                # Atomically return key to original owner's available wallet
                key_obj.current_owner = original_owner
                key_obj.status = KeyStatus.AVAILABLE
                key_obj.activated_on_device_id = None
                key_obj.activated_for_customer = None
                key_obj.activated_at = None
                key_obj.save(update_fields=[
                    'current_owner', 'status', 'activated_on_device_id', 'activated_for_customer', 'activated_at'
                ])

                refund_tx = KeyTransaction.objects.create(
                    batch_id=uuid.uuid4(),
                    key=key_obj,
                    from_user=customer,
                    to_user=original_owner,
                    action=KeyAction.REFUNDED,
                    notes=f"Refunded 1 locker key on deletion of inactive customer #{customer.id} (IMEI: {imei or 'N/A'}) by Admin #{request.user.id}",
                )
                refund_txn_id = f"TXN-REF-{refund_tx.id:06d}"
                refunded_key_string = key_obj.key_string

            deleted_cust_id = customer.id
            deleted_username = customer.username

            AuditLog.objects.create(
                user=request.user,
                action="DELETED_INACTIVE_CUSTOMER_WITH_KEY_REFUND",
                ip_address=get_client_ip(request),
                details={
                    "admin_id": request.user.id,
                    "admin_username": request.user.username,
                    "customer_id": deleted_cust_id,
                    "customer_username": deleted_username,
                    "imei": imei,
                    "refunded_key": refunded_key_string,
                    "original_owner_id": original_owner.id if original_owner else None,
                    "original_owner_username": original_owner.username if original_owner else None,
                    "refund_transaction_id": refund_txn_id,
                    "deleted_at": timezone.now().isoformat(),
                },
            )

            customer.delete()

        return Response({
            "success": True,
            "message": f"Inactive customer '{deleted_username}' deleted permanently." + (
                f" 1 key ({refunded_key_string}) refunded to {original_owner.username}." if refunded_key_string else ""
            ),
            "deleted_customer_id": deleted_cust_id,
            "imei": imei,
            "refunded_keys_count": 1 if refunded_key_string else 0,
            "refunded_key_string": refunded_key_string,
            "original_key_owner": {
                "id": original_owner.id,
                "username": original_owner.username,
                "role": original_owner.role,
            } if original_owner else None,
            "refund_transaction_id": refund_txn_id,
        }, status=status.HTTP_200_OK)

    def _authorize_customer_edit(self, request, customer):
        role = getattr(request.user, 'role', '')
        if role in ('SUPER_ADMIN', 'STAFF_OPERATIONS', 'STAFF_SUPPORT'):
            return None
        if role == 'STAFF_VIEWER':
            return Response(
                {"detail": "Viewer staff accounts have read-only access."},
                status=status.HTTP_403_FORBIDDEN,
            )
        from devices.models import DeviceLockStatus
        device = customer.registered_devices.first()
        is_enrolled = bool(
            device and (
                getattr(device, 'is_activated', False)
                or device.status in [DeviceLockStatus.ACTIVE, DeviceLockStatus.LOCKED]
            )
        )
        if role == 'RETAILER' and is_enrolled:
            return Response(
                {"detail": "Customer information cannot be modified once the device is activated."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if is_enrolled or role in ('DISTRIBUTOR', 'SUB_DISTRIBUTOR', 'SUPER_DISTRIBUTOR'):
            return Response(
                {"detail": "Only Super Admin / Authorized Admin staff can edit customer details after enrollment."},
                status=status.HTTP_403_FORBIDDEN,
            )
        return None

    def _audit_customer_update(self, request, customer, before_snapshot):
        after_snapshot = {
            "name": f"{customer.first_name or ''} {customer.last_name or ''}".strip(),
            "mobile_number": customer.mobile_number,
            "alternate_mobile_number": customer.alternate_mobile_number,
            "customer_photo": customer.customer_photo.name if customer.customer_photo else None,
        }
        changed = {
            k: {"old": before_snapshot.get(k), "new": after_snapshot.get(k)}
            for k in after_snapshot
            if before_snapshot.get(k) != after_snapshot.get(k)
        }
        if changed:
            AuditLog.objects.create(
                user=request.user,
                action="ADMIN_EDITED_CUSTOMER_DETAILS",
                ip_address=get_client_ip(request),
                details={
                    "customer_id": customer.id,
                    "customer_code": customer.customer_code,
                    "changed_fields": changed,
                    "edited_by": request.user.username,
                    "edited_by_role": request.user.role,
                },
            )

    def partial_update(self, request, *args, **kwargs):
        customer = self.get_object()
        denied = self._authorize_customer_edit(request, customer)
        if denied:
            return denied
        before = {
            "name": f"{customer.first_name or ''} {customer.last_name or ''}".strip(),
            "mobile_number": customer.mobile_number,
            "alternate_mobile_number": customer.alternate_mobile_number,
            "customer_photo": customer.customer_photo.name if customer.customer_photo else None,
        }
        resp = super().partial_update(request, *args, **kwargs)
        customer.refresh_from_db()
        self._audit_customer_update(request, customer, before)
        return resp

    def update(self, request, *args, **kwargs):
        customer = self.get_object()
        denied = self._authorize_customer_edit(request, customer)
        if denied:
            return denied
        before = {
            "name": f"{customer.first_name or ''} {customer.last_name or ''}".strip(),
            "mobile_number": customer.mobile_number,
            "alternate_mobile_number": customer.alternate_mobile_number,
            "customer_photo": customer.customer_photo.name if customer.customer_photo else None,
        }
        resp = super().update(request, *args, **kwargs)
        customer.refresh_from_db()
        self._audit_customer_update(request, customer, before)
        return resp

    @action(detail=True, methods=['post', 'put', 'patch'], url_path='admin-edit')
    def admin_edit(self, request, pk=None):
        """
        Admin Panel - Edit Customer Details After Enrollment:
        PATCH/POST /api/customers/{id}/admin-edit/
        Editable fields: Customer Name (name/full_name/first_name/last_name),
        Mobile Number, Alternate Mobile Number, and Customer Photo (multipart or base64).
        Restricted strictly to Super Admin / Authorized Admin staff.
        """
        if getattr(request.user, 'role', '') not in ('SUPER_ADMIN', 'STAFF_OPERATIONS', 'STAFF_SUPPORT'):
            return Response(
                {"detail": "Only Super Admin or Authorized Admin Staff can edit customer details."},
                status=status.HTTP_403_FORBIDDEN,
            )

        customer = self.get_object()
        before = {
            "name": f"{customer.first_name or ''} {customer.last_name or ''}".strip(),
            "mobile_number": customer.mobile_number,
            "alternate_mobile_number": customer.alternate_mobile_number,
            "customer_photo": customer.customer_photo.name if customer.customer_photo else None,
        }

        payload = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
        allowed_fields = {}

        raw_name = (payload.get('full_name') or payload.get('name') or '').strip()
        if raw_name:
            parts = raw_name.split(' ', 1)
            allowed_fields['first_name'] = parts[0]
            allowed_fields['last_name'] = parts[1] if len(parts) > 1 else ''
        else:
            if 'first_name' in payload:
                allowed_fields['first_name'] = str(payload.get('first_name') or '').strip()
            if 'last_name' in payload:
                allowed_fields['last_name'] = str(payload.get('last_name') or '').strip()

        if 'mobile_number' in payload and payload.get('mobile_number') is not None:
            new_mob = str(payload.get('mobile_number')).strip()
            if not new_mob:
                return Response({"detail": "Customer mobile number cannot be empty."}, status=status.HTTP_400_BAD_REQUEST)
            allowed_fields['mobile_number'] = new_mob

        if 'alternate_mobile_number' in payload:
            allowed_fields['alternate_mobile_number'] = str(payload.get('alternate_mobile_number') or '').strip()

        # Photo via multipart FILES or base64 string
        new_photo = request.FILES.get('customer_photo') or request.FILES.get('photo')
        if not new_photo and isinstance(payload.get('customer_photo') or payload.get('photo'), str):
            raw_b64 = payload.get('customer_photo') or payload.get('photo')
            if raw_b64.strip():
                import base64
                from django.core.files.base import ContentFile
                try:
                    format_ext = 'jpg'
                    if ';base64,' in raw_b64:
                        header, b64_data = raw_b64.split(';base64,', 1)
                        if 'png' in header:
                            format_ext = 'png'
                        elif 'webp' in header:
                            format_ext = 'webp'
                    else:
                        b64_data = raw_b64
                    decoded = base64.b64decode(b64_data)
                    new_photo = ContentFile(decoded, name=f"cust_{customer.id}_photo.{format_ext}")
                except Exception:
                    return Response({"detail": "Invalid base64 image data provided."}, status=status.HTTP_400_BAD_REQUEST)

        if new_photo:
            old_photo = customer.customer_photo
            if old_photo and getattr(old_photo, 'path', None) and os.path.isfile(old_photo.path):
                try:
                    os.remove(old_photo.path)
                except Exception:
                    pass
            customer.customer_photo = new_photo

        for attr, val in allowed_fields.items():
            setattr(customer, attr, val)
        customer.save()
        self._audit_customer_update(request, customer, before)

        serializer = self.get_serializer(customer)
        return Response({
            "success": True,
            "message": "Customer details updated successfully.",
            "customer": serializer.data,
        }, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get'], url_path='loan-providers')
    def loan_providers(self, request):
        """
        Returns all Loan Providers / Financiers matching the mobile app dropdown.
        """
        from devices.models import LoanProvider
        providers = [
            {"code": code, "name": label}
            for code, label in LoanProvider.choices
        ]
        return Response({"loan_providers": providers})

    @action(detail=False, methods=['post'], url_path='enroll')
    def enroll(self, request):
        """
        Step 1: Customer & Device Onboarding (Screen: Customer Device Details).
        Saves Customer basic info, photo, signature, Device IMEI, Loan Provider, 
        and activates Token Key. (EMI is attached in Step 2 via /api/devices/{id}/attach-emi/).
        """
        data = request.data
        user = request.user

        # 1. Customer Details
        full_name = data.get('full_name', '').strip()
        mobile_number = data.get('mobile_number', '').strip()
        if not full_name or not mobile_number:
            return Response(
                {"detail": "Fields 'full_name' and 'mobile_number' are required."},
                status=status.HTTP_400_BAD_REQUEST
            )

        name_parts = full_name.split(' ', 1)
        first_name = name_parts[0]
        last_name = name_parts[1] if len(name_parts) > 1 else ''

        username, email = build_unique_customer_username(
            email=data.get('email', ''),
            mobile_number=mobile_number,
        )
        password = data.get('password') or (f"PL@{mobile_number[-4:]}" if len(mobile_number) >= 4 else "PL@1234")

        # 2. Device & Loan Details
        from devices.models import Device, DeviceCategory, OSType, DeviceScannerState, DeviceLockStatus, LockProvider
        from devices.imei_lookup import lookup_imei
        from keys.models import DeviceKey, KeyStatus, KeyAction, KeyTransaction

        os_type_input = str(data.get('os_type') or '').upper()
        device_type_input = str(data.get('device_type') or '').upper()
        brand_input = str(data.get('brand') or '').upper()
        serial_number = (data.get('serial_number') or data.get('serialNumber') or '').strip()
        imei = data.get('imei', '').strip()

        is_ios = (os_type_input == 'IOS') or (device_type_input == 'IOS') or (brand_input == 'APPLE')

        client_brand = data.get('brand') or data.get('device_brand') or data.get('phone_brand')
        client_model = data.get('model') or data.get('device_model') or data.get('phone_model') or data.get('model_name')
        client_device_name = data.get('device_name') or data.get('phone_name')

        if is_ios:
            if not serial_number and not imei:
                return Response(
                    {"detail": "Field 'serial_number' is required for iOS device enrollment."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            if not imei:
                imei = serial_number
            os_type = OSType.IOS
            brand = client_brand or 'Apple'
            model = client_model or 'iPhone'
            device_category = DeviceCategory.MOBILE
            device_state = data.get('device_state', DeviceScannerState.NEW)
            device_name = client_device_name or f"{brand} {model}".strip()
            lock_provider = LockProvider.APPLE_MDM
        else:
            if not imei:
                return Response(
                    {"detail": "Field 'imei' is required for device enrollment."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            from devices.imei_lookup import lookup_imei, is_placeholder_device_name
            detected = lookup_imei(imei)
            if client_brand and not is_placeholder_device_name(brand=client_brand):
                brand = str(client_brand).strip()
            elif detected.get('is_identified'):
                brand = detected.get('brand', 'Android')
            else:
                brand = detected.get('brand', 'Android')

            # Real model prioritization: strictly use client-sent model if provided; do NOT let TAC guess overwrite it
            if client_model and not is_placeholder_device_name(model=client_model):
                model = str(client_model).strip()
            elif detected.get('is_identified'):
                model = detected.get('model', '')
            else:
                model = ''

            device_category = data.get('device_category') or detected.get('device_category', DeviceCategory.MOBILE)
            os_type = data.get('os_type') or detected.get('os_type', OSType.ANDROID)
            device_state = data.get('device_state', DeviceScannerState.NEW)
            if client_device_name and not is_placeholder_device_name(device_name=client_device_name):
                device_name = str(client_device_name).strip()
            elif model:
                device_name = f"{brand} {model}".strip()
            else:
                device_name = f"{brand} ({imei[-4:]})".strip()
            lock_provider = data.get('lock_provider')
            if not lock_provider:
                mdm_type = (data.get('mdm_type') or '').upper()
                if mdm_type == 'DLC':
                    lock_provider = LockProvider.ROCKETPAY
                elif mdm_type == 'DPC':
                    lock_provider = LockProvider.PARTNER_MDM
                elif os_type == OSType.IOS:
                    lock_provider = LockProvider.APPLE_MDM
                else:
                    lock_provider = LockProvider.ROCKETPAY if os_type == OSType.ANDROID else LockProvider.OWN_AGENT

        loan_provider = data.get('loan_provider', 'NO_LOAN_CASH')
        loan_provider_other = data.get('loan_provider_other', '')
        loan_account_number = data.get('loan_account_number', '')

        # Check existing IMEI or Serial Number
        if Device.objects.filter(imei=imei).exists():
            return Response(
                {"detail": f"A device with IMEI/ID {imei} is already registered in the system."},
                status=status.HTTP_400_BAD_REQUEST
            )
        if serial_number and Device.objects.filter(serial_number=serial_number).exists():
            return Response(
                {"detail": f"A device with Serial Number {serial_number} is already registered in the system."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # 3. Check Activation Key / Service Key Balance
        key_string = (data.get('activation_key_string') or '').strip()
        key_obj = None
        if key_string:
            key_obj = DeviceKey.objects.filter(key_string=key_string).first()
            if not key_obj:
                return Response({"detail": f"Activation key '{key_string}' not found."}, status=status.HTTP_404_NOT_FOUND)
            if key_obj.status != KeyStatus.AVAILABLE:
                return Response({"detail": f"Activation key '{key_string}' is already {key_obj.status}."}, status=status.HTTP_400_BAD_REQUEST)
            if user.role != 'SUPER_ADMIN' and key_obj.current_owner != user:
                return Response({"detail": "You do not own this activation key."}, status=status.HTTP_403_FORBIDDEN)
        else:
            from keys.services import (
                resolve_service_code,
                get_service_balance_info,
                get_service_key_queryset,
            )
            service_code = resolve_service_code(
                service=data.get('service') or data.get('service_code'),
                mdm_type=data.get('mdm_type'),
                lock_provider=lock_provider,
                os_type=os_type,
                device_category=device_category,
            )
            if user.role != 'SUPER_ADMIN':
                balance_info = get_service_balance_info(user, service_code)
                if balance_info['available_balance'] <= 0:
                    return Response(
                        {
                            "detail": balance_info["message"],
                            "error_code": "ZERO_KEY_BALANCE",
                            **balance_info,
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                key_obj = get_service_key_queryset(user, service_code).order_by('id').first()

        # Item 12: Check Approved Phone Models (TAC list for Android)
        if not is_ios:
            tac = imei[:8]
            from devices.models import ApprovedDeviceTAC
            from accounts.models import PlatformSettings
            ps = PlatformSettings.get_settings()
            current_env = 'STAGING' if ('staging' in (ps.rocketpay_base_url or '').lower()) else 'PRODUCTION'
            
            if ApprovedDeviceTAC.objects.filter(environment__in=[current_env, 'ALL'], active=True).exists():
                is_approved = ApprovedDeviceTAC.objects.filter(
                    tac=tac,
                    environment__in=[current_env, 'ALL'],
                    active=True
                ).exists()
                if not is_approved:
                    return Response(
                        {"detail": f"Device model with TAC '{tac}' is not in the approved list for {current_env}. Enrolment rejected."},
                        status=status.HTTP_400_BAD_REQUEST
                    )

        # Item 9: Enrolment Order - save device first in atomic transaction, then enrol with MDM, roll back if fails
        with transaction.atomic():
            # Option A: Always create a fresh Customer record per enrollment (duplicate customer mobile_number allowed)
            customer = User.objects.create(
                username=username,
                email=email,
                first_name=first_name,
                last_name=last_name,
                mobile_number=mobile_number,
                alternate_mobile_number=data.get('alternate_mobile_number', ''),
                address=data.get('address', ''),
                city=data.get('city', ''),
                state=data.get('state', ''),
                pincode=data.get('pincode', ''),
                role='CUSTOMER',
                parent=user,
                is_active=True
            )
            customer.set_password(password)
            customer.customer_code = f"PR-{customer.id:04d}"
            customer.save(update_fields=['customer_code'])

            # Handle files (photo, signature - multipart or base64)
            if 'customer_photo' in request.FILES:
                customer.customer_photo = request.FILES['customer_photo']
            if 'customer_signature' in request.FILES:
                customer.customer_signature = request.FILES['customer_signature']
            elif isinstance(data.get('customer_signature'), str) and data.get('customer_signature').strip():
                import base64
                from django.core.files.base import ContentFile
                raw_sig = data.get('customer_signature').strip()
                try:
                    sig_ext = 'png'
                    if ';base64,' in raw_sig:
                        hdr, b64_sig = raw_sig.split(';base64,', 1)
                        if 'jpeg' in hdr or 'jpg' in hdr:
                            sig_ext = 'jpg'
                    else:
                        b64_sig = raw_sig
                    customer.customer_signature = ContentFile(base64.b64decode(b64_sig), name=f"cust_{customer.id}_sig.{sig_ext}")
                except Exception:
                    pass
            customer.save()

            # Create Device in DB first
            retailer_wallpaper_url = getattr(user, 'default_wallpaper_url', None) if lock_provider != LockProvider.ROCKETPAY else None
            device = Device.objects.create(
                customer=customer,
                retailer=user,
                device_category=device_category,
                os_type=os_type,
                device_state=device_state,
                imei=imei,
                secondary_imei=data.get('secondary_imei', '') or data.get('imei2', ''),
                serial_number=serial_number,
                brand=brand,
                model=model,
                device_name=device_name,
                loan_provider=loan_provider,
                loan_provider_other=loan_provider_other,
                loan_account_number=loan_account_number,
                activation_key=key_obj,
                status=DeviceLockStatus.INACTIVE,
                is_activated=False,
                lock_provider=lock_provider,
                provider_status='PENDING',
                custom_wallpaper_url=retailer_wallpaper_url,
                wallpaper_locked=bool(retailer_wallpaper_url),
                wallpaper_history=[retailer_wallpaper_url] if retailer_wallpaper_url else []
            )

            # Enrol with RocketPay if lock_provider is ROCKETPAY
            rp_device_id = None
            qr_code_data = None
            qr_codes_data = {}
            if lock_provider == LockProvider.ROCKETPAY:
                from devices.services.rocketpay_service import RocketPayService
                mdm_type = data.get('mdm_type', 'DLC').upper()
                frp_email = data.get('frp_email') or data.get('google_account_email', '')
                is_running = (device_state == DeviceScannerState.RUNNING)

                rp_result = RocketPayService.enroll_device(
                    device=device,
                    customer_name=full_name,
                    customer_mobile=mobile_number,
                    retailer_name=getattr(user, 'business_name', '') or user.username,
                    user=user,
                    mdm_type=mdm_type,
                    frp_email=frp_email,
                    is_running=is_running
                )
                if not rp_result.get('success'):
                    transaction.set_rollback(True)
                    return Response(
                        {"detail": f"RocketPay DLC enrollment failed: {rp_result.get('error')}. Device and customer registration rolled back."},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                rp_device_id = rp_result.get('provider_device_id')
                qr_code_data = rp_result.get('qr_code_data')
                device.provider_device_id = rp_device_id
                device.provider_status = rp_result.get('provider_status', 'PENDING')
                if qr_code_data:
                    device.qr_code_url = qr_code_data
                    device.qr_codes = {"qr_service_app": qr_code_data}
                    device.save(update_fields=['provider_device_id', 'provider_status', 'qr_code_url', 'qr_codes'])
                else:
                    device.save(update_fields=['provider_device_id', 'provider_status'])
            elif lock_provider == LockProvider.PARTNER_MDM:
                from devices.services.partner_mdm_service import PartnerMDMService
                loan_data = {}
                if data.get('monthly_emi') or data.get('number_of_emi') or data.get('emi_months'):
                    loan_data = {
                        'device_price': data.get('device_price') or data.get('price'),
                        'down_payment': data.get('down_payment', 0),
                        'processing_fee': data.get('processing_fee', 0),
                        'number_of_emi': data.get('number_of_emi') or data.get('emi_months'),
                        'monthly_emi': data.get('monthly_emi'),
                        'first_emi_date': data.get('first_emi_date')
                    }
                pm_result = PartnerMDMService.enroll_device(
                    device=device,
                    customer_name=full_name,
                    customer_mobile=mobile_number,
                    customer_address=data.get('address', ''),
                    loan_data=loan_data,
                    user=user
                )
                if not pm_result.get('success'):
                    transaction.set_rollback(True)
                    return Response(
                        {"detail": f"Partner MDM enrollment failed: {pm_result.get('error')}. Device and customer registration rolled back."},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                rp_device_id = pm_result.get('provider_device_id')
                qr_code_data = pm_result.get('qr_code_url')
                qr_codes_data = pm_result.get('qr_codes') or {}
                device.provider_device_id = str(rp_device_id)
                device.provider_status = pm_result.get('provider_status', 'PENDING')
                device.qr_code_url = qr_code_data
                device.qr_codes = qr_codes_data
                device.save(update_fields=['provider_device_id', 'provider_status', 'qr_code_url', 'qr_codes'])
            elif lock_provider == LockProvider.APPLE_MDM:
                from devices.services.apple_mdm import AppleMDMService
                
                # Enroll iPhone into Apple MDM via Loksiz v1.4
                apple_res = AppleMDMService.add_device(
                    imei=imei,
                    serial_number=serial_number or imei,
                    customer_name=full_name,
                    customer_mobile=mobile_number,
                    customer_email=email,
                    imei2=data.get('secondary_imei') or data.get('imei2')
                )
                if apple_res.get('error') != 0:
                    transaction.set_rollback(True)
                    err_msg = apple_res.get('msg') or apple_res.get('message') or "Apple MDM enrollment failed."
                    return Response(
                        {"detail": f"Apple MDM enrollment failed: {err_msg}", "details": apple_res},
                        status=status.HTTP_400_BAD_REQUEST
                    )

                device_reg_num = (apple_res.get('data') or {}).get('deviceRegNum') or ''
                rp_device_id = device_reg_num
                device.provider_device_id = str(device_reg_num) if device_reg_num else device.provider_device_id
                device.provider_status = 'PENDING'
                device.save(update_fields=['provider_device_id', 'provider_status'])

                if device_reg_num and (data.get('monthly_emi') or data.get('number_of_emi') or data.get('emi_months') or data.get('tenure')):
                    try:
                        AppleMDMService.add_emi_details(
                            device_reg_num=device_reg_num,
                            loan_no=loan_account_number or f"LOAN-{device.id}",
                            finance_type_bank=loan_provider or "Prime Locker",
                            product_price=float(data.get('product_price') or data.get('device_price') or data.get('price') or 15000),
                            down_payment=float(data.get('down_payment', 0)),
                            balance_amount=float(data.get('balance_amount') or (float(data.get('product_price') or data.get('device_price') or 15000) - float(data.get('down_payment', 0)))),
                            tenure=int(data.get('tenure') or data.get('number_of_emi') or data.get('emi_months') or 6),
                            per_month_emi=float(data.get('monthly_emi', 2000)),
                            due_date=str(data.get('first_emi_date') or timezone.localdate()),
                            tenure_type="MONTHLY"
                        )
                    except Exception as exc:
                        logger.warning(f"Failed to push initial Apple MDM EMI details: {exc}")

            # Activate Key if present
            if key_obj:
                key_obj.status = KeyStatus.ACTIVATED
                key_obj.activated_on_device_id = imei
                key_obj.activated_for_customer = customer
                key_obj.activated_at = timezone.now()
                key_obj.save()

                KeyTransaction.objects.create(
                    key=key_obj,
                    from_user=user,
                    to_user=customer,
                    action=KeyAction.ACTIVATED
                )

            AuditLog.objects.create(
                user=user,
                action="ENROLLED_CUSTOMER_DEVICE",
                ip_address=get_client_ip(request),
                details={
                    "customer_id": customer.id,
                    "device_id": device.id,
                    "imei": device.imei,
                    "loan_provider": loan_provider,
                    "lock_provider": lock_provider,
                    "provider_device_id": rp_device_id
                }
            )

        photo_url = request.build_absolute_uri(customer.customer_photo.url) if customer.customer_photo else None
        sig_url = request.build_absolute_uri(customer.customer_signature.url) if customer.customer_signature else None

        if not getattr(customer, 'customer_code', None):
            customer.customer_code = f"PR-{customer.id:04d}"
            customer.save(update_fields=['customer_code'])

        # Auto-generate & store Customer Enrollment Agreement PDF inside Customer Documents
        raw_consent = data.get('consent_accepted')
        if raw_consent is None:
            consent_accepted = True
        elif isinstance(raw_consent, str):
            consent_accepted = raw_consent.lower() in ('true', '1', 'yes')
        else:
            consent_accepted = bool(raw_consent)

        from accounts.services.agreement_pdf_service import create_or_update_customer_agreement
        agreement_obj = create_or_update_customer_agreement(
            customer=customer,
            device=device,
            retailer=user,
            signature_file=None,
            consent_accepted=consent_accepted,
            ip_address=get_client_ip(request),
            actor=user,
        )
        agr_url = request.build_absolute_uri(f"/api/customers/{customer.id}/agreement/")
        agr_pdf_url = request.build_absolute_uri(f"/api/customers/{customer.id}/agreement-pdf/")

        return Response({
            "message": "Customer and device successfully enrolled. You can now attach an EMI plan in the next step.",
            "customer": {
                "id": customer.id,
                "customer_id": customer.customer_code,
                "customer_code": customer.customer_code,
                "name": f"{customer.first_name} {customer.last_name}".strip(),
                "mobile_number": customer.mobile_number,
                "alternate_mobile_number": customer.alternate_mobile_number,
                "email": customer.email,
                "customer_photo": photo_url,
                "customer_signature": sig_url,
            },
            "agreement": {
                "id": agreement_obj.id,
                "agreement_number": agreement_obj.agreement_number,
                "status": agreement_obj.status,
                "consent_accepted": agreement_obj.consent_accepted,
                "consent_at": agreement_obj.consent_at,
                "agreement_url": agr_url,
                "agreement_pdf_url": agr_pdf_url,
            },
            "documents": {
                "customer_photo": photo_url,
                "customer_signature": sig_url,
                "agreement_id": agreement_obj.id,
                "agreement_number": agreement_obj.agreement_number,
                "agreement_status": agreement_obj.status,
                "agreement_url": agr_url,
                "agreement_pdf_url": agr_pdf_url,
            },
            "device": {
                "id": device.id,
                "imei": device.imei,
                "serial_number": device.serial_number,
                "brand": device.brand,
                "model": device.model,
                "device_name": device.device_name,
                "device_category": device.device_category,
                "os_type": device.os_type,
                "device_state": device.device_state,
                "loan_provider": device.loan_provider,
                "loan_provider_display": device.get_loan_provider_display(),
                "loan_account_number": device.loan_account_number,
                "status": device.status,
                "emi_schedule_exists": False,
                "emi_schedule": None,
                "lock_provider": device.lock_provider,
                "provider_device_id": device.provider_device_id,
                "provider_status": device.provider_status,
                "qr_code_data": qr_code_data,
                "qr_codes": qr_codes_data,
                "qr_service_app": (qr_codes_data.get('qr_service_app') if isinstance(qr_codes_data, dict) else None) or qr_code_data,
                "qr_running_device": qr_codes_data.get('qr_running_device') if isinstance(qr_codes_data, dict) else None,
                "offline_unlock_code": device.offline_unlock_code,
                "activation_key": key_obj.key_string if key_obj else None,
                "retailer_name": (device.retailer.business_name or device.retailer.get_full_name() or device.retailer.username) if device.retailer else "",
                "retailer_phone": (device.retailer.store_phone or device.retailer.mobile_number or "") if device.retailer else "",
                "customer_name": (device.customer.get_full_name() or device.customer.username) if device.customer else ""
            },
            "next_step": {
                "action": "ATTACH_EMI_PLAN",
                "endpoint": f"/api/devices/{device.id}/attach-emi/",
                "method": "POST"
            }
        }, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='reset-password')
    def reset_password(self, request, pk=None):
        """
        Store / Retailer resets a customer's password (POST /api/customers/{id}/reset-password/).
        Accessible by Retailer (owner of the customer), upline Distributors, or Super Admin/Staff.
        """
        customer = self.get_object()
        return self._do_customer_password_reset(customer, request)

    @action(detail=False, methods=['post'], url_path='reset-password')
    def reset_customer_password(self, request):
        """
        Store / Retailer resets customer password by mobile or customer_id (POST /api/customers/reset-password/).
        Accepts: customer_id, mobile_number, or username in request body.
        """
        customer_id = request.data.get('customer_id') or request.data.get('id')
        mobile_number = request.data.get('mobile_number', '').strip()
        username = request.data.get('username', '').strip()

        customer = None
        if customer_id:
            customer = User.objects.filter(id=customer_id, role='CUSTOMER').first()
        elif mobile_number:
            customer = User.objects.filter(mobile_number=mobile_number, role='CUSTOMER').first()
            if not customer and mobile_number.startswith('+91'):
                customer = User.objects.filter(mobile_number=mobile_number[3:], role='CUSTOMER').first()
            elif not customer and len(mobile_number) == 10 and mobile_number.isdigit():
                customer = User.objects.filter(mobile_number=f"+91{mobile_number}", role='CUSTOMER').first()
        elif username:
            customer = User.objects.filter(username=username, role='CUSTOMER').first()

        if not customer:
            return Response(
                {"error": "Customer account not found. Please provide a valid customer_id, mobile_number, or username."},
                status=status.HTTP_404_NOT_FOUND
            )

        return self._do_customer_password_reset(customer, request)

    def _do_customer_password_reset(self, customer, request):
        new_password = request.data.get('new_password', '')
        success, data, status_code = execute_admin_password_reset(
            customer, request.user, request=request, new_password=new_password
        )
        return Response(data, status=status_code)

    def _authorize_agreement_access(self, user, customer):
        from .models import is_company_user
        if is_company_user(user) or user.role == 'SUPER_ADMIN':
            return True
        if customer == user:
            return True
        return customer in user.get_all_subordinates()

    @action(detail=True, methods=['post'], url_path='sign-agreement')
    def sign_agreement(self, request, pk=None):
        """
        Records Customer Consent + Digital Signature and regenerates the permanent PDF
        saved inside Customer Documents:
        POST /api/customers/{id}/sign-agreement/
        """
        customer = self.get_object()
        if not self._authorize_agreement_access(request.user, customer):
            return Response({"detail": "You do not have permission to sign this agreement."}, status=status.HTTP_403_FORBIDDEN)

        raw_consent = request.data.get('consent_accepted')
        if raw_consent is None:
            consent_accepted = True
        elif isinstance(raw_consent, str):
            consent_accepted = raw_consent.lower() in ('true', '1', 'yes')
        else:
            consent_accepted = bool(raw_consent)

        if not consent_accepted:
            return Response({"detail": "Customer consent must be accepted to sign the agreement."}, status=status.HTTP_400_BAD_REQUEST)

        sig_file = request.FILES.get('customer_signature') or request.FILES.get('signature')
        if not sig_file and isinstance(request.data.get('customer_signature') or request.data.get('signature'), str):
            raw_b64 = (request.data.get('customer_signature') or request.data.get('signature')).strip()
            if raw_b64:
                import base64
                from django.core.files.base import ContentFile
                try:
                    ext = 'png'
                    if ';base64,' in raw_b64:
                        hdr, b64_str = raw_b64.split(';base64,', 1)
                        if 'jpg' in hdr or 'jpeg' in hdr:
                            ext = 'jpg'
                    else:
                        b64_str = raw_b64
                    sig_file = ContentFile(base64.b64decode(b64_str), name=f"cust_{customer.id}_sig.{ext}")
                except Exception:
                    return Response({"detail": "Invalid base64 signature data provided."}, status=status.HTTP_400_BAD_REQUEST)

        if sig_file:
            customer.customer_signature = sig_file
            customer.save(update_fields=['customer_signature'])

        from accounts.services.agreement_pdf_service import create_or_update_customer_agreement
        device = customer.registered_devices.order_by('-created_at').first()
        agreement = create_or_update_customer_agreement(
            customer=customer,
            device=device,
            retailer=customer.parent,
            signature_file=None,
            consent_accepted=True,
            ip_address=get_client_ip(request),
            actor=request.user,
        )
        return Response({
            "success": True,
            "message": "Customer consent and digital signature saved; Agreement PDF updated.",
            "agreement_id": agreement.id,
            "agreement_number": agreement.agreement_number,
            "status": agreement.status,
            "consent_accepted": agreement.consent_accepted,
            "consent_at": agreement.consent_at,
            "agreement_url": request.build_absolute_uri(f"/api/customers/{customer.id}/agreement/"),
            "agreement_pdf_url": request.build_absolute_uri(f"/api/customers/{customer.id}/agreement-pdf/"),
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['get'], url_path='agreement')
    def agreement(self, request, pk=None):
        """
        View Customer Enrollment Agreement details (or download PDF with ?download=pdf):
        GET /api/customers/{id}/agreement/
        """
        customer = self.get_object()
        if not self._authorize_agreement_access(request.user, customer):
            return Response({"detail": "You do not have permission to view this agreement."}, status=status.HTTP_403_FORBIDDEN)

        from accounts.models import CustomerAgreement
        from accounts.services.agreement_pdf_service import create_or_update_customer_agreement
        agr = CustomerAgreement.objects.filter(customer=customer).order_by('-created_at').first()
        if not agr or not agr.agreement_pdf:
            device = customer.registered_devices.order_by('-created_at').first()
            agr = create_or_update_customer_agreement(
                customer=customer,
                device=device,
                retailer=customer.parent,
                consent_accepted=True,
                ip_address=get_client_ip(request),
                actor=request.user,
            )

        if str(request.query_params.get('download', '')).lower() == 'pdf':
            return self._stream_customer_agreement_pdf(agr)

        return Response({
            "agreement_id": agr.id,
            "agreement_number": agr.agreement_number,
            "status": agr.status,
            "consent_accepted": agr.consent_accepted,
            "consent_at": agr.consent_at,
            "customer_id": customer.id,
            "customer_name": f"{customer.first_name or ''} {customer.last_name or ''}".strip() or customer.username,
            "mobile_number": customer.mobile_number,
            "retailer_name": (agr.retailer.business_name or agr.retailer.get_full_name()) if agr.retailer else None,
            "device_imei": agr.device.imei if agr.device else None,
            "agreement_pdf_url": request.build_absolute_uri(f"/api/customers/{customer.id}/agreement-pdf/"),
            "created_at": agr.created_at,
        })

    @action(detail=True, methods=['get'], url_path='agreement-pdf')
    def agreement_pdf(self, request, pk=None):
        """
        Direct PDF download of Customer Enrollment Agreement saved in Customer Documents:
        GET /api/customers/{id}/agreement-pdf/
        """
        customer = self.get_object()
        if not self._authorize_agreement_access(request.user, customer):
            return Response({"detail": "You do not have permission to download this agreement."}, status=status.HTTP_403_FORBIDDEN)

        from accounts.models import CustomerAgreement
        from accounts.services.agreement_pdf_service import create_or_update_customer_agreement
        agr = CustomerAgreement.objects.filter(customer=customer).order_by('-created_at').first()
        if not agr or not agr.agreement_pdf:
            device = customer.registered_devices.order_by('-created_at').first()
            agr = create_or_update_customer_agreement(
                customer=customer,
                device=device,
                retailer=customer.parent,
                consent_accepted=True,
                ip_address=get_client_ip(request),
                actor=request.user,
            )
        return self._stream_customer_agreement_pdf(agr)

    def _stream_customer_agreement_pdf(self, agr):
        from django.http import HttpResponse
        from accounts.services.agreement_pdf_service import render_customer_agreement_pdf_bytes
        if agr.agreement_pdf and getattr(agr.agreement_pdf, 'path', None) and os.path.isfile(agr.agreement_pdf.path):
            with open(agr.agreement_pdf.path, 'rb') as f:
                pdf_bytes = f.read()
        else:
            pdf_bytes = render_customer_agreement_pdf_bytes(agr)
        resp = HttpResponse(pdf_bytes, content_type='application/pdf')
        resp['Content-Disposition'] = f'inline; filename="Agreement_{agr.agreement_number}.pdf"'
        return resp

    @action(detail=True, methods=['post', 'put', 'patch', 'delete'], url_path='edit-photo')
    def edit_photo(self, request, pk=None):
        """
        Customer Photo Edit Option for Admin and Authorized Managers.
        Endpoint: POST/PUT/PATCH/DELETE /api/customers/{id}/edit-photo/
        Accepts: multipart/form-data with 'customer_photo' (or 'photo') OR base64 image string.
        DELETE: Clears customer photo.
        Super Admin / Company Admin can edit at any time.
        """
        customer = self.get_object()
        user = request.user

        # Permission check:
        # Super Admin and Company Admin have unrestricted permission to edit customer photo.
        from .models import is_company_user
        if not is_company_user(user):
            if user.role != 'SUPER_ADMIN':
                if user.role == 'RETAILER':
                    from devices.models import DeviceLockStatus
                    device = customer.registered_devices.first()
                    if device and (getattr(device, 'is_activated', False) or device.status in [DeviceLockStatus.ACTIVE, DeviceLockStatus.LOCKED]):
                        return Response(
                            {"detail": "Customer photo cannot be modified once the device is activated."},
                            status=status.HTTP_400_BAD_REQUEST
                        )
                # Check hierarchy
                if customer != user and customer not in user.get_all_subordinates():
                    return Response(
                        {"detail": "You do not have permission to edit this customer's photo."},
                        status=status.HTTP_403_FORBIDDEN
                    )

        # Handle DELETE: remove photo
        if request.method == 'DELETE':
            if customer.customer_photo:
                try:
                    if hasattr(customer.customer_photo, 'path') and os.path.isfile(customer.customer_photo.path):
                        os.remove(customer.customer_photo.path)
                except Exception:
                    pass
                customer.customer_photo = None
                customer.save(update_fields=['customer_photo'])

                AuditLog.objects.create(
                    user=user,
                    action="CUSTOMER_PHOTO_REMOVED",
                    ip_address=get_client_ip(request),
                    details={
                        "customer_id": customer.id,
                        "customer_code": customer.customer_code,
                        "removed_by": user.username,
                        "role": user.role
                    }
                )

            return Response({
                "success": True,
                "message": "Customer photo removed successfully.",
                "customer_id": customer.id,
                "customer_photo": None
            }, status=status.HTTP_200_OK)

        # Handle POST/PUT/PATCH: upload or replace photo
        new_photo = request.FILES.get('customer_photo') or request.FILES.get('photo') or request.FILES.get('image')
        
        # Support base64 image string in request.data if not sent as multipart file
        if not new_photo and isinstance(request.data.get('customer_photo') or request.data.get('photo'), str):
            raw_b64 = request.data.get('customer_photo') or request.data.get('photo')
            import base64
            from django.core.files.base import ContentFile
            try:
                format_ext = 'jpg'
                if ';base64,' in raw_b64:
                    header, b64_data = raw_b64.split(';base64,', 1)
                    if 'png' in header:
                        format_ext = 'png'
                    elif 'webp' in header:
                        format_ext = 'webp'
                else:
                    b64_data = raw_b64
                decoded_file = base64.b64decode(b64_data)
                filename = f"cust_{customer.id}_photo.{format_ext}"
                new_photo = ContentFile(decoded_file, name=filename)
            except Exception:
                return Response(
                    {"detail": "Invalid base64 image data provided."},
                    status=status.HTTP_400_BAD_REQUEST
                )

        if not new_photo:
            return Response(
                {"detail": "No photo file provided. Please send 'customer_photo' as multipart form-data or base64 string."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Validate file extension
        valid_extensions = ['.jpg', '.jpeg', '.png', '.webp', '.bmp']
        ext = os.path.splitext(new_photo.name)[1].lower() if new_photo.name else '.jpg'
        content_type = getattr(new_photo, 'content_type', '') or ''
        if ext not in valid_extensions and not content_type.startswith('image/'):
            return Response(
                {"detail": f"Invalid image format '{ext}'. Allowed formats: JPG, JPEG, PNG, WEBP, BMP."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Remove previous photo file from disk if present
        old_photo = customer.customer_photo
        if old_photo:
            try:
                if hasattr(old_photo, 'path') and os.path.isfile(old_photo.path):
                    os.remove(old_photo.path)
            except Exception:
                pass

        customer.customer_photo = new_photo
        customer.save(update_fields=['customer_photo'])

        AuditLog.objects.create(
            user=user,
            action="CUSTOMER_PHOTO_UPDATED",
            ip_address=get_client_ip(request),
            details={
                "customer_id": customer.id,
                "customer_code": customer.customer_code,
                "customer_name": f"{customer.first_name} {customer.last_name}".strip(),
                "photo_name": getattr(new_photo, 'name', 'updated_photo'),
                "updated_by": user.username,
                "updated_by_role": user.role
            }
        )

        photo_url = request.build_absolute_uri(customer.customer_photo.url) if request else customer.customer_photo.url
        sig_url = request.build_absolute_uri(customer.customer_signature.url) if customer.customer_signature and request else (customer.customer_signature.url if customer.customer_signature else None)

        contract = getattr(customer, 'emi_contracts', None) and customer.emi_contracts.first()
        agr_url = None
        agr_pdf_url = None
        if contract:
            from django.urls import reverse
            try:
                base_agr = reverse('customeremicontract-agreement', kwargs={'pk': contract.pk})
                base_pdf = reverse('customeremicontract-agreement-pdf', kwargs={'pk': contract.pk})
                agr_url = request.build_absolute_uri(base_agr) if request else base_agr
                agr_pdf_url = request.build_absolute_uri(base_pdf) if request else base_pdf
            except Exception:
                agr_url = f"/api/emi/contracts/{contract.pk}/agreement/"
                agr_pdf_url = f"/api/emi/contracts/{contract.pk}/agreement-pdf/"

        return Response({
            "success": True,
            "message": "Customer photo updated successfully.",
            "customer_id": customer.id,
            "customer_code": customer.customer_code,
            "customer_name": f"{customer.first_name} {customer.last_name}".strip() or customer.username,
            "customer_photo": photo_url,
            "documents": {
                "customer_photo": photo_url,
                "customer_signature": sig_url,
                "agreement_url": agr_url,
                "agreement_pdf_url": agr_pdf_url
            }
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post', 'put', 'patch', 'delete'], url_path='photo')
    def photo(self, request, pk=None):
        """Alias for edit-photo endpoint."""
        return self.edit_photo(request, pk)

def _normalize_indian_mobile_candidates(raw):
    """Return canonical Indian mobile variants only when raw is a valid 10-digit (or 0/91/+91-prefixed) phone."""
    import re
    cleaned = str(raw or '').strip()
    if not cleaned or not re.fullmatch(r'[\d\s+\-()]+', cleaned):
        return []
    digits = ''.join(ch for ch in cleaned if ch.isdigit())
    if len(digits) == 10:
        last10 = digits
    elif len(digits) == 11 and digits.startswith('0'):
        last10 = digits[1:]
    elif len(digits) == 12 and digits.startswith('91'):
        last10 = digits[2:]
    else:
        return []
    return [
        last10,
        f'+91{last10}',
        f'91{last10}',
        f'0{last10}',
        f'+91 {last10}',
        f'+91 {last10[:5]} {last10[5:]}',
    ]


def _find_user_by_identifier(identifier, include_customer=True):
    """Resolve a user by username, email, or normalized mobile number (preferring non-CUSTOMER roles on shared numbers)."""
    raw = (identifier or '').strip()
    if not raw:
        return None
    base_qs = User.objects.all() if include_customer else User.objects.exclude(role='CUSTOMER')
    non_customer_first = models.Case(
        models.When(role='CUSTOMER', then=1),
        default=0,
        output_field=models.IntegerField(),
    )
    user = (
        base_qs.filter(username__iexact=raw).first()
        or base_qs.filter(email__iexact=raw).first()
        or base_qs.filter(mobile_number=raw).order_by(non_customer_first, '-is_active', '-date_joined').first()
    )
    if user:
        return user
    candidates = _normalize_indian_mobile_candidates(raw)
    if candidates:
        return base_qs.filter(mobile_number__in=candidates).order_by(non_customer_first, '-is_active', '-date_joined').first()
    return None


def _send_otp_sms(mobile_number, otp_code, purpose):
    """
    Dispatch OTP SMS via configured SMS gateway with DLT compliance.
    All gateway configuration (URL, API Key, Sender ID, DLT Template ID, PE ID, TM ID)
    is securely read from environment variables (.env).
    """
    sms_url = os.environ.get('SMS_GATEWAY_URL', '').strip()
    sms_key = os.environ.get('SMS_GATEWAY_KEY', '').strip()
    sender_id = os.environ.get('SMS_SENDER_ID', '').strip()
    template_id = os.environ.get('SMS_DLT_TEMPLATE_ID', '').strip()
    entity_id = os.environ.get('SMS_DLT_ENTITY_ID', '').strip()
    tm_id = os.environ.get('SMS_DLT_TM_ID', '').strip()

    is_configured = (
        sms_url
        and sms_key
        and sms_url != 'https://api.sms-provider.com/send'
        and sms_key != 'your_sms_gateway_key_here'
        and bool(mobile_number)
    )
    if not is_configured:
        logger.info("OTP SMS skipped (gateway unconfigured) for purpose=%s", purpose)
        return False

    # Exact approved DLT Content Template text
    message_text = f"PRIME LOCKER PRO: Your OTP for verification is {otp_code}. This OTP is valid for 5 minutes. Do not share it with anyone."

    digits_only = ''.join(ch for ch in str(mobile_number) if ch.isdigit())
    clean_phone_10 = digits_only[-10:] if len(digits_only) >= 10 else digits_only
    phone_91 = f"91{clean_phone_10}"

    payload_dict = {
        'authkey': sms_key,
        'apikey': sms_key,
        'to': mobile_number,
        'mobile': clean_phone_10,
        'phone': clean_phone_10,
        'mobiles': clean_phone_10,
        'message': message_text,
        'text': message_text,
        'msg': message_text,
        'sender': sender_id,
        'sender_id': sender_id,
        'header': sender_id,
        'template_id': template_id,
        'dlt_template_id': template_id,
        'dlt_te_id': template_id,
        'otp': str(otp_code),
        'route': '4',
    }
    if entity_id:
        payload_dict['pe_id'] = entity_id
        payload_dict['entity_id'] = entity_id
    if tm_id:
        payload_dict['tm_id'] = tm_id
        payload_dict['telemarketer_id'] = tm_id

    # If APITxT, format as application/x-www-form-urlencoded as per official API documentation
    if 'apitxt.com' in sms_url.lower():
        payload = urllib.parse.urlencode(payload_dict).encode('utf-8')
        content_type = 'application/x-www-form-urlencoded'
    else:
        payload = json.dumps(payload_dict).encode('utf-8')
        content_type = 'application/json'

    headers = {
        'Content-Type': content_type,
        'Authorization': f'Bearer {sms_key}',
        'apikey': sms_key,
        'authkey': sms_key,
    }
    req = urllib.request.Request(
        sms_url,
        data=payload,
        headers=headers,
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            resp_body = resp.read().decode('utf-8', errors='ignore') if hasattr(resp, 'read') else ''
            logger.info("Dispatched DLT OTP SMS to %s (purpose=%s, resp=%s)", mobile_number, purpose, resp_body[:100])
            return True
    except Exception as exc:
        logger.warning("Failed to dispatch %s OTP SMS via gateway: %s", purpose, exc)
        return False


def _issue_and_send_otp(user, purpose, cooldown_seconds=60):
    from django.utils import timezone
    # Check cooldown: only allow one OTP generation per cooldown_seconds
    recent_otp = PasswordResetOTP.objects.filter(
        user=user,
        purpose=purpose,
        created_at__gte=timezone.now() - timezone.timedelta(seconds=cooldown_seconds)
    ).order_by('-created_at').first()
    if recent_otp:
        elapsed = (timezone.now() - recent_otp.created_at).total_seconds()
        remaining = max(1, int(cooldown_seconds - elapsed))
        return None, remaining

    PasswordResetOTP.objects.filter(user=user, purpose=purpose, is_used=False).update(is_used=True)
    otp_code = str(secrets.randbelow(900000) + 100000)
    otp_record = PasswordResetOTP.objects.create(user=user, otp=otp_code, purpose=purpose)
    _send_otp_sms(user.mobile_number, otp_code, purpose)
    return otp_record, cooldown_seconds


def _verify_user_otp(identifier, otp_code, purpose, include_customer=True):
    user = _find_user_by_identifier(identifier, include_customer=include_customer)
    if not user:
        return None, None
    otp_record = PasswordResetOTP.objects.filter(
        user=user,
        otp=otp_code,
        purpose=purpose,
        is_used=False,
    ).order_by('-created_at').first()
    if otp_record and otp_record.is_valid():
        return user, otp_record
    return user, None


def _account_blocked_response(user, retailer_only=True):
    if retailer_only and getattr(user, 'role', None) != Role.RETAILER:
        return Response(
            {"error": "OTP login and self-service OTP reset are available for Retailer accounts only."},
            status=status.HTTP_403_FORBIDDEN,
        )
    if not user.is_active or getattr(user, 'approval_step', 'ACTIVE') == 'SUSPENDED':
        return Response(
            {"error": "This account is inactive or suspended. Please contact support."},
            status=status.HTTP_403_FORBIDDEN,
        )
    return None


def _handle_otp_request(serializer_cls, request, purpose, strict_user_check=True, include_customer=False):
    serializer = serializer_cls(data=request.data)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    identifier = serializer.validated_data['identifier']
    user = _find_user_by_identifier(identifier, include_customer=include_customer)

    if not user:
        if strict_user_check:
            return Response(
                {"error": "No registered account found with this mobile number."},
                status=status.HTTP_404_NOT_FOUND
            )
        return Response(
            {"message": "If the account exists, an OTP has been sent.", "resend_countdown_seconds": 60},
            status=status.HTTP_200_OK,
        )

    blocked = _account_blocked_response(user)
    if blocked:
        return blocked

    if not (user.mobile_number and str(user.mobile_number).strip()):
        return Response(
            {"error": "No registered mobile number is linked to this account."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    otp_record, cooldown_or_remaining = _issue_and_send_otp(user, purpose)
    if not otp_record:
        return Response(
            {
                "error": f"Please wait {cooldown_or_remaining} seconds before requesting a new OTP.",
                "resend_countdown_seconds": cooldown_or_remaining
            },
            status=status.HTTP_429_TOO_MANY_REQUESTS
        )

    return Response(
        {
            "success": True,
            "message": "OTP sent successfully to registered mobile number.",
            "resend_countdown_seconds": cooldown_or_remaining,
            "mobile_number": user.mobile_number,
        },
        status=status.HTTP_200_OK,
    )


class PasswordResetRequestView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        return _handle_otp_request(PasswordResetRequestSerializer, request, 'PASSWORD_RESET', strict_user_check=True)


class PasswordResetVerifyOTPView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = PasswordResetVerifyOTPSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        identifier = serializer.validated_data['identifier']
        otp_code = serializer.validated_data['otp']
        user, otp_record = _verify_user_otp(identifier, otp_code, 'PASSWORD_RESET', include_customer=False)
        if not user:
            return Response(
                {"error": "No registered account found with this mobile number."},
                status=status.HTTP_404_NOT_FOUND,
            )
        blocked = _account_blocked_response(user)
        if blocked:
            return blocked
        if not otp_record:
            return Response({"error": "Invalid or expired OTP"}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            {"valid": True, "message": "OTP verified successfully."},
            status=status.HTTP_200_OK,
        )


class PasswordResetConfirmView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = PasswordResetConfirmSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        identifier = serializer.validated_data['identifier']
        otp_code = serializer.validated_data['otp']
        new_password = serializer.validated_data['new_password']

        user, otp_record = _verify_user_otp(identifier, otp_code, 'PASSWORD_RESET', include_customer=False)
        if not user:
            return Response(
                {"error": "No registered account found with this mobile number."},
                status=status.HTTP_404_NOT_FOUND,
            )
        blocked = _account_blocked_response(user)
        if blocked:
            return blocked
        if not otp_record:
            return Response({"error": "Invalid or expired OTP"}, status=status.HTTP_400_BAD_REQUEST)

        user.set_password(new_password)
        user.save(update_fields=['password'])
        otp_record.is_used = True
        otp_record.save(update_fields=['is_used'])

        AuditLog.objects.create(
            user=user,
            action="PASSWORD_RESET",
            ip_address=get_client_ip(request),
        )
        return Response({"message": "Password reset successful."}, status=status.HTTP_200_OK)


class MPINSetupView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        serializer = MPINSetupSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        user = request.user
        user.set_mpin(serializer.validated_data['mpin'])
        user.save(update_fields=['mpin_hash', 'has_mpin', 'mpin_updated_at'])

        AuditLog.objects.create(
            user=user,
            action="MPIN_SET",
            ip_address=get_client_ip(request),
        )
        return Response(
            {
                "message": "MPIN created successfully.",
                "has_mpin": True,
                "user": build_auth_user_payload(user),
            },
            status=status.HTTP_200_OK,
        )


class MPINLoginView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = MPINLoginSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        identifier = serializer.validated_data['identifier']
        mpin = serializer.validated_data['mpin']
        keep_me_signed_in = serializer.validated_data.get('keep_me_signed_in', True)

        user = _find_user_by_identifier(identifier, include_customer=False)
        if not user:
            return Response({"error": "Invalid mobile number or MPIN."}, status=status.HTTP_401_UNAUTHORIZED)
        if not user.is_active or getattr(user, 'approval_step', 'ACTIVE') == 'SUSPENDED':
            return Response({"error": "This account is inactive or suspended."}, status=status.HTTP_401_UNAUTHORIZED)
        if not user.has_mpin:
            return Response(
                {
                    "error": "MPIN is not set for this account. Please login with password first.",
                    "has_mpin": False,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not user.check_mpin(mpin):
            return Response({"error": "Invalid mobile number or MPIN."}, status=status.HTTP_401_UNAUTHORIZED)

        AuditLog.objects.create(
            user=user,
            action="MPIN_LOGIN",
            ip_address=get_client_ip(request),
        )
        return Response(
            build_login_response_data(user, keep_me_signed_in=keep_me_signed_in),
            status=status.HTTP_200_OK,
        )


class MPINForgotView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        return _handle_otp_request(MPINForgotSerializer, request, 'MPIN_RESET', strict_user_check=True)


class MPINVerifyOTPView(APIView):
    """
    POST /api/auth/mpin/verify-otp/
    Standalone OTP verification endpoint for Forgot MPIN / Reset MPIN.
    Allows frontend to confirm OTP is correct before showing the "Enter New MPIN" screen.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = MPINVerifyOTPSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        identifier = serializer.validated_data['identifier']
        otp_code = serializer.validated_data['otp']

        user, otp_record = _verify_user_otp(identifier, otp_code, 'MPIN_RESET', include_customer=False)
        if not user:
            return Response(
                {"error": "No registered account found with this mobile number."},
                status=status.HTTP_404_NOT_FOUND,
            )
        blocked = _account_blocked_response(user)
        if blocked:
            return blocked
        if not otp_record:
            return Response(
                {"valid": False, "error": "Invalid or expired OTP."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(
            {
                "valid": True,
                "success": True,
                "message": "OTP verified successfully. You can now create your new MPIN.",
            },
            status=status.HTTP_200_OK,
        )


class MPINResetView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = MPINResetSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        identifier = serializer.validated_data['identifier']
        otp_code = serializer.validated_data['otp']
        new_mpin = serializer.validated_data['new_mpin']

        user, otp_record = _verify_user_otp(identifier, otp_code, 'MPIN_RESET', include_customer=False)
        if not user:
            return Response(
                {"error": "No registered account found with this mobile number."},
                status=status.HTTP_404_NOT_FOUND,
            )
        blocked = _account_blocked_response(user)
        if blocked:
            return blocked
        if not otp_record:
            return Response({"error": "Invalid or expired OTP"}, status=status.HTTP_400_BAD_REQUEST)

        user.set_mpin(new_mpin)
        user.save(update_fields=['mpin_hash', 'has_mpin', 'mpin_updated_at'])
        otp_record.is_used = True
        otp_record.save(update_fields=['is_used'])

        AuditLog.objects.create(
            user=user,
            action="MPIN_RESET",
            ip_address=get_client_ip(request),
        )
        return Response(
            {"message": "MPIN reset successful.", "has_mpin": True},
            status=status.HTTP_200_OK,
        )


class LoginOTPSendView(APIView):
    """
    POST /api/auth/login-otp/send/ (alias /api/auth/otp/send/)
    Sends a 6-digit OTP to the registered retailer mobile number with a 60-second resend cooldown timer.
    Rejects unregistered mobile numbers with 404.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        return _handle_otp_request(LoginOTPRequestSerializer, request, 'LOGIN_OTP', strict_user_check=True)


class LoginOTPVerifyView(APIView):
    """
    POST /api/auth/login-otp/verify/ (alias /api/auth/otp/login/)
    Verifies the 6-digit login OTP for the registered retailer mobile number.
    Returns full JWT tokens, user payload, and logs AuditLog(action="OTP_LOGIN").
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = LoginOTPVerifySerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        identifier = serializer.validated_data['identifier']
        otp_code = serializer.validated_data['otp']
        keep_me_signed_in = serializer.validated_data.get('keep_me_signed_in', True)

        user, otp_record = _verify_user_otp(identifier, otp_code, 'LOGIN_OTP', include_customer=False)
        if not user:
            return Response(
                {"error": "No registered account found with this mobile number."},
                status=status.HTTP_404_NOT_FOUND,
            )
        blocked = _account_blocked_response(user)
        if blocked:
            return blocked
        if not otp_record:
            return Response(
                {"error": "Invalid or expired OTP. Please enter the correct OTP or request a new one."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Mark OTP as used to prevent replay
        otp_record.is_used = True
        otp_record.save(update_fields=['is_used'])

        AuditLog.objects.create(
            user=user,
            action="OTP_LOGIN",
            ip_address=get_client_ip(request),
            details={"method": "mobile_otp", "mobile_number": user.mobile_number}
        )

        return Response(
            build_login_response_data(user, keep_me_signed_in=keep_me_signed_in),
            status=status.HTTP_200_OK,
        )


def get_all_downstream_users(user):
    """Returns a flat list of all users in this user's downstream hierarchy."""
    if user.role == 'SUPER_ADMIN':
        return list(User.objects.exclude(id=user.id))
    subordinates = list(user.children.all())
    for sub in subordinates:
        subordinates.extend(get_all_downstream_users(sub))
    return subordinates


class DashboardView(APIView):
    """
    Phase 5B: Main Executive & Role-Aware Overview Dashboard.
    Returns Network KPIs, Device/EMI KPIs, Financial Collections, Key Inventory, and Recent Activity.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from django.db.models import Sum, Count, Q
        from django.utils import timezone
        from decimal import Decimal
        from keys.models import DeviceKey, KeyStatus, KeyRequest, KeyRequestStatus
        from emi.models import CustomerEMIContract, EMIInstallment, InstallmentStatus, EMIContractStatus

        user = request.user
        today = timezone.localdate()

        # 1. Network / Hierarchy scoping
        if user.role == 'SUPER_ADMIN':
            downline_qs = User.objects.all()
            retailer_ids = list(User.objects.filter(role='RETAILER').values_list('id', flat=True))
        elif user.role == 'RETAILER':
            downline_qs = User.objects.filter(parent=user)
            retailer_ids = [user.id]
        else:
            downline_users = get_all_downstream_users(user)
            downline_ids = [u.id for u in downline_users]
            downline_qs = User.objects.filter(id__in=downline_ids)
            retailer_ids = [u.id for u in downline_users if u.role == 'RETAILER']

        from django.db.models import Case, When, IntegerField

        agg_network = downline_qs.aggregate(
            super_distributors=Count(Case(When(role='SUPER_DISTRIBUTOR', then=1), output_field=IntegerField())),
            distributors=Count(Case(When(role='DISTRIBUTOR', then=1), output_field=IntegerField())),
            sub_distributors=Count(Case(When(role='SUB_DISTRIBUTOR', then=1), output_field=IntegerField())),
            retailers=Count(Case(When(role='RETAILER', then=1), output_field=IntegerField())),
            customers=Count(Case(When(role='CUSTOMER', then=1), output_field=IntegerField())),
            active_users=Count(Case(When(is_active=True, then=1), output_field=IntegerField())),
            inactive_users=Count(Case(When(is_active=False, then=1), output_field=IntegerField())),
        )

        from devices.models import Device, DeviceLockStatus
        uninstalled_cust_count = downline_qs.filter(
            role='CUSTOMER',
            registered_devices__status=DeviceLockStatus.UNENROLLED
        ).distinct().count()

        network_kpis = {
            "super_distributors": agg_network.get('super_distributors') or 0,
            "distributors": agg_network.get('distributors') or 0,
            "sub_distributors": agg_network.get('sub_distributors') or 0,
            "retailers": agg_network.get('retailers') or 0,
            "customers": agg_network.get('customers') or 0,
            "active_users": agg_network.get('active_users') or 0,
            "inactive_users": agg_network.get('inactive_users') or 0,
            "uninstalled_customers": uninstalled_cust_count,
        }

        # 2. Device & EMI Status KPIs
        contracts_qs = CustomerEMIContract.objects.filter(retailer_id__in=retailer_ids)
        agg_dev = contracts_qs.aggregate(
            total=Count('id'),
            active=Count(Case(When(status=EMIContractStatus.ACTIVE, then=1), output_field=IntegerField())),
            locked=Count(Case(When(status=EMIContractStatus.LOCKED, then=1), output_field=IntegerField())),
            completed=Count(Case(When(status=EMIContractStatus.COMPLETED, then=1), output_field=IntegerField())),
        )

        uninstalled_dev_count = Device.objects.filter(
            retailer_id__in=retailer_ids,
            status=DeviceLockStatus.UNENROLLED
        ).count()

        device_and_emi_kpis = {
            "total_registered_devices": agg_dev.get('total') or 0,
            "active_unlocked_devices": agg_dev.get('active') or 0,
            "locked_devices": agg_dev.get('locked') or 0,
            "completed_emi_contracts": agg_dev.get('completed') or 0,
            "uninstalled_devices": uninstalled_dev_count,
            "uninstalled_customers": uninstalled_cust_count,
        }

        # 3. Financial & Collection KPIs
        from .dashboard_service import (
            resolve_date_range,
            build_today_key_usage,
            build_business_network_stats,
            build_key_usage_analytics,
            build_super_distributor_stats,
        )
        range_param = request.query_params.get('range', '').lower()
        start_date_str = request.query_params.get('start_date')
        end_date_str = request.query_params.get('end_date')
        start_date, end_date, today = resolve_date_range(range_param, start_date_str, end_date_str)

        installments_qs = EMIInstallment.objects.filter(contract__retailer_id__in=retailer_ids)

        # Auto-mark overdue installments where due_date < today
        installments_qs.filter(
            status__in=[InstallmentStatus.UPCOMING, InstallmentStatus.DUE],
            due_date__lt=today
        ).update(status=InstallmentStatus.OVERDUE)

        total_financed = contracts_qs.aggregate(total=Sum('financed_amount'))['total'] or Decimal('0.00')
        paid_qs = installments_qs.filter(status=InstallmentStatus.PAID)
        total_collected = paid_qs.aggregate(total=Sum('paid_amount'))['total'] or Decimal('0.00')
        today_collected = paid_qs.filter(collection_date__date=today).aggregate(total=Sum('paid_amount'))['total'] or Decimal('0.00')
        month_collected = paid_qs.filter(
            collection_date__year=today.year,
            collection_date__month=today.month
        ).aggregate(total=Sum('paid_amount'))['total'] or Decimal('0.00')

        if start_date:
            range_collected = paid_qs.filter(
                collection_date__date__gte=start_date,
                collection_date__date__lte=end_date
            ).aggregate(total=Sum('paid_amount'))['total'] or Decimal('0.00')
        else:
            range_collected = total_collected

        overdue_qs = installments_qs.filter(status=InstallmentStatus.OVERDUE)
        total_overdue_amount = overdue_qs.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        overdue_count = overdue_qs.count()

        # Online vs Offline breakdown & Platform Commissions (2% on Online/AutoPay, 0% on Offline)
        online_paid_qs = paid_qs.filter(payment_mode='ONLINE_GATEWAY')
        offline_paid_qs = paid_qs.exclude(payment_mode='ONLINE_GATEWAY')

        total_platform_commission = paid_qs.aggregate(total=Sum('admin_commission'))['total'] or Decimal('0.00')
        today_platform_commission = paid_qs.filter(collection_date__date=today).aggregate(total=Sum('admin_commission'))['total'] or Decimal('0.00')
        month_platform_commission = paid_qs.filter(
            collection_date__year=today.year,
            collection_date__month=today.month
        ).aggregate(total=Sum('admin_commission'))['total'] or Decimal('0.00')

        online_autopay_volume = online_paid_qs.aggregate(total=Sum('paid_amount'))['total'] or Decimal('0.00')
        offline_collections_volume = offline_paid_qs.aggregate(total=Sum('paid_amount'))['total'] or Decimal('0.00')

        commission_kpis = {
            "total_platform_commission": total_platform_commission,
            "today_platform_commission": today_platform_commission,
            "this_month_platform_commission": month_platform_commission,
            "online_autopay_volume": online_autopay_volume,
            "offline_collections_volume": offline_collections_volume,
            "online_commission_rate_pct": 2.0,
            "offline_commission_rate_pct": 0.0,
        }

        financial_kpis = {
            "total_financed_amount": total_financed,
            "total_collected_amount": total_collected,
            "range_collected_amount": range_collected,
            "total_pending_amount": max(total_financed - total_collected, Decimal('0.00')),
            "today_collection_amount": today_collected,
            "this_month_collection_amount": month_collected,
            "total_overdue_amount": total_overdue_amount,
            "overdue_installments_count": overdue_count,
            "total_platform_commission": total_platform_commission,
            "today_platform_commission": today_platform_commission,
            "this_month_platform_commission": month_platform_commission,
            "online_autopay_volume": online_autopay_volume,
            "offline_collections_volume": offline_collections_volume,
            "online_commission_rate_pct": 2.0,
            "offline_commission_rate_pct": 0.0,
            "date_filter": {
                "start_date": str(start_date) if start_date else None,
                "end_date": str(end_date) if start_date else None,
                "range": range_param or None
            }
        }

        # 4. Key Inventory KPIs (Owned by current user)
        owned_keys = DeviceKey.objects.filter(current_owner=user)
        available_keys = owned_keys.filter(status=KeyStatus.AVAILABLE).count()
        activated_keys = owned_keys.filter(status=KeyStatus.ACTIVATED).count()
        revoked_keys = owned_keys.filter(status=KeyStatus.REVOKED).count()

        avail_owned = owned_keys.filter(status=KeyStatus.AVAILABLE)
        dlc_keys_left = avail_owned.filter(Q(key_string__istartswith='DLC-') | Q(device_type__iexact='DLC')).count()
        android_keys_left = avail_owned.filter(
            (Q(key_string__istartswith='AND-') | Q(device_type__iexact='ANDROID')) &
            ~Q(key_string__istartswith='DLC-') & ~Q(key_string__istartswith='IOS-')
        ).count()
        ios_keys_left = avail_owned.filter(Q(key_string__istartswith='IOS-') | Q(device_type__iexact='IOS')).count()

        by_type = list(
            owned_keys.values('device_type', 'status')
            .annotate(count=Count('id'))
            .order_by('device_type', 'status')
        )
        from accounts.models import is_company_user
        if user.role == 'SUPER_ADMIN' or is_company_user(user):
            pending_requests = KeyRequest.objects.filter(status=KeyRequestStatus.PENDING).count()
            approved_requests = KeyRequest.objects.filter(status=KeyRequestStatus.APPROVED).count()
            rejected_requests = KeyRequest.objects.filter(status=KeyRequestStatus.REJECTED).count()
        else:
            downline_ids = [u.id for u in downline_qs]
            pending_requests = KeyRequest.objects.filter(Q(parent=user) | Q(requester_id__in=downline_ids), status=KeyRequestStatus.PENDING).count()
            approved_requests = KeyRequest.objects.filter(Q(parent=user) | Q(requester_id__in=downline_ids), status=KeyRequestStatus.APPROVED).count()
            rejected_requests = KeyRequest.objects.filter(Q(parent=user) | Q(requester_id__in=downline_ids), status=KeyRequestStatus.REJECTED).count()

        key_inventory_kpis = {
            "available_keys": available_keys,
            "available_key_count": available_keys,
            "available_keys_count": available_keys,
            "total_available_keys": available_keys,
            "count": available_keys,
            "key_count": available_keys,
            "activated_keys": activated_keys,
            "revoked_keys": revoked_keys,
            "dlc_keys_left": dlc_keys_left,
            "android_keys_left": android_keys_left,
            "ios_keys_left": ios_keys_left,
            "total_keys_left": dlc_keys_left + android_keys_left + ios_keys_left,
            "keys_left": {
                "dlc_keys_left": dlc_keys_left,
                "android_keys_left": android_keys_left,
                "ios_keys_left": ios_keys_left,
                "total_keys_left": dlc_keys_left + android_keys_left + ios_keys_left
            },
            "pending_key_requests_received": pending_requests,
            "pending_key_requests": pending_requests,
            "approved_key_requests": approved_requests,
            "rejected_key_requests": rejected_requests,
            "declined_key_requests": rejected_requests,
            "total_key_requests": pending_requests + approved_requests + rejected_requests,
            "by_device_type": by_type
        }

        # 5. Recent Payments (Latest 5)
        recent_payments_qs = paid_qs.select_related('contract__customer', 'contract__retailer').order_by('-collection_date')[:5]
        recent_payments = []
        for p in recent_payments_qs:
            c = p.contract.customer
            r = p.contract.retailer
            c_name = f"{c.first_name} {c.last_name}".strip() or c.username
            r_store = r.business_name or f"{r.first_name} {r.last_name}".strip() or r.username
            recent_payments.append({
                "installment_id": p.id,
                "contract_id": p.contract_id,
                "customer_name": c_name,
                "store_name": r_store,
                "amount": p.paid_amount,
                "payment_mode": p.payment_mode,
                "collection_date": p.collection_date
            })

        # 6. Recent Audit Activity (Latest 10)
        if user.role == 'SUPER_ADMIN':
            recent_logs_qs = AuditLog.objects.select_related('user').order_by('-timestamp')[:10]
        else:
            allowed_user_ids = [user.id] + list(downline_qs.values_list('id', flat=True))
            recent_logs_qs = AuditLog.objects.filter(user_id__in=allowed_user_ids).select_related('user').order_by('-timestamp')[:10]

        recent_activity = AuditLogSerializer(recent_logs_qs, many=True).data

        user_name = f"{user.first_name} {user.last_name}".strip() or user.username

        # RP11: RocketPay Wallet Key Balance for Super Admin & Company Staff
        rocketpay_wallet = None
        from accounts.models import is_company_user
        if is_company_user(user):
            from devices.services.rocketpay_service import RocketPayService
            try:
                rocketpay_wallet = RocketPayService.get_wallet_balance()
            except Exception:
                rocketpay_wallet = {"outstanding": 0, "low_balance_warning": True}

        today_key_usage = build_today_key_usage(today)
        business_network_stats = build_business_network_stats(downline_qs, today)
        dashboard_analytics = build_key_usage_analytics(downline_qs, start_date=start_date, end_date=end_date, today=today)
        super_distributor_summary = None
        if user.role in ('SUPER_DISTRIBUTOR', 'SUPER_ADMIN'):
            super_distributor_summary = build_super_distributor_stats(
                user,
                month=request.query_params.get('month'),
                year=request.query_params.get('year'),
            )

        return Response({
            "user_profile": {
                "id": user.id,
                "name": user_name,
                "username": user.username,
                "role": user.role,
                "business_name": user.business_name,
                "preferred_language": getattr(user, 'preferred_language', 'EN'),
                "available_keys": available_keys,
                "available_key_count": available_keys,
                "available_keys_count": available_keys,
                "total_available_keys": available_keys,
                "keys_available": available_keys,
                "key_count": available_keys,
                "count": available_keys,
            },
            "available_keys": available_keys,
            "available_key_count": available_keys,
            "available_keys_count": available_keys,
            "total_available_keys": available_keys,
            "keys_available": available_keys,
            "key_count": available_keys,
            "count": available_keys,
            "pending_key_requests": pending_requests,
            "pending_key_requests_received": pending_requests,
            "approved_key_requests": approved_requests,
            "rejected_key_requests": rejected_requests,
            "declined_key_requests": rejected_requests,
            "total_key_requests": pending_requests + approved_requests + rejected_requests,
            "network_kpis": network_kpis,
            "business_network_stats": business_network_stats,
            "today_key_usage": today_key_usage,
            "analytics": dashboard_analytics,
            "super_distributor_dashboard": super_distributor_summary,
            "device_and_emi_kpis": device_and_emi_kpis,
            "financial_kpis": financial_kpis,
            "commission_kpis": commission_kpis,
            "key_inventory_kpis": key_inventory_kpis,
            "rocketpay_wallet": rocketpay_wallet,
            "recent_payments": recent_payments,
            "recent_activity": recent_activity
        })


class AuditLogViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Phase 5B: Dedicated Audit Logs Viewer (Sidebar -> Audit Logs).
    Supports pagination, filtering by action/role/user/date/search, and ?export=csv.
    """
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = AuditLogSerializer

    def get_queryset(self):
        from django.db.models import Q
        user = self.request.user

        if user.role == 'SUPER_ADMIN':
            qs = AuditLog.objects.select_related('user').order_by('-timestamp')
        else:
            downline_users = get_all_downstream_users(user)
            allowed_ids = [user.id] + [u.id for u in downline_users]
            qs = AuditLog.objects.filter(user_id__in=allowed_ids).select_related('user').order_by('-timestamp')

        # Filters
        action_filter = self.request.query_params.get('action')
        if action_filter:
            qs = qs.filter(action__icontains=action_filter)

        user_id = self.request.query_params.get('user_id')
        if user_id:
            qs = qs.filter(user_id=user_id)

        role_filter = self.request.query_params.get('role')
        if role_filter:
            qs = qs.filter(user__role=role_filter.upper())

        start_date = self.request.query_params.get('start_date')
        if start_date:
            qs = qs.filter(timestamp__date__gte=start_date)

        end_date = self.request.query_params.get('end_date')
        if end_date:
            qs = qs.filter(timestamp__date__lte=end_date)

        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(
                Q(action__icontains=search) |
                Q(user__username__icontains=search) |
                Q(user__first_name__icontains=search) |
                Q(user__business_name__icontains=search) |
                Q(ip_address__icontains=search)
            )

        return qs

    def list(self, request, *args, **kwargs):
        if request.query_params.get('export') == 'csv':
            from reports.utils import generate_csv_response
            qs = self.filter_queryset(self.get_queryset())
            headers = ["Log ID", "Timestamp", "User", "Role", "Business Name", "Action", "IP Address", "Details"]
            rows = []
            for log in qs[:5000]:
                u = log.user
                uname = (f"{u.first_name} {u.last_name}".strip() or u.username) if u else "System"
                urole = u.role if u else "N/A"
                ubiz = (u.business_name or "") if u else ""
                rows.append([
                    log.id,
                    log.timestamp.strftime('%Y-%m-%d %H:%M:%S'),
                    uname,
                    urole,
                    ubiz,
                    log.action,
                    log.ip_address or "",
                    str(log.details or {})
                ])
            return generate_csv_response("audit_logs_report.csv", headers, rows)

        return super().list(request, *args, **kwargs)


class CurrentUserView(APIView):
    """
    P1 Endpoint: GET /api/auth/me/
    Returns the authenticated user's profile, role, parent, key counts,
    and permissions. Used by the web panel to restore session on page reload.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        full_name = f"{user.first_name} {user.last_name}".strip()
        
        parent_data = None
        if user.parent:
            p_name = f"{user.parent.first_name} {user.parent.last_name}".strip() or user.parent.username
            parent_data = {
                "id": user.parent.id,
                "name": p_name,
                "role": user.parent.role,
                "business_name": user.parent.business_name
            }

        # Available keys breakdown (all roles except CUSTOMER)
        from keys.services import get_user_available_keys_breakdown
        by_type = get_user_available_keys_breakdown(user)

        # Children counts (optimized SQL aggregation to prevent loading all users into memory)
        from .models import is_company_user
        if is_company_user(user):
            from django.db.models import Count
            role_map = dict(
                User.objects.exclude(id=user.id)
                .values('role')
                .annotate(c=Count('id'))
                .values_list('role', 'c')
            )
            children_counts = {
                'distributors': role_map.get('DISTRIBUTOR', 0),
                'sub_distributors': role_map.get('SUB_DISTRIBUTOR', 0),
                'retailers': role_map.get('RETAILER', 0),
                'customers': role_map.get('CUSTOMER', 0),
                'total': sum(role_map.values()),
            }
        elif user.role == 'RETAILER':
            cust_count = User.objects.filter(parent=user, role='CUSTOMER').count()
            children_counts = {
                'distributors': 0,
                'sub_distributors': 0,
                'retailers': 0,
                'customers': cust_count,
                'total': cust_count,
            }
        else:
            subordinates = user.get_all_subordinates()
            children_counts = {
                'distributors': sum(1 for u in subordinates if u.role == 'DISTRIBUTOR'),
                'sub_distributors': sum(1 for u in subordinates if u.role == 'SUB_DISTRIBUTOR'),
                'retailers': sum(1 for u in subordinates if u.role == 'RETAILER'),
                'customers': sum(1 for u in subordinates if u.role == 'CUSTOMER'),
                'total': len(subordinates),
            }

        logo_url = None
        if user.logo:
            logo_url = request.build_absolute_uri(user.logo.url) if request else user.logo.url

        total_avail = by_type.get('total', 0) if isinstance(by_type, dict) else (by_type or 0)

        return Response({
            "id": user.id,
            "username": user.username,
            "email": user.email,
            "first_name": user.first_name or "",
            "last_name": user.last_name or "",
            "name": full_name or user.business_name or user.username,
            "role": user.role,
            "mobile_number": user.mobile_number,
            "alternate_mobile_number": user.alternate_mobile_number,
            "business_name": user.business_name,
            "preferred_language": getattr(user, 'preferred_language', 'EN') or 'EN',
            "default_wallpaper_url": getattr(user, 'default_wallpaper_url', None),
            "store_phone": user.store_phone,
            "logo": logo_url,
            "state": user.state,
            "city": user.city,
            "pincode": user.pincode,
            "address": user.address,
            "pan_number": user.pan_number,
            "gst_number": user.gst_number,
            "can_reclaim_keys": user.can_reclaim_keys,
            "is_active": user.is_active,
            "date_joined": user.date_joined,
            "parent": parent_data,
            "available_keys": by_type,
            "available_key_count": total_avail,
            "available_keys_count": total_avail,
            "total_available_keys": total_avail,
            "keys_available": total_avail,
            "key_count": total_avail,
            "keys_count": total_avail,
            "total_keys": total_avail,
            "children_counts": children_counts,
            "permissions": {
                "is_super_admin": user.role == 'SUPER_ADMIN',
                "can_lock_devices": user.role != 'CUSTOMER',
                "can_generate_keys": user.role == 'SUPER_ADMIN',
                "can_reclaim_keys": user.role == 'SUPER_ADMIN' or user.can_reclaim_keys,
                "can_add_partners": user.can_add_partners,
                "can_see_devices": user.can_see_devices,
                "can_see_customer_phones": user.can_see_customer_phones,
            },
            "has_mpin": bool(getattr(user, "has_mpin", False)),
            "approval_step": user.approval_step,
            "suspend_reason": user.suspend_reason,
        })

    def patch(self, request):
        """
        Partner Business Profile Update (Item 14: PATCH /api/auth/me/).
        Allows updating name, business_name, address, city, store_phone, and logo.
        """
        user = request.user
        data = request.data

        if 'name' in data:
            name_val = str(data['name']).strip()
            parts = name_val.split(' ', 1)
            user.first_name = parts[0]
            user.last_name = parts[1] if len(parts) > 1 else ''
        elif 'first_name' in data:
            user.first_name = str(data['first_name']).strip()
        if 'last_name' in data:
            user.last_name = str(data['last_name']).strip()

        if 'business_name' in data:
            user.business_name = str(data['business_name']).strip()
        if 'address' in data:
            user.address = str(data['address']).strip()
        if 'city' in data:
            user.city = str(data['city']).strip()
        if 'state' in data:
            user.state = str(data['state']).strip()
        if 'pincode' in data:
            user.pincode = str(data['pincode']).strip()
        if 'store_phone' in data:
            user.store_phone = str(data['store_phone']).strip()

        if 'logo' in request.FILES:
            user.logo = request.FILES['logo']

        user.save()

        AuditLog.objects.create(
            user=user,
            action="UPDATED_BUSINESS_PROFILE",
            ip_address=get_client_ip(request),
            details={"updated_fields": list(data.keys())}
        )

        return self.get(request)



class LogoutView(APIView):
    """
    POST /api/auth/logout/
    Blacklists the supplied JWT refresh token and logs the user logout.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        refresh_token = request.data.get('refresh')
        if not refresh_token:
            return Response({"detail": "Refresh token is required in 'refresh' field."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            from rest_framework_simplejwt.tokens import RefreshToken, TokenError
            token = RefreshToken(refresh_token)
            token.blacklist()
            AuditLog.objects.create(
                user=request.user,
                action="USER_LOGOUT",
                ip_address=get_client_ip(request),
                details={"method": "jwt_blacklist"}
            )
            return Response({"detail": "Successfully logged out."}, status=status.HTTP_200_OK)
        except Exception as e:
            return Response({"detail": str(e) if str(e) else "Invalid token or token already blacklisted."}, status=status.HTTP_400_BAD_REQUEST)


class ChangePasswordView(APIView):
    """
    Screen A-42: POST /api/auth/change-password/
    Allows the logged-in user to change their password securely.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from .serializers import ChangePasswordSerializer
        serializer = ChangePasswordSerializer(data=request.data, context={'request': request})
        if serializer.is_valid():
            user = request.user
            user.set_password(serializer.validated_data['new_password'])
            user.save()
            AuditLog.objects.create(
                user=user,
                action="PASSWORD_CHANGED",
                ip_address=get_client_ip(request),
                details={"method": "profile_self_service"}
            )
            return Response({"detail": "Password updated successfully."}, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class ProtectedMediaView(APIView):
    """
    Bug 3 Fix: Authenticated & Hierarchy-Scoped Media File Server.
    Protects /media/kyc_documents/, /media/customer_photos/, /media/customer_signatures/
    so unauthenticated or unauthorized users cannot access sensitive customer KYC data.
    Allows public direct access for APK releases in /media/apks/.
    """
    permission_classes = [permissions.AllowAny]

    def get(self, request, file_path):
        clean_path = os.path.normpath(file_path).lstrip('/\\')
        full_path = os.path.abspath(os.path.join(settings.MEDIA_ROOT, clean_path))
        media_root_abs = os.path.abspath(str(settings.MEDIA_ROOT))

        if not full_path.startswith(media_root_abs):
            return Response({"detail": "Access denied."}, status=status.HTTP_403_FORBIDDEN)

        if not os.path.exists(full_path):
            raise Http404("File not found.")

        # Allow unauthenticated access for APK downloads and controlled device wallpapers/branding
        is_public_asset = (
            clean_path.startswith('apks')
            or clean_path.startswith('branding')
            or clean_path.startswith('device_wallpapers')
            or clean_path.startswith('retailer_wallpapers')
            or clean_path.endswith('.apk')
        )
        if is_public_asset:
            content_type, _ = mimetypes.guess_type(full_path)
            return FileResponse(open(full_path, 'rb'), content_type=content_type or 'application/octet-stream')

        # Enforce authentication for protected KYC documents & private files
        if not request.user or not request.user.is_authenticated:
            return Response({"detail": "Authentication credentials were not provided."}, status=status.HTTP_401_UNAUTHORIZED)

        # Super Admin has global access to all files
        user = request.user
        if user.role != 'SUPER_ADMIN':
            target_user = User.objects.filter(
                models.Q(kyc_document__endswith=clean_path) |
                models.Q(customer_photo__endswith=clean_path) |
                models.Q(customer_signature__endswith=clean_path) |
                models.Q(id_front_image__endswith=clean_path) |
                models.Q(id_back_image__endswith=clean_path)
            ).first()

            if target_user:
                if target_user != user and target_user not in user.get_all_subordinates():
                    return Response(
                        {"detail": "You do not have permission to access this document."},
                        status=status.HTTP_403_FORBIDDEN
                    )

        content_type, _ = mimetypes.guess_type(full_path)
        return FileResponse(open(full_path, 'rb'), content_type=content_type or 'application/octet-stream')


def send_system_notification(recipient, title, message, notification_type='SYSTEM', reference_id=None, sender=None):
    from .models import Notification
    return Notification.objects.create(
        recipient=recipient,
        sender=sender,
        title=title,
        message=message,
        notification_type=notification_type,
        reference_id=str(reference_id) if reference_id else None
    )


class NotificationViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Screen A-41 Bell Icon Notifications.
    Lists alerts, supports unread count, and mark-read actions.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get_serializer_class(self):
        from .serializers import NotificationSerializer
        return NotificationSerializer

    def get_queryset(self):
        from .models import Notification
        qs = Notification.objects.filter(recipient=self.request.user)
        if self.request.query_params.get('unread') == 'true':
            qs = qs.filter(is_read=False)
        notif_type = self.request.query_params.get('type')
        if notif_type:
            qs = qs.filter(notification_type__iexact=notif_type)
        return qs

    @action(detail=False, methods=['get'], url_path='unread-count')
    def unread_count(self, request):
        from .models import Notification
        count = Notification.objects.filter(recipient=request.user, is_read=False).count()
        return Response({"unread_count": count})

    @action(detail=True, methods=['post'], url_path='mark-read')
    def mark_read(self, request, pk=None):
        notif = self.get_object()
        notif.is_read = True
        notif.save(update_fields=['is_read'])
        return Response({"status": "marked_as_read", "id": notif.id})

    @action(detail=False, methods=['post'], url_path='mark-all-read')
    def mark_all_read(self, request):
        from .models import Notification
        updated = Notification.objects.filter(recipient=request.user, is_read=False).update(is_read=True)
        return Response({"status": "all_marked_as_read", "updated_count": updated})


class PlatformSettingsView(APIView):
    """
    Screen A-39 / A-40: Company & System Settings.
    GET: View company profile, support contacts, and grace period settings.
    PATCH / PUT: Super Admin updates system configurations.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .models import PlatformSettings
        from .serializers import PlatformSettingsSerializer
        settings_obj = PlatformSettings.get_settings()
        serializer = PlatformSettingsSerializer(settings_obj, context={'request': request})
        return Response(serializer.data)

    def patch(self, request):
        if request.user.role != 'SUPER_ADMIN':
            return Response({"detail": "Only Super Admin can update system settings."}, status=status.HTTP_403_FORBIDDEN)
        from .models import PlatformSettings
        from .serializers import PlatformSettingsSerializer
        settings_obj = PlatformSettings.get_settings()
        serializer = PlatformSettingsSerializer(settings_obj, data=request.data, partial=True, context={'request': request})
        if serializer.is_valid():
            serializer.save()
            AuditLog.objects.create(
                user=request.user,
                action="UPDATED_SYSTEM_SETTINGS",
                ip_address=get_client_ip(request),
                details=request.data
            )
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def put(self, request):
        return self.patch(request)


class SupportContactsView(APIView):
    """
    Public / customer / retailer endpoint: GET /api/support-contacts/
    Returns company support contacts including primary helpline, multiple support numbers, and email.
    """
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        from .models import PlatformSettings
        settings_obj = PlatformSettings.get_settings()
        return Response({
            "company_name": settings_obj.company_name,
            "primary_support_phone": settings_obj.support_phone,
            "support_phone": settings_obj.support_phone,
            "support_phones": settings_obj.support_phones,
            "support_phones_list": settings_obj.get_support_phones_list(),
            "support_email": settings_obj.support_email,
            "company_address": settings_obj.company_address
        })


class StaffViewSet(viewsets.ModelViewSet):
    """
    Super Admin only: Manage internal company staff roles (Operations, Collections, Support, Viewer).
    """
    permission_classes = [permissions.IsAuthenticated]

    def get_serializer_class(self):
        from .serializers import StaffUserSerializer
        return StaffUserSerializer

    def get_queryset(self):
        if self.request.user.role != 'SUPER_ADMIN':
            return User.objects.none()
        return User.objects.filter(role__in=[
            'STAFF_OPERATIONS', 'STAFF_COLLECTIONS', 'STAFF_SUPPORT', 'STAFF_VIEWER'
        ]).order_by('-date_joined')

    def perform_create(self, serializer):
        from rest_framework import exceptions
        if self.request.user.role != 'SUPER_ADMIN':
            raise exceptions.PermissionDenied("Only Super Admin can create staff accounts.")
        instance = serializer.save()
        AuditLog.objects.create(
            user=self.request.user,
            action="CREATED_STAFF_MEMBER",
            ip_address=get_client_ip(self.request),
            details={"staff_id": instance.id, "email": instance.email, "role": instance.role}
        )

    def perform_destroy(self, instance):
        from rest_framework import exceptions
        if self.request.user.role != 'SUPER_ADMIN':
            raise exceptions.PermissionDenied("Only Super Admin can remove staff.")
        instance.is_active = False
        instance.save(update_fields=['is_active'])
        AuditLog.objects.create(
            user=self.request.user,
            action="DEACTIVATED_STAFF_MEMBER",
            ip_address=get_client_ip(self.request),
            details={"staff_id": instance.id, "email": instance.email}
        )

    @action(detail=True, methods=['post'], url_path='reset-password')
    def reset_password(self, request, pk=None):
        """Super Admin resets password for an internal company staff member."""
        staff_user = self.get_object()
        new_password = request.data.get('new_password', '')
        success, data, status_code = execute_admin_password_reset(
            staff_user, request.user, request=request, new_password=new_password
        )
        return Response(data, status=status_code)


class WhatsAppCampaignView(APIView):
    """
    WhatsApp Automated Messaging & Broadcast Campaigns.
    GET: View available message templates and recent delivery logs.
    POST: Super Admin / Collections Staff triggers batch WhatsApp messages.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .models import WhatsAppMessageLog
        from .serializers import WhatsAppMessageLogSerializer
        from .whatsapp import WhatsAppService
        recent_logs = WhatsAppMessageLog.objects.all()[:50]
        serializer = WhatsAppMessageLogSerializer(recent_logs, many=True)
        return Response({
            "templates": WhatsAppService.TEMPLATES,
            "recent_deliveries": serializer.data
        })

    def post(self, request):
        user = request.user
        if user.role not in ['SUPER_ADMIN', 'STAFF_OPERATIONS', 'STAFF_COLLECTIONS']:
            return Response({"detail": "You do not have permission to launch WhatsApp campaigns."}, status=status.HTTP_403_FORBIDDEN)

        from .whatsapp import WhatsAppService
        template_name = request.data.get('template_name')
        if not template_name or template_name not in WhatsAppService.TEMPLATES:
            return Response({
                "detail": f"Valid 'template_name' is required. Choices: {list(WhatsAppService.TEMPLATES.keys())}"
            }, status=status.HTTP_400_BAD_REQUEST)

        segment = request.data.get('segment', 'CUSTOM')
        phone_numbers = request.data.get('phone_numbers', [])
        params = request.data.get('parameters', {})

        from emi.models import CustomerEMIContract, EMIContractStatus
        recipients = []
        if segment == 'OVERDUE_ALL':
            from emi.models import EMIInstallment, InstallmentStatus
            from django.utils import timezone
            today = timezone.localdate()
            EMIInstallment.objects.filter(
                status__in=[InstallmentStatus.UPCOMING, InstallmentStatus.DUE],
                due_date__lt=today
            ).update(status=InstallmentStatus.OVERDUE)

            overdue_insts = EMIInstallment.objects.filter(
                status=InstallmentStatus.OVERDUE
            ).select_related('contract__customer')

            seen_phones = set()
            for inst in overdue_insts:
                c = inst.contract.customer
                if c and c.mobile_number and c.mobile_number not in seen_phones:
                    seen_phones.add(c.mobile_number)
                    name = f"{c.first_name} {c.last_name}".strip() or c.username
                    recipients.append((c.mobile_number, name))
        elif segment == 'LOCKED_DEVICES':
            locked_contracts = CustomerEMIContract.objects.filter(status=EMIContractStatus.LOCKED).select_related('customer')
            for c in locked_contracts:
                if c.customer and c.customer.mobile_number:
                    recipients.append((c.customer.mobile_number, c.customer.get_full_name() or c.customer.username))
        elif phone_numbers:
            for p in phone_numbers:
                recipients.append((p, 'Customer'))

        if not recipients:
            return Response({"detail": "No recipients found for the selected segment."}, status=status.HTTP_400_BAD_REQUEST)

        results = []
        for phone, name in recipients:
            p_copy = params.copy()
            p_copy.setdefault('customer_name', name)
            res = WhatsAppService.send_template(phone, template_name, p_copy, recipient_name=name)
            results.append({'phone': phone, 'status': res.get('status')})

        AuditLog.objects.create(
            user=user,
            action="LAUNCHED_WHATSAPP_CAMPAIGN",
            ip_address=get_client_ip(request),
            details={"template": template_name, "segment": segment, "recipient_count": len(recipients)}
        )

        return Response({
            "message": f"WhatsApp campaign '{template_name}' dispatched successfully to {len(recipients)} recipients.",
            "total_recipients": len(recipients),
            "results": results[:20]
        })


class BannerViewSet(viewsets.ModelViewSet):
    """
    Screen A-42 Banners Management.
    GET /api/banners/ : lists active banners for user's role (or all banners for admins/staff).
    POST, PUT, PATCH, DELETE : managed by Super Admin and Staff Operations.
    """
    from .models import Banner
    from .serializers import BannerSerializer
    queryset = Banner.objects.all()
    serializer_class = BannerSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        from .models import is_company_user
        if is_company_user(user):
            return self.queryset.all()
        return self.queryset.filter(
            is_active=True,
            target_role__in=['ALL', getattr(user, 'role', 'ALL')]
        )

    def perform_create(self, serializer):
        user = self.request.user
        if user.role not in ['SUPER_ADMIN', 'STAFF_OPERATIONS']:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Only Super Admin or Operations Staff can manage banners.")
        serializer.save(created_by=user)

    def perform_update(self, serializer):
        user = self.request.user
        if user.role not in ['SUPER_ADMIN', 'STAFF_OPERATIONS']:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Only Super Admin or Operations Staff can manage banners.")
        serializer.save()

    def perform_destroy(self, instance):
        user = self.request.user
        if user.role not in ['SUPER_ADMIN', 'STAFF_OPERATIONS']:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Only Super Admin or Operations Staff can manage banners.")
        instance.delete()

class RetailerTermsAndConditionsView(APIView):
    """
    Returns Retailer Agreement Terms & Conditions for the Account section.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .models import PlatformSettings
        ps = PlatformSettings.get_settings()
        return Response({
            "company_name": ps.company_name,
            "terms_and_conditions": ps.retailer_terms_and_conditions,
            "updated_at": ps.updated_at
        })


class DeviceActivateAuthView(APIView):
    """
    POST /auth/device-activate/
    Customer App Activation without password.
    Takes {customer_id} (e.g. PR-6327, Activation Key, or Mobile Number),
    links physical device (storing FCM token), activates device,
    and returns customer-scoped JWT tokens {access, refresh, user, device, contract}.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        raw_id = request.data.get('customer_id') or request.data.get('customerId') or request.data.get('code', '')
        raw_id = str(raw_id).strip()
        if not raw_id:
            return Response(
                {"detail": "Field 'customer_id' is required (e.g. PR-6327, Activation Key, or Mobile Number)."},
                status=status.HTTP_400_BAD_REQUEST
            )

        fcm_token = request.data.get('fcm_token') or request.data.get('fcmToken', '')
        imei = request.data.get('imei', '').strip()
        brand = request.data.get('brand', '').strip()
        model = request.data.get('model', '').strip()
        app_version = request.data.get('app_version', '').strip()

        # Find Customer
        customer = None
        
        # 1. Match by customer_code (e.g. PR-6327 or pr-6327)
        customer = User.objects.filter(role='CUSTOMER', customer_code__iexact=raw_id).first()

        # 2. If starts with PR- or CUST-, extract suffix
        if not customer and (raw_id.upper().startswith('PR-') or raw_id.upper().startswith('CUST-')):
            parts = raw_id.split('-', 1)
            if len(parts) == 2 and parts[1].isdigit():
                customer = User.objects.filter(role='CUSTOMER', id=int(parts[1])).first()

        # 3. Match by Activation Key (e.g. DLC-XXXX or AND-XXXX)
        if not customer:
            from keys.models import DeviceKey
            key_obj = DeviceKey.objects.filter(key_string__iexact=raw_id).first()
            if key_obj:
                if key_obj.activated_for_customer:
                    customer = key_obj.activated_for_customer
                else:
                    dev = key_obj.enrolled_device.first()
                    if dev and dev.customer:
                        customer = dev.customer

        # 4. Match by mobile number
        if not customer:
            clean_mobile = raw_id.replace(' ', '').replace('-', '')
            if clean_mobile.startswith('+91'):
                clean_mobile = clean_mobile[3:]
            customer = User.objects.filter(role='CUSTOMER', mobile_number__icontains=clean_mobile).first()

        # 5. Match by numeric ID
        if not customer and raw_id.isdigit():
            customer = User.objects.filter(role='CUSTOMER', id=int(raw_id)).first()

        # 6. Match by username / email
        if not customer:
            customer = User.objects.filter(role='CUSTOMER').filter(
                models.Q(username__iexact=raw_id) | models.Q(email__iexact=raw_id)
            ).first()

        # 7. Match by Device IMEI (imei / secondary_imei) for running-device activation
        matched_by_imei_dev = None
        if not customer:
            clean_imei = ''.join(c for c in raw_id if c.isalnum())
            if len(clean_imei) >= 6:
                from devices.models import Device
                matched_by_imei_dev = Device.objects.filter(
                    models.Q(imei__iexact=raw_id) |
                    models.Q(secondary_imei__iexact=raw_id) |
                    models.Q(imei__iexact=clean_imei) |
                    models.Q(secondary_imei__iexact=clean_imei)
                ).first()
                if matched_by_imei_dev and matched_by_imei_dev.customer:
                    customer = matched_by_imei_dev.customer

        if not customer:
            return Response(
                {"detail": f"Customer not found for identifier '{raw_id}'. Please check the Customer ID and try again."},
                status=status.HTTP_404_NOT_FOUND
            )

        if not customer.is_active:
            return Response(
                {"detail": "Customer account is inactive. Please contact support or retailer."},
                status=status.HTTP_403_FORBIDDEN
            )

        # Ensure customer has customer_code set
        if not getattr(customer, 'customer_code', None):
            customer.customer_code = f"PR-{customer.id:04d}"
            customer.save(update_fields=['customer_code'])

        # Find or link Device
        from devices.models import Device, DeviceLockStatus
        device = matched_by_imei_dev
        if not device and imei:
            device = customer.registered_devices.filter(imei=imei).first()
            if not device:
                device = Device.objects.filter(imei=imei).first()
                if device and not device.customer_id:
                    device.customer = customer
                    device.save(update_fields=['customer'])

        if not device:
            device = customer.registered_devices.first()

        if device:
            # Check if this physical device was already activated in the past (indicating phone reset / re-provisioning)
            was_previously_activated = bool(device.is_activated and device.activated_at)
            explicit_reset = bool(
                request.data.get('is_reset') or 
                request.data.get('phone_reset') or 
                request.data.get('factory_reset')
            )
            if was_previously_activated or explicit_reset:
                device.phone_reset_detected = True
                device.phone_reset_detected_at = timezone.now()
                device.phone_reset_approved = False
                device.status = DeviceLockStatus.LOCKED

            device.is_activated = True
            if not device.activated_at:
                device.activated_at = timezone.now()
            if device.status == DeviceLockStatus.INACTIVE and not getattr(device, 'phone_reset_detected', False):
                device.status = DeviceLockStatus.ACTIVE
            if fcm_token:
                device.fcm_token = fcm_token
            if app_version:
                device.app_version = app_version

            from devices.imei_lookup import is_placeholder_device_name
            if brand and is_placeholder_device_name(brand=device.brand):
                device.brand = brand
            elif brand and not device.brand:
                device.brand = brand
            if model and (is_placeholder_device_name(model=device.model) or not device.model):
                device.model = model
                eff_brand = brand or device.brand or ''
                device.device_name = f"{eff_brand} {model}".strip() or device.device_name
            elif brand and is_placeholder_device_name(device_name=device.device_name):
                device.device_name = f"{device.brand} {device.model or ''}".strip()

            device.last_online_at = timezone.now()
            device.save()
            try:
                from devices.services.realtime_sync import publish_device_sync_event
                publish_device_sync_event(device, event_type="DEVICE_ACTIVATED")
            except Exception:
                pass

        # Generate customer-scoped JWT tokens
        from rest_framework_simplejwt.tokens import RefreshToken
        from datetime import timedelta
        refresh = RefreshToken.for_user(customer)
        refresh['username'] = customer.username
        refresh['role'] = customer.role
        refresh.set_exp(lifetime=timedelta(days=365))

        # Fetch contract if exists
        contract = getattr(customer, 'emi_contracts', None) and customer.emi_contracts.first()

        AuditLog.objects.create(
            user=customer,
            action="DEVICE_ACTIVATE_AUTH",
            ip_address=get_client_ip(request),
            details={
                "customer_code": customer.customer_code,
                "customer_id": customer.id,
                "device_id": device.id if device else None,
                "imei": device.imei if device else imei,
                "fcm_token_registered": bool(fcm_token)
            }
        )

        cust_code = customer.customer_code or f"PR-{customer.id:04d}"
        cust_name = f"{customer.first_name} {customer.last_name}".strip() or customer.username
        retailer = getattr(device, 'retailer', None) if device else None
        r_name = ""
        r_phone = ""
        r_business = ""
        if retailer:
            r_name = (retailer.business_name or retailer.get_full_name() or retailer.username).strip()
            r_phone = str(retailer.store_phone or retailer.mobile_number or "").strip()
            r_business = str(retailer.business_name or r_name).strip()

        return Response({
            "access": str(refresh.access_token),
            "refresh": str(refresh),
            "user": {
                "id": customer.id,
                "customer_id": cust_code,
                "customer_code": cust_code,
                "name": cust_name,
                "first_name": customer.first_name,
                "last_name": customer.last_name,
                "username": customer.username,
                "email": customer.email,
                "mobile_number": customer.mobile_number,
                "role": customer.role,
            },
            "device": {
                "id": device.id,
                "imei": device.imei,
                "serial_number": device.serial_number,
                "brand": device.brand,
                "model": device.model,
                "status": device.status,
                "is_activated": device.is_activated,
                "fcm_token": device.fcm_token,
                "offline_unlock_code": device.offline_unlock_code,
                "lock_message": device.lock_message,
                "retailer_name": r_name,
                "retailer_phone": r_phone,
                "retailer_mobile": r_phone,
                "store_name": r_business or r_name,
                "store_phone": r_phone,
                "customer_name": cust_name,
                "customer_phone": customer.mobile_number or "",
                "customer_mobile": customer.mobile_number or "",
                "retailer_details": {
                    "id": retailer.id if retailer else None,
                    "name": r_name,
                    "business_name": r_business,
                    "mobile_number": r_phone,
                    "phone": r_phone,
                    "store_phone": r_phone
                } if retailer else None,
            } if device else None,
            "retailer_name": r_name,
            "retailer_phone": r_phone,
            "retailer_mobile": r_phone,
            "store_name": r_business or r_name,
            "store_phone": r_phone,
            "customer_name": cust_name,
            "retailer_details": {
                "id": retailer.id if retailer else None,
                "name": r_name,
                "business_name": r_business,
                "mobile_number": r_phone,
                "phone": r_phone
            } if retailer else None,
            "emi_schedule_exists": bool(contract),
            "emi_schedule": {
                "id": contract.id,
                "status": contract.status,
                "total_amount": str(contract.total_amount),
                "monthly_emi_amount": str(contract.monthly_emi_amount),
                "total_emis": contract.tenure_months,
                "paid_emis": contract.paid_installments_count,
                "pending_emis": contract.remaining_installments_count,
            } if contract else None,
            "contract": {
                "id": contract.id,
                "status": contract.status,
                "monthly_emi_amount": str(contract.monthly_emi_amount),
                "total_amount": str(contract.total_amount),
            } if contract else None,
            "message": "Device successfully activated and linked."
        }, status=status.HTTP_200_OK)


def _require_retailer_role(request):
    """Ensures only Retailer App users invoke self-service bank/mandate endpoints."""
    if request.user.role != 'RETAILER':
        return Response(
            {"detail": "Only Retailer accounts can manage retailer bank details and UPI e-Mandate."},
            status=status.HTTP_403_FORBIDDEN,
        )
    return None


class RetailerBankDetailsView(APIView):
    """
    Retailer App endpoint to view, add, update, and verify bank account details.
    Automatically syncs with the Admin Panel via RetailerBankAccount.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        denied = _require_retailer_role(request)
        if denied:
            return denied

        bank_acct = RetailerBankAccount.objects.filter(retailer=request.user).first()
        if not bank_acct:
            return Response(
                {
                    "has_bank_details": False,
                    **build_retailer_bank_mandate_summary(request.user),
                },
                status=status.HTTP_200_OK,
            )

        return Response(
            {
                "has_bank_details": True,
                **RetailerBankAccountOwnSerializer(bank_acct).data,
            },
            status=status.HTTP_200_OK,
        )

    def _save_bank_details(self, request):
        denied = _require_retailer_role(request)
        if denied:
            return denied

        serializer = RetailerBankAccountSubmitSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated = dict(serializer.validated_data)
        verify_now = validated.pop('verify_now', True)

        with transaction.atomic():
            existing = RetailerBankAccount.objects.filter(retailer=request.user).first()
            created = existing is None
            if created:
                bank_acct = RetailerBankAccount.objects.create(retailer=request.user, **validated)
                changed_core = True
            else:
                changed_core = (
                    existing.account_number != validated['account_number']
                    or existing.ifsc_code != validated['ifsc_code']
                    or existing.account_holder_name != validated['account_holder_name']
                    or existing.bank_name != validated['bank_name']
                )
                for field, value in validated.items():
                    setattr(existing, field, value)
                if changed_core:
                    existing.verification_status = BankVerificationStatus.PENDING
                    existing.verified_at = None
                    existing.verified_by = None
                    existing.verification_ref = None
                    existing.verification_remarks = None
                existing.save()
                bank_acct = existing

            RetailerMandateHistory.objects.create(
                bank_account=bank_acct,
                retailer=request.user,
                event_type='BANK_DETAILS_SUBMITTED' if created else 'BANK_DETAILS_UPDATED',
                status=bank_acct.verification_status,
                mandate_reference_id=bank_acct.mandate_reference_id,
                notes="Bank account details submitted from Retailer Application.",
                performed_by=request.user,
            )

        AuditLog.objects.create(
            user=request.user,
            action='RETAILER_BANK_DETAILS_SUBMITTED' if created else 'RETAILER_BANK_DETAILS_UPDATED',
            ip_address=get_client_ip(request),
            details={
                "bank_name": bank_acct.bank_name,
                "account_number_masked": bank_acct.masked_account_number,
                "ifsc_code": bank_acct.ifsc_code,
            },
        )

        response_message = "Bank details saved successfully."
        if verify_now:
            from emi.services.cashfree_service import CashfreeService
            verify_res = CashfreeService.verify_bank_account(
                account_number=bank_acct.account_number,
                ifsc_code=bank_acct.ifsc_code,
                account_holder_name=bank_acct.account_holder_name,
                mobile_number=bank_acct.mobile_number,
            )
            _apply_bank_verification_result(
                bank_acct,
                verify_res,
                actor=request.user,
                event_type='GATEWAY_BANK_VERIFY',
                request=request,
            )
            response_message = verify_res.get('message') or response_message

        retailer_ref = User.objects.select_related('bank_account').get(pk=request.user.pk)
        return Response(
            {
                "has_bank_details": True,
                "message": response_message,
                "bank_details": RetailerBankAccountOwnSerializer(bank_acct).data,
                "bank_mandate_details": build_retailer_bank_mandate_summary(retailer_ref),
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    def post(self, request):
        return self._save_bank_details(request)

    def put(self, request):
        return self._save_bank_details(request)

    def patch(self, request):
        return self._save_bank_details(request)


class RetailerBankVerifyView(APIView):
    """Triggers verification of the retailer's saved bank account via Cashfree."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        denied = _require_retailer_role(request)
        if denied:
            return denied

        bank_acct = RetailerBankAccount.objects.filter(retailer=request.user).first()
        if not bank_acct:
            return Response(
                {"detail": "Please add your bank account details before verifying."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from emi.services.cashfree_service import CashfreeService
        verify_res = CashfreeService.verify_bank_account(
            account_number=bank_acct.account_number,
            ifsc_code=bank_acct.ifsc_code,
            account_holder_name=bank_acct.account_holder_name,
            mobile_number=bank_acct.mobile_number,
        )
        _apply_bank_verification_result(
            bank_acct,
            verify_res,
            actor=request.user,
            event_type='GATEWAY_BANK_VERIFY',
            request=request,
        )
        retailer_ref = User.objects.select_related('bank_account').get(pk=request.user.pk)
        return Response(
            {
                "message": verify_res.get('message'),
                "verification_status": bank_acct.verification_status,
                "bank_details": RetailerBankAccountOwnSerializer(bank_acct).data,
                "bank_mandate_details": build_retailer_bank_mandate_summary(retailer_ref),
            },
            status=status.HTTP_200_OK,
        )


class RetailerUPIMandateRegisterView(APIView):
    """Initiates a Cashfree UPI e-Mandate for the authenticated Retailer."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        denied = _require_retailer_role(request)
        if denied:
            return denied

        bank_acct = RetailerBankAccount.objects.filter(retailer=request.user).first()
        if not bank_acct:
            return Response(
                {"detail": "Please submit your bank account details before registering UPI e-Mandate."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        auth_mode = (request.data.get('auth_mode') or 'UPI').strip().upper()
        return_url = request.data.get('return_url')
        max_amount = str(request.data.get('max_amount') or '50000.00')

        from emi.services.cashfree_service import CashfreeService
        gw_res = CashfreeService.create_retailer_upi_mandate(
            bank_acct,
            auth_mode=auth_mode,
            return_url=return_url,
            max_amount=max_amount,
        )

        if not gw_res.get('success'):
            bank_acct.mandate_status = MandateStatus.FAILED
            bank_acct.save(update_fields=['mandate_status', 'updated_at'])
            RetailerMandateHistory.objects.create(
                bank_account=bank_acct,
                retailer=request.user,
                event_type='MANDATE_INITIATION_FAILED',
                status=MandateStatus.FAILED,
                mandate_reference_id=bank_acct.mandate_reference_id,
                notes=gw_res.get('error') or "Failed to initiate UPI e-Mandate via Cashfree.",
                raw_payload=gw_res,
                performed_by=request.user,
            )
            return Response(
                {
                    "error": gw_res.get('error') or "Failed to initiate UPI e-Mandate.",
                    "details": gw_res.get('details'),
                    "bank_details": RetailerBankAccountOwnSerializer(bank_acct).data,
                },
                status=status.HTTP_502_BAD_GATEWAY,
            )

        normalized = CashfreeService.normalize_mandate_status(gw_res.get('mandate_status', 'PENDING_AUTH'))
        bank_acct.mandate_id = gw_res.get('mandate_id')
        bank_acct.mandate_reference_id = gw_res.get('mandate_reference_id') or gw_res.get('mandate_id')
        auth_url = gw_res.get('mandate_auth_url')
        if auth_url and auth_url.startswith('/'):
            auth_url = request.build_absolute_uri(auth_url)
            gw_res['mandate_auth_url'] = auth_url
        if not auth_url and bank_acct.mandate_id:
            auth_url = request.build_absolute_uri(f"/api/emi/mandate/checkout/{bank_acct.mandate_id}/")
            gw_res['mandate_auth_url'] = auth_url
        bank_acct.mandate_auth_url = auth_url
        bank_acct.mandate_status = normalized
        bank_acct.mandate_registered_at = timezone.now()
        bank_acct.save()

        RetailerMandateHistory.objects.create(
            bank_account=bank_acct,
            retailer=request.user,
            event_type='MANDATE_INITIATED',
            status=normalized,
            mandate_reference_id=bank_acct.mandate_reference_id,
            notes=gw_res.get('message') or "UPI e-Mandate registered with Cashfree.",
            raw_payload=gw_res,
            performed_by=request.user,
        )

        AuditLog.objects.create(
            user=request.user,
            action='RETAILER_UPI_MANDATE_INITIATED',
            ip_address=get_client_ip(request),
            details={
                "mandate_id": bank_acct.mandate_id,
                "mandate_reference_id": bank_acct.mandate_reference_id,
                "mandate_status": normalized,
            },
        )

        retailer_ref = User.objects.select_related('bank_account').get(pk=request.user.pk)
        return Response(
            {
                **gw_res,
                "upi_mandate_status": bank_acct.mandate_status,
                "bank_details": RetailerBankAccountOwnSerializer(bank_acct).data,
                "bank_mandate_details": build_retailer_bank_mandate_summary(retailer_ref),
            },
            status=status.HTTP_201_CREATED,
        )


class RetailerUPIMandateStatusView(APIView):
    """Checks and syncs the authenticated Retailer's UPI e-Mandate status."""
    permission_classes = [permissions.IsAuthenticated]

    def _handle(self, request):
        denied = _require_retailer_role(request)
        if denied:
            return denied

        bank_acct = RetailerBankAccount.objects.filter(retailer=request.user).first()
        if not bank_acct:
            return Response(
                {
                    "has_bank_details": False,
                    "synced": False,
                    **build_retailer_bank_mandate_summary(request.user),
                },
                status=status.HTTP_200_OK,
            )

        sync_data = _sync_retailer_mandate_status(bank_acct, actor=request.user, request=request)
        bank_acct.refresh_from_db()
        history_qs = RetailerMandateHistory.objects.filter(retailer=request.user).select_related('performed_by')[:10]
        return Response(
            {
                **sync_data,
                "has_bank_details": True,
                "bank_details": RetailerBankAccountOwnSerializer(bank_acct).data,
                "history": RetailerMandateHistorySerializer(history_qs, many=True).data,
            },
            status=status.HTTP_200_OK,
        )

    def get(self, request):
        return self._handle(request)

    def post(self, request):
        return self._handle(request)


class UserRoleTransferView(APIView):
    """
    POST /api/users/{id}/transfer-role/
    Allows authorized Admin / Upline to transfer any user between partner roles.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        try:
            target_user = User.objects.get(pk=pk)
        except User.DoesNotExist:
            return Response({"detail": "User not found."}, status=status.HTTP_404_NOT_FOUND)

        dummy_vs = BaseRoleViewSet()
        return dummy_vs._do_partner_role_transfer(target_user, request)


class UserParentReassignView(APIView):
    """
    POST /api/users/{id}/reassign-parent/
    GET  /api/users/{id}/eligible-parents/
    Universal endpoint for Super Admin and Staff Operations to reassign any child user's parent.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        try:
            target_user = User.objects.get(pk=pk)
        except User.DoesNotExist:
            return Response({"detail": "User not found."}, status=status.HTTP_404_NOT_FOUND)

        new_parent_id = request.data.get('new_parent_id') or request.data.get('parent_id') or request.data.get('parent')
        remarks = request.data.get('remarks', '')
        reassign_devices = request.data.get('reassign_customer_devices', True)
        if isinstance(reassign_devices, str):
            reassign_devices = reassign_devices.lower() in ('true', '1', 'yes')

        success, data, status_code = execute_parent_reassignment(
            target_user, new_parent_id, request.user, request=request, remarks=remarks, reassign_devices=reassign_devices
        )
        return Response(data, status=status_code)

    def get(self, request, pk):
        try:
            target_user = User.objects.get(pk=pk)
        except User.DoesNotExist:
            return Response({"detail": "User not found."}, status=status.HTTP_404_NOT_FOUND)

        search = request.query_params.get('search') or request.query_params.get('q')
        role = request.query_params.get('role')
        parents = get_eligible_parents_for_user(target_user, search=search, role=role)
        parent_obj = target_user.parent
        parent_summary = {
            "id": parent_obj.id,
            "username": parent_obj.username,
            "name": f"{parent_obj.first_name} {parent_obj.last_name}".strip() or parent_obj.username,
            "role": parent_obj.role,
            "role_display": parent_obj.get_role_display(),
            "business_name": parent_obj.business_name or "",
            "mobile_number": parent_obj.mobile_number or ""
        } if parent_obj else None

        target_name = f"{target_user.first_name} {target_user.last_name}".strip() or target_user.username
        return Response({
            "target_user": {
                "id": target_user.id,
                "username": target_user.username,
                "role": target_user.role,
                "role_display": target_user.get_role_display(),
                "name": target_name,
                "business_name": target_user.business_name or "",
                "mobile_number": target_user.mobile_number or "",
                "current_parent": parent_summary,
                "current_distributor": parent_summary
            },
            "user_id": target_user.id,
            "username": target_user.username,
            "role": target_user.role,
            "current_parent": parent_summary,
            "current_distributor": parent_summary,
            "count": len(parents),
            "eligible_parents": parents
        })


class UserPasswordResetView(APIView):
    """
    POST /api/users/{id}/reset-password/
    POST /api/users/reset-password/
    Universal endpoint allowing Super Admin and authorized managers to reset password for ANY user.
    Supports lookup by URL parameter {id}, or in request body: 'user_id' / 'id', 'mobile_number' / 'mobile', or 'username'.
    Optional 'new_password' in request body; if omitted, generates secure temporary password.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk=None):
        user_id = pk or request.data.get('user_id') or request.data.get('id')
        mobile_number = str(request.data.get('mobile_number') or request.data.get('mobile') or '').strip()
        username = str(request.data.get('username') or '').strip()

        target_user = None
        if user_id:
            try:
                target_user = User.objects.get(pk=user_id)
            except (User.DoesNotExist, ValueError):
                return Response(
                    {"detail": f"User with id '{user_id}' not found."},
                    status=status.HTTP_404_NOT_FOUND
                )
        elif mobile_number:
            target_user = _find_user_by_identifier(mobile_number)
        elif username:
            target_user = _find_user_by_identifier(username)

        if not target_user:
            return Response(
                {"detail": "User not found. Please provide a valid 'user_id', 'mobile_number', or 'username'."},
                status=status.HTTP_404_NOT_FOUND
            )

        new_password = request.data.get('new_password', '')
        success, data, status_code = execute_admin_password_reset(
            target_user, request.user, request=request, new_password=new_password
        )
        return Response(data, status=status_code)


class SuperDistributorDashboardView(APIView):
    """
    Super Distributor Dashboard (Item 14):
    GET /api/dashboard/super-distributor/?month=12&year=2026
    Returns: Active Retailers, Inactive Retailers, Today's Activations (server date),
    Monthly Activations (filterable by month & year), and drill-down URLs.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        if user.role not in ('SUPER_DISTRIBUTOR', 'SUPER_ADMIN') and not is_company_user(user):
            return Response(
                {"detail": "Only Super Distributors or Company Admin can view Super Distributor dashboard."},
                status=status.HTTP_403_FORBIDDEN,
            )

        month = request.query_params.get('month')
        year = request.query_params.get('year')
        try:
            if month:
                m_int = int(month)
                if not 1 <= m_int <= 12:
                    return Response({"detail": "month must be between 1 and 12."}, status=status.HTTP_400_BAD_REQUEST)
            if year:
                int(year)
        except ValueError:
            return Response({"detail": "Invalid month or year parameter."}, status=status.HTTP_400_BAD_REQUEST)

        from .dashboard_service import build_super_distributor_stats
        stats = build_super_distributor_stats(user, month=month, year=year)
        return Response({"success": True, **stats})


class UserKeyUsageReportView(APIView):
    """
    Key Usage by User Type Report (Item 9):
    GET /api/dashboard/user-key-usage/?role=RETAILER|DISTRIBUTOR|SUPER_DISTRIBUTOR
    Returns Account Name, Available Balance, Used Keys, and Transferred Keys.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        if not (is_company_user(user) or user.role in ('SUPER_DISTRIBUTOR', 'DISTRIBUTOR')):
            return Response({"detail": "Access denied."}, status=status.HTTP_403_FORBIDDEN)

        role_filter = (request.query_params.get('role') or 'RETAILER').strip().upper()
        if role_filter not in ('RETAILER', 'DISTRIBUTOR', 'SUPER_DISTRIBUTOR'):
            return Response(
                {"detail": "Invalid role filter. Must be RETAILER, DISTRIBUTOR, or SUPER_DISTRIBUTOR."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        allowed_ids = None
        if not is_company_user(user):
            allowed_ids = [u.id for u in get_all_downstream_users(user) if u.role == role_filter]

        from .dashboard_service import build_user_key_usage_report
        rows = build_user_key_usage_report(role_code=role_filter, allowed_user_ids=allowed_ids)
        return Response({
            "role": role_filter,
            "count": len(rows),
            "report": rows,
        })


class KeyUsageReportView(APIView):
    """
    Date-wise & Monthly Key Usage Report (Item 9):
    GET /api/dashboard/key-usage-report/?range=today|yesterday|7d|30d|this_month&start_date=...&end_date=...
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        if not is_company_user(user):
            return Response({"detail": "Admin access required."}, status=status.HTTP_403_FORBIDDEN)

        from .dashboard_service import resolve_date_range, build_today_key_usage, build_key_usage_analytics
        start_date, end_date, today = resolve_date_range(
            request.query_params.get('range'),
            request.query_params.get('start_date'),
            request.query_params.get('end_date'),
        )
        today_usage = build_today_key_usage(today)
        analytics = build_key_usage_analytics(User.objects.all(), start_date=start_date, end_date=end_date, today=today)
        return Response({
            "today_key_usage": today_usage,
            "analytics": analytics,
        })


SUPPORTED_LANGUAGES = [
    {"code": "EN", "name": "English", "native_name": "English"},
    {"code": "KN", "name": "Kannada", "native_name": "ಕನ್ನಡ"},
    {"code": "HI", "name": "Hindi", "native_name": "हिंदी"},
    {"code": "TE", "name": "Telugu", "native_name": "తెలుగు"},
    {"code": "TA", "name": "Tamil", "native_name": "தமிழ்"},
    {"code": "UR", "name": "Urdu", "native_name": "اردو"},
    {"code": "MR", "name": "Marathi", "native_name": "मराठी"},
    {"code": "GU", "name": "Gujarati", "native_name": "ગુજરાતી"},
]


class SupportedLanguagesView(APIView):
    """
    App Language Theme List (Item 10B):
    GET /api/auth/languages/
    """
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        return Response({"languages": SUPPORTED_LANGUAGES})


class LanguageThemeView(APIView):
    """
    App Language Theme Selection (Item 10B):
    GET  /api/auth/language/ : Returns user's current language + supported options
    POST /api/auth/language/ : Sets user's preferred language (EN, KN, HI, TE, TA, UR, MR, GU)
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        curr = getattr(request.user, 'preferred_language', 'EN') or 'EN'
        lang_obj = next((l for l in SUPPORTED_LANGUAGES if l['code'] == curr), SUPPORTED_LANGUAGES[0])
        return Response({
            "preferred_language": curr,
            "language": lang_obj,
            "supported_languages": SUPPORTED_LANGUAGES,
        })

    def post(self, request):
        raw_code = str(request.data.get('language') or request.data.get('preferred_language') or request.data.get('code') or '').strip().upper()
        valid_codes = {l['code'] for l in SUPPORTED_LANGUAGES}
        # Allow matching by name as well
        if raw_code not in valid_codes:
            by_name = next((l['code'] for l in SUPPORTED_LANGUAGES if l['name'].upper() == raw_code), None)
            raw_code = by_name or raw_code

        if raw_code not in valid_codes:
            return Response({
                "detail": f"Unsupported language '{raw_code}'. Choose one of: {sorted(valid_codes)}"
            }, status=status.HTTP_400_BAD_REQUEST)

        user = request.user
        user.preferred_language = raw_code
        user.save(update_fields=['preferred_language'])

        AuditLog.objects.create(
            user=user,
            action="UPDATED_APP_LANGUAGE",
            ip_address=get_client_ip(request),
            details={"preferred_language": raw_code},
        )
        lang_obj = next(l for l in SUPPORTED_LANGUAGES if l['code'] == raw_code)
        return Response({
            "success": True,
            "message": f"App language updated to {lang_obj['name']} ({lang_obj['native_name']}).",
            "preferred_language": raw_code,
            "language": lang_obj,
        })

    def patch(self, request):
        return self.post(request)

    def put(self, request):
        return self.post(request)


