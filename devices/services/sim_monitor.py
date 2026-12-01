"""
SIM Change & Anti-Fraud Telemetry Processor (Item 12).
- Detects SIM replacement, SIM removal, and dual-SIM slot 2 changes.
- Enforces iOS restriction: does not fabricate local SIM swap claims on iOS devices
  unless supplied via supported MDM/operator metadata.
- Masks sensitive ICCID/IMSI/phone numbers (XXXX1234).
- Deduplicates repeat alerts and sends SMS strictly to the original registered retailer.
"""
import json
import logging
import os
import urllib.parse
import urllib.request
from django.utils import timezone
from accounts.models import AuditLog, NotificationType
from devices.models import OSType, SIMChangeAlertLog
from devices.services.sync_helpers import mask_sensitive_identifier, notify_device_hierarchy

logger = logging.getLogger(__name__)


def _format_masked_sim(operator=None, number=None, serial=None):
    op = str(operator or '').strip() or 'Unknown'
    tail = mask_sensitive_identifier(number or serial)
    return f"{op} - {tail}" if tail else op


def _dispatch_sim_alert_sms(mobile_number, message_text):
    """Dispatches SIM change security SMS to registered retailer and returns (status, response_text)."""
    if not mobile_number:
        return 'SKIPPED', 'No registered retailer mobile number.'

    sms_url = os.environ.get('SMS_GATEWAY_URL', '').strip()
    sms_key = os.environ.get('SMS_GATEWAY_KEY', '').strip()
    sender_id = os.environ.get('SMS_SENDER_ID', 'PRLOCK').strip()
    template_id = os.environ.get('SMS_SIM_ALERT_TEMPLATE_ID', os.environ.get('SMS_DLT_TEMPLATE_ID', '')).strip()

    is_configured = (
        sms_url
        and sms_key
        and sms_url != 'https://api.sms-provider.com/send'
        and sms_key != 'your_sms_gateway_key_here'
    )
    if not is_configured:
        logger.info("[SIM ALERT SMS SIMULATED] To %s: %s", mask_sensitive_identifier(mobile_number), message_text)
        return 'SIMULATED', 'SMS gateway unconfigured; logged in simulation mode.'

    digits_only = ''.join(ch for ch in str(mobile_number) if ch.isdigit())
    clean_phone = digits_only[-10:] if len(digits_only) >= 10 else digits_only
    payload_dict = {
        'authkey': sms_key,
        'apikey': sms_key,
        'to': mobile_number,
        'mobile': clean_phone,
        'phone': clean_phone,
        'message': message_text,
        'text': message_text,
        'sender': sender_id,
        'template_id': template_id,
        'route': '4',
    }
    try:
        if 'apitxt.com' in sms_url.lower():
            body = urllib.parse.urlencode(payload_dict).encode('utf-8')
            ctype = 'application/x-www-form-urlencoded'
        else:
            body = json.dumps(payload_dict).encode('utf-8')
            ctype = 'application/json'
        req = urllib.request.Request(
            sms_url,
            data=body,
            headers={'Content-Type': ctype, 'Authorization': f'Bearer {sms_key}', 'apikey': sms_key},
            method='POST',
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            resp_text = resp.read().decode('utf-8', errors='ignore')[:300]
            return 'SENT', resp_text
    except Exception as exc:
        logger.warning("SIM alert SMS delivery failed to %s: %s", mask_sensitive_identifier(mobile_number), exc)
        return 'FAILED', str(exc)[:300]


def process_sim_telemetry(device, incoming_data, ip_address='127.0.0.1'):
    """
    Compares incoming SIM slot 1 & slot 2 telemetry against stored device SIM state.
    Returns list of created SIMChangeAlertLog records.
    """
    if device.os_type == OSType.IOS and not incoming_data.get('mdm_carrier_verified'):
        # Apple does not permit direct local SIM/ICCID monitoring on standard iOS
        return []

    events = []
    now = timezone.now()

    def _sim_struct(op, num, ser):
        return {
            "operator": op or "",
            "number": mask_sensitive_identifier(num),
            "serial": mask_sensitive_identifier(ser),
        }

    # Check Slot 1
    in_op1 = (incoming_data.get('sim_operator') or '').strip()
    in_num1 = (incoming_data.get('sim_number') or '').strip()
    in_ser1 = (incoming_data.get('sim_serial') or '').strip()
    sim1_removed = str(incoming_data.get('sim_removed') or incoming_data.get('sim_state', '')).upper() in ('TRUE', '1', 'ABSENT', 'REMOVED', 'EMPTY')

    if sim1_removed and (device.sim_serial or device.sim_number or device.sim_operator):
        events.append((
            1, 'SIM_REMOVED',
            _format_masked_sim(device.sim_operator, device.sim_number, device.sim_serial),
            'No SIM / Removed',
            _sim_struct(device.sim_operator, device.sim_number, device.sim_serial),
            {"operator": "Removed", "number": "", "serial": ""},
        ))
    elif (device.sim_serial and in_ser1 and device.sim_serial.strip() != in_ser1) or (
        not device.sim_serial and device.sim_number and in_num1 and device.sim_number.strip() != in_num1
    ):
        events.append((
            1, 'SIM_REPLACED',
            _format_masked_sim(device.sim_operator, device.sim_number, device.sim_serial),
            _format_masked_sim(in_op1 or device.sim_operator, in_num1, in_ser1),
            _sim_struct(device.sim_operator, device.sim_number, device.sim_serial),
            _sim_struct(in_op1 or device.sim_operator, in_num1, in_ser1),
        ))

    # Check Slot 2 (Dual SIM)
    in_op2 = (incoming_data.get('sim_operator_2') or '').strip()
    in_num2 = (incoming_data.get('sim_number_2') or '').strip()
    sim2_removed = str(incoming_data.get('sim_2_removed') or incoming_data.get('sim_state_2', '')).upper() in ('TRUE', '1', 'ABSENT', 'REMOVED', 'EMPTY')

    if sim2_removed and (device.sim_number_2 or device.sim_operator_2):
        events.append((
            2, 'SIM_REMOVED',
            _format_masked_sim(device.sim_operator_2, device.sim_number_2, None),
            'No SIM / Removed',
            _sim_struct(device.sim_operator_2, device.sim_number_2, None),
            {"operator": "Removed", "number": "", "serial": ""},
        ))
    elif device.sim_number_2 and in_num2 and device.sim_number_2.strip() != in_num2:
        events.append((
            2, 'SLOT_CHANGED',
            _format_masked_sim(device.sim_operator_2, device.sim_number_2, None),
            _format_masked_sim(in_op2 or device.sim_operator_2, in_num2, None),
            _sim_struct(device.sim_operator_2, device.sim_number_2, None),
            _sim_struct(in_op2 or device.sim_operator_2, in_num2, None),
        ))

    if not events:
        return []

    created_logs = []
    if not isinstance(device.sim_history, list):
        device.sim_history = []

    retailer = device.retailer
    retailer_mobile = str(getattr(retailer, 'mobile_number', '') or getattr(retailer, 'store_phone', '') or '').strip()
    retailer_name = (getattr(retailer, 'business_name', None) or (retailer.get_full_name() if retailer else '') or (retailer.username if retailer else ''))
    customer = device.customer
    cust_name = (customer.get_full_name() if customer else '') or (customer.username if customer else 'Customer')

    for slot, ev_type, old_summary, new_summary, old_struct, new_struct in events:
        dedup_key = f"{device.imei}|slot{slot}|{ev_type}|{old_summary}|{new_summary}"
        if SIMChangeAlertLog.objects.filter(device=device, dedup_key=dedup_key).exists():
            continue

        device.sim_changed = True
        device.sim_change_detected_at = now
        device.sim_history.append({
            "timestamp": now.isoformat(),
            "slot": slot,
            "event_type": ev_type,
            "previous_sim": old_struct,
            "new_sim": new_struct,
            "previous_summary": old_summary,
            "new_summary": new_summary,
            "reason": f"SIM {ev_type.replace('_', ' ').lower()} detected via telemetry",
        })

        masked_imei = mask_sensitive_identifier(device.imei)
        dev_label = device.device_name or f"{device.brand or ''} {device.model or ''}".strip() or masked_imei
        alert_msg = (
            f"PRIME LOCKER PRO SIM Change Detected! "
            f"Customer: {cust_name} | Device: {dev_label} | IMEI: {masked_imei} | "
            f"Old SIM: {old_summary} | New SIM: {new_summary} | "
            f"Time: {now.strftime('%Y-%m-%d %H:%M:%S')} | Retailer: {retailer_name}"
        )

        sms_status, sms_resp = _dispatch_sim_alert_sms(retailer_mobile, alert_msg)

        alert_log = SIMChangeAlertLog.objects.create(
            device=device,
            retailer=retailer,
            customer=customer,
            slot=slot,
            event_type=ev_type,
            old_sim_summary=old_summary,
            new_sim_summary=new_summary,
            dedup_key=dedup_key,
            retailer_mobile=mask_sensitive_identifier(retailer_mobile),
            sms_status=sms_status,
            sms_provider_response=sms_resp,
        )
        created_logs.append(alert_log)

        AuditLog.objects.create(
            user=customer or retailer,
            action="DEVICE_SIM_CHANGED",
            ip_address=ip_address,
            details={
                "device_id": device.id,
                "imei_masked": masked_imei,
                "slot": slot,
                "event_type": ev_type,
                "previous_sim": old_summary,
                "new_sim": new_summary,
                "sms_status": sms_status,
            },
        )

        if retailer:
            notify_device_hierarchy(
                device=device,
                title="SIM Change Detected!",
                message=alert_msg,
                notification_type=NotificationType.SYSTEM,
                include_admins=False,
            )

    return created_logs
