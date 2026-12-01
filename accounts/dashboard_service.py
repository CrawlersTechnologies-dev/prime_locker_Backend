"""
Dashboard & Analytics Query Engine (Items 9 & 14).
Computes live database metrics for:
  - Today's Key Usage (Android, Google DLC Locker, iOS)
  - Business Network Statistics (Retailer, Distributor, Super Distributor breakdown)
  - Key Usage by User Type Report
  - Daily / Monthly Consumption & Registration Growth Analytics
  - Super Distributor Dashboard (Active/Inactive Retailers, Today & Monthly Activations)
"""
from datetime import timedelta
from django.db.models import Count, Q
from django.db.models.functions import TruncDate, TruncMonth
from django.utils import timezone


def resolve_date_range(range_param, start_date_str=None, end_date_str=None):
    today = timezone.localdate()
    r = str(range_param or '').strip().lower()
    start_date = None
    end_date = today

    if r == 'today':
        start_date = today
        end_date = today
    elif r == 'yesterday':
        start_date = today - timedelta(days=1)
        end_date = start_date
    elif r in ('7d', 'last_7_days'):
        start_date = today - timedelta(days=6)
        end_date = today
    elif r in ('30d', 'last_30_days'):
        start_date = today - timedelta(days=29)
        end_date = today
    elif r == 'this_month':
        start_date = today.replace(day=1)
        end_date = today
    elif start_date_str:
        try:
            start_date = timezone.datetime.strptime(start_date_str, '%Y-%m-%d').date()
        except ValueError:
            start_date = None
        if end_date_str:
            try:
                end_date = timezone.datetime.strptime(end_date_str, '%Y-%m-%d').date()
            except ValueError:
                end_date = today

    return start_date, end_date, today


def _platform_q():
    android_q = (
        (Q(key_string__istartswith='AND-') | Q(device_type__iexact='ANDROID'))
        & ~Q(key_string__istartswith='DLC-')
        & ~Q(key_string__istartswith='IOS-')
        & ~Q(key_string__istartswith='TV-')
    )
    dlc_q = Q(key_string__istartswith='DLC-') | Q(device_type__iexact='DLC')
    ios_q = Q(key_string__istartswith='IOS-') | Q(device_type__iexact='IOS')
    return android_q, dlc_q, ios_q


def build_today_key_usage(target_date=None):
    """
    Counts only confirmed DeviceKey rows with status=ACTIVATED on target_date.
    """
    from keys.models import DeviceKey, KeyStatus
    today = target_date or timezone.localdate()
    android_q, dlc_q, ios_q = _platform_q()

    used_qs = DeviceKey.objects.filter(
        status=KeyStatus.ACTIVATED,
        activated_at__date=today,
    )
    and_used = used_qs.filter(android_q).count()
    dlc_used = used_qs.filter(dlc_q).count()
    ios_used = used_qs.filter(ios_q).count()

    return {
        "date": str(today),
        "today_android_keys_used": and_used,
        "today_google_dlc_keys_used": dlc_used,
        "today_ios_keys_used": ios_used,
        "total_keys_used_today": and_used + dlc_used + ios_used,
    }


def build_business_network_stats(downline_qs, today=None):
    """
    Returns detailed Total, Active, Inactive, Blocked, and Today's New counts
    for RETAILER, DISTRIBUTOR, and SUPER_DISTRIBUTOR.
    """
    today = today or timezone.localdate()
    stats = {}

    for role_code, label in (
        ('RETAILER', 'retailer'),
        ('DISTRIBUTOR', 'distributor'),
        ('SUPER_DISTRIBUTOR', 'super_distributor'),
    ):
        role_qs = downline_qs.filter(role=role_code)
        total = role_qs.count()
        blocked = role_qs.filter(Q(approval_step='SUSPENDED') | Q(is_active=False)).count()
        active = role_qs.filter(is_active=True, approval_step='ACTIVE').count()
        inactive = max(total - active - role_qs.filter(approval_step='SUSPENDED', is_active=True).count(), 0)
        todays_new = role_qs.filter(date_joined__date=today).count()

        stats[label] = {
            "total": total,
            "active": active,
            "inactive": inactive,
            "blocked": blocked,
            "todays_new": todays_new,
        }

    return stats


def build_key_usage_analytics(downline_qs, start_date=None, end_date=None, today=None):
    """
    Generates chart-ready datasets for Android vs Google DLC vs iOS Key Usage,
    Daily/Monthly Key Consumption, and Registration Growth.
    """
    from keys.models import DeviceKey, KeyStatus

    today = today or timezone.localdate()
    eff_start = start_date or (today - timedelta(days=29))
    eff_end = end_date or today
    android_q, dlc_q, ios_q = _platform_q()

    activated_qs = DeviceKey.objects.filter(
        status=KeyStatus.ACTIVATED,
        activated_at__date__gte=eff_start,
        activated_at__date__lte=eff_end,
    )

    platform_comparison = {
        "android_keys_used": activated_qs.filter(android_q).count(),
        "google_dlc_keys_used": activated_qs.filter(dlc_q).count(),
        "ios_keys_used": activated_qs.filter(ios_q).count(),
    }

    daily_consumption = [
        {"date": str(row['day']), "count": row['count']}
        for row in activated_qs.annotate(day=TruncDate('activated_at'))
        .values('day')
        .annotate(count=Count('id'))
        .order_by('day')
    ]

    monthly_qs = DeviceKey.objects.filter(status=KeyStatus.ACTIVATED, activated_at__isnull=False)
    monthly_consumption = [
        {"month": row['month'].strftime('%Y-%m') if row['month'] else None, "count": row['count']}
        for row in monthly_qs.annotate(month=TruncMonth('activated_at'))
        .values('month')
        .annotate(count=Count('id'))
        .order_by('-month')[:12]
    ]

    growth = {}
    for role_code, key in (
        ('RETAILER', 'retailer_growth'),
        ('DISTRIBUTOR', 'distributor_growth'),
        ('SUPER_DISTRIBUTOR', 'super_distributor_growth'),
    ):
        rows = (
            downline_qs.filter(
                role=role_code,
                date_joined__date__gte=eff_start,
                date_joined__date__lte=eff_end,
            )
            .annotate(day=TruncDate('date_joined'))
            .values('day')
            .annotate(count=Count('id'))
            .order_by('day')
        )
        growth[key] = [{"date": str(r['day']), "count": r['count']} for r in rows]

    return {
        "start_date": str(eff_start),
        "end_date": str(eff_end),
        "platform_comparison": platform_comparison,
        "daily_key_consumption": daily_consumption,
        "monthly_key_consumption": list(reversed(monthly_consumption)),
        **growth,
    }


