"""
IMEI TAC (Type Allocation Code) Lookup Engine.
Auto-detects Brand, Model, Category, and OS Type from the 15-digit IMEI number.
Avoids misleading generic labels when a TAC is not recognized so real device
hardware telemetry always takes precedence.
"""

KNOWN_TACS = {
    # Apple iPhones (iOS)
    '35205511': {'brand': 'Apple', 'model': 'iPhone 15 Pro Max', 'category': 'MOBILE', 'os': 'IOS'},
    '35205411': {'brand': 'Apple', 'model': 'iPhone 15 Pro', 'category': 'MOBILE', 'os': 'IOS'},
    '35205211': {'brand': 'Apple', 'model': 'iPhone 15', 'category': 'MOBILE', 'os': 'IOS'},
    '35304610': {'brand': 'Apple', 'model': 'iPhone 14 Pro Max', 'category': 'MOBILE', 'os': 'IOS'},
    '35304510': {'brand': 'Apple', 'model': 'iPhone 14', 'category': 'MOBILE', 'os': 'IOS'},
    '35678211': {'brand': 'Apple', 'model': 'iPhone 13 Pro', 'category': 'MOBILE', 'os': 'IOS'},
    '35678011': {'brand': 'Apple', 'model': 'iPhone 13', 'category': 'MOBILE', 'os': 'IOS'},
    '35456711': {'brand': 'Apple', 'model': 'iPhone 12', 'category': 'MOBILE', 'os': 'IOS'},
    '35391510': {'brand': 'Apple', 'model': 'iPhone 11', 'category': 'MOBILE', 'os': 'IOS'},
    '35912311': {'brand': 'Apple', 'model': 'iPhone 16 Pro', 'category': 'MOBILE', 'os': 'IOS'},
    '35912211': {'brand': 'Apple', 'model': 'iPhone 16', 'category': 'MOBILE', 'os': 'IOS'},

    # Samsung Galaxy (Android)
    '35891022': {'brand': 'Samsung', 'model': 'Galaxy S23 Ultra', 'category': 'MOBILE', 'os': 'ANDROID'},
    '35891021': {'brand': 'Samsung', 'model': 'Galaxy S23', 'category': 'MOBILE', 'os': 'ANDROID'},
    '35789211': {'brand': 'Samsung', 'model': 'Galaxy S22 5G', 'category': 'MOBILE', 'os': 'ANDROID'},
    '35442111': {'brand': 'Samsung', 'model': 'Galaxy A54 5G', 'category': 'MOBILE', 'os': 'ANDROID'},
    '35442011': {'brand': 'Samsung', 'model': 'Galaxy A34 5G', 'category': 'MOBILE', 'os': 'ANDROID'},
    '35661211': {'brand': 'Samsung', 'model': 'Galaxy M34 5G', 'category': 'MOBILE', 'os': 'ANDROID'},
    '35991011': {'brand': 'Samsung', 'model': 'Galaxy Z Fold 5', 'category': 'MOBILE', 'os': 'ANDROID'},
    '35189211': {'brand': 'Samsung', 'model': 'Galaxy S24 Ultra', 'category': 'MOBILE', 'os': 'ANDROID'},
    '35294011': {'brand': 'Samsung', 'model': 'Galaxy A15 5G', 'category': 'MOBILE', 'os': 'ANDROID'},
    '35381011': {'brand': 'Samsung', 'model': 'Galaxy M14 5G', 'category': 'MOBILE', 'os': 'ANDROID'},
    '35714211': {'brand': 'Samsung', 'model': 'Galaxy F54 5G', 'category': 'MOBILE', 'os': 'ANDROID'},

    # Xiaomi / Redmi / POCO
    '86789105': {'brand': 'Xiaomi', 'model': 'Redmi Note 13 Pro', 'category': 'MOBILE', 'os': 'ANDROID'},
    '86789005': {'brand': 'Xiaomi', 'model': 'Redmi Note 12', 'category': 'MOBILE', 'os': 'ANDROID'},
    '86543205': {'brand': 'POCO', 'model': 'POCO X6 Pro 5G', 'category': 'MOBILE', 'os': 'ANDROID'},
    '86891206': {'brand': 'Xiaomi', 'model': 'Redmi 13C 5G', 'category': 'MOBILE', 'os': 'ANDROID'},
    '86432106': {'brand': 'POCO', 'model': 'POCO M6 Pro 5G', 'category': 'MOBILE', 'os': 'ANDROID'},
    '86667106': {'brand': 'Xiaomi', 'model': 'Redmi Note 13 5G', 'category': 'MOBILE', 'os': 'ANDROID'},

    # OnePlus / Oppo / Realme / Vivo / iQOO / Motorola
    '86123405': {'brand': 'OnePlus', 'model': 'OnePlus 12R', 'category': 'MOBILE', 'os': 'ANDROID'},
    '86123305': {'brand': 'OnePlus', 'model': 'OnePlus Nord CE 3', 'category': 'MOBILE', 'os': 'ANDROID'},
    '86987605': {'brand': 'Realme', 'model': 'Realme 12 Pro+ 5G', 'category': 'MOBILE', 'os': 'ANDROID'},
    '86987505': {'brand': 'Realme', 'model': 'Realme Narzo 60', 'category': 'MOBILE', 'os': 'ANDROID'},
    '86345605': {'brand': 'Vivo', 'model': 'Vivo V29 5G', 'category': 'MOBILE', 'os': 'ANDROID'},
    '86345705': {'brand': 'Vivo', 'model': 'Vivo V50 Pro', 'category': 'MOBILE', 'os': 'ANDROID'},
    '86214506': {'brand': 'Oppo', 'model': 'Oppo Reno 11 5G', 'category': 'MOBILE', 'os': 'ANDROID'},
    '86214606': {'brand': 'Oppo', 'model': 'Oppo F25 Pro 5G', 'category': 'MOBILE', 'os': 'ANDROID'},
    '35512309': {'brand': 'Motorola', 'model': 'Moto G54 5G', 'category': 'MOBILE', 'os': 'ANDROID'},
    '35512409': {'brand': 'Google', 'model': 'Pixel 8', 'category': 'MOBILE', 'os': 'ANDROID'},
}

