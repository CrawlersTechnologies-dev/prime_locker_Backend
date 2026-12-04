from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Notification, Role, User
from devices.imei_lookup import is_placeholder_device_name, lookup_imei
from devices.models import (
    CommandStatus,
    CommandType,
    Device,
    DeviceCommand,
    DeviceLockStatus,
    LockProvider,
    OSType,
    SIMChangeAlertLog,
    VideoCategory,
    VideoSourceType,
)
from emi.models import CustomerEMIContract, EMIPlanTemplate
from keys.models import DeviceKey, KeyStatus


class PrimeLockerProDeviceUpgradeTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='upg_admin', email='upg_admin@test.com', password='Password@123'
        )
        self.super_dist = User.objects.create_user(
            username='upg_sd', email='upg_sd@test.com', password='Password@123',
            role=Role.SUPER_DISTRIBUTOR, mobile_number='+919000000101', business_name='SD Corp'
        )
        self.dist = User.objects.create_user(
            username='upg_dist', email='upg_dist@test.com', password='Password@123',
            role=Role.DISTRIBUTOR, parent=self.super_dist, mobile_number='+919000000102', business_name='Dist Hub'
        )
        self.retailer = User.objects.create_user(
            username='upg_ret', email='upg_ret@test.com', password='Password@123',
            role=Role.RETAILER, parent=self.dist, mobile_number='+919000000103', business_name='Retail Shop'
        )
        self.customer = User.objects.create_user(
            username='upg_cust', email='upg_cust@test.com', password='Password@123',
            role=Role.CUSTOMER, parent=self.retailer, mobile_number='+919000000104', first_name='Ravi', last_name='Kumar'
        )
        self.device = Device.objects.create(
            imei='861234000000011',
            brand='Xiaomi',
            model='Redmi Note 13',
            device_name='Xiaomi Redmi Note 13',
            os_type=OSType.ANDROID,
            lock_provider=LockProvider.PARTNER_MDM,
            customer=self.customer,
            retailer=self.retailer,
            status=DeviceLockStatus.LOCKED,
            is_activated=True,
            last_online_at=timezone.now(),
        )
        self.admin_client = APIClient()
        self.admin_client.force_authenticate(user=self.admin)
        self.ret_client = APIClient()
        self.ret_client.force_authenticate(user=self.retailer)
        self.dist_client = APIClient()
        self.dist_client.force_authenticate(user=self.dist)
        self.sd_client = APIClient()
        self.sd_client.force_authenticate(user=self.super_dist)
        self.anon_client = APIClient()

    def test_1_unlock_code_auto_unlock_and_full_panel_sync(self):
        # Generate offline unlock code as admin
        gen_resp = self.admin_client.post(f'/api/devices/{self.device.id}/generate-offline-code/', {'valid_hours': 24}, format='json')
        self.assertEqual(gen_resp.status_code, status.HTTP_200_OK)
        unlock_code = gen_resp.data['offline_unlock_code']

        # Pending lock command exists before unlock
        pending_lock = DeviceCommand.objects.create(
            device=self.device, command_type=CommandType.LOCK, status=CommandStatus.PENDING, issued_by=self.admin
        )

        # Device verifies unlock code directly -> auto unlocks by default
        verify_resp = self.anon_client.post('/api/devices/verify-offline-code/', {
            'imei': self.device.imei,
            'code': unlock_code,
        }, format='json')
        self.assertEqual(verify_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(verify_resp.data['valid'])
        self.assertEqual(verify_resp.data['lock_status'], 'UNLOCKED')
        self.assertEqual(verify_resp.data['device_status'], 'ACTIVE')
        self.assertEqual(verify_resp.data['unlock_status'], 'SUCCESS')
        self.assertEqual(verify_resp.data['unlock_method'], 'Unlock Code')

        self.device.refresh_from_db()
        pending_lock.refresh_from_db()
        self.assertEqual(self.device.status, DeviceLockStatus.ACTIVE)
        self.assertEqual(self.device.last_unlock_method, 'Unlock Code')
        self.assertEqual(self.device.last_unlock_status, 'SUCCESS')
        self.assertIsNotNone(self.device.last_unlocked_at)
        self.assertEqual(pending_lock.status, CommandStatus.EXECUTED)

        # Verify sync across Admin, Super Distributor, and Retailer views
        for cli in (self.admin_client, self.sd_client, self.ret_client):
            d_resp = cli.get(f'/api/devices/{self.device.id}/')
            self.assertEqual(d_resp.status_code, status.HTTP_200_OK)
            self.assertEqual(d_resp.data['lock_status'], 'UNLOCKED')
            self.assertFalse(d_resp.data['is_locked'])
            self.assertFalse(d_resp.data['lock_button_on'])
            self.assertEqual(d_resp.data['last_unlock_method'], 'Unlock Code')
            self.assertEqual(d_resp.data['last_unlock_status'], 'SUCCESS')

    def test_2_online_offline_3_minute_threshold_and_heartbeat_sync(self):
        # Fresh heartbeat -> ONLINE + GREEN
        hb = self.anon_client.post('/api/devices/heartbeat/', {'imei': self.device.imei, 'battery_level': 88}, format='json')
        self.assertEqual(hb.status_code, status.HTTP_200_OK)
        self.assertEqual(hb.data['connectivity_status'], 'ONLINE')
        self.assertEqual(hb.data['indicator_color'], 'GREEN')
        self.assertTrue(hb.data['is_online'])

        # Make last_online_at 4 minutes old -> OFFLINE + RED (> 3 min cutoff)
        self.device.last_online_at = timezone.now() - timedelta(minutes=4)
        self.device.save(update_fields=['last_online_at'])

        d_resp = self.ret_client.get(f'/api/devices/{self.device.id}/')
        self.assertFalse(d_resp.data['is_online'])
        self.assertEqual(d_resp.data['connectivity_status'], 'OFFLINE')
        self.assertEqual(d_resp.data['indicator_color'], 'RED')

        # Filter by connectivity_status
        off_list = self.ret_client.get('/api/devices/?connectivity_status=OFFLINE')
        self.assertEqual(len(off_list.data['results']), 1)

        stale_resp = self.admin_client.post('/api/devices/sync-offline-status/')
        self.assertEqual(stale_resp.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(stale_resp.data['offline_devices_synced'], 1)

    def test_3_tac_placeholder_removed_and_real_hardware_overwrites(self):
        # Unknown 35569011 TAC must NEVER resolve to "Samsung / Android Model TAC-35569011"
        tac_res = lookup_imei('355690110000123')
        self.assertFalse(tac_res['is_identified'])
        self.assertEqual(tac_res['model'], '')
        self.assertNotIn('Samsung', tac_res['brand'])
        self.assertFalse(is_placeholder_device_name('Xiaomi Redmi Note 13'))
        self.assertTrue(is_placeholder_device_name('Samsung / Android Model TAC-35569011'))

        placeholder_dev = Device.objects.create(
            imei='355690110000123',
            brand='Samsung / Android',
            model='Model TAC-35569011',
            device_name='Samsung / Android Model TAC-35569011',
            retailer=self.retailer,
            customer=self.customer,
            status=DeviceLockStatus.ACTIVE,
        )
        hb = self.anon_client.post('/api/devices/heartbeat/', {
            'imei': placeholder_dev.imei,
            'brand': 'Realme',
            'model': 'Narzo 70',
        }, format='json')
        self.assertEqual(hb.status_code, status.HTTP_200_OK)
        placeholder_dev.refresh_from_db()
        self.assertEqual(placeholder_dev.brand, 'Realme')
        self.assertEqual(placeholder_dev.model, 'Narzo 70')
        self.assertEqual(placeholder_dev.device_name, 'Realme Narzo 70')

    def test_4_recent_activity_and_command_ack_sync(self):
        cmd = DeviceCommand.objects.create(
            device=self.device,
            command_type=CommandType.LOCK,
            status=CommandStatus.PENDING,
            issued_by=self.admin,
        )
        ra = self.admin_client.get(f'/api/devices/{self.device.id}/recent-activity/')
        self.assertEqual(ra.status_code, status.HTTP_200_OK)
        self.assertEqual(ra.data['activities'][0]['status_text'], 'Lock (waiting for the device)')

        ack = self.anon_client.post('/api/devices/command-ack/', {
            'imei': self.device.imei,
            'command_id': cmd.id,
            'status': 'EXECUTED',
        }, format='json')
        self.assertEqual(ack.status_code, status.HTTP_200_OK)
        ra2 = self.admin_client.get(f'/api/devices/{self.device.id}/recent-activity/')
        self.assertEqual(ra2.data['activities'][0]['status'], 'EXECUTED')
        self.assertEqual(ra2.data['activities'][0]['status_text'], 'Lock (completed)')

    def test_7_conditional_emi_schedule_visibility(self):
        DeviceKey.objects.create(key_string='AND-UPG-0001', device_type='ANDROID', status=KeyStatus.AVAILABLE, current_owner=self.retailer)
        with patch('devices.services.partner_mdm_service.PartnerMDMService.enroll_device', return_value={
            'success': True, 'provider_device_id': 'PM-MOCK-7', 'provider_status': 'PENDING', 'qr_code_url': '', 'qr_codes': {},
        }):
            enroll_resp = self.ret_client.post('/api/customers/enroll/', {
                'full_name': 'Sita Devi',
                'mobile_number': '+919111111222',
                'imei': '869999000000123',
                'os_type': 'ANDROID',
                'lock_provider': 'PARTNER_MDM',
            }, format='json')
        self.assertEqual(enroll_resp.status_code, status.HTTP_201_CREATED, enroll_resp.data)
        self.assertFalse(enroll_resp.data['device']['emi_schedule_exists'])
        self.assertIsNone(enroll_resp.data['device']['emi_schedule'])

        dev_id = enroll_resp.data['device']['id']
        d_resp = self.ret_client.get(f'/api/devices/{dev_id}/')
        self.assertFalse(d_resp.data['emi_schedule_exists'])
        self.assertIsNone(d_resp.data['emi_schedule'])

        hb_before = self.anon_client.post('/api/devices/heartbeat/', {'imei': '869999000000123'}, format='json')
        self.assertFalse(hb_before.data['emi_schedule_exists'])
        self.assertIsNone(hb_before.data['emi_schedule'])

        # Retailer creates EMI contract explicitly
        plan = EMIPlanTemplate.objects.create(name='6M Standard', tenure_months=6, created_by=self.admin)
        emi_resp = self.ret_client.post('/api/emi-contracts/', {
            'customer': enroll_resp.data['customer']['id'],
            'plan_template': plan.id,
            'device_imei': '869999000000123',
            'lock_device': dev_id,
            'total_amount': '12000.00',
            'product_price': '12000.00',
            'down_payment': '2000.00',
            'tenure_months': 5,
            'first_emi_date': str((timezone.localdate() + timedelta(days=30))),
        }, format='json')
        self.assertEqual(emi_resp.status_code, status.HTTP_201_CREATED)

        hb_after = self.anon_client.post('/api/devices/heartbeat/', {'imei': '869999000000123'}, format='json')
        self.assertTrue(hb_after.data['emi_schedule_exists'])
        self.assertIsNotNone(hb_after.data['emi_schedule'])
        self.assertEqual(hb_after.data['emi_schedule']['total_emis'], 5)

        # Delete EMI schedule -> disappears again
        del_resp = self.ret_client.delete(f"/api/emi-contracts/{emi_resp.data['id']}/")
        self.assertIn(del_resp.status_code, [status.HTTP_200_OK, status.HTTP_204_NO_CONTENT])
        d_after_del = self.ret_client.get(f'/api/devices/{dev_id}/')
        self.assertFalse(d_after_del.data['emi_schedule_exists'])

    def test_10a_dynamic_feature_detection(self):
        feat_resp = self.admin_client.get(f'/api/devices/{self.device.id}/features/')
        self.assertEqual(feat_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(feat_resp.data['platform'], 'ANDROID')
        caps = {c['feature_key']: c for c in feat_resp.data['features']}
        self.assertTrue(caps['SIM_CHANGE_ALERT']['supported'])
        self.assertTrue(caps['SIM_CHANGE_ALERT']['activated'])
        self.assertTrue(caps['SIM_CHANGE_ALERT']['working'])

        ios_dev = Device.objects.create(
            imei='358888000000999',
            os_type=OSType.IOS,
            lock_provider=LockProvider.APPLE_MDM,
            customer=self.customer,
            retailer=self.retailer,
            status=DeviceLockStatus.INACTIVE,
            is_activated=False,
        )
        ios_feat = self.admin_client.get(f'/api/devices/{ios_dev.id}/features/')
        self.assertEqual(ios_feat.data['platform'], 'IOS')
        ios_caps = {c['feature_key']: c for c in ios_feat.data['features']}
        self.assertNotIn('SIM_CHANGE_ALERT', ios_caps)
        self.assertFalse(ios_caps['DEVICE_LOCK']['activated'])

    def test_12_sim_removal_slot2_dedupe_ios_restriction_and_masking(self):
        self.device.sim_operator = 'Jio 5G'
        self.device.sim_number = '+919876543210'
        self.device.sim_serial = '8991870000000001234'
        self.device.sim_operator_2 = 'Airtel'
        self.device.sim_number_2 = '+919811112222'
        self.device.save()

        # Dual SIM slot 2 swap + Slot 1 removal in one check-in
        resp = self.anon_client.post('/api/devices/heartbeat/', {
            'imei': self.device.imei,
            'sim_removed': True,
            'sim_operator_2': 'BSNL',
            'sim_number_2': '+919400009999',
        }, format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        logs = SIMChangeAlertLog.objects.filter(device=self.device)
        self.assertEqual(logs.count(), 2)
        for log in logs:
            self.assertNotIn('12349876', log.old_sim_summary)
            self.assertIn('XXXX', log.retailer_mobile)

        # Identical repeat telemetry should be deduplicated
        self.anon_client.post('/api/devices/heartbeat/', {
            'imei': self.device.imei,
            'sim_removed': True,
            'sim_operator_2': 'BSNL',
            'sim_number_2': '+919400009999',
        }, format='json')
        self.assertEqual(SIMChangeAlertLog.objects.filter(device=self.device).count(), 2)

        # iOS device without mdm_carrier_verified skips unsupported SIM check
        ios_dev = Device.objects.create(
            imei='358888000000777', os_type=OSType.IOS, retailer=self.retailer, customer=self.customer,
            sim_serial='8991000011112222', status=DeviceLockStatus.ACTIVE,
        )
        self.anon_client.post('/api/devices/heartbeat/', {'imei': ios_dev.imei, 'sim_removed': True}, format='json')
        self.assertEqual(SIMChangeAlertLog.objects.filter(device=ios_dev).count(), 0)

    def test_13_google_dlc_locker_video_upload_and_enrollment_options(self):
        fake_mp4 = SimpleUploadedFile('dlc_guide.mp4', b'\x00\x00\x00\x18ftypmp42', content_type='video/mp4')
        upload_resp = self.admin_client.post('/api/installation-videos/', {
            'title': 'Google DLC Locker Setup Guide',
            'category': VideoCategory.DLC_LOCKER,
            'source_type': VideoSourceType.FILE,
            'video_file': fake_mp4,
            'target_role': 'RETAILER',
            'is_active': True,
        }, format='multipart')
        self.assertEqual(upload_resp.status_code, status.HTTP_201_CREATED)

        opts_resp = self.ret_client.get('/api/installation-videos/enrollment-options/')
        self.assertEqual(opts_resp.status_code, status.HTTP_200_OK)
        dlc_opt = next((o for o in opts_resp.data['options'] if o['category'] == 'DLC_LOCKER'), None)
        self.assertIsNotNone(dlc_opt)
        self.assertEqual(dlc_opt['label'], 'Google DLC Locker')
        self.assertIsNotNone(dlc_opt['video'])

    def test_15_retailer_wallpaper_bulk_apply_and_restore(self):
        # 0. Official Prime Locker Overdue EMI default wallpaper endpoint & public media serving
        def_resp = self.anon_client.get('/api/devices/default-wallpaper/')
        self.assertEqual(def_resp.status_code, status.HTTP_200_OK)
        self.assertIn('/media/branding/prime_locker_overdue_wallpaper.jpg', def_resp.data['default_wallpaper_url'])

        img_resp = self.anon_client.get('/media/branding/prime_locker_overdue_wallpaper.jpg')
        self.assertEqual(img_resp.status_code, status.HTTP_200_OK)

        # 1. Enabling Wallpaper Control without custom image automatically applies Overdue EMI image
        ctrl_on = self.ret_client.post(f'/api/devices/{self.device.id}/set-wallpaper/', {'lock_wallpaper': True}, format='json')
        self.assertEqual(ctrl_on.status_code, status.HTTP_200_OK)
        self.assertTrue(ctrl_on.data['wallpaper_locked'])
        self.assertIn('prime_locker_overdue_wallpaper.jpg', ctrl_on.data['wallpaper_url'])

        # 2. Removing controlled wallpaper clears override & restores customer's phone default wallpaper
        rm_default = self.ret_client.post(f'/api/devices/{self.device.id}/remove-wallpaper/')
        self.assertEqual(rm_default.status_code, status.HTTP_200_OK)
        self.assertTrue(rm_default.data['restored_customer_default'])
        self.assertIsNone(rm_default.data['wallpaper_url'])
        self.assertFalse(rm_default.data['wallpaper_locked'])

        last_cmd = DeviceCommand.objects.filter(device=self.device, command_type=CommandType.SET_WALLPAPER).order_by('-id').first()
        self.assertEqual(last_cmd.parameters['action'], 'RESTORE_CUSTOMER_DEFAULT')
        self.assertTrue(last_cmd.parameters['restore_customer_default'])

        hb_restored = self.anon_client.post('/api/devices/heartbeat/', {'imei': self.device.imei}, format='json')
        self.assertEqual(hb_restored.status_code, status.HTTP_200_OK)
        self.assertTrue(hb_restored.data['policies']['restore_customer_default'])
        self.assertFalse(hb_restored.data['policies']['wallpaper_locked'])

        # 3. Retailer bulk wallpaper upload -> applies to eligible existing & new customer devices
        set_resp = self.ret_client.post('/api/retailer/wallpaper/', {
            'wallpaper_url': 'https://cdn.example.com/shop_brand_v1.jpg',
            'apply_to_existing': True,
        }, format='json')
        self.assertEqual(set_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(set_resp.data['applied_device_count'], 1)
        self.device.refresh_from_db()
        self.assertEqual(self.device.custom_wallpaper_url, 'https://cdn.example.com/shop_brand_v1.jpg')

        DeviceKey.objects.create(key_string='AND-WP-0001', device_type='ANDROID', status=KeyStatus.AVAILABLE, current_owner=self.retailer)
        with patch('devices.services.partner_mdm_service.PartnerMDMService.enroll_device', return_value={
            'success': True, 'provider_device_id': 'PM-MOCK-15', 'provider_status': 'PENDING', 'qr_code_url': '', 'qr_codes': {},
        }):
            enroll_resp = self.ret_client.post('/api/customers/enroll/', {
                'full_name': 'Mohan Lal',
                'mobile_number': '+919222222333',
                'imei': '869999000000456',
                'os_type': 'ANDROID',
                'lock_provider': 'PARTNER_MDM',
            }, format='json')
        self.assertEqual(enroll_resp.status_code, status.HTTP_201_CREATED, enroll_resp.data)
        new_dev = Device.objects.get(id=enroll_resp.data['device']['id'])
        self.assertEqual(new_dev.custom_wallpaper_url, 'https://cdn.example.com/shop_brand_v1.jpg')

        # 4. Retailer removes wallpaper -> restores customer default wallpaper across all devices
        del_ret_wp = self.ret_client.delete('/api/retailer/wallpaper/')
        self.assertEqual(del_ret_wp.status_code, status.HTTP_200_OK)
        self.assertTrue(del_ret_wp.data['restored_customer_default'])
        self.assertIsNone(del_ret_wp.data['wallpaper_url'])
        new_dev.refresh_from_db()
        self.assertIsNone(new_dev.custom_wallpaper_url)
        self.assertFalse(new_dev.wallpaper_locked)

    def test_16_location_tracking_all_paths(self):
        # 1. High-precision GPS (>7 decimals, >10 digits total) via heartbeat must NOT 400
        hb = self.anon_client.post('/api/devices/heartbeat/', {
            'imei': self.device.imei,
            'latitude': 28.613939123456,
            'longitude': 122.084057512345,
            'accuracy': 11.5,
            'address': 'Sector 18, Gurugram',
        }, format='json')
        self.assertEqual(hb.status_code, status.HTTP_200_OK, hb.data)
        self.device.refresh_from_db()
        self.assertAlmostEqual(float(self.device.current_latitude), 28.6139391, places=6)
        self.assertAlmostEqual(float(self.device.current_longitude), 122.0840575, places=6)
        self.assertEqual(self.device.current_address, 'Sector 18, Gurugram')
        self.assertAlmostEqual(self.device.location_history.first().accuracy, 11.5)

        # 2. Aliases (lat/lng/accuracy) & 0.0 latitude via POST /api/devices/{id}/location/
        loc_post = self.admin_client.post(f'/api/devices/{self.device.id}/location/', {
            'lat': 0.0,
            'lng': 77.594562789,
            'accuracy': 5.0,
            'address': 'Equator Test Point',
        }, format='json')
        self.assertEqual(loc_post.status_code, status.HTTP_200_OK, loc_post.data)
        self.assertTrue(loc_post.data['is_available'])
        self.assertEqual(loc_post.data['latitude'], 0.0)
        self.assertAlmostEqual(loc_post.data['longitude'], 77.5945628, places=6)

        # 3. Live nested PartnerMDM response extraction on GET /api/devices/{id}/location/
        fresh_pm = Device.objects.create(
            imei='861234000000099', brand='Vivo', model='Y20', os_type=OSType.ANDROID,
            lock_provider=LockProvider.PARTNER_MDM, customer=self.customer, retailer=self.retailer,
            status=DeviceLockStatus.ACTIVE, is_activated=True,
        )
        with patch('devices.services.partner_mdm_service.PartnerMDMService._is_sim_mode', return_value=False), \
             patch('devices.services.partner_mdm_service.PartnerMDMService._call_api', return_value={
                 'success': True, 'data': {'latitude': 12.971598765, 'longitude': 77.594562765, 'address': 'MG Road, Bengaluru', 'accuracy': 8.2}
             }):
            pm_loc = self.admin_client.get(f'/api/devices/{fresh_pm.id}/location/')
        self.assertEqual(pm_loc.status_code, status.HTTP_200_OK, pm_loc.data)
        self.assertTrue(pm_loc.data['is_available'])
        self.assertAlmostEqual(pm_loc.data['latitude'], 12.9715988, places=6)
        self.assertEqual(pm_loc.data['address'], 'MG Road, Bengaluru')

        # 4. RocketPay webhook location callback saves coordinates
        rp_dev = Device.objects.create(
            imei='861234000000088', brand='Samsung', model='A15', os_type=OSType.ANDROID,
            lock_provider=LockProvider.ROCKETPAY, provider_device_id='RP-KEY-88',
            customer=self.customer, retailer=self.retailer, status=DeviceLockStatus.ACTIVE, is_activated=True,
        )
        from devices.services.rocketpay_service import RocketPayService
        res = RocketPayService.process_webhook_payload({
            'event': 'device.location',
            'device_id': 'RP-KEY-88',
            'location': {'latitude': 19.076090123, 'longitude': 72.877426123, 'address': 'Bandra, Mumbai'},
        })
        self.assertEqual(res['status'], 'processed')
        rp_dev.refresh_from_db()
        self.assertAlmostEqual(float(rp_dev.current_latitude), 19.0760901, places=6)
        self.assertEqual(rp_dev.current_address, 'Bandra, Mumbai')
