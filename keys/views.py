import uuid
import random
import string
from django.db import transaction, models
from django.contrib.auth import get_user_model
from rest_framework import viewsets, permissions, status
from rest_framework.decorators import action
from rest_framework.response import Response
from .models import DeviceKey, KeyTransaction, KeyStatus, KeyAction, KeyRequest, KeyRequestStatus
from accounts.models import AuditLog
from accounts.views import get_client_ip
from .serializers import (
    DeviceKeySerializer,
    GenerateKeysSerializer,
    TransferKeysSerializer,
    ActivateKeySerializer,
    KeyRequestSerializer,
    KeyTransactionSerializer
)

User = get_user_model()

ROLE_RANK = {
    'SUPER_ADMIN': 5,
    'SUPER_DISTRIBUTOR': 4,
    'DISTRIBUTOR': 3,
    'SUB_DISTRIBUTOR': 2,
    'RETAILER': 1,
    'CUSTOMER': 0,
}

def generate_random_string(length=8):
    return ''.join(random.choices(string.ascii_uppercase + string.digits, k=length))

def is_downstream_user(ancestor, target):
    """Check if target user is in ancestor's hierarchy"""
    curr = target.parent
    visited = set()
    while curr and curr.id not in visited:
        if curr == ancestor:
            return True
        visited.add(curr.id)
        curr = curr.parent
    return False


def _get_device_type_q_filter(device_type):
    """
    Builds the Q filter for device keys matching device_type and service code aliases:
    - DLC: ['DLC', 'DLC_LOCKER', 'ANDROID_DLC', 'ANDROID_DLC_LOCKER', 'ROCKETPAY']
    - IOS: ['IOS', 'IPHONE', 'MOBILE_IOS', 'IOS_LOCKER', 'APPLE_MDM', 'IOS_AGENT']
    - ANDROID: ['ANDROID', 'MOBILE_ANDROID', 'ANDROID_MDM', 'MDM', 'PARTNER_MDM', 'DPC']
    - TV: ['TV', 'SMART_TV', 'TV_LOCKER']
    - MOBILE / ALL: matches Android + iOS mobile family
    """
    from django.db.models import Q
    dev_type_upper = (device_type or '').strip().upper()
    if dev_type_upper in ['DLC', 'DLC_LOCKER', 'ANDROID_DLC', 'ANDROID_DLC_LOCKER', 'ROCKETPAY']:
        return Q(device_type__iexact='DLC') | Q(key_string__istartswith='DLC-')
    elif dev_type_upper in ['IOS', 'IPHONE', 'MOBILE_IOS', 'IOS_LOCKER', 'APPLE_MDM', 'IOS_AGENT']:
        return Q(device_type__iexact='IOS') | Q(key_string__istartswith='IOS-')
    elif dev_type_upper in ['ANDROID', 'MOBILE_ANDROID', 'ANDROID_MDM', 'MDM', 'PARTNER_MDM', 'DPC']:
        return (
            (Q(device_type__iexact='ANDROID') | Q(key_string__istartswith='AND-'))
            & ~Q(key_string__istartswith='DLC-') & ~Q(key_string__istartswith='IOS-') & ~Q(key_string__istartswith='TV-')
        )
    elif dev_type_upper in ['TV', 'SMART_TV', 'TV_LOCKER']:
        return Q(device_type__iexact='TV') | Q(key_string__istartswith='TV-')
    elif dev_type_upper in ['MOBILE', 'ALL']:
        return (
            Q(device_type__iexact='ANDROID') | Q(key_string__istartswith='AND-')
            | Q(device_type__iexact='IOS') | Q(key_string__istartswith='IOS-')
            | Q(device_type__iexact='MOBILE')
        )
    else:
        return Q(device_type__iexact=device_type)


