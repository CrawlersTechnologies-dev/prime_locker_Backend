"""
Shared helpers for Device Status Sync, Unlock Audit, Hierarchy Notifications,
Wallpaper History/Restore, Command Lifecycle Resolution, and SIM Masking.
"""
from django.utils import timezone
from accounts.models import AuditLog, NotificationType, Role, User
from devices.models import (
    CommandStatus,
    CommandType,
    DeviceCommand,
    DeviceLockStatus,
    LockProvider,
    OSType,
)
from devices.services.realtime_sync import publish_device_sync_event


def mask_sensitive_identifier(val):
    raw = str(val or '').strip()
    if not raw:
        return ''
    if len(raw) <= 4:
        return 'X' * len(raw)
    return ('X' * max(4, len(raw) - 4)) + raw[-4:]


def get_hierarchy_recipients(device, include_admins=False):
    """Returns deduplicated list of User recipients for a device event across all tiers."""
    recipients = []
    seen_ids = set()

    def _add(u):
        if u and getattr(u, 'id', None) and u.id not in seen_ids:
            seen_ids.add(u.id)
            recipients.append(u)

    _add(getattr(device, 'retailer', None))
    _add(getattr(device, 'customer', None))

    curr = getattr(getattr(device, 'retailer', None), 'parent', None)
    depth = 0
    while curr and depth < 5:
        _add(curr)
        curr = getattr(curr, 'parent', None)
        depth += 1

    if include_admins:
        for adm in User.objects.filter(role__in=[Role.SUPER_ADMIN, Role.STAFF_OPERATIONS], is_active=True)[:5]:
            _add(adm)

    return recipients


def notify_device_hierarchy(device, title, message, notification_type=NotificationType.SYSTEM, sender=None, include_admins=False):
    from accounts.views import send_system_notification
    for recipient in get_hierarchy_recipients(device, include_admins=include_admins):
        try:
            send_system_notification(
                recipient=recipient,
                title=title,
                message=message,
                notification_type=notification_type,
                reference_id=device.id,
                sender=sender,
            )
        except Exception:
            pass


def supersede_pending_lock_commands(device, command_types=(CommandType.LOCK, CommandType.UNLOCK), error_msg=None):
    """
    Resolves stale PENDING LOCK/UNLOCK commands so Recent Activity does not
    linger indefinitely as 'Waiting for device' after status has settled.
    """
    now = timezone.now()
    qs = device.commands.filter(command_type__in=command_types, status=CommandStatus.PENDING)
    if qs.exists():
        qs.update(
            status=CommandStatus.EXECUTED,
            executed_at=now,
            error_message=error_msg or '',
        )


def dispatch_unlock_to_device(device, method='Unlock Code', actor=None, reason='', ip_address='127.0.0.1', instant_executed=True):
    """
    Executes atomic unlock status update, EMI contract sync, command resolution,
    FCM/provider unlock, multi-tier notifications (Retailer, Distributor, Super Distributor,
    Customer, Admin), audit logging, and real-time sync publish.
    """
    from emi.models import EMIContractStatus

    now = timezone.now()
    device.status = DeviceLockStatus.ACTIVE
    device.last_unlocked_at = now
    device.last_unlock_method = method
    device.last_unlock_status = 'SUCCESS'
    update_fields = ['status', 'last_unlocked_at', 'last_unlock_method', 'last_unlock_status']

    if getattr(device, 'phone_reset_detected', False):
        device.phone_reset_detected = False
        device.phone_reset_approved = False
        update_fields.extend(['phone_reset_detected', 'phone_reset_approved'])

    device.save(update_fields=update_fields)

    # Resolve any older waiting LOCK/UNLOCK commands
    supersede_pending_lock_commands(device)

    cmd_status = CommandStatus.EXECUTED if instant_executed else CommandStatus.PENDING
    cmd = DeviceCommand.objects.create(
        device=device,
        command_type=CommandType.UNLOCK,
        status=cmd_status,
        executed_at=now if instant_executed else None,
        issued_by=actor if (actor and getattr(actor, 'is_authenticated', False)) else None,
        parameters={
            "method": method,
            "reason": reason or f"Unlocked via {method}",
            "unlocked_at": now.isoformat(),
        },
    )

    # Push via FCM & External Lock Providers
    if getattr(device, 'fcm_token', None):
        try:
            from devices.services.fcm_service import FCMService
            FCMService.send_command(device, CommandType.UNLOCK, {"method": method})
        except Exception:
            pass

    if device.lock_provider == LockProvider.ROCKETPAY:
        from devices.services.rocketpay_service import RocketPayService
        RocketPayService.unlock_device(device=device, reason=reason or f"Unlocked via {method}", user=actor)
    elif device.lock_provider == LockProvider.PARTNER_MDM:
        from devices.services.partner_mdm_service import PartnerMDMService
        PartnerMDMService.unlock_device(device=device, reason=reason or f"Unlocked via {method}", user=actor)
    elif device.lock_provider == LockProvider.APPLE_MDM or device.os_type == OSType.IOS:
        from devices.services.apple_mdm import AppleMDMService
        AppleMDMService.take_action(
            device_reg_num=device.provider_device_id or device.serial_number or device.imei,
            action="UNLOCK",
        )

    if device.emi_contract:
        device.emi_contract.status = EMIContractStatus.ACTIVE
        device.emi_contract.save(update_fields=['status'])

    # Notify Retailer, Distributor, Super Distributor, Customer, and Admin
    notify_device_hierarchy(
        device=device,
        title="Device Unlocked",
        message=f"Device {device.imei} was unlocked via {method} at {now.strftime('%Y-%m-%d %H:%M:%S')}.",
        notification_type=NotificationType.DEVICE_UNLOCK,
        sender=actor if (actor and getattr(actor, 'is_authenticated', False)) else None,
        include_admins=True,
    )

    AuditLog.objects.create(
        user=actor if (actor and getattr(actor, 'is_authenticated', False)) else (device.retailer or device.customer),
        action="OFFLINE_CODE_UNLOCKED" if 'Code' in method else "REMOTE_UNLOCK_DEVICE",
        ip_address=ip_address,
        details={
            "device_id": device.id,
            "imei": device.imei,
            "unlock_method": method,
            "unlock_status": "SUCCESS",
            "unlocked_at": now.isoformat(),
            "reason": reason,
        },
    )

    snapshot = publish_device_sync_event(
        device,
        event_type="DEVICE_UNLOCKED",
        extra={
            "command_id": cmd.id,
            "command_status": cmd.status,
            "unlock_method": method,
            "unlock_status": "SUCCESS",
            "unlocked_at": now.isoformat(),
        },
    )
    return cmd, snapshot