def build_user_key_usage_report(role_code='RETAILER', allowed_user_ids=None):
    """
    Returns Retailer-wise, Distributor-wise, or Super Distributor-wise key usage:
    Account Name, Available Balance, Used Keys (Android/DLC/iOS), Transferred Keys.
    """
    from accounts.models import User
    from keys.models import DeviceKey, KeyAction, KeyStatus, KeyTransaction
    from keys.services import get_user_available_keys_breakdown

    qs = User.objects.filter(role=role_code.upper()).order_by('first_name', 'username')
    if allowed_user_ids is not None:
        qs = qs.filter(id__in=allowed_user_ids)

    android_q, dlc_q, ios_q = _platform_q()
    rows = []
    for u in qs[:200]:
        avail = get_user_available_keys_breakdown(u) or {}
        if u.role == 'RETAILER':
            used_base = DeviceKey.objects.filter(
                Q(transactions__from_user=u, transactions__action=KeyAction.ACTIVATED) |
                Q(enrolled_device__retailer=u, status=KeyStatus.ACTIVATED)
            ).distinct()
        else:
            down_ids = [sub.id for sub in u.get_all_subordinates()]
            used_base = DeviceKey.objects.filter(
                status=KeyStatus.ACTIVATED,
                enrolled_device__retailer_id__in=down_ids,
            ).distinct()

        and_used = used_base.filter(android_q).count()
        dlc_used = used_base.filter(dlc_q).count()
        ios_used = used_base.filter(ios_q).count()
        transferred = KeyTransaction.objects.filter(from_user=u, action=KeyAction.ALLOCATED).count()

        acc_name = u.business_name or f"{u.first_name} {u.last_name}".strip() or u.username
        rows.append({
            "user_id": u.id,
            "username": u.username,
            "account_name": acc_name,
            "role": u.role,
            "available_balance": {
                "total": avail.get('mdm_keys', 0) + avail.get('dlc_keys', 0) + avail.get('ios_keys', 0),
                "android_keys": avail.get('mdm_keys', 0),
                "dlc_keys": avail.get('dlc_keys', 0),
                "ios_keys": avail.get('ios_keys', 0),
            },
            "used_keys": {
                "total": and_used + dlc_used + ios_used,
                "android_keys": and_used,
                "dlc_keys": dlc_used,
                "ios_keys": ios_used,
            },
            "transferred_keys": transferred,
        })
    return rows


def build_super_distributor_stats(user, month=None, year=None):
    """
    Super Distributor Dashboard KPIs (Item 14):
    - Active Retailers & Inactive Retailers strictly under this Super Distributor
    - Today's Activations (using server localdate, distinct activated devices)
    - Monthly Activations filterable by month & year
    """
    from accounts.models import User, is_company_user
    from devices.models import Device

    today = timezone.localdate()
    target_month = int(month) if month else today.month
    target_year = int(year) if year else today.year

    if is_company_user(user):
        retailer_qs = User.objects.filter(role='RETAILER')
    else:
        sub_ids = [u.id for u in user.get_all_subordinates() if u.role == 'RETAILER']
        retailer_qs = User.objects.filter(id__in=sub_ids, role='RETAILER')

    active_retailers = retailer_qs.filter(is_active=True, approval_step='ACTIVE').count()
    inactive_retailers = retailer_qs.exclude(is_active=True, approval_step='ACTIVE').count()

    retailer_ids = list(retailer_qs.values_list('id', flat=True))
    activated_devices = Device.objects.filter(
        retailer_id__in=retailer_ids,
        is_activated=True,
        activated_at__isnull=False,
    ).distinct()

    todays_activations = activated_devices.filter(activated_at__date=today).count()
    monthly_activations = activated_devices.filter(
        activated_at__year=target_year,
        activated_at__month=target_month,
    ).count()

    return {
        "super_distributor_id": user.id,
        "server_date": str(today),
        "month": target_month,
        "year": target_year,
        "active_retailers": active_retailers,
        "inactive_retailers": inactive_retailers,
        "total_retailers": active_retailers + inactive_retailers,
        "todays_activations": todays_activations,
        "monthly_activations": monthly_activations,
        "drilldown_endpoints": {
            "active_retailers_url": "/api/retailers/?status=active",
            "inactive_retailers_url": "/api/retailers/?status=inactive",
            "todays_activations_url": "/api/devices/?activation_period=today",
            "monthly_activations_url": f"/api/devices/?activation_period=monthly&month={target_month}&year={target_year}",
        },
    }
