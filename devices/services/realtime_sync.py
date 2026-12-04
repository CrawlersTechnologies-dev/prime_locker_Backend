"""
Real-time synchronization service for Prime Locker Pro.
Publishes device lock/unlock, online/offline connectivity, and recent activity
events to Firebase Firestore / Realtime DB (when configured) and an in-process
SSE/subscriber bus for live Admin, Super Distributor, and Retailer dashboards.
"""
import json
import logging
import queue
import threading
from django.utils import timezone

logger = logging.getLogger(__name__)

_SUBSCRIBERS_LOCK = threading.Lock()
_SUBSCRIBERS = set()


def subscribe_live_events():
    q = queue.Queue(maxsize=100)
    with _SUBSCRIBERS_LOCK:
        _SUBSCRIBERS.add(q)
    return q


def unsubscribe_live_events(q):
    with _SUBSCRIBERS_LOCK:
        _SUBSCRIBERS.discard(q)


def build_device_sync_snapshot(device, event_type="STATUS_SYNC", extra=None):
    from devices.models import DeviceLockStatus
    is_locked = (device.status == DeviceLockStatus.LOCKED)
    display_lock_status = "LOCKED" if is_locked else ("UNLOCKED" if device.status == DeviceLockStatus.ACTIVE else device.status)
    online = device.is_online

    retailer = getattr(device, 'retailer', None)
    distributor = getattr(retailer, 'parent', None) if retailer else None
    super_distributor = getattr(distributor, 'parent', None) if distributor else None
    if super_distributor and super_distributor.role != 'SUPER_DISTRIBUTOR':
        super_distributor = distributor if (distributor and distributor.role == 'SUPER_DISTRIBUTOR') else None

    payload = {
        "event_type": event_type,
        "timestamp": timezone.now().isoformat(),
        "device_id": device.id,
        "imei": device.imei,
        "device_name": device.device_name or f"{device.brand or ''} {device.model or ''}".strip() or device.imei,
        "status": device.status,
        "lock_status": display_lock_status,
        "is_locked": is_locked,
        "lock_button_on": is_locked,
        "is_activated": bool(device.is_activated),
        "is_online": online,
        "connectivity_status": "ONLINE" if online else "OFFLINE",
        "indicator_color": "GREEN" if online else "RED",
        "last_seen_at": device.last_online_at.isoformat() if device.last_online_at else None,
        "last_unlocked_at": device.last_unlocked_at.isoformat() if device.last_unlocked_at else None,
        "last_unlock_method": device.last_unlock_method,
        "last_unlock_status": device.last_unlock_status,
        "current_latitude": float(device.current_latitude) if device.current_latitude is not None else None,
        "current_longitude": float(device.current_longitude) if device.current_longitude is not None else None,
        "current_address": device.current_address,
        "last_location_at": device.last_location_at.isoformat() if device.last_location_at else None,
        "retailer_id": retailer.id if retailer else None,
        "distributor_id": distributor.id if distributor else None,
        "super_distributor_id": super_distributor.id if super_distributor else None,
        "customer_id": device.customer_id,
    }
    if extra:
        payload.update(extra)
    return payload


def publish_device_sync_event(device, event_type="STATUS_SYNC", extra=None):
    """
    Publishes real-time device status & activity snapshot to:
    1. Connected SSE dashboard listeners
    2. Firebase Firestore (if firebase_admin app is initialized)
    """
    snapshot = build_device_sync_snapshot(device, event_type=event_type, extra=extra)

    # 1. Broadcast to local SSE listeners
    with _SUBSCRIBERS_LOCK:
        dead = []
        for q in _SUBSCRIBERS:
            try:
                q.put_nowait(snapshot)
            except queue.Full:
                dead.append(q)
            except Exception:
                dead.append(q)
        for q in dead:
            _SUBSCRIBERS.discard(q)

    # 2. Push to Firebase Firestore if configured
    try:
        import firebase_admin
        from firebase_admin import firestore
        if firebase_admin._apps:
            db = firestore.client()
            db.collection("device_sync").document(str(device.imei)).set(snapshot, merge=True)
    except Exception as exc:
        logger.debug("Firestore sync skipped/failed for %s: %s", device.imei, exc)

    return snapshot