class KeyViewSet(viewsets.GenericViewSet, viewsets.mixins.ListModelMixin, viewsets.mixins.RetrieveModelMixin):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = DeviceKeySerializer

    def get_queryset(self):
        # Users can only see keys they currently own
        return DeviceKey.objects.filter(current_owner=self.request.user)

    @action(detail=False, methods=['post'])
    def generate(self, request):
        """Only SUPER_ADMIN can generate keys"""
        if request.user.role != 'SUPER_ADMIN':
            return Response({"detail": "Only Super Admin can generate keys."}, status=status.HTTP_403_FORBIDDEN)
            
        serializer = GenerateKeysSerializer(data=request.data)
        if serializer.is_valid():
            prefix = serializer.validated_data['prefix'].upper()
            if not prefix.endswith('-'):
                prefix += '-'
                
            device_type = serializer.validated_data['device_type']
            if prefix.startswith('DLC'):
                device_type = 'DLC'
            elif prefix.startswith('AND'):
                device_type = 'ANDROID'
            elif prefix.startswith('IOS'):
                device_type = 'IOS'
            elif prefix.startswith('TV'):
                device_type = 'TV'

            quantity = serializer.validated_data['quantity']
            reference_note = serializer.validated_data.get('reference_note', '').strip()
            
            batch_id = uuid.uuid4()
            new_keys = []
            
            with transaction.atomic():
                for _ in range(quantity):
                    while True:
                        key_string = f"{prefix}{generate_random_string(8)}"
                        if not DeviceKey.objects.filter(key_string=key_string).exists():
                            break
                            
                    key = DeviceKey(
                        key_string=key_string,
                        device_type=device_type,
                        status=KeyStatus.AVAILABLE,
                        current_owner=request.user,
                        batch_id=batch_id
                    )
                    new_keys.append(key)
                    
                DeviceKey.objects.bulk_create(new_keys)
                
                created_keys = DeviceKey.objects.filter(batch_id=batch_id)
                transactions = [
                    KeyTransaction(
                        batch_id=batch_id,
                        key=k,
                        from_user=request.user,
                        to_user=request.user,
                        action=KeyAction.GENERATED,
                        notes=reference_note or f"Generated {quantity} {device_type} keys"
                    )
                    for k in created_keys
                ]
                KeyTransaction.objects.bulk_create(transactions)
                
                AuditLog.objects.create(
                    user=request.user,
                    action="GENERATED_KEYS",
                    ip_address=get_client_ip(request),
                    details={
                        "batch_id": str(batch_id),
                        "quantity": quantity,
                        "device_type": device_type,
                        "prefix": prefix,
                        "reference_note": reference_note
                    }
                )

            return Response({
                "message": f"Successfully generated {quantity} keys.",
                "batch_id": batch_id
            }, status=status.HTTP_201_CREATED)
            
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['get'])
    def dashboard(self, request):
        """Get summary of owned keys grouped by device type/prefix and status (B5 Fix)"""
        from django.db.models import Count, Case, When, Value, CharField
        
        # Group by platform prefix to cleanly distinguish DLC, Android vs iOS stock
        inventory_annotated = DeviceKey.objects.filter(current_owner=request.user).annotate(
            platform=Case(
                When(key_string__istartswith='DLC-', then=Value('DLC')),
                When(device_type__iexact='DLC', then=Value('DLC')),
                When(key_string__istartswith='IOS-', then=Value('IOS')),
                When(device_type__iexact='IOS', then=Value('IOS')),
                When(key_string__istartswith='AND-', then=Value('ANDROID')),
                When(device_type__iexact='ANDROID', then=Value('ANDROID')),
                When(key_string__istartswith='TV-', then=Value('TV')),
                When(device_type__iexact='TV', then=Value('TV')),
                default=Value('DLC'),
                output_field=CharField()
            )
        ).values('platform', 'status').annotate(count=Count('id')).order_by('platform', 'status')
        
        summary = [
            {
                "device_type": item['platform'],
                "status": item['status'],
                "count": item['count']
            }
            for item in inventory_annotated
        ]

        from .services import get_user_available_keys_breakdown
        breakdown = get_user_available_keys_breakdown(request.user) or {}
        dlc_keys_left = breakdown.get('dlc_keys', 0)
        android_keys_left = breakdown.get('mdm_keys', 0)
        mdm_keys_left = breakdown.get('mdm_keys', 0)
        ios_keys_left = breakdown.get('ios_keys', 0)
        tv_keys_left = breakdown.get('tv_keys', 0)
        total_keys_left = breakdown.get('total', 0)

        return Response({
            "inventory": summary,
            "dlc_keys_left": dlc_keys_left,
            "android_keys_left": android_keys_left,
            "mdm_keys_left": mdm_keys_left,
            "ios_keys_left": ios_keys_left,
            "tv_keys_left": tv_keys_left,
            "total_keys_left": total_keys_left,
            "available_key_count": total_keys_left,
            "available_keys_count": total_keys_left,
            "total_available_keys": total_keys_left,
            "count": total_keys_left,
            "key_count": total_keys_left,
            "total_keys": total_keys_left,
            "available_keys": breakdown,
            "keys_left": {
                "dlc_keys_left": dlc_keys_left,
                "android_keys_left": android_keys_left,
                "mdm_keys_left": mdm_keys_left,
                "ios_keys_left": ios_keys_left,
                "tv_keys_left": tv_keys_left,
                "total_keys_left": total_keys_left
            }
        })

    @action(detail=False, methods=['get'], url_path='check-balance')
    def check_balance(self, request):
        """
        Checks retailer's available key balance for a specific service
        (ANDROID_MDM, ANDROID_DLC, IOS_LOCKER, SMART_TV) or returns all services.
        """
        from .services import resolve_service_code, get_service_balance_info, get_user_available_keys_breakdown
        service_param = (
            request.query_params.get('service')
            or request.query_params.get('lock_provider')
            or request.query_params.get('os_type')
            or request.query_params.get('mdm_type')
        )
        if service_param and str(service_param).strip().upper() not in ('ALL', 'TOTAL', 'ANY', 'SUM'):
            code = resolve_service_code(service=service_param)
            return Response(get_service_balance_info(request.user, code))

        services = [
            get_service_balance_info(request.user, code)
            for code in ('ANDROID_MDM', 'ANDROID_DLC', 'IOS_LOCKER')
        ]
        breakdown = get_user_available_keys_breakdown(request.user) or {}
        total_available = (
            breakdown.get('mdm_keys', 0)
            + breakdown.get('dlc_keys', 0)
            + breakdown.get('ios_keys', 0)
        )
        return Response({
            'services': services,
            'total_available': total_available,
            'available_key_count': total_available,
            'available_keys_count': total_available,
            'available_balance': total_available,
            'count': total_available,
            'key_count': total_available,
            'total_keys': total_available,
            'available_keys': breakdown,
            'mdm_keys': breakdown.get('mdm_keys', 0),
            'android_keys': breakdown.get('android_keys', 0),
            'dpc_keys': breakdown.get('dpc_keys', 0),
            'ios_keys': breakdown.get('ios_keys', 0),
            'dlc_keys': breakdown.get('dlc_keys', 0),
        })

    @action(detail=False, methods=['get'], url_path='device-types')
    def device_types(self, request):
        """
        Send Keys Dropdown Options (Items 5 & 6):
        GET /api/keys/device-types/
        Returns strictly: Android Keys, Google DLC Locker Keys, and iOS Keys (Smart TV removed).
        """
        from .services import SEND_KEY_DEVICE_TYPES, get_user_available_keys_breakdown
        breakdown = get_user_available_keys_breakdown(request.user) or {}
        options = []
        for opt in SEND_KEY_DEVICE_TYPES:
            code = opt['code']
            bal = breakdown.get(code, 0)
            options.append({**opt, 'available_balance': bal})
        return Response({
            'device_types': options,
            'balances': {
                'ANDROID': breakdown.get('ANDROID', 0),
                'DLC': breakdown.get('DLC', 0),
                'IOS': breakdown.get('IOS', 0),
                'android_keys': breakdown.get('android_keys', 0),
                'dlc_keys': breakdown.get('dlc_keys', 0),
                'ios_keys': breakdown.get('ios_keys', 0),
            },
        })

    @action(detail=False, methods=['get'])
    def recipients(self, request):
        """
        Step 1: Select Role -> GET /api/keys/recipients/ (returns allowed roles)
        Step 2: Select User of that Role -> GET /api/keys/recipients/?role=RETAILER (returns users of that role)
        """
        user = request.user
        sender_rank = ROLE_RANK.get(user.role, 0)

        # Lower-tier roles that this user can allocate to
        allowed_roles = [
            role for role, rank in ROLE_RANK.items()
            if rank < sender_rank and role != 'CUSTOMER'
        ]

        selected_role = request.query_params.get('role')
        if not selected_role:
            return Response({
                "selectable_roles": allowed_roles
            })

        selected_role = selected_role.upper()
        if selected_role not in allowed_roles:
            return Response({
                "detail": f"Invalid role '{selected_role}'. You can select from: {allowed_roles}"
            }, status=status.HTTP_400_BAD_REQUEST)

        # Get active users of this role
        if user.role == 'SUPER_ADMIN':
            users_qs = User.objects.filter(role=selected_role, is_active=True)
        else:
            # Users in their downstream network
            def get_all_subordinates(parent_user):
                subs = list(parent_user.children.all())
                for s in subs:
                    subs.extend(get_all_subordinates(s))
                return subs

            sub_ids = [u.id for u in get_all_subordinates(user)]
            users_qs = User.objects.filter(id__in=sub_ids, role=selected_role, is_active=True)

        search = request.query_params.get('search') or request.query_params.get('q')
        if search:
            search = search.strip()
            search_q = (
                models.Q(username__icontains=search) |
                models.Q(first_name__icontains=search) |
                models.Q(last_name__icontains=search) |
                models.Q(mobile_number__icontains=search) |
                models.Q(business_name__icontains=search)
            )
            if search.isdigit():
                search_q |= models.Q(id=int(search))
            else:
                import re
                nums = re.findall(r'\d+', search)
                if nums:
                    search_q |= models.Q(id=int(nums[0]))
            users_qs = users_qs.filter(search_q)

        device_type = request.query_params.get('device_type')
        from django.db.models import Q

        from .services import get_user_available_keys_breakdown
        my_breakdown = get_user_available_keys_breakdown(user) or {}
        my_dlc = my_breakdown.get('dlc_keys', 0)
        my_and = my_breakdown.get('mdm_keys', 0)
        my_ios = my_breakdown.get('ios_keys', 0)
        my_tv = my_breakdown.get('tv_keys', 0)

        data = []
        for u in users_qs:
            keys_qs = DeviceKey.objects.filter(current_owner=u, status=KeyStatus.AVAILABLE)
            if device_type:
                keys_qs = keys_qs.filter(_get_device_type_q_filter(device_type))
            keys_count = keys_qs.count()

            u_breakdown = get_user_available_keys_breakdown(u) or {}
            u_dlc = u_breakdown.get('dlc_keys', 0)
            u_and = u_breakdown.get('mdm_keys', 0)
            u_ios = u_breakdown.get('ios_keys', 0)
            u_tv = u_breakdown.get('tv_keys', 0)

            name = f"{u.first_name} {u.last_name}".strip() or u.username

            if user.role == 'SUPER_ADMIN':
                reclaimable_count = u_breakdown.get('total', keys_count)
            else:
                reclaim_filter = models.Q(
                    current_owner=u,
                    status=KeyStatus.AVAILABLE,
                    transactions__from_user=user,
                    transactions__to_user=u,
                    transactions__action=KeyAction.ALLOCATED
                )
                if device_type:
                    reclaim_filter &= _get_device_type_q_filter(device_type)
                reclaimable_count = DeviceKey.objects.filter(reclaim_filter).distinct().count()

            parent_info = {
                "id": u.parent.id,
                "name": f"{u.parent.first_name} {u.parent.last_name}".strip() or u.parent.username,
                "username": u.parent.username,
                "role": u.parent.role,
                "role_display": u.parent.get_role_display(),
                "business_name": u.parent.business_name or "",
                "mobile_number": u.parent.mobile_number or ""
            } if u.parent else None

            data.append({
                "id": u.id,
                "name": name,
                "username": u.username,
                "role": u.role,
                "role_display": u.get_role_display(),
                "business_name": u.business_name,
                "mobile_number": u.mobile_number,
                "city": u.city,
                "state": u.state,
                "parent": parent_info,
                "current_distributor": parent_info,
                "current_available_keys": u_breakdown.get('total', keys_count),
                "reclaimable_keys_from_you": reclaimable_count,
                "dlc_keys": u_dlc,
                "android_keys": u_and,
                "mdm_keys": u_and,
                "ios_keys": u_ios,
                "tv_keys": u_tv,
                "available_keys": u_breakdown,
            })

        return Response({
            "selected_role": selected_role,
            "count": len(data),
            "my_keys_available": {
                "dlc_keys_left": my_dlc,
                "android_keys_left": my_and,
                "mdm_keys_left": my_and,
                "ios_keys_left": my_ios,
                "tv_keys_left": my_tv,
                "total_keys_left": my_breakdown.get('total', my_dlc + my_and + my_ios + my_tv),
                "available_keys": my_breakdown,
            },
            "users": data,
            "recipients": data
        })

    @action(detail=False, methods=['post'])
    def allocate(self, request):
        """
        Transfer keys down the hierarchy at any time.
        Super-Admin can transfer directly to Super Distributors, Distributors, Sub-Distributors, or Retailers.
        Super-Distributors can transfer directly to Sub-Distributors or Retailers in their network.
        """
        serializer = TransferKeysSerializer(data=request.data)
        if serializer.is_valid():
            target_role = serializer.validated_data.get('target_role')
            target_user_id = serializer.validated_data['target_user_id']
            device_type = serializer.validated_data['device_type']
            quantity = serializer.validated_data['quantity']
            reference_note = serializer.validated_data.get('reference_note', '').strip()
            
            target_user = User.objects.filter(id=target_user_id).first()
            if not target_user:
                return Response({"detail": "Target user not found."}, status=status.HTTP_404_NOT_FOUND)
                
            # If target_role was provided, validate matching role
            if target_role and target_user.role != target_role.upper():
                return Response({
                    "detail": f"Target user {target_user.username} has role '{target_user.role}', but you selected '{target_role}'."
                }, status=status.HTTP_400_BAD_REQUEST)

            # Cannot transfer to self
            if target_user == request.user:
                return Response({"detail": "You cannot allocate keys to yourself. Please specify a recipient downstream user."}, status=status.HTTP_400_BAD_REQUEST)

            # Cannot transfer to Customers (they don't hold inventory)
            if target_user.role == 'CUSTOMER':
                return Response({"detail": "Keys cannot be allocated to Customers. Keys are activated when registering a device for a customer."}, status=status.HTTP_400_BAD_REQUEST)

            sender_rank = ROLE_RANK.get(request.user.role, 0)
            target_rank = ROLE_RANK.get(target_user.role, 0)

            # Must transfer to a lower role tier
            if sender_rank <= target_rank:
                return Response({
                    "detail": f"You can only allocate keys to lower-tier roles. Your role is {request.user.role}, but target is {target_user.role}."
                }, status=status.HTTP_403_FORBIDDEN)
                
            target_name = f"{target_user.first_name} {target_user.last_name}".strip() or target_user.username
            dev_type_q = _get_device_type_q_filter(device_type)
            batch_id = uuid.uuid4()
            with transaction.atomic():
                q_filter = models.Q(current_owner=request.user, status=KeyStatus.AVAILABLE) & dev_type_q
                available_keys = DeviceKey.objects.filter(q_filter)[:quantity]
                
                if len(available_keys) < quantity:
                    return Response({
                        "detail": f"Insufficient {device_type} keys available. You currently hold {len(available_keys)} available {device_type} keys."
                    }, status=status.HTTP_400_BAD_REQUEST)
                
                key_ids = [k.id for k in available_keys]
                
                DeviceKey.objects.filter(id__in=key_ids).update(current_owner=target_user)
                
                transactions = [
                    KeyTransaction(
                        batch_id=batch_id,
                        key_id=k_id, 
                        from_user=request.user, 
                        to_user=target_user, 
                        action=KeyAction.ALLOCATED,
                        notes=reference_note or f"Allocated {quantity} {device_type} keys to {target_name}"
                    ) for k_id in key_ids
                ]
                KeyTransaction.objects.bulk_create(transactions)
                
            remaining_count = DeviceKey.objects.filter(
                models.Q(current_owner=request.user, status=KeyStatus.AVAILABLE) & dev_type_q
            ).count()

            AuditLog.objects.create(
                user=request.user,
                action="ALLOCATED_KEYS",
                ip_address=get_client_ip(request),
                details={
                    "target_user": target_user.username,
                    "quantity": quantity,
                    "device_type": device_type,
                    "reference_note": reference_note
                }
            )

            transferred_key_strings = [k.key_string for k in available_keys]
            from .services import get_user_available_keys_breakdown, KEY_CATEGORY_LABELS
            sender_breakdown = get_user_available_keys_breakdown(request.user) or {}
            recipient_breakdown = get_user_available_keys_breakdown(target_user) or {}
            transaction_id = f"TXN-KEY-{str(batch_id)[:8].upper()}"
            category_label = KEY_CATEGORY_LABELS.get(device_type, device_type)

            return Response({
                "success": True,
                "message": f"Successfully allocated {quantity} {category_label} to {target_name} ({target_user.role}).",
                "transaction_id": transaction_id,
                "key_category": category_label,
                "recipient": {
                    "id": target_user.id,
                    "name": target_name,
                    "role": target_user.role,
                    "business_name": target_user.business_name
                },
                "device_type": device_type,
                "quantity": quantity,
                "batch_id": str(batch_id),
                "transfer_status": "SUCCESS",
                "sender_wallet": sender_breakdown,
                "recipient_wallet": recipient_breakdown,
                "transferred_keys": transferred_key_strings,
                "first_key": transferred_key_strings[0] if transferred_key_strings else "",
                "your_remaining_available_keys": remaining_count
            })
            
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['post'])
    def reclaim(self, request):
        """
        Unilateral Reclaim: Higher authorities have full access to retrieve unactivated keys
        from lower-tier users irrespective of reasons, and without requiring permission from the lower user.
        - Super-Admin can reclaim keys from any user in the network (e.g. from authorized Distributors).
        - Super Distributors, Distributors, and Sub-Distributors can reclaim from their downline users (e.g. Retailers).
        - Validates the original transfer transaction for non-admin distributors so only keys originally
          allocated by that distributor can be reclaimed.
        - Synchronizes both sender and recipient wallets immediately and returns a transaction ID.
        """
        serializer = TransferKeysSerializer(data=request.data)
        if serializer.is_valid():
            target_user_id = serializer.validated_data['target_user_id']
            device_type = serializer.validated_data['device_type']
            quantity = serializer.validated_data['quantity']
            
            target_user = User.objects.filter(id=target_user_id).first()
            if not target_user:
                return Response({"detail": "Target user not found."}, status=status.HTTP_404_NOT_FOUND)
                
            if target_user == request.user:
                return Response({"detail": "You cannot reclaim keys from yourself."}, status=status.HTTP_400_BAD_REQUEST)

            sender_rank = ROLE_RANK.get(request.user.role, 0)
            target_rank = ROLE_RANK.get(target_user.role, 0)

            if sender_rank <= target_rank:
                return Response({
                    "detail": f"You can only reclaim keys from lower-tier roles. Your role is {request.user.role}, target is {target_user.role}."
                }, status=status.HTTP_403_FORBIDDEN)

            # Higher authorities can reclaim from their own downline; Super-Admin can reclaim from anyone
            if request.user.role != 'SUPER_ADMIN' and not is_downstream_user(request.user, target_user):
                return Response({
                    "detail": "You can only reclaim keys from downline users within your own hierarchy."
                }, status=status.HTTP_403_FORBIDDEN)
                
            target_name = f"{target_user.first_name} {target_user.last_name}".strip() or target_user.username
            reason = (request.data.get('reason') or serializer.validated_data.get('reference_note', '')).strip()
            dev_type_q = _get_device_type_q_filter(device_type)
            batch_id = uuid.uuid4()
            transaction_id = f"TXN-REC-{str(batch_id)[:8].upper()}"

            with transaction.atomic():
                # Validate original transfer transaction:
                # If non-super-admin distributor, only keys allocated by request.user to target_user can be reclaimed
                if request.user.role != 'SUPER_ADMIN':
                    q_filter = models.Q(
                        current_owner=target_user,
                        status=KeyStatus.AVAILABLE,
                        transactions__from_user=request.user,
                        transactions__to_user=target_user,
                        transactions__action=KeyAction.ALLOCATED
                    ) & dev_type_q
                    available_keys = list(DeviceKey.objects.filter(q_filter).distinct()[:quantity])
                    
                    if len(available_keys) < quantity:
                        return Response({
                            "detail": f"Target user {target_user.username} only has {len(available_keys)} available {device_type} keys originally allocated by you (requested {quantity})."
                        }, status=status.HTTP_400_BAD_REQUEST)
                else:
                    # Super Admin can reclaim from any distributor / authorized downline user
                    q_filter = models.Q(current_owner=target_user, status=KeyStatus.AVAILABLE) & dev_type_q
                    available_keys = list(DeviceKey.objects.filter(q_filter).distinct()[:quantity])
                    
                    if len(available_keys) < quantity:
                        return Response({
                            "detail": f"Target user {target_user.username} only has {len(available_keys)} available {device_type} keys to reclaim (requested {quantity})."
                        }, status=status.HTTP_400_BAD_REQUEST)
                
                key_ids = [k.id for k in available_keys]
                
                # Deduct keys from recipient wallet and credit back to sender wallet
                DeviceKey.objects.filter(id__in=key_ids).update(current_owner=request.user)
                
                transactions = [
                    KeyTransaction(
                        batch_id=batch_id,
                        key_id=k_id, 
                        from_user=target_user, 
                        to_user=request.user, 
                        action=KeyAction.RECLAIMED,
                        notes=reason or f"Reclaimed {quantity} {device_type} keys from {target_name}"
                    ) for k_id in key_ids
                ]
                KeyTransaction.objects.bulk_create(transactions)

            # Instantly synchronize both wallet balances
            from .services import get_user_available_keys_breakdown
            sender_breakdown = get_user_available_keys_breakdown(request.user) or {}
            recipient_breakdown = get_user_available_keys_breakdown(target_user) or {}
            sender_total = sender_breakdown.get('total', 0)
            recipient_total = recipient_breakdown.get('total', 0)

            AuditLog.objects.create(
                user=request.user,
                action="RECLAIMED_KEYS",
                ip_address=get_client_ip(request),
                details={
                    "transaction_id": transaction_id,
                    "batch_id": str(batch_id),
                    "reclaimed_from": target_user.username,
                    "quantity": quantity,
                    "device_type": device_type,
                    "reason": reason
                }
            )

            # Send in-app notification to the target user
            try:
                from accounts.models import Notification, NotificationType
                Notification.objects.create(
                    recipient=target_user,
                    sender=request.user,
                    title="Keys Reclaimed",
                    message=f"{quantity} {device_type} key(s) have been reclaimed by {request.user.get_role_display()} '{request.user.get_full_name() or request.user.username}'. Transaction ID: {transaction_id}.",
                    notification_type=NotificationType.SYSTEM
                )
            except Exception:
                pass
                
            return Response({
                "success": True,
                "message": f"Successfully reclaimed {quantity} {device_type} keys from {target_name} ({target_user.role}).",
                "transaction_id": transaction_id,
                "batch_id": str(batch_id),
                "quantity": quantity,
                "device_type": device_type,
                "reclaimed_from": {
                    "id": target_user.id,
                    "name": target_name,
                    "username": target_user.username,
                    "role": target_user.role,
                    "business_name": target_user.business_name,
                    "mobile_number": target_user.mobile_number,
                },
                "sender_wallet": {
                    "user_id": request.user.id,
                    "username": request.user.username,
                    "role": request.user.role,
                    "total_available_keys": sender_total,
                    "available_keys": sender_breakdown,
                },
                "recipient_wallet": {
                    "user_id": target_user.id,
                    "username": target_user.username,
                    "role": target_user.role,
                    "total_available_keys": recipient_total,
                    "available_keys": recipient_breakdown,
                },
                "your_total_available_keys": sender_total,
                "reclaimed_keys": [k.key_string for k in available_keys],
            })
            
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
            
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['post'])
    def activate(self, request):
        """Retailer activates a key for a customer/device"""
        serializer = ActivateKeySerializer(data=request.data)
        if serializer.is_valid():
            key_string = serializer.validated_data['key_string']
            device_id = serializer.validated_data['device_id']
            customer_id = serializer.validated_data['customer_id']
            
            customer = User.objects.filter(id=customer_id, role='CUSTOMER').first()
            if not customer:
                return Response({"detail": "Customer not found."}, status=status.HTTP_404_NOT_FOUND)
                
            with transaction.atomic():
                key = DeviceKey.objects.select_for_update().filter(key_string=key_string).first()
                if not key:
                    return Response({"detail": "Invalid key."}, status=status.HTTP_404_NOT_FOUND)
                    
                if key.current_owner != request.user:
                    return Response({"detail": "You do not own this key."}, status=status.HTTP_403_FORBIDDEN)
                    
                if key.status != KeyStatus.AVAILABLE:
                    return Response({"detail": f"Key is already {key.status}."}, status=status.HTTP_400_BAD_REQUEST)
                    
                from django.utils import timezone
                
                key.status = KeyStatus.ACTIVATED
                key.activated_on_device_id = device_id
                key.activated_for_customer = customer
                key.activated_at = timezone.now()
                key.save()
                
                KeyTransaction.objects.create(
                    batch_id=uuid.uuid4(),
                    key=key,
                    from_user=request.user,
                    to_user=customer,
                    action=KeyAction.ACTIVATED
                )
                
            return Response({"message": f"Key successfully activated for device {device_id}."})
            
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['get'], url_path='transactions')
    def transactions(self, request):
        """
        P1 Endpoint: Key history (Screen N-07).
        Lists all key lifecycle events (GENERATED, ALLOCATED, RECLAIMED, ACTIVATED).
        Filters: ?type=, ?device_type=, ?start_date=, ?end_date=, ?search=, ?export=csv
        """
        user = request.user
        qs = KeyTransaction.objects.select_related('key', 'from_user', 'to_user').order_by('-timestamp', '-id')

        if user.role != 'SUPER_ADMIN':
            subordinates = user.get_all_subordinates()
            sub_ids = [u.id for u in subordinates]
            qs = qs.filter(
                models.Q(from_user=user) | models.Q(to_user=user) |
                models.Q(from_user_id__in=sub_ids) | models.Q(to_user_id__in=sub_ids)
            )

        action_param = request.query_params.get('type') or request.query_params.get('action')
        if action_param:
            qs = qs.filter(action__iexact=action_param)

        device_type = request.query_params.get('device_type')
        if device_type:
            qs = qs.filter(key__device_type__iexact=device_type)

        start_date = request.query_params.get('start_date')
        if start_date:
            qs = qs.filter(timestamp__date__gte=start_date)

        end_date = request.query_params.get('end_date')
        if end_date:
            qs = qs.filter(timestamp__date__lte=end_date)

        search = request.query_params.get('search')
        if search:
            qs = qs.filter(
                models.Q(key__key_string__icontains=search) |
                models.Q(from_user__username__icontains=search) |
                models.Q(from_user__first_name__icontains=search) |
                models.Q(from_user__business_name__icontains=search) |
                models.Q(to_user__username__icontains=search) |
                models.Q(to_user__first_name__icontains=search) |
                models.Q(to_user__business_name__icontains=search)
            )

        ordering_param = request.query_params.get('ordering')
        if ordering_param:
            alias_map = {
                'created_at': 'timestamp',
                '-created_at': '-timestamp',
                'date': 'timestamp',
                '-date': '-timestamp',
            }
            target_field = alias_map.get(ordering_param, ordering_param)
            clean_field = target_field.lstrip('-')
            valid_fields = {f.name for f in KeyTransaction._meta.get_fields()}
            if clean_field in valid_fields:
                qs = qs.order_by(target_field)
            else:
                qs = qs.order_by('-timestamp', '-id')

        # Check if caller requested individual/detailed rows or default whole-count grouping
        view_mode = request.query_params.get('view', '').lower()
        raw_mode = request.query_params.get('raw', '').lower() in ['true', '1', 'yes']
        group_mode = request.query_params.get('group', 'true').lower() not in ['false', '0', 'no']

        if view_mode == 'detailed' or raw_mode or not group_mode:
            if request.query_params.get('export') == 'csv':
                from reports.utils import generate_csv_response
                headers = ["ID", "Batch ID", "Key String", "Device Type", "Action", "From User", "To User", "Date Time", "Notes"]
                rows = []
                for t in qs[:5000]:
                    f_name = (f"{t.from_user.first_name} {t.from_user.last_name}".strip() or t.from_user.username) if t.from_user else "System"
                    t_name = (f"{t.to_user.first_name} {t.to_user.last_name}".strip() or t.to_user.username) if t.to_user else "N/A"
                    rows.append([
                        t.id,
                        str(t.batch_id or ""),
                        t.key.key_string if t.key else "",
                        t.key.device_type if t.key else "",
                        t.action,
                        f_name,
                        t_name,
                        t.timestamp.strftime('%Y-%m-%d %H:%M:%S'),
                        t.notes or ""
                    ])
                return generate_csv_response("key_transactions_report.csv", headers, rows)

            page = self.paginate_queryset(qs)
            if page is not None:
                serializer = KeyTransactionSerializer(page, many=True)
                return self.get_paginated_response(serializer.data)

            serializer = KeyTransactionSerializer(qs, many=True)
            return Response(serializer.data)

        # Default: Grouped Whole Count view (e.g. +50 Keys instead of 50 individual +1 rows)
        grouped = {}
        for t in qs:
            group_key = t.batch_id if t.batch_id else (
                t.action,
                t.from_user_id,
                t.to_user_id,
                t.key.device_type if t.key else None,
                t.timestamp.strftime('%Y-%m-%d %H:%M:%S'),
                t.notes
            )
            if group_key not in grouped:
                from_details = None
                if t.from_user:
                    u = t.from_user
                    name = f"{u.first_name} {u.last_name}".strip() or u.username
                    from_details = {"id": u.id, "name": name, "role": u.role, "business_name": u.business_name}

                to_details = None
                if t.to_user:
                    u = t.to_user
                    name = f"{u.first_name} {u.last_name}".strip() or u.username
                    to_details = {"id": u.id, "name": name, "role": u.role, "business_name": u.business_name}

                dev_type = t.key.device_type if t.key else ""
                from .services import KEY_CATEGORY_LABELS
                category_label = KEY_CATEGORY_LABELS.get(str(dev_type).upper(), dev_type)
                sender_name = from_details['name'] if from_details else "System"
                receiver_name = to_details['name'] if to_details else "Customer"
                txn_id = f"TXN-KEY-{str(t.batch_id)[:8].upper()}" if t.batch_id else f"TXN-KEY-{t.id:06d}"

                grouped[group_key] = {
                    "id": t.id,
                    "transaction_id": txn_id,
                    "batch_id": str(t.batch_id) if t.batch_id else None,
                    "action": t.action,
                    "transfer_status": "SUCCESS",
                    "device_type": dev_type,
                    "key_category": category_label,
                    "quantity": 0,
                    "number_of_keys": 0,
                    "first_key": t.key.key_string if t.key else "",
                    "key_string": "",
                    "keys": [],
                    "from_user": t.from_user_id,
                    "sender_name": sender_name,
                    "from_user_details": from_details,
                    "to_user": t.to_user_id,
                    "receiver_name": receiver_name,
                    "to_user_details": to_details,
                    "notes": t.notes,
                    "timestamp": t.timestamp.isoformat(),
                    "transfer_date_time": t.timestamp.isoformat(),
                }

            grouped[group_key]["quantity"] += 1
            grouped[group_key]["number_of_keys"] += 1
            if t.key:
                grouped[group_key]["keys"].append(t.key.key_string)

        grouped_list = list(grouped.values())
        for item in grouped_list:
            qty = item["quantity"]
            first = item["first_key"]
            item["count"] = qty
            item["key_count"] = qty
            item["total_keys"] = qty
            item["total_count"] = qty
            item["keys_count"] = qty
            item["display_count"] = str(qty)
            if qty > 1:
                item["key_string"] = f"{qty} Keys ({first} (+{qty - 1} more))"
                item["display_key"] = f"{qty} Keys"
                item["batch_summary"] = f"{qty} Keys"
            else:
                item["key_string"] = first
                item["display_key"] = first
                item["batch_summary"] = "1 Key"

        if request.query_params.get('export') == 'csv':
            from reports.utils import generate_csv_response
            headers = ["ID", "Batch ID", "Key String", "Quantity", "Device Type", "Action", "From User", "To User", "Date Time", "Notes"]
            rows = []
            for item in grouped_list[:5000]:
                f_name = item['from_user_details']['name'] if item['from_user_details'] else "System"
                t_name = item['to_user_details']['name'] if item['to_user_details'] else "N/A"
                rows.append([
                    item['id'],
                    item['batch_id'] or "",
                    item['key_string'],
                    item['quantity'],
                    item['device_type'],
                    item['action'],
                    f_name,
                    t_name,
                    item['timestamp'],
                    item['notes'] or ""
                ])
            return generate_csv_response("key_transactions_summary.csv", headers, rows)

        page = self.paginate_queryset(grouped_list)
        if page is not None:
            return self.get_paginated_response(page)

        return Response(grouped_list)