PLACEHOLDER_MODEL_PREFIXES = (
    'Model TAC-',
    'Model 35',
    'Model 86',
    'Model 01',
)

PLACEHOLDER_MODELS = {
    '',
    'Unknown',
    'Unknown Model',
    'Android Device',
    'Samsung / Android',
}

PLACEHOLDER_BRANDS = {
    '',
    'Unknown',
    'Android Device',
    'Samsung / Android',
    'Xiaomi / OnePlus / Realme',
}


def is_placeholder_device_name(device_name=None, brand=None, model=None):
    """Returns True if any explicitly provided brand/model/device_name is a generic TAC placeholder."""
    if model is not None:
        m = str(model).strip()
        if m in PLACEHOLDER_MODELS or any(m.startswith(p) for p in PLACEHOLDER_MODEL_PREFIXES):
            return True
    if brand is not None:
        b = str(brand).strip()
        if b in PLACEHOLDER_BRANDS:
            return True
    if device_name is not None:
        dn = str(device_name).strip()
        if not dn or dn in PLACEHOLDER_MODELS or dn in PLACEHOLDER_BRANDS or 'TAC-' in dn or dn.startswith('Samsung / Android'):
            return True
    return False


def lookup_imei(imei_string: str) -> dict:
    """
    Cleans IMEI and extracts TAC to lookup hardware brand, model, and OS.
    Checks ApprovedDeviceTAC whitelist first (if populated), then KNOWN_TACS,
    and avoids emitting misleading 'Samsung / Android Model TAC-...' placeholders.
    """
    clean_imei = str(imei_string).strip().replace('-', '').replace(' ', '')
    if len(clean_imei) < 8:
        return {
            "is_valid": False,
            "error": "IMEI must be at least 8 digits."
        }

    tac = clean_imei[:8]
    prefix = clean_imei[:2]

    # 1. Exact local ApprovedDeviceTAC lookup (if present in DB)
    try:
        from devices.models import ApprovedDeviceTAC
        tac_entry = ApprovedDeviceTAC.objects.filter(tac=tac, active=True).first()
        if tac_entry:
            return {
                "is_valid": True,
                "is_identified": True,
                "imei": clean_imei,
                "tac": tac,
                "brand": tac_entry.brand,
                "model": tac_entry.marketing_name or tac_entry.model_number,
                "device_category": "MOBILE",
                "os_type": "IOS" if str(tac_entry.brand).strip().lower() == 'apple' else "ANDROID",
                "confidence": "HIGH"
            }
    except Exception:
        pass

    # 2. Exact built-in KNOWN_TACS match
    if tac in KNOWN_TACS:
        info = KNOWN_TACS[tac]
        return {
            "is_valid": True,
            "is_identified": True,
            "imei": clean_imei,
            "tac": tac,
            "brand": info['brand'],
            "model": info['model'],
            "device_category": info['category'],
            "os_type": info['os'],
            "confidence": "HIGH"
        }

    # 3. Clean neutral fallback without fabricating "Samsung / Android Model TAC-..."
    inferred_brand = "Android"
    inferred_category = "MOBILE"
    inferred_os = "ANDROID"

    if prefix == '01':
        inferred_brand = "Apple"
        inferred_os = "IOS"

    return {
        "is_valid": True,
        "is_identified": False,
        "imei": clean_imei,
        "tac": tac,
        "brand": inferred_brand,
        "model": "",
        "device_category": inferred_category,
        "os_type": inferred_os,
        "confidence": "HEURISTIC"
    }
