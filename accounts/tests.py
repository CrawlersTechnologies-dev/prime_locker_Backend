from django.test import TestCase, override_settings
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from rest_framework import status

from accounts.models import Role, PlatformSettings
from devices.models import ApprovedDeviceTAC, TACEnvironment
from keys.models import DeviceKey, KeyStatus

User = get_user_model()


@override_settings(ROCKETPAY_SIMULATION=True, PARTNER_MDM_SIMULATION=True, APPLE_MDM_SIMULATION=True)
class AccountsBackendTests(TestCase):
    def setUp(self):
        self.retailer = User.objects.create_user(
            username='test_retailer_acc',
            email='retailer_acc@test.com',
            password='Password@123',
            role=Role.RETAILER,
            mobile_number='+919855555555',
            business_name='Initial Store Name',
            address='123 Main Street',
            city='Bengaluru',
            store_phone='+9180222222'
        )

        # Set up PlatformSettings in STAGING mode for testing
        ps = PlatformSettings.get_settings()
        ps.rocketpay_base_url = 'https://api-staging.rocketpay.co.in'
        ps.save()

        # Create Approved TAC
        self.approved_tac = ApprovedDeviceTAC.objects.create(
            tac='86667106',
            brand='VIVO',
            model_number='V2205',
            marketing_name='Y35',
            environment=TACEnvironment.STAGING,
            active=True
        )

        self.client = APIClient()
        self.client.force_authenticate(user=self.retailer)

    def test_partner_business_profile_patch(self):
        """Tests PATCH /api/auth/me/ updates name, business_name, address, city, store_phone"""
        url = '/api/auth/me/'
        update_data = {
            'name': 'Updated Retailer Name',
            'business_name': 'New Royal Electronics',
            'address': '456 MG Road',
            'city': 'Mysuru',
            'store_phone': '+91821444444'
        }
        resp = self.client.patch(url, update_data, format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        self.retailer.refresh_from_db()
        self.assertEqual(self.retailer.first_name, 'Updated')
        self.assertEqual(self.retailer.last_name, 'Retailer Name')
        self.assertEqual(self.retailer.business_name, 'New Royal Electronics')
        self.assertEqual(self.retailer.address, '456 MG Road')
        self.assertEqual(self.retailer.city, 'Mysuru')
        self.assertEqual(self.retailer.store_phone, '+91821444444')

    def test_tac_list_check_endpoint(self):
        """Tests GET /api/tac-list/check/?imei=... returns approved or rejected status"""
        # Approved IMEI (TAC: 86667106)
        resp_approved = self.client.get('/api/tac-list/check/?imei=866671069999999')
        self.assertEqual(resp_approved.status_code, status.HTTP_200_OK)
        self.assertTrue(resp_approved.data.get('eligible'))
        self.assertEqual(resp_approved.data.get('brand'), 'VIVO')

        # Unapproved IMEI (TAC: 99999999)
        resp_unapproved = self.client.get('/api/tac-list/check/?imei=999999990000000')
        self.assertEqual(resp_unapproved.status_code, status.HTTP_200_OK)
        self.assertFalse(resp_unapproved.data.get('eligible'))

    def test_enrollment_rejects_unapproved_tac(self):
        """Tests that customer enrollment rejects phones with unapproved TAC codes"""
        # Create an available key for the retailer
        key = DeviceKey.objects.create(
            key_string='AND-TEST-TAC-001',
            device_type='ANDROID',
            status=KeyStatus.AVAILABLE,
            current_owner=self.retailer
        )

        enroll_url = '/api/customers/enroll/'
        # Use an unapproved IMEI (TAC: 35000000)
        unapproved_payload = {
            'full_name': 'Test Unapproved Customer',
            'mobile_number': '+919866666666',
            'imei': '350000001234567',
            'brand': 'UnknownBrand',
            'model': 'UnknownModel',
            'activation_key_string': key.key_string,
            'lock_provider': 'ROCKETPAY'
        }

        resp = self.client.post(enroll_url, unapproved_payload, format='json')
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('not in the approved list', resp.data.get('detail', ''))

        # Verify key was not activated and was kept available
        key.refresh_from_db()
        self.assertEqual(key.status, KeyStatus.AVAILABLE)

    def test_dpc_enrollment_returns_qr_code(self):
        """Tests RP5: Enrolling device with mdm_type=DPC returns qr_code_data"""
        key = DeviceKey.objects.create(
            key_string='AND-TEST-DPC-001',
            device_type='ANDROID',
            status=KeyStatus.AVAILABLE,
            current_owner=self.retailer
        )
        payload = {
            'full_name': 'Test DPC Customer',
            'mobile_number': '+919877777777',
            'imei': '866671060005555',
            'brand': 'VIVO',
            'model': 'Y35',
            'activation_key_string': key.key_string,
            'lock_provider': 'ROCKETPAY',
            'mdm_type': 'DPC',
            'frp_email': 'customer@gmail.com'
        }
        resp = self.client.post('/api/customers/enroll/', payload, format='json')
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertIn('device', resp.data)
        self.assertTrue(resp.data['device'].get('qr_code_data'))

    def test_superadmin_dashboard_shows_rocketpay_wallet(self):
        """Tests RP11: Super Admin dashboard returns RocketPay wallet key balance"""
        admin = User.objects.create_superuser(
            username='test_admin_wallet',
            email='admin_wallet@test.com',
            password='Password@123',
            role=Role.SUPER_ADMIN
        )
        client = APIClient()
        client.force_authenticate(user=admin)
        resp = client.get('/api/dashboard/')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIn('rocketpay_wallet', resp.data)
        self.assertIsNotNone(resp.data['rocketpay_wallet'])
        self.assertIn('commission_kpis', resp.data)
        self.assertIn('total_platform_commission', resp.data['commission_kpis'])
        self.assertIn('online_autopay_volume', resp.data['commission_kpis'])
        self.assertIn('offline_collections_volume', resp.data['commission_kpis'])
        self.assertEqual(resp.data['commission_kpis']['online_commission_rate_pct'], 2.0)
        self.assertEqual(resp.data['commission_kpis']['offline_commission_rate_pct'], 0.0)

    def test_duplicate_mobile_numbers_login_does_not_crash(self):
        """Tests that two accounts sharing mobile number identifier authenticate correctly without 500 server crash"""
        shared_number = '9988112233'
        user_a = User.objects.create_user(
            username=shared_number,
            email='user_a@test.com',
            password='PasswordA@123',
            role=Role.CUSTOMER,
            mobile_number='+919988112233',
            parent=self.retailer
        )
        user_b = User.objects.create_user(
            username='user_shared_b',
            email='user_b@test.com',
            password='PasswordB@123',
            role=Role.CUSTOMER,
            mobile_number=shared_number,
            parent=self.retailer
        )

        login_client = APIClient()

        # Login with shared mobile and User A's password
        resp_a = login_client.post('/api/auth/login/', {'username': shared_number, 'password': 'PasswordA@123'}, format='json')
        self.assertEqual(resp_a.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_a.data['user']['username'], shared_number)

        # Login with shared mobile and User B's password
        resp_b = login_client.post('/api/auth/login/', {'username': shared_number, 'password': 'PasswordB@123'}, format='json')
        self.assertEqual(resp_b.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_b.data['user']['username'], 'user_shared_b')

        # Login with wrong password returns 401, not 500 crash
        resp_fail = login_client.post('/api/auth/login/', {'username': shared_number, 'password': 'WrongPassword@999'}, format='json')
        self.assertEqual(resp_fail.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_store_resets_customer_password(self):
        """Tests that a store retailer can reset password for their enrolled customer"""
        customer = User.objects.create_user(
            username='cust_pwd_reset',
            email='cust_pwd@test.com',
            password='OldPassword@123',
            role=Role.CUSTOMER,
            mobile_number='+919876500011',
            parent=self.retailer
        )

        reset_url = f'/api/customers/{customer.id}/reset-password/'
        resp = self.client.post(reset_url, {'new_password': 'BrandNewPassword@456'}, format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.data['success'])

        # Verify customer can now log in with the new password
        login_client = APIClient()
        resp_login = login_client.post('/api/auth/login/', {'username': customer.username, 'password': 'BrandNewPassword@456'}, format='json')
        self.assertEqual(resp_login.status_code, status.HTTP_200_OK)
        self.assertIn('access', resp_login.data)

        # Another retailer cannot reset this customer's password (out of store scope -> 404 or 403)
        other_retailer = User.objects.create_user(
            username='other_retailer_pwd',
            email='other_retailer@test.com',
            password='Password@123',
            role=Role.RETAILER,
            mobile_number='+919876500022'
        )
        other_client = APIClient()
        other_client.force_authenticate(user=other_retailer)
        resp_other = other_client.post(reset_url, {'new_password': 'HackerPassword@123'}, format='json')
        self.assertIn(resp_other.status_code, [status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND])

        # A customer cannot reset another customer's password -> 403 Forbidden
        customer_client = APIClient()
        customer_client.force_authenticate(user=customer)
        resp_cust = customer_client.post(reset_url, {'new_password': 'HackerPassword@123'}, format='json')
        self.assertIn(resp_cust.status_code, [status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND])

    def test_distributor_resets_downstream_customer_password(self):
        """Tests that a distributor can reset password for customer in their downline without 500"""
        distributor = User.objects.create_user(
            username='test_distributor_up',
            email='distributor_up@test.com',
            password='Password@123',
            role=Role.DISTRIBUTOR,
            mobile_number='+919876599001'
        )
        # Retailer is child of distributor
        self.retailer.parent = distributor
        self.retailer.save()

        customer = User.objects.create_user(
            username='cust_dist_downline',
            email='cust_downline@test.com',
            password='OldPassword@123',
            role=Role.CUSTOMER,
            mobile_number='+919876599002',
            parent=self.retailer
        )

        dist_client = APIClient()
        dist_client.force_authenticate(user=distributor)

        reset_url = f'/api/customers/{customer.id}/reset-password/'
        resp = dist_client.post(reset_url, {'new_password': 'DistributorReset@123'}, format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.data['success'])

        customer.refresh_from_db()
        self.assertTrue(customer.check_password('DistributorReset@123'))

    def test_customer_lifecycle_inactive_editable_active_locked(self):
        from devices.models import Device, DeviceLockStatus
        customer = User.objects.create_user(
            username='cust_lifecycle_test',
            email='lifecycle@test.com',
            password='Password@123',
            role=Role.CUSTOMER,
            mobile_number='+919876543210',
            address='Initial Street',
            parent=self.retailer
        )
        device = Device.objects.create(
            retailer=self.retailer,
            customer=customer,
            imei='999988887777666',
            brand='Samsung',
            model='Galaxy A15',
            status=DeviceLockStatus.INACTIVE,
            is_activated=False
        )
        client = APIClient()
        client.force_authenticate(user=self.retailer)
        detail_resp = client.get(f'/api/customers/{customer.id}/')
        self.assertEqual(detail_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_resp.data['status'], 'INACTIVE')

        # Retailer edits while INACTIVE -> succeeds
        patch_resp = client.patch(f'/api/customers/{customer.id}/', {'address': 'Updated Street 1'}, format='json')
        self.assertEqual(patch_resp.status_code, status.HTTP_200_OK)
        customer.refresh_from_db()
        self.assertEqual(customer.address, 'Updated Street 1')

        # Device is activated
        device.is_activated = True
        device.status = DeviceLockStatus.ACTIVE
        device.save()

        # Status is now ACTIVE
        detail_resp2 = client.get(f'/api/customers/{customer.id}/')
        self.assertEqual(detail_resp2.data['status'], 'ACTIVE')

        # Retailer tries to edit while ACTIVE -> returns 400
        patch_resp2 = client.patch(f'/api/customers/{customer.id}/', {'address': 'Blocked Street'}, format='json')
        self.assertEqual(patch_resp2.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("cannot be modified once the device is activated", patch_resp2.data['detail'])

    def test_uninstalled_customer_status_and_dashboard_filter(self):
        from devices.models import Device, DeviceLockStatus
        customer = User.objects.create_user(
            username='cust_uninstalled_test',
            email='uninstalled@test.com',
            password='Password@123',
            role=Role.CUSTOMER,
            mobile_number='+919876543211',
            parent=self.retailer
        )
        device = Device.objects.create(
            retailer=self.retailer,
            customer=customer,
            imei='999988887777555',
            brand='Vivo',
            model='Y20',
            status=DeviceLockStatus.UNENROLLED,
            provider_status='UNREGISTERED'
        )
        client = APIClient()
        client.force_authenticate(user=self.retailer)
        
        detail_resp = client.get(f'/api/customers/{customer.id}/')
        self.assertEqual(detail_resp.data['status'], 'UNINSTALL')

        list_resp = client.get('/api/customers/?status=uninstalled')
        self.assertEqual(list_resp.status_code, status.HTTP_200_OK)
        ids = [c['id'] for c in list_resp.data.get('results', list_resp.data)]
        self.assertIn(customer.id, ids)

        dash_resp = client.get('/api/dashboard/')
        self.assertEqual(dash_resp.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(dash_resp.data['device_and_emi_kpis']['uninstalled_customers'], 1)

    def test_retailer_terms_and_conditions_endpoint(self):
        ps = PlatformSettings.get_settings()
        ps.retailer_terms_and_conditions = "Prime Locker Retailer Agreement: All devices must be verified."
        ps.save()

        client = APIClient()
        client.force_authenticate(user=self.retailer)
        resp = client.get('/api/settings/terms-and-conditions/')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIn("Prime Locker Retailer Agreement", resp.data['terms_and_conditions'])

    def test_unified_customer_and_device_details_consistency(self):
        from devices.models import Device, DeviceLockStatus
        customer = User.objects.create_user(
            username='cust_unified_test',
            email='unified@test.com',
            first_name='Rahul',
            last_name='Sharma',
            password='Password@123',
            role=Role.CUSTOMER,
            mobile_number='+919876543212',
            address='MG Road 123',
            city='Bengaluru',
            state='Karnataka',
            pincode='560001',
            id_type='AADHAAR',
            id_number='123456789012',
            parent=self.retailer
        )
        device = Device.objects.create(
            retailer=self.retailer,
            customer=customer,
            imei='999988887777444',
            brand='Xiaomi',
            model='Redmi Note 12',
            status=DeviceLockStatus.ACTIVE,
            is_activated=True
        )
        client = APIClient()
        client.force_authenticate(user=self.retailer)
        
        cust_resp = client.get(f'/api/customers/{customer.id}/')
        dev_resp = client.get(f'/api/devices/{device.id}/')

        cust_data = cust_resp.data
        dev_cust = dev_resp.data['customer_details']

        self.assertEqual(cust_data['name'], dev_cust['name'])
        self.assertEqual(cust_data['mobile_number'], dev_cust['mobile_number'])
        self.assertEqual(cust_data['address'], dev_cust['address'])
        self.assertEqual(cust_data['city'], dev_cust['city'])
        self.assertEqual(cust_data['state'], dev_cust['state'])
        self.assertEqual(cust_data['pincode'], dev_cust['pincode'])
        self.assertEqual(cust_data['status'], dev_cust['status'])

    def test_device_activate_auth_with_customer_code(self):
        from devices.models import Device, DeviceLockStatus
        customer = User.objects.create_user(
            username='cust_dev_act_1',
            email='devact1@test.com',
            password='Password@123',
            role=Role.CUSTOMER,
            mobile_number='+919111222333',
            parent=self.retailer
        )
        customer.customer_code = f"PR-{customer.id:04d}"
        customer.save()

        device = Device.objects.create(
            retailer=self.retailer,
            customer=customer,
            imei='864201234567891',
            brand='Samsung',
            model='Galaxy A15',
            status=DeviceLockStatus.INACTIVE,
            is_activated=False
        )

        client = APIClient()
        # Test with uppercase PR-XXXX
        resp = client.post('/auth/device-activate/', {
            'customer_id': customer.customer_code,
            'fcm_token': 'fcm_token_sample_abc123',
            'imei': '864201234567891',
            'app_version': '1.0.2'
        }, format='json')

        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIn('access', resp.data)
        self.assertIn('refresh', resp.data)
        self.assertEqual(resp.data['user']['id'], customer.id)
        self.assertEqual(resp.data['user']['customer_code'], customer.customer_code)
        self.assertEqual(resp.data['device']['status'], DeviceLockStatus.ACTIVE)
        self.assertTrue(resp.data['device']['is_activated'])

        device.refresh_from_db()
        self.assertEqual(device.fcm_token, 'fcm_token_sample_abc123')
        self.assertTrue(device.is_activated)
        self.assertEqual(device.status, DeviceLockStatus.ACTIVE)

    def test_device_activate_auth_with_lowercase_code(self):
        from devices.models import Device, DeviceLockStatus
        customer = User.objects.create_user(
            username='cust_dev_act_2',
            email='devact2@test.com',
            password='Password@123',
            role=Role.CUSTOMER,
            mobile_number='+919111222334',
            parent=self.retailer
        )
        customer.customer_code = f"PR-{customer.id:04d}"
        customer.save()

        Device.objects.create(
            retailer=self.retailer,
            customer=customer,
            imei='864201234567892',
            status=DeviceLockStatus.INACTIVE
        )

        client = APIClient()
        # Test with lowercase pr-xxxx
        resp = client.post('/auth/device-activate/', {
            'customer_id': customer.customer_code.lower()
        }, format='json')

        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data['user']['id'], customer.id)

    def test_device_activate_auth_with_mobile_number(self):
        from devices.models import Device, DeviceLockStatus
        customer = User.objects.create_user(
            username='cust_dev_act_3',
            email='devact3@test.com',
            password='Password@123',
            role=Role.CUSTOMER,
            mobile_number='+919111222335',
            parent=self.retailer
        )
        Device.objects.create(
            retailer=self.retailer,
            customer=customer,
            imei='864201234567893',
            status=DeviceLockStatus.INACTIVE
        )

        client = APIClient()
        resp = client.post('/auth/device-activate/', {
            'customer_id': '9111222335'
        }, format='json')

        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data['user']['id'], customer.id)

    def test_device_activate_invalid_id_returns_404(self):
        client = APIClient()
        resp = client.post('/auth/device-activate/', {
            'customer_id': 'PR-NONEXISTENT-9999'
        }, format='json')
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)
        self.assertIn("Customer not found", resp.data['detail'])

    def test_device_activate_by_imei(self):
        """Verify device activation succeeds when customer_id is the device's IMEI"""
        from devices.models import Device, DeviceLockStatus
        customer = User.objects.create_user(
            username='cust_imei_act',
            email='cust_imei_act@example.com',
            mobile_number='9888777666',
            role='CUSTOMER',
            customer_code='PR-7788'
        )
        device = Device.objects.create(
            retailer=self.retailer,
            customer=customer,
            imei='861803254940484',
            secondary_imei='861803254940485',
            status=DeviceLockStatus.INACTIVE
        )

        client = APIClient()
        resp = client.post('/auth/device-activate/', {
            'customer_id': '861803254940484',
            'fcm_token': 'fcm_running_token_123'
        }, format='json')

        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data['user']['id'], customer.id)
        self.assertIn('access', resp.data)
        self.assertEqual(resp.data.get('retailer_name'), 'Initial Store Name')
        self.assertEqual(resp.data.get('retailer_phone'), '+9180222222')
        self.assertEqual(resp.data.get('customer_name'), 'cust_imei_act')
        self.assertEqual(resp.data.get('device', {}).get('retailer_name'), 'Initial Store Name')
        device.refresh_from_db()
        self.assertTrue(device.is_activated)
        self.assertEqual(device.fcm_token, 'fcm_running_token_123')

    def test_retailer_generic_mdm_enrollment_qrs_endpoint(self):
        """Verify GET /mdm/enrollment-qrs/ returns generic QRs (qr_service_app, qr_running_device, qr_wireless)"""
        for url in ['/api/mdm/enrollment-qrs/', '/mdm/enrollment-qrs/']:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, status.HTTP_200_OK)
            self.assertIn('qr_service_app', resp.data)
            self.assertIn('qr_running_device', resp.data)
            self.assertIn('qr_wireless', resp.data)
            self.assertTrue(resp.data['qr_service_app'])
            self.assertTrue(resp.data['qr_running_device'])
            self.assertIsNone(resp.data['qr_wireless'])

    def test_customer_enroll_ios_with_serial_number_and_no_imei(self):
        """Verify iOS customer enrollment accepts serial_number without requiring IMEI"""
        from devices.models import Device, OSType, LockProvider
        # Allocate an iOS key to retailer
        ios_key = DeviceKey.objects.create(
            key_string='IOS-TEST-KEY-001',
            device_type='IOS',
            status=KeyStatus.AVAILABLE,
            current_owner=self.retailer
        )

        payload = {
            'full_name': 'Rohit Sharma',
            'mobile_number': '+919877777777',
            'os_type': 'IOS',
            'serial_number': 'C02TESTIPHONE15',
            'brand': 'Apple',
            'model': 'iPhone 15 Pro',
            'loan_provider': 'NO_LOAN_CASH'
        }

        resp = self.client.post('/api/customers/enroll/', payload, format='json')
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertIn('device', resp.data)
        dev_data = resp.data['device']
        self.assertEqual(dev_data['os_type'], 'IOS')
        self.assertEqual(dev_data['lock_provider'], 'APPLE_MDM')
        self.assertEqual(dev_data['serial_number'], 'C02TESTIPHONE15')
        self.assertTrue(dev_data['provider_device_id'])

        # Verify device in DB
        created_dev = Device.objects.get(id=dev_data['id'])
        self.assertEqual(created_dev.os_type, OSType.IOS)
        self.assertEqual(created_dev.lock_provider, LockProvider.APPLE_MDM)
        self.assertEqual(created_dev.serial_number, 'C02TESTIPHONE15')
        self.assertTrue(created_dev.provider_device_id)

        # Verify key was consumed
        ios_key.refresh_from_db()
        self.assertEqual(ios_key.status, KeyStatus.ACTIVATED)

    def test_customer_enroll_ios_zero_balance_blocked(self):
        """Verify iOS enrollment is blocked with ZERO_KEY_BALANCE when retailer has 0 iOS keys"""
        # Ensure 0 available iOS keys
        DeviceKey.objects.filter(current_owner=self.retailer, device_type='IOS').delete()

        payload = {
            'full_name': 'Virat Kohli',
            'mobile_number': '+919866666667',
            'os_type': 'IOS',
            'serial_number': 'C02NOBALIPHONE',
            'brand': 'Apple',
            'model': 'iPhone 14'
        }

        resp = self.client.post('/api/customers/enroll/', payload, format='json')
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp.data.get('error_code'), 'ZERO_KEY_BALANCE')

    def test_transfer_retailer_role(self):
        """Verify role transfer from RETAILER to SUB_DISTRIBUTOR via /api/retailers/{id}/transfer-role/ and /api/users/{id}/transfer-role/"""
        admin = User.objects.create_superuser(
            username='super_admin_test_transfer',
            email='admin_trans@test.com',
            password='Password@123',
            role=Role.SUPER_ADMIN
        )
        distributor = User.objects.create_user(
            username='distributor_test_transfer',
            email='dist_trans@test.com',
            password='Password@123',
            role=Role.DISTRIBUTOR
        )

        admin_client = APIClient()
        admin_client.force_authenticate(user=admin)

        resp = admin_client.post(f'/api/retailers/{self.retailer.id}/transfer-role/', {
            'new_role': 'SUB_DISTRIBUTOR',
            'new_parent_id': distributor.id,
            'remarks': 'Promoted to Sub Distributor'
        }, format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data['user']['role'], 'SUB_DISTRIBUTOR')
        self.assertEqual(resp.data['user']['old_role'], 'RETAILER')

        self.retailer.refresh_from_db()
        self.assertEqual(self.retailer.role, Role.SUB_DISTRIBUTOR)
        self.assertEqual(self.retailer.parent, distributor)

        # Also verify via /api/users/{id}/transfer-role/
        resp2 = admin_client.post(f'/api/users/{self.retailer.id}/transfer-role/', {
            'new_role': 'DISTRIBUTOR',
            'remarks': 'Promoted to Distributor'
        }, format='json')
        self.assertEqual(resp2.status_code, status.HTTP_200_OK)
        self.retailer.refresh_from_db()
        self.assertEqual(self.retailer.role, Role.DISTRIBUTOR)

        # Demote back to RETAILER under distributor
        resp3 = admin_client.post(f'/api/users/{self.retailer.id}/transfer-role/', {
            'new_role': 'RETAILER',
            'new_parent_id': distributor.id
        }, format='json')
        self.assertEqual(resp3.status_code, status.HTTP_200_OK)
        self.retailer.refresh_from_db()
        self.assertEqual(self.retailer.role, Role.RETAILER)

        # Retailer cannot transfer roles (forbidden)
        ret_client = APIClient()
        ret_client.force_authenticate(user=self.retailer)
        resp_unauth = ret_client.post(f'/api/users/{self.retailer.id}/transfer-role/', {
            'new_role': 'SUPER_DISTRIBUTOR'
        }, format='json')
        self.assertEqual(resp_unauth.status_code, status.HTTP_403_FORBIDDEN)

    def test_customer_serializer_prefetched_cache_optimization(self):
        """Verify CustomerSerializer reads device and contract summaries from prefetched cache"""
        from accounts.serializers import CustomerSerializer
        from devices.models import Device, DeviceCategory, OSType, DeviceLockStatus, LockProvider

        customer = User.objects.create_user(
            username='cust_prefetch_test',
            email='cust_prefetch@test.com',
            role=Role.CUSTOMER,
            parent=self.retailer,
            mobile_number='+919876111222'
        )
        device = Device.objects.create(
            customer=customer,
            retailer=self.retailer,
            imei='866671060000999',
            brand='VIVO',
            model='Y35',
            device_category=DeviceCategory.MOBILE,
            os_type=OSType.ANDROID,
            status=DeviceLockStatus.ACTIVE,
            is_activated=True,
            lock_provider=LockProvider.ROCKETPAY
        )

        # Query with prefetch_related
        cust_qs = User.objects.filter(id=customer.id).select_related('parent').prefetch_related(
            'registered_devices',
            'emi_contracts__installments'
        )
        loaded_cust = cust_qs.first()
        self.assertTrue(hasattr(loaded_cust, '_prefetched_objects_cache'))
        self.assertIn('registered_devices', loaded_cust._prefetched_objects_cache)

        ser = CustomerSerializer(loaded_cust)
        self.assertEqual(ser.data['status'], 'ACTIVE')
        self.assertEqual(ser.data['device_summary']['imei'], '866671060000999')
        self.assertTrue(ser.data['is_device_activated'])