class KeyRequestViewSet(viewsets.ModelViewSet):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = KeyRequestSerializer

    def get_queryset(self):
        user = self.request.user
        from accounts.models import is_company_user
        if is_company_user(user):
            qs = KeyRequest.objects.all().select_related('requester', 'parent')
        else:
            downline_ids = [u.id for u in user.get_all_subordinates()]
            qs = KeyRequest.objects.filter(
                models.Q(requester=user) |
                models.Q(parent=user) |
                models.Q(requester_id__in=downline_ids)
            ).select_related('requester', 'parent')

        status_param = self.request.query_params.get('status')
        if status_param:
            norm_status = status_param.strip().upper()
            if norm_status in ('DECLINED', 'REJECTED'):
                qs = qs.filter(status=KeyRequestStatus.REJECTED)
            elif norm_status == 'APPROVED':
                qs = qs.filter(status=KeyRequestStatus.APPROVED)
            elif norm_status == 'PENDING':
                qs = qs.filter(status=KeyRequestStatus.PENDING)
            elif norm_status not in ('ALL', ''):
                qs = qs.filter(status=norm_status)

        device_type_param = self.request.query_params.get('device_type')
        if device_type_param:
            qs = qs.filter(device_type__iexact=device_type_param.strip())

        os_type_param = self.request.query_params.get('os_type')
        if os_type_param:
            qs = qs.filter(os_type__iexact=os_type_param.strip())

        requester_param = self.request.query_params.get('requester')
        if requester_param:
            qs = qs.filter(requester_id=requester_param)

        parent_param = self.request.query_params.get('parent')
        if parent_param:
            qs = qs.filter(parent_id=parent_param)

        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(
                models.Q(requester__username__icontains=search) |
                models.Q(requester__first_name__icontains=search) |
                models.Q(requester__business_name__icontains=search) |
                models.Q(device_type__icontains=search) |
                models.Q(os_type__icontains=search) |
                models.Q(notes__icontains=search)
            )

        ordering = self.request.query_params.get('ordering', '-created_at')
        if ordering:
            qs = qs.order_by(ordering)
        else:
            qs = qs.order_by('-created_at')

        return qs

    @action(detail=False, methods=['get'])
    def counts(self, request):
        """Returns counts of pending, approved, and rejected/declined key requests."""
        qs = self.get_queryset()
        total = qs.count()
        pending = qs.filter(status=KeyRequestStatus.PENDING).count()
        approved = qs.filter(status=KeyRequestStatus.APPROVED).count()
        rejected = qs.filter(status=KeyRequestStatus.REJECTED).count()
        return Response({
            "total": total,
            "pending": pending,
            "approved": approved,
            "rejected": rejected,
            "declined": rejected,
        })

    def perform_create(self, serializer):
        parent = self.request.user.parent
        if not parent:
            from accounts.models import User
            parent = User.objects.filter(role='SUPER_ADMIN', is_active=True).order_by('id').first()
            if not parent:
                from rest_framework.exceptions import ValidationError
                raise ValidationError({"detail": "You do not have a parent assigned to request keys from."})
        
        from .services import resolve_service_code, resolve_strict_send_key_category, SERVICE_META
        device_type = serializer.validated_data.get('device_type', '').upper()
        os_type = serializer.validated_data.get('os_type')
        canonical_cat, err = resolve_strict_send_key_category(os_type or device_type)
        if err:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({"device_type": err})
        device_type = canonical_cat
        os_type = canonical_cat
            
        instance = serializer.save(
            requester=self.request.user,
            parent=parent,
            os_type=os_type,
            status=KeyRequestStatus.PENDING
        )

        AuditLog.objects.create(
            user=self.request.user,
            action="CREATED_KEY_REQUEST",
            ip_address=get_client_ip(self.request),
            details={
                "request_id": instance.id,
                "parent_id": instance.parent_id,
                "quantity": instance.quantity,
                "device_type": instance.device_type,
                "os_type": instance.os_type
            }
        )

        if instance.parent:
            from accounts.views import send_system_notification
            send_system_notification(
                recipient=instance.parent,
                sender=self.request.user,
                title="New Key Request Received",
                message=f"{self.request.user.username} requested {instance.quantity} {instance.os_type or instance.device_type} keys.",
                notification_type="KEY_REQUEST",
                reference_id=instance.id
            )

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        key_req = self.get_object()
        
        from accounts.models import is_company_user
        if key_req.parent != request.user and not is_company_user(request.user):
            return Response({"detail": "You are not authorized to approve this request."}, status=status.HTTP_403_FORBIDDEN)
            
        if key_req.status != KeyRequestStatus.PENDING:
            return Response({"detail": f"Request is already {key_req.status}."}, status=status.HTTP_400_BAD_REQUEST)

        # Support partial approval via ?quantity or body
        approve_qty = key_req.quantity
        if 'quantity' in request.data:
            try:
                custom_qty = int(request.data['quantity'])
                if custom_qty > 0:
                    approve_qty = min(custom_qty, key_req.quantity)
            except (ValueError, TypeError):
                pass
            
        with transaction.atomic():
            from .services import resolve_service_code, get_service_key_queryset, SERVICE_ALIASES, SERVICE_META
            requested_target = (key_req.os_type or key_req.device_type or '').upper()
            norm_target = requested_target.replace(' ', '_').replace('-', '_')

            # 1. First look for available keys owned directly by request.user
            available_keys = []
            if norm_target in SERVICE_ALIASES:
                svc_code = resolve_service_code(service=requested_target)
                available_keys = list(get_service_key_queryset(request.user, svc_code)[:approve_qty])
            else:
                available_keys = list(
                    DeviceKey.objects.filter(
                        current_owner=request.user,
                        status=KeyStatus.AVAILABLE,
                        device_type__iexact=key_req.device_type,
                    )[:approve_qty]
                )

            # 2. If request.user is a company staff / admin and needs more keys, draw from company pool
            if len(available_keys) < approve_qty and is_company_user(request.user):
                from accounts.models import User
                company_user_ids = list(
                    User.objects.filter(
                        role__in=['SUPER_ADMIN', 'COMPANY_ADMIN', 'STAFF_OPERATOR']
                    ).values_list('id', flat=True)
                )
                existing_key_ids = [k.id for k in available_keys]
                needed = approve_qty - len(available_keys)

                if norm_target in SERVICE_ALIASES:
                    svc_code = resolve_service_code(service=requested_target)
                    meta = SERVICE_META.get(svc_code, SERVICE_META['ANDROID_MDM'])
                    extra_keys = list(
                        DeviceKey.objects.filter(
                            current_owner_id__in=company_user_ids,
                            status=KeyStatus.AVAILABLE,
                        ).exclude(id__in=existing_key_ids).filter(meta['filter'])[:needed]
                    )
                else:
                    extra_keys = list(
                        DeviceKey.objects.filter(
                            current_owner_id__in=company_user_ids,
                            status=KeyStatus.AVAILABLE,
                            device_type__iexact=key_req.device_type,
                        ).exclude(id__in=existing_key_ids)[:needed]
                    )
                available_keys.extend(extra_keys)

            # 3. If still not enough and request.user is SUPER_ADMIN, auto-generate remaining keys
            if len(available_keys) < approve_qty and request.user.role == 'SUPER_ADMIN':
                needed = approve_qty - len(available_keys)
                dev_type = key_req.device_type or 'ANDROID'
                if norm_target in SERVICE_ALIASES:
                    svc_code = resolve_service_code(service=requested_target)
                    dev_type = SERVICE_META.get(svc_code, {}).get('device_type', dev_type)

                prefix_map = {
                    'ANDROID': 'AND',
                    'IOS': 'IOS',
                    'TV': 'TV',
                    'DLC': 'DLC',
                    'MOBILE': 'MOB'
                }
                prefix = prefix_map.get(dev_type.upper(), 'MOB')
                new_keys = []
                for _ in range(needed):
                    for _attempt in range(10):
                        k_str = f"{prefix}-{generate_random_string(8)}"
                        if not DeviceKey.objects.filter(key_string=k_str).exists():
                            break
                    new_keys.append(DeviceKey(
                        key_string=k_str,
                        device_type=dev_type.upper(),
                        current_owner=request.user,
                        status=KeyStatus.AVAILABLE
                    ))
                DeviceKey.objects.bulk_create(new_keys)
                created_keys = list(DeviceKey.objects.filter(key_string__in=[k.key_string for k in new_keys]))
                available_keys.extend(created_keys)

            if len(available_keys) < approve_qty:
                return Response({
                    "detail": f"You do not have enough {requested_target} keys available to fulfill this request. Available: {len(available_keys)}, Requested: {approve_qty}."
                }, status=status.HTTP_400_BAD_REQUEST)
                
            batch_id = uuid.uuid4()
            key_ids = [k.id for k in available_keys]
            DeviceKey.objects.filter(id__in=key_ids).update(current_owner=key_req.requester)
            
            transactions = [
                KeyTransaction(
                    batch_id=batch_id,
                    key_id=k.id, 
                    from_user=request.user, 
                    to_user=key_req.requester, 
                    action=KeyAction.ALLOCATED
                ) for k in available_keys
            ]
            KeyTransaction.objects.bulk_create(transactions)
            
            if approve_qty < key_req.quantity:
                key_req.notes = f"{key_req.notes or ''} [Partially Approved: {approve_qty}/{key_req.quantity}]".strip()
                key_req.quantity = approve_qty

            key_req.status = KeyRequestStatus.APPROVED
            key_req.save()
            
            transferred_key_strings = list(DeviceKey.objects.filter(id__in=key_ids).values_list('key_string', flat=True))

            # Send Notification to Requester (M9)
            from accounts.views import send_system_notification
            from accounts.models import NotificationType
            send_system_notification(
                recipient=key_req.requester,
                sender=request.user,
                title="Key Request Approved",
                message=f"Your key request for {approve_qty} {requested_target} keys has been approved.",
                notification_type=NotificationType.KEY_REQUEST_APPROVED,
                reference_id=key_req.id
            )

            AuditLog.objects.create(
                user=request.user,
                action="APPROVED_KEY_REQUEST",
                ip_address=get_client_ip(request),
                details={
                    "request_id": key_req.id,
                    "requester": key_req.requester.username,
                    "approved_quantity": approve_qty,
                    "transferred_keys": transferred_key_strings
                }
            )

        return Response({
            "message": f"Successfully approved {approve_qty} {requested_target} keys.",
            "transferred_keys": transferred_key_strings,
            "approved_quantity": approve_qty,
            "status": KeyRequestStatus.APPROVED
        })

    @action(detail=True, methods=['post'], url_path='decline')
    def decline(self, request, pk=None):
        """Alias for reject to support Admin Panel 'Decline' action."""
        return self.reject(request, pk=pk)

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        key_req = self.get_object()
        
        from accounts.models import is_company_user
        if key_req.parent != request.user and not is_company_user(request.user):
            return Response({"detail": "You are not authorized to decline this request."}, status=status.HTTP_403_FORBIDDEN)
            
        if key_req.status != KeyRequestStatus.PENDING:
            return Response({"detail": f"Request is already {key_req.status}."}, status=status.HTTP_400_BAD_REQUEST)
            
        reason = request.data.get('reason', '')
        if reason:
            key_req.notes = f"{key_req.notes or ''} [Rejected Reason: {reason}]".strip()

        key_req.status = KeyRequestStatus.REJECTED
        key_req.save()

        # Send Notification to Requester (M9)
        from accounts.views import send_system_notification
        from accounts.models import NotificationType
        send_system_notification(
            recipient=key_req.requester,
            sender=request.user,
            title="Key Request Declined",
            message=f"Your key request for {key_req.quantity} {key_req.device_type} keys was declined. Reason: {reason or 'Not specified'}",
            notification_type=NotificationType.KEY_REQUEST_REJECTED,
            reference_id=key_req.id
        )

        AuditLog.objects.create(
            user=request.user,
            action="REJECTED_KEY_REQUEST",
            ip_address=get_client_ip(request),
            details={
                "request_id": key_req.id,
                "requester": key_req.requester.username,
                "quantity": key_req.quantity,
                "reason": reason
            }
        )

        return Response({
            "message": "Request declined successfully.",
            "reason": reason,
            "status": KeyRequestStatus.REJECTED
        })
