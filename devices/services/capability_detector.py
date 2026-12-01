"""
Dynamic Platform Capability Detection Engine (Item 10A).
Detects and stores platform-specific capabilities separately per device across:
  - ANDROID (Android MDM / Prime Agent)
  - DLC (Google DLC Locker / RocketPay)
  - IOS (Apple MDM / Supervised DEP)
Tracks SUPPORTED, ACTIVATED, and WORKING independently for every feature.
"""
from django.utils import timezone
from devices.models import (
    DeviceFeatureCapability,
    DeviceLockStatus,
    DeviceScannerState,
    LockProvider,
    OSType,
)


def resolve_device_platform(device):
    if device.lock_provider == LockProvider.ROCKETPAY:
        return 'DLC'
    if device.lock_provider == LockProvider.APPLE_MDM or device.os_type == OSType.IOS:
        return 'IOS'
    return 'ANDROID'


def detect_and_sync_capabilities(device):
    """
    Evaluates real provider configuration, enrollment state, device state (NEW vs RUNNING),
    and executed commands/webhooks to update DeviceFeatureCapability rows.
    Returns structured summary of features.
    """
    platform = resolve_device_platform(device)
    is_enrolled = bool(device.is_activated or device.provider_device_id or device.status in (DeviceLockStatus.ACTIVE, DeviceLockStatus.LOCKED))
    is_new_device = (device.device_state == DeviceScannerState.NEW)
    recent_ping = device.is_online

    specs = []

    if platform == 'ANDROID':
        has_dpc = (device.lock_provider == LockProvider.PARTNER_MDM)
        specs = [
            ('DEVICE_LOCK_UNLOCK', 'Device Lock / Unlock', True, is_enrolled, is_enrolled and (recent_ping or has_dpc)),
            ('CAMERA_BLOCK', 'Camera Block', True, bool(device.camera_disabled), bool(device.camera_disabled and is_enrolled)),
            ('SOCIAL_MEDIA_LOCK', 'Social Media Lock', True, bool(device.social_media_disabled or device.whatsapp_disabled or device.instagram_disabled or device.facebook_disabled), bool((device.social_media_disabled or device.whatsapp_disabled) and is_enrolled)),
            ('HIDE_SHOW_APPS', 'Hide Apps / Show Apps', is_new_device or has_dpc, bool(device.hide_application), bool(device.hide_application and is_enrolled)),
            ('HARD_RESET_PROTECTION', 'Hard Reset Protection', is_new_device or has_dpc, bool(device.block_factory_reset), bool(device.block_factory_reset and is_enrolled)),
            ('FRP_PROTECTION', 'Factory Reset Protection (FRP)', True, bool(device.frp_protection_enabled), bool(device.frp_protection_enabled and is_enrolled)),
            ('SIM_CHANGE_ALERT', 'SIM Change Alert', True, is_enrolled, bool(is_enrolled and (device.sim_operator or device.sim_serial or recent_ping))),
            ('WALLPAPER_MANAGEMENT', 'Wallpaper Management', True, bool(device.custom_wallpaper_url or device.wallpaper_locked), bool((device.custom_wallpaper_url or device.wallpaper_locked) and is_enrolled)),
            ('LOCATION_TRACKING', 'Location Tracking', True, bool(device.current_latitude and device.current_longitude) or is_enrolled, bool(device.last_location_at is not None)),
            ('WIFI_MANAGEMENT', 'Wi-Fi Management', is_new_device or has_dpc, bool(device.wifi_disabled) or is_enrolled, bool(is_enrolled and recent_ping)),
            ('USB_DEBUGGING_CONTROL', 'USB Debugging Control', is_new_device or has_dpc, bool(device.usb_debugging_disabled), bool(device.usb_debugging_disabled and is_enrolled)),
            ('OFFLINE_LOCK_UNLOCK', 'Offline Lock / Unlock', True, bool(device.offline_unlock_code), bool(device.offline_unlock_code and is_enrolled)),
        ]
    elif platform == 'DLC':
        provider_ready = bool(device.provider_device_id or is_enrolled)
        provider_active = provider_ready and str(device.provider_status or '').upper() not in ('', 'FAILED', 'UNREGISTERED')
        controls = {}
        try:
            from devices.services.rocketpay_service import RocketPayService
            if device.provider_device_id:
                ctrl_res = RocketPayService.get_controls_status(device)
                if isinstance(ctrl_res, dict) and not ctrl_res.get('error'):
                    controls = ctrl_res
        except Exception:
            controls = {}

        on_list = set(str(x).upper() for x in (controls.get('on') or []))
        has_emi = bool(device.emi_contract_id)
        specs = [
            ('REMOTE_DEVICE_LOCK', 'Remote Device Lock', True, provider_ready, provider_active),
            ('REMOTE_DEVICE_UNLOCK', 'Remote Device Unlock', True, provider_ready, provider_active),
            ('EMI_LOCK', 'EMI Lock', True, has_emi and provider_ready, has_emi and provider_active),
            ('EMI_UNLOCK', 'EMI Unlock', True, has_emi and provider_ready, has_emi and provider_active),
            ('DEVICE_STATUS', 'Device Status', True, provider_ready, provider_active),
            ('DEVICE_SYNCHRONIZATION', 'Device Synchronization', True, provider_ready, provider_active),
            ('SUPPORTED_DEVICE_POLICIES', 'Supported Device Policies', True, provider_ready, bool(on_list) or provider_active),
            ('CAMERA_CONTROL', 'Camera Lock (Provider)', True, 'CAMERA' in on_list or bool(device.camera_disabled), 'CAMERA' in on_list),
            ('HARD_RESET_CONTROL', 'Hard Reset Block (Provider)', True, 'HARD_RESET' in on_list or bool(device.block_factory_reset), 'HARD_RESET' in on_list or provider_active),
            ('AUDIO_REMINDER', 'Audio Warning / Screen Reminder', True, provider_ready, provider_active),
        ]
    else:  # IOS
        supervised_ready = bool(device.provider_device_id or is_enrolled)
        mdm_working = supervised_ready and str(device.provider_status or '').upper() not in ('', 'FAILED', 'UNREGISTERED')
        specs = [
            ('DEVICE_LOCK', 'Device Lock', True, supervised_ready, mdm_working),
            ('DEVICE_UNLOCK_CLEAR_PASSCODE', 'Device Unlock / Clear Passcode', supervised_ready, supervised_ready, mdm_working),
            ('LOST_MODE', 'Lost Mode (Supervised)', supervised_ready, supervised_ready, mdm_working),
            ('DEVICE_INFORMATION', 'Device Information', True, supervised_ready, mdm_working),
            ('DEVICE_LOCATION', 'Device Location (Lost Mode / Authorized)', supervised_ready, bool(device.current_latitude and device.current_longitude) or supervised_ready, bool(device.last_location_at) or mdm_working),
            ('APP_MANAGEMENT', 'App Management', supervised_ready, supervised_ready, mdm_working),
            ('APP_INSTALLATION', 'App Installation', supervised_ready, supervised_ready, mdm_working),
            ('APP_REMOVAL', 'App Removal', supervised_ready, supervised_ready, mdm_working),
            ('RESTRICTIONS_MANAGEMENT', 'Restrictions Management', True, bool(device.camera_disabled or device.social_media_disabled or supervised_ready), mdm_working),
            ('WIFI_CONFIGURATION', 'Wi-Fi Configuration', supervised_ready, supervised_ready, mdm_working),
            ('DEVICE_POLICY_MANAGEMENT', 'Device Policy Management', True, supervised_ready, mdm_working),
            ('MDM_SYNCHRONIZATION', 'MDM Synchronization', True, supervised_ready, mdm_working),
        ]

    # Remove stale platform rows if device lock_provider changed
    DeviceFeatureCapability.objects.filter(device=device).exclude(platform=platform).delete()

    saved_features = []
    for key, label, supported, activated, working in specs:
        cap, _ = DeviceFeatureCapability.objects.update_or_create(
            device=device,
            platform=platform,
            feature_key=key,
            defaults={
                'feature_label': label,
                'supported': bool(supported),
                'activated': bool(supported and activated),
                'working': bool(supported and activated and working),
                'details': {
                    'device_state': device.device_state,
                    'lock_provider': device.lock_provider,
                    'is_enrolled': is_enrolled,
                },
            },
        )
        saved_features.append(cap)

    is_running_mode = (device.device_state == DeviceScannerState.RUNNING and is_enrolled)
    visible = []
    for cap in saved_features:
        if is_running_mode:
            if not (cap.supported and (cap.activated or cap.working)):
                continue
        else:
            if not cap.supported:
                continue
        visible.append({
            'feature_key': cap.feature_key,
            'feature_label': cap.feature_label,
            'platform': cap.platform,
            'supported': cap.supported,
            'activated': cap.activated,
            'working': cap.working,
            'statuses': {
                'SUPPORTED': cap.supported,
                'ACTIVATED': cap.activated,
                'WORKING': cap.working,
            },
            'last_checked_at': cap.last_checked_at.isoformat() if cap.last_checked_at else timezone.now().isoformat(),
        })

    return {
        'device_id': device.id,
        'imei': device.imei,
        'platform': platform,
        'device_state': device.device_state,
        'is_running_enrolled': is_running_mode,
        'lock_provider': device.lock_provider,
        'total_visible_features': len(visible),
        'features': visible,
    }