def apply_wallpaper_to_device(device, wallpaper_url, lock_wallpaper=True, actor=None):
    """
    Applies a wallpaper URL to a device while preserving history for instant restore.
    Returns (success, command_or_none).
    """
    if device.lock_provider == LockProvider.ROCKETPAY:
        return False, None

    clean_url = str(wallpaper_url or '').strip()
    if not clean_url:
        return False, None

    current_url = (device.custom_wallpaper_url or '').strip()
    history = list(device.wallpaper_history or [])

    if current_url and current_url != clean_url:
        device.previous_wallpaper_url = current_url
        if not history or history[-1] != current_url:
            history.append(current_url)

    if not history or history[-1] != clean_url:
        history.append(clean_url)

    device.custom_wallpaper_url = clean_url
    device.wallpaper_locked = bool(lock_wallpaper)
    device.wallpaper_history = history[-20:]
    device.save(update_fields=['custom_wallpaper_url', 'previous_wallpaper_url', 'wallpaper_locked', 'wallpaper_history'])

    cmd = DeviceCommand.objects.create(
        device=device,
        command_type=CommandType.SET_WALLPAPER,
        issued_by=actor if (actor and getattr(actor, 'is_authenticated', False)) else None,
        parameters={
            "wallpaper_url": clean_url,
            "wallpaper_locked": device.wallpaper_locked,
        },
    )
    if getattr(device, 'fcm_token', None):
        try:
            from devices.services.fcm_service import FCMService
            FCMService.send_command(device, CommandType.SET_WALLPAPER, {
                "wallpaper_url": clean_url,
                "wallpaper_locked": device.wallpaper_locked,
            })
        except Exception:
            pass

    publish_device_sync_event(device, event_type="WALLPAPER_UPDATED", extra={"wallpaper_url": clean_url})
    return True, cmd


def restore_last_wallpaper_on_device(device, actor=None):
    """
    Removes the currently active wallpaper and restores the last assigned non-blank
    wallpaper from history (or retailer default) so the screen never becomes blank.
    """
    current_url = (device.custom_wallpaper_url or '').strip()
    history = [u for u in (device.wallpaper_history or []) if str(u or '').strip()]

    # Remove trailing entries matching current_url
    while history and history[-1] == current_url:
        history.pop()

    restored_url = history[-1] if history else (device.previous_wallpaper_url or '')
    if restored_url == current_url:
        restored_url = ''
    if not restored_url and device.retailer and getattr(device.retailer, 'default_wallpaper_url', None):
        candidate = str(device.retailer.default_wallpaper_url).strip()
        if candidate != current_url:
            restored_url = candidate
        elif getattr(device.retailer, 'previous_wallpaper_url', None):
            restored_url = str(device.retailer.previous_wallpaper_url).strip()

    if restored_url:
        device.custom_wallpaper_url = restored_url
        device.previous_wallpaper_url = current_url or device.previous_wallpaper_url
        if not history or history[-1] != restored_url:
            history.append(restored_url)
        device.wallpaper_history = history[-20:]
        device.wallpaper_locked = True
        device.save(update_fields=['custom_wallpaper_url', 'previous_wallpaper_url', 'wallpaper_history', 'wallpaper_locked'])

        cmd = DeviceCommand.objects.create(
            device=device,
            command_type=CommandType.SET_WALLPAPER,
            issued_by=actor if (actor and getattr(actor, 'is_authenticated', False)) else None,
            parameters={"wallpaper_url": restored_url, "restored": True},
        )
        if getattr(device, 'fcm_token', None):
            try:
                from devices.services.fcm_service import FCMService
                FCMService.send_command(device, CommandType.SET_WALLPAPER, {"wallpaper_url": restored_url, "restored": True})
            except Exception:
                pass
        publish_device_sync_event(device, event_type="WALLPAPER_RESTORED", extra={"wallpaper_url": restored_url})
        return True, restored_url, cmd

    # Fallback: if there is truly only 1 wallpaper ever assigned and no prior one exists, retain it rather than blanking
    return False, current_url, None