@override_settings(ROCKETPAY_SIMULATION=True, PARTNER_MDM_SIMULATION=True)
class PrimeLockerProRequirementsTests(TestCase):
    def setUp(self):
        self.distributor = User.objects.create_user(
            username='dist_pro',
            email='dist_pro@test.com',
            password='Password@123',
            role=Role.DISTRIBUTOR,
            mobile_number='+919700000001'
        )
        self.retailer = User.objects.create_user(
            username='ret_pro',
            email='ret_pro@test.com',
            password='Password@123',
            role=Role.RETAILER,
            mobile_number='+919855551234',
            business_name='Prime Pro Mobiles',
            first_name='Ramesh',
            last_name='Kumar',
            parent=self.distributor
        )
        ps = PlatformSettings.get_settings()
        ps.rocketpay_base_url = 'https://api-staging.rocketpay.co.in'
        ps.save()

        ApprovedDeviceTAC.objects.create(
            tac='86667106',
            brand='VIVO',
            model_number='V2205',
            marketing_name='Y35',
            environment=TACEnvironment.STAGING,
            active=True
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.retailer)

    def test_enroll_blocked_on_zero_balance_and_allowed_after_key_allocation(self):
        from keys.services import ZERO_KEY_MESSAGE

        base_payload = {
            'full_name': 'Suresh Customer',
            'mobile_number': '9911223344',
            'imei': '866671061111222',
            'brand': 'VIVO',
            'model': 'Y35',
        }

        # Zero balance across all 3 services blocks enrollment
        for svc_payload, expected_service in [
            ({'mdm_type': 'PARTNER_MDM'}, 'Android MDM'),
            ({'mdm_type': 'DLC'}, 'Android DLC Locker'),
            ({'os_type': 'IOS'}, 'iOS Locker'),
        ]:
            resp = self.client.post('/api/customers/enroll/', {**base_payload, **svc_payload}, format='json')
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(resp.data['error_code'], 'ZERO_KEY_BALANCE')
            self.assertEqual(resp.data['available_balance'], 0)
            self.assertFalse(resp.data['can_enroll'])
            self.assertEqual(resp.data['service'], expected_service)
            self.assertEqual(resp.data['detail'], ZERO_KEY_MESSAGE)

        # Allocate 1 DLC key to retailer
        dlc_key = DeviceKey.objects.create(
            key_string='DLC-TEST-9001',
            device_type='DLC',
            current_owner=self.retailer,
            status=KeyStatus.AVAILABLE,
        )

        # Android MDM still has 0 balance and stays blocked
        resp_mdm = self.client.post('/api/customers/enroll/', {**base_payload, 'mdm_type': 'PARTNER_MDM'}, format='json')
        self.assertEqual(resp_mdm.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp_mdm.data['service'], 'Android MDM')

        # Android DLC Locker now has 1 key and succeeds, auto-consuming the DLC key
        resp_dlc = self.client.post('/api/customers/enroll/', {**base_payload, 'mdm_type': 'DLC'}, format='json')
        self.assertEqual(resp_dlc.status_code, status.HTTP_201_CREATED)
        dlc_key.refresh_from_db()
        self.assertEqual(dlc_key.status, KeyStatus.ACTIVATED)

        bal_after = self.client.get('/api/keys/check-balance/?service=ANDROID_DLC')
        self.assertEqual(bal_after.data['available_balance'], 0)
        self.assertFalse(bal_after.data['can_enroll'])

    def test_customer_can_edit_flag_before_and_after_activation(self):
        from devices.models import Device, DeviceLockStatus

        customer = User.objects.create_user(
            username='cust_dyn_edit',
            email='custdyn@test.com',
            password='Password@123',
            role=Role.CUSTOMER,
            mobile_number='+919922334455',
            first_name='Before',
            last_name='Activation',
            parent=self.retailer
        )
        device = Device.objects.create(
            retailer=self.retailer,
            customer=customer,
            imei='866671069998887',
            status=DeviceLockStatus.INACTIVE,
            is_activated=False
        )

        # Before activation: editable
        detail_before = self.client.get(f'/api/customers/{customer.id}/')
        self.assertEqual(detail_before.status_code, status.HTTP_200_OK)
        self.assertTrue(detail_before.data['can_edit'])
        self.assertFalse(detail_before.data['is_device_activated'])

        patch_before = self.client.patch(f'/api/customers/{customer.id}/', {'city': 'Pune'}, format='json')
        self.assertEqual(patch_before.status_code, status.HTTP_200_OK)
        self.assertEqual(patch_before.data['city'], 'Pune')

        # After activation: read-only for retailer
        device.is_activated = True
        device.status = DeviceLockStatus.ACTIVE
        device.save()

        detail_after = self.client.get(f'/api/customers/{customer.id}/')
        self.assertEqual(detail_after.status_code, status.HTTP_200_OK)
        self.assertFalse(detail_after.data['can_edit'])
        self.assertTrue(detail_after.data['is_device_activated'])

        patch_after = self.client.patch(f'/api/customers/{customer.id}/', {'city': 'Mumbai'}, format='json')
        self.assertIn(patch_after.status_code, [status.HTTP_400_BAD_REQUEST, status.HTTP_403_FORBIDDEN])
        customer.refresh_from_db()
        self.assertEqual(customer.city, 'Pune')

    def test_forgot_password_mobile_otp_verify_and_confirm(self):
        from accounts.models import PasswordResetOTP

        anon = APIClient()

        # Request OTP via normalized 10-digit mobile number (stored with +91)
        req_resp = anon.post('/api/auth/password-reset-request/', {'mobile_number': '9855551234'}, format='json')
        self.assertEqual(req_resp.status_code, status.HTTP_200_OK)

        otp_obj = PasswordResetOTP.objects.filter(user=self.retailer, purpose='PASSWORD_RESET', is_used=False).latest('created_at')

        # Wrong OTP fails verification
        bad_verify = anon.post('/api/auth/password-reset-verify-otp/', {'mobile_number': '9855551234', 'otp': '000000'}, format='json')
        self.assertEqual(bad_verify.status_code, status.HTTP_400_BAD_REQUEST)

        # Valid OTP passes standalone verification step without marking OTP used
        good_verify = anon.post('/api/auth/password-reset-verify-otp/', {'mobile_number': '9855551234', 'otp': otp_obj.otp}, format='json')
        self.assertEqual(good_verify.status_code, status.HTTP_200_OK)
        self.assertTrue(good_verify.data['valid'])

        # Mismatched confirm fails
        mismatch_resp = anon.post('/api/auth/password-reset-confirm/', {
            'mobile_number': '9855551234',
            'otp': otp_obj.otp,
            'new_password': 'NewStrong@123',
            'confirm_password': 'Different@123',
        }, format='json')
        self.assertEqual(mismatch_resp.status_code, status.HTTP_400_BAD_REQUEST)

        # Matching confirm succeeds and marks OTP used
        confirm_resp = anon.post('/api/auth/password-reset-confirm/', {
            'mobile_number': '9855551234',
            'otp': otp_obj.otp,
            'new_password': 'NewStrong@123',
            'confirm_password': 'NewStrong@123',
        }, format='json')
        self.assertEqual(confirm_resp.status_code, status.HTTP_200_OK)

        # Cannot reuse same OTP
        reuse_resp = anon.post('/api/auth/password-reset-confirm/', {
            'mobile_number': '9855551234',
            'otp': otp_obj.otp,
            'new_password': 'AnotherStrong@123',
            'confirm_password': 'AnotherStrong@123',
        }, format='json')
        self.assertEqual(reuse_resp.status_code, status.HTTP_400_BAD_REQUEST)

        # Login with new password succeeds
        login_resp = anon.post('/api/auth/login/', {'username': '9855551234', 'password': 'NewStrong@123'}, format='json')
        self.assertEqual(login_resp.status_code, status.HTTP_200_OK)
        self.assertIn('access', login_resp.data)

    def test_mpin_full_lifecycle_and_forgot_reset(self):
        from accounts.models import PasswordResetOTP

        anon = APIClient()

        # 1. First-time login indicates has_mpin=False
        first_login = anon.post('/api/auth/login/', {'username': 'ret_pro', 'password': 'Password@123'}, format='json')
        self.assertEqual(first_login.status_code, status.HTTP_200_OK)
        self.assertFalse(first_login.data['has_mpin'])
        self.assertFalse(first_login.data['user']['has_mpin'])
        self.assertEqual(first_login.data['user']['business_name'], 'Prime Pro Mobiles')

        # MPIN login rejected cleanly before setup
        pre_mpin_login = anon.post('/api/auth/mpin/login/', {'mobile_number': '9855551234', 'mpin': '1234'}, format='json')
        self.assertEqual(pre_mpin_login.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(pre_mpin_login.data['has_mpin'])

        # 2. Setup validation: reject 5-digit, non-numeric, and mismatched confirm
        token_client = APIClient()
        token_client.credentials(HTTP_AUTHORIZATION=f"Bearer {first_login.data['access']}")

        for bad_payload in [
            {'mpin': '12345', 'confirm_mpin': '12345'},
            {'mpin': 'abcd', 'confirm_mpin': 'abcd'},
            {'mpin': '1234', 'confirm_mpin': '4321'},
        ]:
            bad_setup = token_client.post('/api/auth/mpin/setup/', bad_payload, format='json')
            self.assertEqual(bad_setup.status_code, status.HTTP_400_BAD_REQUEST)

        # Setup 4-digit MPIN then update to 6-digit MPIN
        setup_4 = token_client.post('/api/auth/mpin/setup/', {'mpin': '1234', 'confirm_mpin': '1234'}, format='json')
        self.assertEqual(setup_4.status_code, status.HTTP_200_OK)
        self.assertTrue(setup_4.data['has_mpin'])

        setup_6 = token_client.post('/api/auth/mpin/setup/', {'mpin': '654321', 'confirm_mpin': '654321'}, format='json')
        self.assertEqual(setup_6.status_code, status.HTTP_200_OK)
        self.assertTrue(setup_6.data['has_mpin'])

        # Subsequent password login also sees has_mpin=True
        second_login = anon.post('/api/auth/login/', {'username': 'ret_pro', 'password': 'Password@123'}, format='json')
        self.assertTrue(second_login.data['has_mpin'])

        # 3. Direct MPIN Login
        wrong_mpin = anon.post('/api/auth/mpin/login/', {'mobile_number': '9855551234', 'mpin': '000000'}, format='json')
        self.assertEqual(wrong_mpin.status_code, status.HTTP_401_UNAUTHORIZED)

        good_mpin = anon.post('/api/auth/mpin/login/', {'mobile_number': '9855551234', 'mpin': '654321'}, format='json')
        self.assertEqual(good_mpin.status_code, status.HTTP_200_OK)
        self.assertIn('access', good_mpin.data)
        self.assertIn('refresh', good_mpin.data)
        self.assertTrue(good_mpin.data['has_mpin'])
        self.assertEqual(good_mpin.data['user']['username'], 'ret_pro')

        # Verify issued JWT works against /api/auth/me/
        mpin_authed = APIClient()
        mpin_authed.credentials(HTTP_AUTHORIZATION=f"Bearer {good_mpin.data['access']}")
        me_resp = mpin_authed.get('/api/auth/me/')
        self.assertEqual(me_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(me_resp.data['has_mpin'])

        # 4. Forgot MPIN + Reset invalidates old MPIN
        forgot_resp = anon.post('/api/auth/mpin/forgot/', {'mobile_number': '+91 98555 51234'}, format='json')
        self.assertEqual(forgot_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(forgot_resp.data.get('resend_countdown_seconds'), 60)
        mpin_otp = PasswordResetOTP.objects.filter(user=self.retailer, purpose='MPIN_RESET', is_used=False).latest('created_at')

        # Purpose isolation: MPIN_RESET OTP cannot be used on password-reset-verify-otp
        cross_purpose = anon.post('/api/auth/password-reset-verify-otp/', {'mobile_number': '9855551234', 'otp': mpin_otp.otp}, format='json')
        self.assertEqual(cross_purpose.status_code, status.HTTP_400_BAD_REQUEST)

        # Standalone MPIN OTP verification
        verify_otp_resp = anon.post('/api/auth/mpin/verify-otp/', {'mobile_number': '9855551234', 'otp': mpin_otp.otp}, format='json')
        self.assertEqual(verify_otp_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(verify_otp_resp.data.get('valid'))

        # Reset MPIN
        reset_resp = anon.post('/api/auth/mpin/reset/', {
            'mobile_number': '9855551234',
            'otp': mpin_otp.otp,
            'new_mpin': '998877',
            'confirm_mpin': '998877',
        }, format='json')
        self.assertEqual(reset_resp.status_code, status.HTTP_200_OK)

        # Old MPIN invalidated
        old_mpin_login = anon.post('/api/auth/mpin/login/', {'mobile_number': '9855551234', 'mpin': '654321'}, format='json')
        self.assertEqual(old_mpin_login.status_code, status.HTTP_401_UNAUTHORIZED)

        # OTP cannot be reused
        reuse_otp = anon.post('/api/auth/mpin/reset/', {
            'mobile_number': '9855551234',
            'otp': mpin_otp.otp,
            'new_mpin': '112233',
            'confirm_mpin': '112233',
        }, format='json')
        self.assertEqual(reuse_otp.status_code, status.HTTP_400_BAD_REQUEST)

        # New MPIN works
        new_mpin_login = anon.post('/api/auth/mpin/login/', {'mobile_number': '9855551234', 'mpin': '998877'}, format='json')
        self.assertEqual(new_mpin_login.status_code, status.HTTP_200_OK)
        self.assertIn('access', new_mpin_login.data)

    def test_login_with_otp_complete_flow(self):
        """Verifies Login via OTP flow: send OTP, resend timer, unregistered rejection, verify OTP, JWT issuance."""
        from accounts.models import PasswordResetOTP

        anon = APIClient()

        # 1. Unregistered mobile number rejected with 404
        unreg_resp = anon.post('/api/auth/login-otp/send/', {'mobile_number': '9111223344'}, format='json')
        self.assertEqual(unreg_resp.status_code, status.HTTP_404_NOT_FOUND)
        self.assertIn("No registered account found", unreg_resp.data.get('error', ''))

        # 2. Registered retailer sends Login OTP
        send_resp = anon.post('/api/auth/login-otp/send/', {'mobile_number': '9855551234'}, format='json')
        self.assertEqual(send_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(send_resp.data.get('success'))
        self.assertEqual(send_resp.data.get('resend_countdown_seconds'), 60)

        # 3. Fast resend rejected by cooldown timer (429)
        fast_resend = anon.post('/api/auth/login-otp/send/', {'mobile_number': '9855551234'}, format='json')
        self.assertEqual(fast_resend.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertIn("Please wait", fast_resend.data.get('error', ''))

        otp_record = PasswordResetOTP.objects.filter(user=self.retailer, purpose='LOGIN_OTP', is_used=False).latest('created_at')

        # 4. Wrong OTP rejected with 400
        bad_otp_resp = anon.post('/api/auth/login-otp/verify/', {'mobile_number': '9855551234', 'otp': '000000'}, format='json')
        self.assertEqual(bad_otp_resp.status_code, status.HTTP_400_BAD_REQUEST)

        # 5. Purpose isolation: LOGIN_OTP cannot be used to reset password or MPIN
        cross_pwd = anon.post('/api/auth/password-reset-confirm/', {
            'mobile_number': '9855551234',
            'otp': otp_record.otp,
            'new_password': 'HackedPassword@123',
            'confirm_password': 'HackedPassword@123',
        }, format='json')
        self.assertEqual(cross_pwd.status_code, status.HTTP_400_BAD_REQUEST)

        cross_mpin = anon.post('/api/auth/mpin/reset/', {
            'mobile_number': '9855551234',
            'otp': otp_record.otp,
            'new_mpin': '1234',
            'confirm_mpin': '1234',
        }, format='json')
        self.assertEqual(cross_mpin.status_code, status.HTTP_400_BAD_REQUEST)

        # 6. Correct OTP logs in and issues JWT tokens
        good_otp_resp = anon.post('/api/auth/login-otp/verify/', {'mobile_number': '9855551234', 'otp': otp_record.otp}, format='json')
        self.assertEqual(good_otp_resp.status_code, status.HTTP_200_OK)
        self.assertIn('access', good_otp_resp.data)
        self.assertIn('refresh', good_otp_resp.data)
        self.assertEqual(good_otp_resp.data['user']['username'], 'ret_pro')

        # 7. Replay / reuse OTP rejected with 400
        replay_resp = anon.post('/api/auth/login-otp/verify/', {'mobile_number': '9855551234', 'otp': otp_record.otp}, format='json')
        self.assertEqual(replay_resp.status_code, status.HTTP_400_BAD_REQUEST)

        # 8. Test alias routes: /api/auth/otp/send/ and /api/auth/otp/login/
        PasswordResetOTP.objects.filter(user=self.retailer).delete()
        alias_send = anon.post('/api/auth/otp/send/', {'mobile_number': '+91 98555 51234'}, format='json')
        self.assertEqual(alias_send.status_code, status.HTTP_200_OK)
        new_otp = PasswordResetOTP.objects.filter(user=self.retailer, purpose='LOGIN_OTP', is_used=False).latest('created_at')
        alias_login = anon.post('/api/auth/otp/login/', {'mobile_number': '9855551234', 'otp': new_otp.otp}, format='json')
        self.assertEqual(alias_login.status_code, status.HTTP_200_OK)
        self.assertIn('access', alias_login.data)

    def test_account_recovery_unregistered_number_rejected(self):
        """Verifies that all recovery and login endpoints reject unregistered, customer-only, and invalid-prefix numbers."""
        from django.contrib.auth import get_user_model
        from accounts.models import PasswordResetOTP
        UserModel = get_user_model()
        anon = APIClient()
        fake_mobile = '9000000000'

        # Forgot MPIN
        resp_mpin = anon.post('/api/auth/mpin/forgot/', {'mobile_number': fake_mobile}, format='json')
        self.assertEqual(resp_mpin.status_code, status.HTTP_404_NOT_FOUND)

        # Login OTP
        resp_login_otp = anon.post('/api/auth/login-otp/send/', {'mobile_number': fake_mobile}, format='json')
        self.assertEqual(resp_login_otp.status_code, status.HTTP_404_NOT_FOUND)

        # Password Reset (request, verify, confirm)
        resp_pwd = anon.post('/api/auth/password-reset-request/', {'mobile_number': fake_mobile}, format='json')
        self.assertEqual(resp_pwd.status_code, status.HTTP_404_NOT_FOUND)
        resp_pwd_verify = anon.post('/api/auth/password-reset-verify-otp/', {'mobile_number': fake_mobile, 'otp': '123456'}, format='json')
        self.assertEqual(resp_pwd_verify.status_code, status.HTTP_404_NOT_FOUND)

        # Enrolled CUSTOMER mobile number must NOT receive Partner/Admin Password Reset or Login OTPs
        cust_mobile = '9811112222'
        customer = UserModel.objects.create_user(
            username='cust_only_otp_test',
            email='cust_only_otp@test.com',
            password='Password@123',
            role='CUSTOMER',
            parent=self.retailer,
            mobile_number=f'+91{cust_mobile}',
        )
        self.assertEqual(anon.post('/api/auth/password-reset-request/', {'mobile_number': cust_mobile}, format='json').status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(anon.post('/api/auth/login-otp/send/', {'mobile_number': cust_mobile}, format='json').status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(anon.post('/api/auth/mpin/forgot/', {'mobile_number': cust_mobile}, format='json').status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(PasswordResetOTP.objects.filter(user=customer).count(), 0)

        # Foreign / extra-digit prefixes must NOT strip down to match registered +919855551234
        self.assertEqual(anon.post('/api/auth/password-reset-request/', {'mobile_number': '+19855551234'}, format='json').status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(anon.post('/api/auth/login-otp/send/', {'mobile_number': '1239855551234'}, format='json').status_code, status.HTTP_404_NOT_FOUND)

        # Non-retailer accounts (Distributor / Staff / Admin) cannot receive Login or Reset OTPs (Retailer-only)
        self.assertEqual(anon.post('/api/auth/password-reset-request/', {'mobile_number': '9700000001'}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(anon.post('/api/auth/login-otp/send/', {'mobile_number': '9700000001'}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(anon.post('/api/auth/mpin/forgot/', {'mobile_number': '9700000001'}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(PasswordResetOTP.objects.filter(user=self.distributor).count(), 0)

        # Retailer with no registered mobile number cannot pretend OTP was sent
        no_mob_retailer = UserModel.objects.create_user(
            username='nomobile_retailer',
            email='nomobile_ret@test.com',
            password='Password@123',
            role='RETAILER',
            parent=self.distributor,
        )
        self.assertEqual(anon.post('/api/auth/password-reset-request/', {'username': no_mob_retailer.username}, format='json').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(anon.post('/api/auth/login-otp/send/', {'username': no_mob_retailer.username}, format='json').status_code, status.HTTP_400_BAD_REQUEST)

        # Suspended retailer account is rejected with 403
        self.retailer.approval_step = 'SUSPENDED'
        self.retailer.save(update_fields=['approval_step'])
        try:
            self.assertEqual(anon.post('/api/auth/password-reset-request/', {'mobile_number': '9855551234'}, format='json').status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(anon.post('/api/auth/login-otp/send/', {'mobile_number': '9855551234'}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        finally:
            self.retailer.approval_step = 'ACTIVE'
            self.retailer.save(update_fields=['approval_step'])

        # Resend OTP after 60s cooldown invalidates previous OTP and issues a fresh one
        from django.utils import timezone
        from datetime import timedelta
        first_send = anon.post('/api/auth/login-otp/send/', {'mobile_number': '9855551234'}, format='json')
        self.assertEqual(first_send.status_code, status.HTTP_200_OK)
        first_otp = PasswordResetOTP.objects.filter(user=self.retailer, purpose='LOGIN_OTP', is_used=False).latest('created_at')
        PasswordResetOTP.objects.filter(pk=first_otp.pk).update(created_at=timezone.now() - timedelta(seconds=61))
        resend = anon.post('/api/auth/login-otp/send/', {'mobile_number': '9855551234'}, format='json')
        self.assertEqual(resend.status_code, status.HTTP_200_OK)
        first_otp.refresh_from_db()
        self.assertTrue(first_otp.is_used)
        # Old OTP must no longer work
        self.assertEqual(anon.post('/api/auth/login-otp/verify/', {'mobile_number': '9855551234', 'otp': first_otp.otp}, format='json').status_code, status.HTTP_400_BAD_REQUEST)
        latest_otp = PasswordResetOTP.objects.filter(user=self.retailer, purpose='LOGIN_OTP', is_used=False).latest('created_at')
        self.assertEqual(anon.post('/api/auth/login-otp/verify/', {'mobile_number': '9855551234', 'otp': latest_otp.otp}, format='json').status_code, status.HTTP_200_OK)

    def test_jio_dlt_otp_sms_dispatch_and_validity(self):
        """Verifies Jio DLT compliant OTP SMS format (PRLOCK / 1277179438043729654) and 5-min validity."""
        from unittest.mock import patch
        import json
        from accounts.views import _send_otp_sms
        from accounts.models import PasswordResetOTP
        from django.utils import timezone
        from datetime import timedelta

        # 1. Test DLT payload structure and exact template text
        captured_requests = []

        class DummyResponse:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass

        def mock_urlopen(req, timeout=None):
            captured_requests.append(req)
            return DummyResponse()

        with patch.dict('os.environ', {
            'SMS_GATEWAY_URL': 'https://api.sms-gateway.test/v1/send',
            'SMS_GATEWAY_KEY': 'test_dlt_key_123',
            'SMS_SENDER_ID': 'PRLOCK',
            'SMS_DLT_TEMPLATE_ID': '1277179438043729654',
            'SMS_DLT_ENTITY_ID': '1001500000000007890',
        }):
            with patch('urllib.request.urlopen', side_effect=mock_urlopen):
                success = _send_otp_sms('9855551234', '586215', 'PASSWORD_RESET')
                self.assertTrue(success)
                self.assertEqual(len(captured_requests), 1)

                req = captured_requests[0]
                self.assertEqual(req.full_url, 'https://api.sms-gateway.test/v1/send')
                body = json.loads(req.data.decode('utf-8'))

                # Verify exact Jio DLT Content Template text
                self.assertEqual(
                    body['message'],
                    "PRIME LOCKER PRO: Your OTP for verification is 586215. This OTP is valid for 5 minutes. Do not share it with anyone."
                )
                self.assertEqual(body['sender'], 'PRLOCK')
                self.assertEqual(body['template_id'], '1277179438043729654')
                self.assertEqual(body['pe_id'], '1001500000000007890')
                self.assertEqual(body['mobile'], '9855551234')
                self.assertEqual(body['otp'], '586215')

        # 2. Test 5-minute OTP validity window (300 seconds)
        fresh_otp = PasswordResetOTP.objects.create(user=self.retailer, otp='112233', purpose='TEST')
        self.assertTrue(fresh_otp.is_valid())

        # At 4 minutes: still valid
        fresh_otp.created_at = timezone.now() - timedelta(minutes=4)
        fresh_otp.save()
        self.assertTrue(fresh_otp.is_valid())

        # At 6 minutes: expired
        fresh_otp.created_at = timezone.now() - timedelta(minutes=6)
        fresh_otp.save()
        self.assertFalse(fresh_otp.is_valid())


@override_settings(
    DEBUG=True,
    CASHFREE_SIMULATION=True,
    CASHFREE_CONFIG={
        'ENV': 'SANDBOX',
        'APP_ID': '',
        'SECRET_KEY': '',
        'WEBHOOK_SECRET': '',
        'API_VERSION': '2023-08-01',
        'BASE_URL': 'https://sandbox.cashfree.com/pg',
    },
)
class RetailerBankAndMandateTests(TestCase):
    def setUp(self):
        from accounts.models import AuditLog, RetailerBankAccount, RetailerMandateHistory
        self.AuditLog = AuditLog
        self.RetailerBankAccount = RetailerBankAccount
        self.RetailerMandateHistory = RetailerMandateHistory

        self.super_admin = User.objects.create_user(
            username='bank_super_admin',
            email='super_bank@test.com',
            password='Password@123',
            role=Role.SUPER_ADMIN,
            mobile_number='+919900000001',
            is_staff=True,
        )
        self.staff_viewer = User.objects.create_user(
            username='bank_viewer',
            email='viewer_bank@test.com',
            password='Password@123',
            role=Role.STAFF_VIEWER,
            mobile_number='+919900000002',
            is_staff=True,
        )
        self.distributor = User.objects.create_user(
            username='bank_dist',
            email='dist_bank@test.com',
            password='Password@123',
            role=Role.DISTRIBUTOR,
            mobile_number='+919900000003',
            parent=self.super_admin,
        )
        self.other_distributor = User.objects.create_user(
            username='bank_other_dist',
            email='other_dist@test.com',
            password='Password@123',
            role=Role.DISTRIBUTOR,
            mobile_number='+919900000004',
            parent=self.super_admin,
        )
        self.retailer = User.objects.create_user(
            username='bank_retailer_1',
            email='ret1_bank@test.com',
            password='Password@123',
            role=Role.RETAILER,
            first_name='Ramesh',
            last_name='Traders',
            business_name='Ramesh Mobile Store',
            mobile_number='+919855511111',
            parent=self.distributor,
        )
        self.retailer_no_bank = User.objects.create_user(
            username='bank_retailer_2',
            email='ret2_bank@test.com',
            password='Password@123',
            role=Role.RETAILER,
            first_name='Suresh',
            last_name='Point',
            mobile_number='+919855522222',
            parent=self.distributor,
        )
        self.customer = User.objects.create_user(
            username='bank_customer_1',
            email='cust_bank@test.com',
            password='Password@123',
            role=Role.CUSTOMER,
            mobile_number='+919855533333',
            parent=self.retailer,
        )

    def _client_for(self, user):
        c = APIClient()
        c.force_authenticate(user=user)
        return c

    def test_bank_validation_and_optional_upi(self):
        ret_client = self._client_for(self.retailer)

        # Mismatched confirm_account_number rejected
        bad_confirm = ret_client.post('/api/retailer/bank-details/', {
            'account_holder_name': 'Ramesh Kumar',
            'bank_name': 'HDFC Bank',
            'account_number': '123456789012',
            'confirm_account_number': '123456789999',
            'ifsc_code': 'HDFC0001234',
            'mobile_number': '9855511111',
        }, format='json')
        self.assertEqual(bad_confirm.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('confirm_account_number', bad_confirm.data)

        # Invalid IFSC rejected
        bad_ifsc = ret_client.post('/api/retailer/bank-details/', {
            'account_holder_name': 'Ramesh Kumar',
            'bank_name': 'HDFC Bank',
            'account_number': '123456789012',
            'confirm_account_number': '123456789012',
            'ifsc_code': 'BADIFSC',
            'mobile_number': '9855511111',
        }, format='json')
        self.assertEqual(bad_ifsc.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('ifsc_code', bad_ifsc.data)

        # Invalid UPI rejected
        bad_upi = ret_client.post('/api/retailer/bank-details/', {
            'account_holder_name': 'Ramesh Kumar',
            'bank_name': 'HDFC Bank',
            'account_number': '123456789012',
            'confirm_account_number': '123456789012',
            'ifsc_code': 'HDFC0001234',
            'upi_id': 'invalid_upi',
            'mobile_number': '9855511111',
        }, format='json')
        self.assertEqual(bad_upi.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('upi_id', bad_upi.data)

        # Submitting without optional UPI ID succeeds
        no_upi = ret_client.post('/api/retailer/bank-details/', {
            'account_holder_name': 'Ramesh Kumar',
            'bank_name': 'HDFC Bank',
            'account_number': '123456789012',
            'confirm_account_number': '123456789012',
            'ifsc_code': 'hdfc0001234',
            'mobile_number': '9855511111',
            'verify_now': False,
        }, format='json')
        self.assertEqual(no_upi.status_code, status.HTTP_201_CREATED)
        self.assertEqual(no_upi.data['bank_details']['ifsc_code'], 'HDFC0001234')
        self.assertIsNone(no_upi.data['bank_details']['upi_id'])
        self.assertIsNone(no_upi.data['bank_details']['upi_id_masked'])
        self.assertEqual(no_upi.data['bank_details']['verification_status'], 'PENDING')

    def test_auto_sync_to_admin_and_authorized_access_controls(self):
        ret_client = self._client_for(self.retailer)
        submit_resp = ret_client.post('/api/retailer/bank-details/', {
            'account_holder_name': 'Ramesh Kumar',
            'bank_name': 'State Bank of India',
            'account_number': '50100123456789',
            'confirm_account_number': '50100123456789',
            'ifsc_code': 'SBIN0004321',
            'upi_id': 'ramesh.store@okaxis',
            'mobile_number': '+919855511111',
            'verify_now': True,
        }, format='json')
        self.assertEqual(submit_resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(submit_resp.data['bank_details']['verification_status'], 'VERIFIED')
        self.assertEqual(submit_resp.data['bank_details']['account_number_masked'], 'XXXXXXXXXX6789')
        self.assertEqual(submit_resp.data['bank_details']['upi_id_masked'], 'ra**********@okaxis')

        # Auto-synced onto Admin Retailer Profile (masked by default)
        admin_client = self._client_for(self.super_admin)
        profile_resp = admin_client.get(f'/api/retailers/{self.retailer.id}/')
        self.assertEqual(profile_resp.status_code, status.HTTP_200_OK)
        summary = profile_resp.data['bank_mandate_details']
        self.assertEqual(summary['retailer_name'], 'Ramesh Traders')
        self.assertEqual(summary['retailer_code'], f'RET-{self.retailer.id:04d}')
        self.assertEqual(summary['account_holder_name'], 'Ramesh Kumar')
        self.assertEqual(summary['bank_name'], 'State Bank of India')
        self.assertEqual(summary['account_number_masked'], 'XXXXXXXXXX6789')
        self.assertEqual(summary['upi_id_masked'], 'ra**********@okaxis')
        self.assertEqual(summary['ifsc_code'], 'SBIN0004321')
        self.assertEqual(summary['verification_status'], 'VERIFIED')
        self.assertNotIn('account_number', summary)
        self.assertNotIn('upi_id', summary)

        # Unmasked access granted only to non-viewer company admin + audit logged
        unmasked_resp = admin_client.get(f'/api/retailers/{self.retailer.id}/bank-details/?unmasked=true')
        self.assertEqual(unmasked_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(unmasked_resp.data['account_number'], '50100123456789')
        self.assertEqual(unmasked_resp.data['upi_id'], 'ramesh.store@okaxis')
        self.assertTrue(
            self.AuditLog.objects.filter(user=self.super_admin, action='VIEWED_UNMASKED_RETAILER_BANK').exists()
        )

        # Parent distributor can view masked summary, denied unmasked
        dist_client = self._client_for(self.distributor)
        dist_bank = dist_client.get(f'/api/retailers/{self.retailer.id}/bank-details/')
        self.assertEqual(dist_bank.status_code, status.HTTP_200_OK)
        self.assertNotIn('account_number', dist_bank.data)
        self.assertEqual(
            dist_client.get(f'/api/retailers/{self.retailer.id}/bank-details/?unmasked=true').status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Viewer staff can read masked details & history, cannot request unmasked or write verify-bank
        viewer_client = self._client_for(self.staff_viewer)
        self.assertEqual(
            viewer_client.get(f'/api/retailers/{self.retailer.id}/bank-details/').status_code,
            status.HTTP_200_OK,
        )
        self.assertEqual(
            viewer_client.get(f'/api/retailers/{self.retailer.id}/bank-details/?unmasked=true').status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            viewer_client.post(f'/api/retailers/{self.retailer.id}/verify-bank/', {'action': 'VERIFY'}, format='json').status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Unrelated distributor, other retailer, and customer denied access
        other_dist_client = self._client_for(self.other_distributor)
        self.assertIn(
            other_dist_client.get(f'/api/retailers/{self.retailer.id}/bank-details/').status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
        other_ret_client = self._client_for(self.retailer_no_bank)
        self.assertIn(
            other_ret_client.get(f'/api/retailers/{self.retailer.id}/bank-details/').status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
        cust_client = self._client_for(self.customer)
        self.assertEqual(cust_client.get('/api/retailer/bank-details/').status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn(
            cust_client.post(f'/api/retailers/{self.retailer.id}/verify-bank/', {'action': 'VERIFY'}, format='json').status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

    def test_mandate_lifecycle_admin_controls_filtering_and_webhooks(self):
        ret_client = self._client_for(self.retailer)
        admin_client = self._client_for(self.super_admin)

        # 1. Submit bank details (without auto verify) then verify from Admin Controls
        ret_client.post('/api/retailer/bank-details/', {
            'account_holder_name': 'Ramesh Traders',
            'bank_name': 'ICICI Bank',
            'account_number': '001122334455',
            'confirm_account_number': '001122334455',
            'ifsc_code': 'ICIC0000112',
            'upi_id': 'ramesh@icici',
            'mobile_number': '9855511111',
            'verify_now': False,
        }, format='json')

        # Admin rejects then verifies
        fail_resp = admin_client.post(f'/api/retailers/{self.retailer.id}/verify-bank/', {
            'action': 'FAILED',
            'remarks': 'Passbook mismatch',
        }, format='json')
        self.assertEqual(fail_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(fail_resp.data['bank_mandate_details']['verification_status'], 'FAILED')

        verify_resp = admin_client.post(f'/api/retailers/{self.retailer.id}/verify-bank/', {
            'action': 'VERIFY',
            'remarks': 'Matched cancelled cheque',
        }, format='json')
        self.assertEqual(verify_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(verify_resp.data['bank_mandate_details']['verification_status'], 'VERIFIED')

        # Updating core bank account number resets verification back to PENDING
        upd_resp = ret_client.patch('/api/retailer/bank-details/', {
            'account_holder_name': 'Ramesh Traders',
            'bank_name': 'ICICI Bank',
            'account_number': '001122339988',
            'confirm_account_number': '001122339988',
            'ifsc_code': 'ICIC0000112',
            'upi_id': 'ramesh@icici',
            'mobile_number': '9855511111',
            'verify_now': False,
        }, format='json')
        self.assertEqual(upd_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(upd_resp.data['bank_details']['verification_status'], 'PENDING')

        # Retailer triggers self-service verify
        self_verify = ret_client.post('/api/retailer/bank-details/verify/', {}, format='json')
        self.assertEqual(self_verify.status_code, status.HTTP_200_OK)
        self.assertEqual(self_verify.data['verification_status'], 'VERIFIED')

        # 2. Retailer initiates UPI e-Mandate
        mandate_resp = ret_client.post('/api/retailer/upi-mandate/register/', {
            'auth_mode': 'UPI',
            'max_amount': '25000.00',
        }, format='json')
        self.assertEqual(mandate_resp.status_code, status.HTTP_201_CREATED)
        mandate_id = mandate_resp.data['mandate_id']
        self.assertTrue(mandate_id.startswith('ret_sub_sim_'))
        self.assertEqual(mandate_resp.data['upi_mandate_status'], 'PENDING')

        # Before mandate completion, filter by PENDING returns both retailers, COMPLETED returns none
        pending_list = admin_client.get('/api/retailers/?mandate_status=PENDING')
        self.assertEqual(pending_list.status_code, status.HTTP_200_OK)
        pending_ids = [r['id'] for r in pending_list.data.get('results', pending_list.data)]
        self.assertIn(self.retailer.id, pending_ids)
        self.assertIn(self.retailer_no_bank.id, pending_ids)

        completed_before = admin_client.get('/api/retailers/?mandate_status=COMPLETED')
        completed_ids_before = [r['id'] for r in completed_before.data.get('results', completed_before.data)]
        self.assertNotIn(self.retailer.id, completed_ids_before)

        # 3. Admin checks UPI e-Mandate status -> simulation returns ACTIVE -> normalized COMPLETED
        check_resp = admin_client.post(f'/api/retailers/{self.retailer.id}/check-mandate-status/', {}, format='json')
        self.assertEqual(check_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(check_resp.data['synced'])
        self.assertEqual(check_resp.data['mandate_status'], 'COMPLETED')
        self.assertIsNotNone(check_resp.data['bank_mandate_details']['mandate_registration_date'])
        self.assertTrue(check_resp.data['bank_mandate_details']['mandate_reference_id'].startswith('UMRN'))

        # Filter by COMPLETED now includes retailer, PENDING excludes retailer
        completed_after = admin_client.get('/api/retailers/?mandate_status=COMPLETED')
        completed_ids_after = [r['id'] for r in completed_after.data.get('results', completed_after.data)]
        self.assertIn(self.retailer.id, completed_ids_after)

        # Retailer status endpoint reflects the same synced state
        ret_status = ret_client.get('/api/retailer/upi-mandate/status/')
        self.assertEqual(ret_status.status_code, status.HTTP_200_OK)
        self.assertEqual(ret_status.data['mandate_status'], 'COMPLETED')

        # 4. Cashfree Webhook: debit success then mandate failure
        anon_client = APIClient()
        debit_ok = anon_client.post('/api/emi/webhook/cashfree/', {
            'type': 'SUBSCRIPTION_DEBIT_SUCCESS',
            'data': {
                'subscription': {'subscription_id': mandate_id, 'umrn': 'UMRN_CF_9001'},
                'payment': {'cf_payment_id': 'cf_pay_9001', 'payment_amount': '1500.00'},
            },
        }, format='json')
        self.assertEqual(debit_ok.status_code, status.HTTP_200_OK)

        profile_after_debit = admin_client.get(f'/api/retailers/{self.retailer.id}/')
        self.assertEqual(profile_after_debit.data['last_mandate_transaction_status'], 'SUCCESS')
        self.assertEqual(profile_after_debit.data['mandate_reference_id'], 'UMRN_CF_9001')

        mandate_fail = anon_client.post('/api/emi/webhook/cashfree/', {
            'type': 'MANDATE_FAILED',
            'data': {'subscription': {'subscription_id': mandate_id}},
        }, format='json')
        self.assertEqual(mandate_fail.status_code, status.HTTP_200_OK)

        failed_list = admin_client.get('/api/retailers/?mandate_status=FAILED')
        failed_ids = [r['id'] for r in failed_list.data.get('results', failed_list.data)]
        self.assertEqual(failed_ids, [self.retailer.id])

        # 5. Admin views complete Mandate History
        hist_resp = admin_client.get(f'/api/retailers/{self.retailer.id}/mandate-history/')
        self.assertEqual(hist_resp.status_code, status.HTTP_200_OK)
        event_types = [h['event_type'] for h in hist_resp.data['history']]
        self.assertIn('BANK_DETAILS_SUBMITTED', event_types)
        self.assertIn('ADMIN_BANK_VERIFY', event_types)
        self.assertIn('MANDATE_INITIATED', event_types)
        self.assertIn('MANDATE_STATUS_CHECKED', event_types)
        self.assertIn('SUBSCRIPTION_DEBIT_SUCCESS', event_types)
        self.assertIn('MANDATE_FAILED', event_types)


class BannerTests(TestCase):
    def setUp(self):
        from accounts.models import User, Banner
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.User = User
        self.Banner = Banner

        self.super_admin = User.objects.create_user(
            username='admin_banner',
            email='admin_banner@primelocker.pro',
            password='Password@123',
            role='SUPER_ADMIN',
            mobile_number='9876543201',
        )
        self.retailer = User.objects.create_user(
            username='ret_banner',
            email='ret_banner@primelocker.pro',
            password='Password@123',
            role='RETAILER',
            mobile_number='9876543202',
        )

        test_image = SimpleUploadedFile(
            name='test_banner.jpg',
            content=b'\x47\x49\x46\x38\x39\x61\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00\x21\xf9\x04\x01\x00\x00\x00\x00\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02\x44\x01\x00\x3b',
            content_type='image/jpeg'
        )
        self.banner_normal = Banner.objects.create(
            title='Normal Offer Banner',
            image=test_image,
            target_role='ALL',
            is_active=True,
            is_popup=False,
            order=1,
            created_by=self.super_admin,
        )
        self.banner_popup = Banner.objects.create(
            title='Popup Offer Banner',
            image=test_image,
            target_role='RETAILER',
            is_active=True,
            is_popup=True,
            order=2,
            created_by=self.super_admin,
        )

    def _client_for(self, user):
        from rest_framework.test import APIClient
        c = APIClient()
        c.force_authenticate(user=user)
        return c

    def test_banner_list_exposes_is_popup(self):
        ret_client = self._client_for(self.retailer)
        resp = ret_client.get('/api/banners/')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        banners = resp.data.get('results', resp.data)
        self.assertEqual(len(banners), 2)

        # Check that is_popup is exposed on every banner
        b_map = {b['id']: b for b in banners}
        self.assertIn(self.banner_normal.id, b_map)
        self.assertIn(self.banner_popup.id, b_map)
        self.assertFalse(b_map[self.banner_normal.id]['is_popup'])
        self.assertTrue(b_map[self.banner_popup.id]['is_popup'])

    def test_admin_can_create_and_update_is_popup(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        admin_client = self._client_for(self.super_admin)
        img = SimpleUploadedFile('new_popup.jpg', b'dummy content', content_type='image/jpeg')

        # Create with is_popup=True
        create_resp = admin_client.post('/api/banners/', {
            'title': 'Diwali Offer Popup',
            'image': img,
            'target_role': 'ALL',
            'is_active': True,
            'is_popup': True,
            'order': 0,
        }, format='multipart')
        self.assertEqual(create_resp.status_code, status.HTTP_201_CREATED)
        self.assertTrue(create_resp.data['is_popup'])
        new_banner_id = create_resp.data['id']

        # Update is_popup to False
        patch_resp = admin_client.patch(f'/api/banners/{new_banner_id}/', {
            'is_popup': False
        }, format='json')
        self.assertEqual(patch_resp.status_code, status.HTTP_200_OK)
        self.assertFalse(patch_resp.data['is_popup'])

    def test_retailer_cannot_modify_banners(self):
        ret_client = self._client_for(self.retailer)
        patch_resp = ret_client.patch(f'/api/banners/{self.banner_popup.id}/', {
            'is_popup': False
        }, format='json')
        self.assertEqual(patch_resp.status_code, status.HTTP_403_FORBIDDEN)


class CustomerPhotoEditTests(TestCase):
    def setUp(self):
        from accounts.models import User, AuditLog
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.super_admin = User.objects.create_user(
            username='admin_photo_test',
            email='admin_photo@primelocker.pro',
            password='AdminPassword@123',
            role='SUPER_ADMIN',
            mobile_number='+919811111111'
        )
        self.retailer = User.objects.create_user(
            username='retailer_photo_test',
            email='retailer_photo@primelocker.pro',
            password='RetailerPassword@123',
            role='RETAILER',
            mobile_number='+919822222222'
        )
        self.other_customer = User.objects.create_user(
            username='other_cust',
            email='other_cust@primelocker.pro',
            password='CustPassword@123',
            role='CUSTOMER',
            mobile_number='+919833333333'
        )
        self.customer = User.objects.create_user(
            username='cust_target',
            email='cust_target@primelocker.pro',
            password='TargetPassword@123',
            role='CUSTOMER',
            parent=self.retailer,
            first_name='Ramesh',
            last_name='Kumar',
            mobile_number='+919844444444'
        )

    def _client_for(self, user):
        from rest_framework.test import APIClient
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def test_admin_can_edit_customer_photo_via_edit_photo_action(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from accounts.models import AuditLog
        admin_client = self._client_for(self.super_admin)
        new_img = SimpleUploadedFile('new_face.jpg', b'\xff\xd8\xff\xe0test_jpeg_data', content_type='image/jpeg')

        resp = admin_client.post(
            f'/api/customers/{self.customer.id}/edit-photo/',
            {'customer_photo': new_img},
            format='multipart'
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.data['success'])
        self.assertIn('customer_photo', resp.data)
        self.assertIn('new_face', resp.data['customer_photo'])
        self.assertIn('documents', resp.data)

        self.customer.refresh_from_db()
        self.assertTrue(bool(self.customer.customer_photo))

        # Check AuditLog
        log = AuditLog.objects.filter(user=self.super_admin, action='CUSTOMER_PHOTO_UPDATED').first()
        self.assertIsNotNone(log)
        self.assertEqual(log.details['customer_id'], self.customer.id)

    def test_admin_can_update_photo_via_base64_string(self):
        import base64
        admin_client = self._client_for(self.super_admin)
        raw_bytes = b'fake_png_binary_image_data'
        b64_str = f"data:image/png;base64,{base64.b64encode(raw_bytes).decode('ascii')}"

        resp = admin_client.post(
            f'/api/customers/{self.customer.id}/edit-photo/',
            {'customer_photo': b64_str},
            format='json'
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.data['success'])
        self.customer.refresh_from_db()
        self.assertTrue(bool(self.customer.customer_photo))

    def test_admin_can_delete_customer_photo(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from accounts.models import AuditLog
        self.customer.customer_photo = SimpleUploadedFile('to_del.jpg', b'data', content_type='image/jpeg')
        self.customer.save()

        admin_client = self._client_for(self.super_admin)
        resp = admin_client.delete(f'/api/customers/{self.customer.id}/edit-photo/')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.data['success'])

        self.customer.refresh_from_db()
        self.assertFalse(bool(self.customer.customer_photo))

        log = AuditLog.objects.filter(user=self.super_admin, action='CUSTOMER_PHOTO_REMOVED').first()
        self.assertIsNotNone(log)

    def test_customer_detail_and_patch_returns_documents_block(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.customer.customer_photo = SimpleUploadedFile('cust.jpg', b'img_bytes', content_type='image/jpeg')
        self.customer.customer_signature = SimpleUploadedFile('sig.png', b'sig_bytes', content_type='image/png')
        self.customer.save()

        admin_client = self._client_for(self.super_admin)
        resp = admin_client.get(f'/api/customers/{self.customer.id}/')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIn('documents', resp.data)
        docs = resp.data['documents']
        self.assertIn('customer_photos', docs['customer_photo'])
        self.assertIn('customer_signatures', docs['customer_signature'])

    def test_retailer_blocked_from_editing_photo_after_activation_but_admin_allowed(self):
        from devices.models import Device, DeviceCategory, OSType, DeviceLockStatus
        from django.core.files.uploadedfile import SimpleUploadedFile

        device = Device.objects.create(
            customer=self.customer,
            retailer=self.retailer,
            device_category=DeviceCategory.MOBILE,
            os_type=OSType.ANDROID,
            imei='867530900000001',
            status=DeviceLockStatus.ACTIVE,
            is_activated=True
        )

        ret_client = self._client_for(self.retailer)
        img1 = SimpleUploadedFile('ret_try.jpg', b'ret_bytes', content_type='image/jpeg')
        resp_ret = ret_client.post(
            f'/api/customers/{self.customer.id}/edit-photo/',
            {'customer_photo': img1},
            format='multipart'
        )
        self.assertEqual(resp_ret.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('cannot be modified once the device is activated', resp_ret.data['detail'])

        # Admin CAN edit even when device is activated
        admin_client = self._client_for(self.super_admin)
        img2 = SimpleUploadedFile('admin_override.jpg', b'admin_bytes', content_type='image/jpeg')
        resp_admin = admin_client.post(
            f'/api/customers/{self.customer.id}/edit-photo/',
            {'customer_photo': img2},
            format='multipart'
        )
        self.assertEqual(resp_admin.status_code, status.HTTP_200_OK)
        self.customer.refresh_from_db()
        self.assertIn('admin_override', self.customer.customer_photo.name)

    def test_unauthorized_customer_cannot_edit_other_customer_photo(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        other_client = self._client_for(self.other_customer)
        img = SimpleUploadedFile('hack.jpg', b'data', content_type='image/jpeg')
        resp = other_client.post(
            f'/api/customers/{self.customer.id}/edit-photo/',
            {'customer_photo': img},
            format='multipart'
        )
        self.assertIn(resp.status_code, [status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND])


class AdminResetPartnerPasswordTests(TestCase):
    def setUp(self):
        self.super_admin = User.objects.create_superuser(
            username='admin_pwd_mgr',
            email='admin_mgr@test.com',
            password='AdminPassword@123',
            role=Role.SUPER_ADMIN
        )
        self.distributor = User.objects.create_user(
            username='dist_pwd_mgr',
            email='dist_mgr@test.com',
            password='DistPassword@123',
            role=Role.DISTRIBUTOR,
            parent=self.super_admin
        )
        self.retailer = User.objects.create_user(
            username='ret_pwd_mgr',
            email='ret_mgr@test.com',
            password='OldRetailerPass@123',
            mobile_number='9876543210',
            role=Role.RETAILER,
            parent=self.distributor
        )
        self.other_distributor = User.objects.create_user(
            username='other_dist_mgr',
            email='other_dist@test.com',
            password='OtherDistPass@123',
            role=Role.DISTRIBUTOR,
            parent=self.super_admin
        )
        self.customer = User.objects.create_user(
            username='cust_pwd_mgr',
            email='cust_mgr@test.com',
            password='CustomerPass@123',
            role=Role.CUSTOMER,
            parent=self.retailer
        )

    def _client_for(self, user):
        from rest_framework.test import APIClient
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def test_admin_resets_retailer_password_with_custom_password(self):
        admin_client = self._client_for(self.super_admin)
        resp = admin_client.post(
            f'/api/retailers/{self.retailer.id}/reset-password/',
            {'new_password': 'BrandNewPassword@2026'},
            format='json'
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.data['success'])
        self.assertEqual(resp.data['temporary_password'], 'BrandNewPassword@2026')

        # Verify retailer can authenticate with new password
        self.retailer.refresh_from_db()
        self.assertTrue(self.retailer.check_password('BrandNewPassword@2026'))
        self.assertFalse(self.retailer.check_password('OldRetailerPass@123'))

    def test_admin_resets_retailer_password_auto_generated(self):
        admin_client = self._client_for(self.super_admin)
        resp = admin_client.post(
            f'/api/retailers/{self.retailer.id}/reset-password/',
            {},
            format='json'
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        temp_pwd = resp.data['temporary_password']
        self.assertTrue(len(temp_pwd) >= 6)

        # Verify retailer password matches the generated password
        self.retailer.refresh_from_db()
        self.assertTrue(self.retailer.check_password(temp_pwd))

    def test_distributor_can_reset_downline_retailer_password(self):
        dist_client = self._client_for(self.distributor)
        resp = dist_client.post(
            f'/api/retailers/{self.retailer.id}/reset-password/',
            {'new_password': 'DistSetPass@2026'},
            format='json'
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.retailer.refresh_from_db()
        self.assertTrue(self.retailer.check_password('DistSetPass@2026'))

    def test_other_distributor_cannot_reset_unrelated_retailer_password(self):
        other_client = self._client_for(self.other_distributor)
        resp = other_client.post(
            f'/api/retailers/{self.retailer.id}/reset-password/',
            {'new_password': 'HackPassword@123'},
            format='json'
        )
        self.assertIn(resp.status_code, [status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND])
        self.retailer.refresh_from_db()
        self.assertTrue(self.retailer.check_password('OldRetailerPass@123'))

    def test_customer_cannot_reset_retailer_password(self):
        cust_client = self._client_for(self.customer)
        resp = cust_client.post(
            f'/api/retailers/{self.retailer.id}/reset-password/',
            {'new_password': 'CustHackPass@123'},
            format='json'
        )
        self.assertIn(resp.status_code, [status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND])

    def test_reset_partner_password_by_mobile_or_username(self):
        admin_client = self._client_for(self.super_admin)
        resp = admin_client.post(
            '/api/retailers/reset-password/',
            {'mobile_number': '9876543210', 'new_password': 'MobileReset@123'},
            format='json'
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.retailer.refresh_from_db()
        self.assertTrue(self.retailer.check_password('MobileReset@123'))

    def test_admin_resets_any_user_password_by_id_universal_endpoint(self):
        """Universal endpoint POST /api/users/{id}/reset-password/ works for any role"""
        admin_client = self._client_for(self.super_admin)

        # 1. Reset Retailer
        resp_ret = admin_client.post(
            f'/api/users/{self.retailer.id}/reset-password/',
            {'new_password': 'UnivRetPass@2026'},
            format='json'
        )
        self.assertEqual(resp_ret.status_code, status.HTTP_200_OK)
        self.retailer.refresh_from_db()
        self.assertTrue(self.retailer.check_password('UnivRetPass@2026'))

        # 2. Reset Distributor
        resp_dist = admin_client.post(
            f'/api/users/{self.distributor.id}/reset-password/',
            {'new_password': 'UnivDistPass@2026'},
            format='json'
        )
        self.assertEqual(resp_dist.status_code, status.HTTP_200_OK)
        self.distributor.refresh_from_db()
        self.assertTrue(self.distributor.check_password('UnivDistPass@2026'))

        # 3. Reset Customer
        resp_cust = admin_client.post(
            f'/api/users/{self.customer.id}/reset-password/',
            {'new_password': 'UnivCustPass@2026'},
            format='json'
        )
        self.assertEqual(resp_cust.status_code, status.HTTP_200_OK)
        self.customer.refresh_from_db()
        self.assertTrue(self.customer.check_password('UnivCustPass@2026'))

    def test_admin_resets_user_password_by_search_universal_endpoint(self):
        """Universal search endpoint POST /api/users/reset-password/ with mobile_number, username, or user_id"""
        admin_client = self._client_for(self.super_admin)

        # By mobile
        resp1 = admin_client.post(
            '/api/users/reset-password/',
            {'mobile_number': '9876543210', 'new_password': 'SearchPass1@2026'},
            format='json'
        )
        self.assertEqual(resp1.status_code, status.HTTP_200_OK)
        self.retailer.refresh_from_db()
        self.assertTrue(self.retailer.check_password('SearchPass1@2026'))

        # By username
        resp2 = admin_client.post(
            '/api/users/reset-password/',
            {'username': 'dist_pwd_mgr', 'new_password': 'SearchPass2@2026'},
            format='json'
        )
        self.assertEqual(resp2.status_code, status.HTTP_200_OK)
        self.distributor.refresh_from_db()
        self.assertTrue(self.distributor.check_password('SearchPass2@2026'))

        # By user_id in body
        resp3 = admin_client.post(
            '/api/users/reset-password/',
            {'user_id': self.customer.id, 'new_password': 'SearchPass3@2026'},
            format='json'
        )
        self.assertEqual(resp3.status_code, status.HTTP_200_OK)
        self.customer.refresh_from_db()
        self.assertTrue(self.customer.check_password('SearchPass3@2026'))

    def test_super_admin_resets_staff_password(self):
        """Super Admin can reset staff password via POST /api/staff/{id}/reset-password/"""
        staff_user = User.objects.create_user(
            username='ops_staff_reset',
            email='ops_reset@test.com',
            password='OldStaffPass@123',
            role=Role.STAFF_OPERATIONS
        )
        admin_client = self._client_for(self.super_admin)
        resp = admin_client.post(
            f'/api/staff/{staff_user.id}/reset-password/',
            {'new_password': 'NewStaffPass@2026'},
            format='json'
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        staff_user.refresh_from_db()
        self.assertTrue(staff_user.check_password('NewStaffPass@2026'))

    def test_non_super_admin_cannot_reset_staff_password(self):
        """Distributor or other non-super-admins cannot reset staff password"""
        staff_user = User.objects.create_user(
            username='sec_staff_user',
            email='sec_staff@test.com',
            password='StaffPass@123',
            role=Role.STAFF_OPERATIONS
        )
        dist_client = self._client_for(self.distributor)
        resp = dist_client.post(
            f'/api/users/{staff_user.id}/reset-password/',
            {'new_password': 'UnauthorizedPass@2026'},
            format='json'
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_cannot_reset_super_admin_password(self):
        """Super Admin account password cannot be reset via reset API"""
        dist_client = self._client_for(self.distributor)
        resp = dist_client.post(
            f'/api/users/{self.super_admin.id}/reset-password/',
            {'new_password': 'TakeoverAdmin@2026'},
            format='json'
        )
        # Should be blocked
        self.assertIn(resp.status_code, [status.HTTP_400_BAD_REQUEST, status.HTTP_403_FORBIDDEN])

    def test_admin_cannot_reset_own_password_via_admin_reset(self):
        """Self-reset is blocked; must use change-password endpoint"""
        admin_client = self._client_for(self.super_admin)
        resp = admin_client.post(
            f'/api/users/{self.super_admin.id}/reset-password/',
            {'new_password': 'AdminSelfNew@2026'},
            format='json'
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_password_length_validation(self):
        """Password shorter than 6 characters is rejected with 400 Bad Request"""
        admin_client = self._client_for(self.super_admin)
        resp = admin_client.post(
            f'/api/users/{self.retailer.id}/reset-password/',
            {'new_password': '123'},
            format='json'
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('at least 6 characters', resp.data['detail'])



class PlatformSettingsSupportPhoneTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.admin = User.objects.create_user(
            username='super_admin_support',
            email='admin_support@test.com',
            password='Password@123',
            role=Role.SUPER_ADMIN
        )
        self.retailer = User.objects.create_user(
            username='retailer_support',
            email='retailer_support@test.com',
            password='Password@123',
            role=Role.RETAILER
        )
        self.client.force_authenticate(user=self.admin)

    def test_multi_support_phones_patch_and_get(self):
        """Admin can configure more than one support phone number with labels and types"""
        payload = {
            "company_name": "Prime Locker Pro",
            "support_phones": [
                {"number": "+91 8000-111-222", "label": "Toll Free Support", "is_primary": True, "type": "CALL"},
                {"number": "+91 9999-888-777", "label": "WhatsApp Help Desk", "is_primary": False, "type": "WHATSAPP"},
                {"number": "+91 8000-111-333", "label": "Finance & EMI Desk", "is_primary": False, "type": "CALL"}
            ],
            "support_email": "help@primelocker.pro"
        }
        res = self.client.patch('/api/settings/', payload, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res.data['support_phones']), 3)
        self.assertEqual(res.data['support_phone'], '+91 8000-111-222')
        self.assertIn('+91 9999-888-777', res.data['support_phones_list'])

        # GET /api/settings/ verifies persistence
        get_res = self.client.get('/api/settings/')
        self.assertEqual(get_res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(get_res.data['support_phones']), 3)
        self.assertEqual(get_res.data['support_phone'], '+91 8000-111-222')

    def test_support_phones_simple_string_list_and_comma_separation(self):
        """Supports simple list of strings and legacy comma-separated string"""
        # 1. Simple list of strings
        res1 = self.client.patch('/api/settings/', {
            "support_phones": ["+91 9000-000-001", "+91 9000-000-002"]
        }, format='json')
        self.assertEqual(res1.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res1.data['support_phones']), 2)
        self.assertEqual(res1.data['support_phone'], '+91 9000-000-001')

        # 2. Legacy comma-separated string in support_phone
        res2 = self.client.patch('/api/settings/', {
            "support_phone": "+91 9111-111-111, +91 9222-222-222"
        }, format='json')
        self.assertEqual(res2.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res2.data['support_phones']), 2)
        self.assertEqual(res2.data['support_phone'], '+91 9111-111-111')

    def test_public_support_contacts_view(self):
        """Unauthenticated clients (customer app, lock screen) can fetch support contacts"""
        unauth_client = APIClient()
        ps = PlatformSettings.get_settings()
        ps.support_phones = [
            {"number": "+91 8000-111-222", "label": "Helpline 1"},
            {"number": "+91 8000-111-333", "label": "Helpline 2"}
        ]
        ps.save()

        res = unauth_client.get('/api/support-contacts/')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res.data['support_phones']), 2)
        self.assertIn('+91 8000-111-222', res.data['support_phones_list'])
        self.assertIn('+91 8000-111-333', res.data['support_phones_list'])


class AdminReassignParentTests(TestCase):
    def setUp(self):
        from devices.models import Device, DeviceLockStatus, OSType

        self.admin = User.objects.create_superuser(
            username='super_admin_rp',
            email='admin_rp@test.com',
            password='AdminPassword@123'
        )

        self.sd = User.objects.create_user(
            username='sd_rp',
            email='sd_rp@test.com',
            password='Password@123',
            role=Role.SUPER_DISTRIBUTOR,
            parent=self.admin,
            mobile_number='+919811111111'
        )

        self.dist1 = User.objects.create_user(
            username='dist1_rp',
            email='dist1_rp@test.com',
            password='Password@123',
            role=Role.DISTRIBUTOR,
            parent=self.sd,
            mobile_number='+919822222222'
        )

        self.dist2 = User.objects.create_user(
            username='dist2_rp',
            email='dist2_rp@test.com',
            password='Password@123',
            role=Role.DISTRIBUTOR,
            parent=self.sd,
            mobile_number='+919833333333'
        )

        self.retailer = User.objects.create_user(
            username='ret_rp',
            email='ret_rp@test.com',
            password='Password@123',
            role=Role.RETAILER,
            parent=self.dist1,
            mobile_number='+919844444444'
        )

        self.retailer2 = User.objects.create_user(
            username='ret2_rp',
            email='ret2_rp@test.com',
            password='Password@123',
            role=Role.RETAILER,
            parent=self.dist2,
            mobile_number='+919855555555'
        )

        self.customer = User.objects.create_user(
            username='cust_rp',
            email='cust_rp@test.com',
            password='Password@123',
            role=Role.CUSTOMER,
            parent=self.retailer,
            mobile_number='+919866666666'
        )

        self.device = Device.objects.create(
            imei='861234567890123',
            brand='Samsung',
            model='Galaxy A14',
            os_type=OSType.ANDROID,
            status=DeviceLockStatus.ACTIVE,
            customer=self.customer,
            retailer=self.retailer
        )

        self.admin_client = APIClient()
        self.admin_client.force_authenticate(user=self.admin)

        self.retailer_client = APIClient()
        self.retailer_client.force_authenticate(user=self.retailer)

    def test_admin_can_reassign_retailer_parent_successfully(self):
        """Admin can reassign retailer parent to another distributor via role action"""
        from accounts.models import AuditLog, Notification

        resp = self.admin_client.post(f'/api/retailers/{self.retailer.id}/reassign-parent/', {
            'new_parent_id': self.dist2.id,
            'remarks': 'Moved to Distributor 2'
        }, format='json')

        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.data['success'])
        self.assertEqual(resp.data['old_parent']['id'], self.dist1.id)
        self.assertEqual(resp.data['new_parent']['id'], self.dist2.id)

        self.retailer.refresh_from_db()
        self.assertEqual(self.retailer.parent_id, self.dist2.id)

        # Audit log verification
        log = AuditLog.objects.filter(action="USER_PARENT_REASSIGNED", user=self.admin).latest('timestamp')
        self.assertEqual(log.details['target_user_id'], self.retailer.id)
        self.assertEqual(log.details['new_parent_id'], self.dist2.id)

        # Downline preservation: Customer is still under retailer
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.parent_id, self.retailer.id)

    def test_universal_user_endpoint_reassign_parent(self):
        """Admin can reassign parent via universal /api/users/{id}/reassign-parent/"""
        resp = self.admin_client.post(f'/api/users/{self.retailer.id}/reassign-parent/', {
            'new_parent_id': self.dist2.id
        }, format='json')

        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.retailer.refresh_from_db()
        self.assertEqual(self.retailer.parent_id, self.dist2.id)

    def test_self_parenting_rejected(self):
        """Setting a user as their own parent is rejected with 400"""
        resp = self.admin_client.post(f'/api/retailers/{self.retailer.id}/reassign-parent/', {
            'new_parent_id': self.retailer.id
        }, format='json')

        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("cannot be their own parent", resp.data['detail'])

    def test_circular_hierarchy_rejected(self):
        """Setting a downstream subordinate as the new parent is rejected with 400"""
        # distributor1 is parent of retailer. Making retailer the parent of distributor1 is circular!
        resp = self.admin_client.post(f'/api/distributors/{self.dist1.id}/reassign-parent/', {
            'new_parent_id': self.retailer.id
        }, format='json')

        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(
            "circular hierarchy" in resp.data['detail'] or "cannot have parent with role" in resp.data['detail']
        )

    def test_incompatible_parent_role_rejected(self):
        """Assigning a parent with incompatible/lower role is rejected with 400"""
        # Retailer cannot be parent of a Distributor (retailer2 is outside dist1's tree)
        resp = self.admin_client.post(f'/api/distributors/{self.dist1.id}/reassign-parent/', {
            'new_parent_id': self.retailer2.id
        }, format='json')

        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("cannot have parent with role", resp.data['detail'])

    def test_non_admin_cannot_reassign_parent(self):
        """Retailer or non-company user cannot reassign parents"""
        resp = self.retailer_client.post(f'/api/users/{self.retailer.id}/reassign-parent/', {
            'new_parent_id': self.dist2.id
        }, format='json')

        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn("Only Super Admin or Staff", resp.data['detail'])

    def test_reassign_customer_parent_updates_devices(self):
        """Reassigning a customer to a new retailer updates the customer's devices"""
        resp = self.admin_client.post(f'/api/customers/{self.customer.id}/reassign-parent/', {
            'new_parent_id': self.retailer2.id,
            'reassign_customer_devices': True
        }, format='json')

        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.parent_id, self.retailer2.id)

        # Device retailer updated to retailer2
        self.device.refresh_from_db()
        self.assertEqual(self.device.retailer_id, self.retailer2.id)

    def test_eligible_parents_endpoint(self):
        """Eligible parents endpoint returns compatible parents and excludes subordinates"""
        resp = self.admin_client.get(f'/api/retailers/{self.retailer.id}/eligible-parents/')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        eligible_ids = [p['id'] for p in resp.data['eligible_parents']]
        self.assertIn(self.dist1.id, eligible_ids)
        self.assertIn(self.dist2.id, eligible_ids)
        self.assertIn(self.sd.id, eligible_ids)
        self.assertIn(self.admin.id, eligible_ids)

        # Excludes self and customer (subordinate)
        self.assertNotIn(self.retailer.id, eligible_ids)
        self.assertNotIn(self.customer.id, eligible_ids)

    def test_perform_update_patch_reassigns_and_validates(self):
        """Standard PATCH /api/retailers/{id}/ with parent validates and updates"""
        # 1. Valid PATCH update
        resp = self.admin_client.patch(f'/api/retailers/{self.retailer.id}/', {
            'parent': self.dist2.id
        }, format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.retailer.refresh_from_db()
        self.assertEqual(self.retailer.parent_id, self.dist2.id)

        # 2. Invalid self-parent PATCH rejected
        resp_bad = self.admin_client.patch(f'/api/retailers/{self.retailer.id}/', {
            'parent': self.retailer.id
        }, format='json')
        self.assertEqual(resp_bad.status_code, status.HTTP_400_BAD_REQUEST)


class RetailerAccountTransferWorkflowTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='transfer_admin',
            email='admin@transfer.com',
            password='AdminPassword@123',
            role='SUPER_ADMIN'
        )
        self.dist_a = User.objects.create_user(
            username='dist_alpha',
            first_name='Distributor',
            last_name='Alpha',
            business_name='Alpha Enterprises',
            mobile_number='9876543111',
            email='alpha@dist.com',
            password='DistPassword@123',
            role='DISTRIBUTOR',
            parent=self.admin
        )
        self.dist_b = User.objects.create_user(
            username='dist_beta',
            first_name='Distributor',
            last_name='Beta',
            business_name='Beta Enterprises',
            mobile_number='9876543222',
            email='beta@dist.com',
            password='DistPassword@123',
            role='DISTRIBUTOR',
            parent=self.admin
        )
        self.retailer = User.objects.create_user(
            username='transfer_retailer',
            first_name='Retailer',
            last_name='Omega',
            business_name='Omega Mobile Store',
            mobile_number='9876543333',
            email='omega@ret.com',
            password='RetPassword@123',
            role='RETAILER',
            parent=self.dist_a
        )
        self.admin_client = APIClient()
        self.admin_client.force_authenticate(user=self.admin)

    def test_search_existing_retailer_and_view_current_distributor(self):
        """Admin searches existing retailers by name, mobile, or ID, displaying current distributor."""
        # 1. Search by name
        resp = self.admin_client.get('/api/retailers/?search=Omega')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        results = resp.data.get('results', resp.data)
        self.assertEqual(len(results), 1)
        ret_data = results[0]
        self.assertEqual(ret_data['id'], self.retailer.id)
        self.assertEqual(ret_data['parent']['id'], self.dist_a.id)
        self.assertEqual(ret_data['current_distributor']['id'], self.dist_a.id)

        # 2. Search by mobile number
        resp_mobile = self.admin_client.get('/api/retailers/?search=9876543333')
        self.assertEqual(resp_mobile.status_code, status.HTTP_200_OK)
        self.assertEqual(len(resp_mobile.data.get('results', resp_mobile.data)), 1)

        # 3. Search by Retailer ID
        resp_id = self.admin_client.get(f'/api/retailers/?search={self.retailer.id}')
        self.assertEqual(resp_id.status_code, status.HTTP_200_OK)
        self.assertEqual(len(resp_id.data.get('results', resp_id.data)), 1)

    def test_select_new_distributor_with_eligible_parents_search(self):
        """Admin queries eligible distributor candidates for the retailer with search filter."""
        # Search candidate distributors for the retailer
        resp = self.admin_client.get(f'/api/retailers/{self.retailer.id}/eligible-parents/?search=Beta&role=DISTRIBUTOR')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        candidates = resp.data['eligible_parents']
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]['id'], self.dist_b.id)
        self.assertEqual(candidates[0]['role'], 'DISTRIBUTOR')

        # Target user details returned with current distributor
        target_user = resp.data['target_user']
        self.assertEqual(target_user['id'], self.retailer.id)
        self.assertEqual(target_user['current_distributor']['id'], self.dist_a.id)

    def test_transfer_retailer_from_distributor_a_to_distributor_b(self):
        """Admin successfully reassigns retailer from Distributor A to Distributor B."""
        reassign_resp = self.admin_client.post(f'/api/retailers/{self.retailer.id}/reassign-parent/', {
            'new_parent_id': self.dist_b.id,
            'remarks': 'Transferred store account from Distributor Alpha to Distributor Beta'
        }, format='json')

        self.assertEqual(reassign_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(reassign_resp.data['success'])
        self.assertEqual(reassign_resp.data['old_parent']['id'], self.dist_a.id)
        self.assertEqual(reassign_resp.data['new_parent']['id'], self.dist_b.id)

        # Reload retailer from database
        self.retailer.refresh_from_db()
        self.assertEqual(self.retailer.parent, self.dist_b)






