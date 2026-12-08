from django.test import TestCase
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from rest_framework import status
from keys.models import DeviceKey, KeyStatus, KeyRequest, KeyRequestStatus

User = get_user_model()

class KeysManagementTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='key_superadmin',
            email='admin@test.com',
            password='AdminPassword@123',
            role='SUPER_ADMIN'
        )
        self.retailer = User.objects.create_user(
            username='key_retailer',
            email='retailer@test.com',
            password='RetailerPassword@123',
            role='RETAILER',
            parent=self.admin
        )
        self.admin_client = APIClient()
        self.admin_client.force_authenticate(user=self.admin)
        self.ret_client = APIClient()
        self.ret_client.force_authenticate(user=self.retailer)

    def test_generate_dlc_keys(self):
        resp = self.admin_client.post('/api/keys/generate/', {
            'prefix': 'DLC',
            'device_type': 'DLC',
            'quantity': 5
        }, format='json')
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        
        dlc_keys = DeviceKey.objects.filter(current_owner=self.admin, device_type='DLC')
        self.assertEqual(dlc_keys.count(), 5)
        self.assertTrue(all(k.key_string.startswith('DLC-') for k in dlc_keys))

    def test_keys_dashboard_and_breakdown(self):
        # Generate DLC and ANDROID keys
        self.admin_client.post('/api/keys/generate/', {'prefix': 'DLC', 'device_type': 'DLC', 'quantity': 3}, format='json')
        self.admin_client.post('/api/keys/generate/', {'prefix': 'AND', 'device_type': 'ANDROID', 'quantity': 2}, format='json')

        dash_resp = self.admin_client.get('/api/keys/dashboard/')
        self.assertEqual(dash_resp.status_code, status.HTTP_200_OK)
        data = dash_resp.data
        self.assertEqual(data['dlc_keys_left'], 3)
        self.assertEqual(data['android_keys_left'], 2)
        self.assertEqual(data['total_keys_left'], 5)

    def test_allocate_dlc_keys_to_retailer(self):
        self.admin_client.post('/api/keys/generate/', {'prefix': 'DLC', 'device_type': 'DLC', 'quantity': 4}, format='json')
        alloc_resp = self.admin_client.post('/api/keys/allocate/', {
            'target_user_id': self.retailer.id,
            'device_type': 'DLC',
            'quantity': 2
        }, format='json')
        self.assertEqual(alloc_resp.status_code, status.HTTP_200_OK)
        
        ret_dash = self.ret_client.get('/api/keys/dashboard/')
        self.assertEqual(ret_dash.data['dlc_keys_left'], 2)

    def test_key_request_dlc_keys(self):
        self.admin_client.post('/api/keys/generate/', {'prefix': 'DLC', 'device_type': 'DLC', 'quantity': 5}, format='json')
        
        # Retailer requests 2 DLC keys
        req_resp = self.ret_client.post('/api/key-requests/', {
            'quantity': 2,
            'device_type': 'DLC'
        }, format='json')
        self.assertEqual(req_resp.status_code, status.HTTP_201_CREATED)
        req_id = req_resp.data['id']

        # Admin approves
        appr_resp = self.admin_client.post(f'/api/key-requests/{req_id}/approve/', {}, format='json')
        self.assertEqual(appr_resp.status_code, status.HTTP_200_OK)

        ret_dash = self.ret_client.get('/api/keys/dashboard/')
        self.assertEqual(ret_dash.data['dlc_keys_left'], 2)


class KeyServiceBalanceTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='svc_key_admin',
            email='svcadmin@test.com',
            password='AdminPassword@123',
            role='SUPER_ADMIN'
        )
        self.retailer = User.objects.create_user(
            username='svc_key_retailer',
            email='svcretailer@test.com',
            password='RetailerPassword@123',
            role='RETAILER',
            parent=self.admin
        )
        self.admin_client = APIClient()
        self.admin_client.force_authenticate(user=self.admin)
        self.ret_client = APIClient()
        self.ret_client.force_authenticate(user=self.retailer)

    def test_check_balance_endpoint_all_services(self):
        from keys.services import ZERO_KEY_MESSAGE

        for service_param, expected_label in [
            ('ANDROID_MDM', 'Android MDM'),
            ('ANDROID_DLC', 'Android DLC Locker'),
            ('IOS_LOCKER', 'iOS Locker'),
        ]:
            resp = self.ret_client.get(f'/api/keys/check-balance/?service={service_param}')
            self.assertEqual(resp.status_code, status.HTTP_200_OK)
            self.assertEqual(resp.data['service'], expected_label)
            self.assertEqual(resp.data['available_balance'], 0)
            self.assertFalse(resp.data['can_enroll'])
            self.assertEqual(resp.data['message'], ZERO_KEY_MESSAGE)

        # Allocate keys across all 3 services and re-verify
        self.admin_client.post('/api/keys/generate/', {'prefix': 'AND', 'device_type': 'ANDROID', 'quantity': 1}, format='json')
        self.admin_client.post('/api/keys/generate/', {'prefix': 'DLC', 'device_type': 'DLC', 'quantity': 2}, format='json')
        self.admin_client.post('/api/keys/generate/', {'prefix': 'IOS', 'device_type': 'IOS', 'quantity': 1}, format='json')

        self.admin_client.post('/api/keys/allocate/', {'target_user_id': self.retailer.id, 'device_type': 'ANDROID', 'quantity': 1}, format='json')
        self.admin_client.post('/api/keys/allocate/', {'target_user_id': self.retailer.id, 'device_type': 'DLC', 'quantity': 2}, format='json')
        self.admin_client.post('/api/keys/allocate/', {'target_user_id': self.retailer.id, 'device_type': 'IOS', 'quantity': 1}, format='json')

        resp_mdm = self.ret_client.get('/api/keys/check-balance/?service=ANDROID_MDM')
        self.assertEqual(resp_mdm.data['available_balance'], 1)
        self.assertTrue(resp_mdm.data['can_enroll'])
        self.assertIsNone(resp_mdm.data['message'])

        resp_dlc = self.ret_client.get('/api/keys/check-balance/?service=ANDROID_DLC')
        self.assertEqual(resp_dlc.data['available_balance'], 2)
        self.assertTrue(resp_dlc.data['can_enroll'])

        resp_ios = self.ret_client.get('/api/keys/check-balance/?service=IOS_LOCKER')
        self.assertEqual(resp_ios.data['available_balance'], 1)
        self.assertTrue(resp_ios.data['can_enroll'])

    def test_key_request_and_approve_for_all_services(self):
        self.admin_client.post('/api/keys/generate/', {'prefix': 'AND', 'device_type': 'ANDROID', 'quantity': 2}, format='json')
        self.admin_client.post('/api/keys/generate/', {'prefix': 'DLC', 'device_type': 'DLC', 'quantity': 2}, format='json')
        self.admin_client.post('/api/keys/generate/', {'prefix': 'IOS', 'device_type': 'IOS', 'quantity': 2}, format='json')

        for service_code in ['ANDROID_MDM', 'ANDROID_DLC', 'IOS_LOCKER']:
            req_resp = self.ret_client.post('/api/key-requests/', {
                'service': service_code,
                'quantity': 1,
                'notes': f'Need {service_code} key'
            }, format='json')
            self.assertEqual(req_resp.status_code, status.HTTP_201_CREATED)
            req_id = req_resp.data['id']

            appr_resp = self.admin_client.post(f'/api/key-requests/{req_id}/approve/', {}, format='json')
            self.assertEqual(appr_resp.status_code, status.HTTP_200_OK)

            bal_resp = self.ret_client.get(f'/api/keys/check-balance/?service={service_code}')
            self.assertEqual(bal_resp.data['available_balance'], 1)
            self.assertTrue(bal_resp.data['can_enroll'])

    def test_send_keys_strict_categories_and_smart_tv_removed(self):
        # Generate ANDROID, DLC, and IOS keys (and verify Smart TV is excluded from Send Keys)
        self.admin_client.post('/api/keys/generate/', {'prefix': 'AND', 'device_type': 'ANDROID', 'quantity': 5}, format='json')
        self.admin_client.post('/api/keys/generate/', {'prefix': 'DLC', 'device_type': 'DLC', 'quantity': 5}, format='json')
        self.admin_client.post('/api/keys/generate/', {'prefix': 'IOS', 'device_type': 'IOS', 'quantity': 5}, format='json')

        # 0. Device types dropdown must list only Android Keys, Google DLC Locker Keys, and iOS Keys (no Smart TV)
        dt_resp = self.admin_client.get('/api/keys/device-types/')
        self.assertEqual(dt_resp.status_code, status.HTTP_200_OK)
        values = [d['code'] for d in dt_resp.data['device_types']]
        self.assertEqual(values, ['ANDROID', 'DLC', 'IOS'])
        self.assertNotIn('TV', values)
        self.assertNotIn('SMART_TV', values)

        # 1. Mixed 'MOBILE' and removed 'SMART_TV'/'TV' must be rejected strictly on allocate
        alloc_mobile = self.admin_client.post('/api/keys/allocate/', {
            'target_user_id': self.retailer.id,
            'device_type': 'MOBILE',
            'quantity': 2,
        }, format='json')
        self.assertEqual(alloc_mobile.status_code, status.HTTP_400_BAD_REQUEST)

        alloc_tv = self.admin_client.post('/api/keys/allocate/', {
            'target_user_id': self.retailer.id,
            'device_type': 'SMART_TV',
            'quantity': 2,
        }, format='json')
        self.assertEqual(alloc_tv.status_code, status.HTTP_400_BAD_REQUEST)

        # 2. Allocate using alias 'ANDROID_MDM' -> strict ANDROID category
        alloc_and = self.admin_client.post('/api/keys/allocate/', {
            'target_user_id': self.retailer.id,
            'device_type': 'ANDROID_MDM',
            'quantity': 2,
        }, format='json')
        self.assertEqual(alloc_and.status_code, status.HTTP_200_OK)
        self.assertEqual(alloc_and.data['key_category'], 'Android Keys')
        self.assertIn('transaction_id', alloc_and.data)
        self.assertEqual(alloc_and.data['recipient_wallet']['android_keys'], 2)
        self.assertEqual(alloc_and.data['recipient_wallet']['dlc_keys'], 0)

        # 3. Allocate using alias 'ANDROID_DLC' -> strict DLC category (does not mix with Android)
        alloc_dlc = self.admin_client.post('/api/keys/allocate/', {
            'target_user_id': self.retailer.id,
            'device_type': 'ANDROID_DLC',
            'quantity': 3,
        }, format='json')
        self.assertEqual(alloc_dlc.status_code, status.HTTP_200_OK)
        self.assertEqual(alloc_dlc.data['key_category'], 'Google DLC Locker Keys')
        self.assertEqual(alloc_dlc.data['recipient_wallet']['dlc_keys'], 3)
        self.assertEqual(alloc_dlc.data['recipient_wallet']['android_keys'], 2)

        # 4. Allocate using alias 'IOS_LOCKER' -> strict IOS category
        alloc_ios = self.admin_client.post('/api/keys/allocate/', {
            'target_user_id': self.retailer.id,
            'device_type': 'IOS_LOCKER',
            'quantity': 2,
        }, format='json')
        self.assertEqual(alloc_ios.status_code, status.HTTP_200_OK)
        self.assertEqual(alloc_ios.data['key_category'], 'iOS Keys')
        self.assertEqual(alloc_ios.data['recipient_wallet']['ios_keys'], 2)

        # 5. Transfer history exposes full category, sender, receiver, quantity, txn id, and status
        txn_resp = self.admin_client.get('/api/keys/transactions/')
        self.assertEqual(txn_resp.status_code, status.HTTP_200_OK)
        rows = txn_resp.data['results'] if isinstance(txn_resp.data, dict) else txn_resp.data
        self.assertGreaterEqual(len(rows), 3)
        first_row = rows[0]
        for field in ['key_category', 'sender_name', 'receiver_name', 'number_of_keys', 'transfer_date_time', 'transaction_id', 'transfer_status']:
            self.assertIn(field, first_row)

        # 6. Reclaim using explicit device_type='ANDROID'
        reclaim_android = self.admin_client.post('/api/keys/reclaim/', {
            'target_user_id': self.retailer.id,
            'device_type': 'ANDROID',
            'quantity': 1,
        }, format='json')
        self.assertEqual(reclaim_android.status_code, status.HTTP_200_OK)
        self.assertGreater(reclaim_android.data['your_total_available_keys'], 0)


class KeyTransactionGroupedCountTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='grp_admin',
            email='grp_admin@test.com',
            password='AdminPassword@123',
            role='SUPER_ADMIN'
        )
        self.distributor = User.objects.create_user(
            username='grp_distributor',
            email='dist@test.com',
            password='DistPassword@123',
            role='DISTRIBUTOR',
            parent=self.admin
        )
        self.admin_client = APIClient()
        self.admin_client.force_authenticate(user=self.admin)

    def test_grouped_transactions_show_whole_count(self):
        # 1. Admin generates 10 DLC keys
        gen_resp = self.admin_client.post('/api/keys/generate/', {
            'prefix': 'DLC',
            'device_type': 'DLC',
            'quantity': 10
        }, format='json')
        self.assertEqual(gen_resp.status_code, status.HTTP_201_CREATED)

        # 2. Admin allocates 5 DLC keys to distributor
        alloc_resp = self.admin_client.post('/api/keys/allocate/', {
            'target_user_id': self.distributor.id,
            'device_type': 'DLC',
            'quantity': 5,
            'reference_note': 'Test batch allocation of 5 keys'
        }, format='json')
        self.assertEqual(alloc_resp.status_code, status.HTTP_200_OK)

        # 3. Query transactions default view (grouped whole count)
        tx_resp = self.admin_client.get('/api/keys/transactions/')
        self.assertEqual(tx_resp.status_code, status.HTTP_200_OK)
        
        # Results should be grouped batches, not 15 individual rows!
        results = tx_resp.data.get('results', tx_resp.data)
        self.assertEqual(len(results), 2)  # Exactly 2 batches: 1 ALLOCATED, 1 GENERATED

        # Check ALLOCATED batch (most recent)
        allocated_batch = results[0]
        self.assertEqual(allocated_batch['action'], 'ALLOCATED')
        self.assertEqual(allocated_batch['quantity'], 5)
        self.assertEqual(allocated_batch['key_string'], '5 Keys')
        self.assertNotIn('+', allocated_batch['key_string'])
        self.assertEqual(len(allocated_batch['keys']), 5)
        self.assertEqual(allocated_batch['to_user'], self.distributor.id)

        # Check GENERATED batch
        generated_batch = results[1]
        self.assertEqual(generated_batch['action'], 'GENERATED')
        self.assertEqual(generated_batch['quantity'], 10)
        self.assertEqual(generated_batch['key_string'], '10 Keys')
        self.assertNotIn('+', generated_batch['key_string'])
        self.assertEqual(len(generated_batch['keys']), 10)

        # 4. Query detailed/raw view (should return individual 15 rows)
        detailed_resp = self.admin_client.get('/api/keys/transactions/?view=detailed')
        self.assertEqual(detailed_resp.status_code, status.HTTP_200_OK)
        detailed_results = detailed_resp.data.get('results', detailed_resp.data)
        self.assertEqual(len(detailed_results), 15)  # 5 allocated + 10 generated
        self.assertEqual(detailed_results[0]['quantity'], 1)

        # 5. CSV export in grouped mode
        csv_resp = self.admin_client.get('/api/keys/transactions/?export=csv')
        self.assertEqual(csv_resp.status_code, status.HTTP_200_OK)
        self.assertIn(b'Quantity', csv_resp.content)


class KeyBreakdownAndCustomerExclusionTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.super_admin = User.objects.create_superuser(
            username='admin_bk',
            email='admin_bk@test.com',
            password='password123',
            role='SUPER_ADMIN'
        )
        self.distributor = User.objects.create_user(
            username='dist_bk',
            email='dist_bk@test.com',
            password='password123',
            role='DISTRIBUTOR',
            parent=self.super_admin
        )
        self.retailer = User.objects.create_user(
            username='ret_bk',
            email='ret_bk@test.com',
            password='password123',
            role='RETAILER',
            parent=self.distributor
        )
        self.customer = User.objects.create_user(
            username='cust_bk',
            email='cust_bk@test.com',
            password='password123',
            role='CUSTOMER',
            parent=self.retailer
        )

        # Create available keys of different types for retailer
        DeviceKey.objects.create(key_string='AND-11111111', device_type='ANDROID', status=KeyStatus.AVAILABLE, current_owner=self.retailer)
        DeviceKey.objects.create(key_string='AND-22222222', device_type='ANDROID', status=KeyStatus.AVAILABLE, current_owner=self.retailer)
        DeviceKey.objects.create(key_string='IOS-33333333', device_type='IOS', status=KeyStatus.AVAILABLE, current_owner=self.retailer)
        DeviceKey.objects.create(key_string='DLC-44444444', device_type='DLC', status=KeyStatus.AVAILABLE, current_owner=self.retailer)
        DeviceKey.objects.create(key_string='DLC-55555555', device_type='DLC', status=KeyStatus.AVAILABLE, current_owner=self.retailer)
        DeviceKey.objects.create(key_string='DLC-66666666', device_type='DLC', status=KeyStatus.AVAILABLE, current_owner=self.retailer)
        DeviceKey.objects.create(key_string='TV-77777777', device_type='TV', status=KeyStatus.AVAILABLE, current_owner=self.retailer)

        # An activated key that should NOT be in available counts
        DeviceKey.objects.create(key_string='AND-99999999', device_type='ANDROID', status=KeyStatus.ACTIVATED, current_owner=self.retailer)

    def test_get_user_available_keys_breakdown_function(self):
        from keys.services import get_user_available_keys_breakdown
        
        # Retailer check
        breakdown = get_user_available_keys_breakdown(self.retailer)
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown['total'], 7)
        self.assertEqual(breakdown['mdm_keys'], 2)
        self.assertEqual(breakdown['ios_keys'], 1)
        self.assertEqual(breakdown['dlc_keys'], 3)
        self.assertEqual(breakdown['tv_keys'], 1)

        # Customer check (MUST return None)
        cust_breakdown = get_user_available_keys_breakdown(self.customer)
        self.assertIsNone(cust_breakdown)

    def test_auth_me_available_keys_for_retailer_and_customer(self):
        # 1. Retailer
        self.client.force_authenticate(user=self.retailer)
        ret_resp = self.client.get('/api/auth/me/')
        self.assertEqual(ret_resp.status_code, status.HTTP_200_OK)
        avail = ret_resp.data.get('available_keys')
        self.assertIsNotNone(avail)
        self.assertEqual(avail['total'], 7)
        self.assertEqual(avail['mdm_keys'], 2)
        self.assertEqual(avail['ios_keys'], 1)
        self.assertEqual(avail['dlc_keys'], 3)
        self.assertEqual(avail['tv_keys'], 1)

        # 2. Customer
        self.client.force_authenticate(user=self.customer)
        cust_resp = self.client.get('/api/auth/me/')
        self.assertEqual(cust_resp.status_code, status.HTTP_200_OK)
        self.assertIsNone(cust_resp.data.get('available_keys'))

    def test_serializers_available_keys(self):
        from accounts.serializers import RetailerSerializer, UserSerializer, CustomerSerializer

        # Retailer Serializer
        ret_data = RetailerSerializer(self.retailer).data
        self.assertIsNotNone(ret_data.get('available_keys'))
        self.assertEqual(ret_data['available_keys']['mdm_keys'], 2)
        self.assertEqual(ret_data['available_keys']['ios_keys'], 1)
        self.assertEqual(ret_data['available_keys']['dlc_keys'], 3)
        self.assertEqual(ret_data['available_keys']['tv_keys'], 1)
        self.assertEqual(ret_data['available_keys']['total'], 7)

        # User Serializer for customer
        user_cust_data = UserSerializer(self.customer).data
        self.assertIsNone(user_cust_data.get('available_keys'))

        # Customer Serializer
        cust_data = CustomerSerializer(self.customer).data
        self.assertNotIn('available_keys', cust_data)

    def test_keys_check_balance_and_dashboard_endpoints(self):
        self.client.force_authenticate(user=self.retailer)
        
        # Check Balance endpoint (excludes Smart TV per Send Keys update)
        bal_resp = self.client.get('/api/keys/check-balance/')
        self.assertEqual(bal_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(bal_resp.data['total_available'], 6)
        self.assertEqual(bal_resp.data['mdm_keys'], 2)
        self.assertEqual(bal_resp.data['ios_keys'], 1)
        self.assertEqual(bal_resp.data['dlc_keys'], 3)
        self.assertNotIn('tv_keys', bal_resp.data)
        self.assertEqual(bal_resp.data['available_keys']['total'], 7)

        # Dashboard endpoint
        dash_resp = self.client.get('/api/keys/dashboard/')
        self.assertEqual(dash_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(dash_resp.data['total_keys_left'], 7)
        self.assertEqual(dash_resp.data['mdm_keys_left'], 2)
        self.assertEqual(dash_resp.data['ios_keys_left'], 1)
        self.assertEqual(dash_resp.data['dlc_keys_left'], 3)
        self.assertEqual(dash_resp.data['tv_keys_left'], 1)


class KeyReclaimAndWalletSyncTests(TestCase):
    def setUp(self):
        self.super_admin = User.objects.create_superuser(
            username='reclaim_superadmin',
            email='reclaim_superadmin@test.com',
            password='AdminPassword@123',
            role='SUPER_ADMIN'
        )
        self.distributor_a = User.objects.create_user(
            username='reclaim_dist_a',
            first_name='Distributor',
            last_name='Alpha',
            business_name='Alpha Dist Corp',
            mobile_number='9876543210',
            email='dist_a@test.com',
            password='Password@123',
            role='DISTRIBUTOR',
            parent=self.super_admin
        )
        self.distributor_b = User.objects.create_user(
            username='reclaim_dist_b',
            first_name='Distributor',
            last_name='Beta',
            business_name='Beta Dist Corp',
            mobile_number='9876543211',
            email='dist_b@test.com',
            password='Password@123',
            role='DISTRIBUTOR',
            parent=self.super_admin
        )
        self.retailer = User.objects.create_user(
            username='reclaim_retailer',
            first_name='Retailer',
            last_name='One',
            business_name='Retailer One Store',
            mobile_number='9876543222',
            email='retailer_one@test.com',
            password='Password@123',
            role='RETAILER',
            parent=self.distributor_a
        )
        self.admin_client = APIClient()
        self.admin_client.force_authenticate(user=self.super_admin)
        self.dist_a_client = APIClient()
        self.dist_a_client.force_authenticate(user=self.distributor_a)
        self.dist_b_client = APIClient()
        self.dist_b_client.force_authenticate(user=self.distributor_b)
        self.ret_client = APIClient()
        self.ret_client.force_authenticate(user=self.retailer)

        # 1. Admin generates 20 DLC keys
        self.admin_client.post('/api/keys/generate/', {
            'prefix': 'DLC',
            'device_type': 'DLC',
            'quantity': 20
        }, format='json')

        # 2. Admin allocates 10 DLC keys to Distributor A
        self.admin_client.post('/api/keys/allocate/', {
            'target_user_id': self.distributor_a.id,
            'device_type': 'DLC',
            'quantity': 10
        }, format='json')

        # 3. Distributor A allocates 6 DLC keys to Retailer
        self.dist_a_client.post('/api/keys/allocate/', {
            'target_user_id': self.retailer.id,
            'device_type': 'DLC',
            'quantity': 6
        }, format='json')

    def test_distributor_can_reclaim_keys_from_own_retailer_with_wallet_sync(self):
        """Distributor can reclaim unactivated keys originally allocated to their retailer."""
        resp = self.dist_a_client.post('/api/keys/reclaim/', {
            'target_user_id': self.retailer.id,
            'device_type': 'DLC',
            'quantity': 4,
            'reason': 'Inventory rebalancing'
        }, format='json')

        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.data['success'])
        self.assertTrue(resp.data['transaction_id'].startswith('TXN-REC-'))
        self.assertEqual(resp.data['quantity'], 4)
        self.assertEqual(resp.data['device_type'], 'DLC')

        # Sender wallet (Distributor A) should now have 4 + 4 = 8 keys
        sender_wallet = resp.data['sender_wallet']
        self.assertEqual(sender_wallet['user_id'], self.distributor_a.id)
        self.assertEqual(sender_wallet['total_available_keys'], 8)
        self.assertEqual(sender_wallet['available_keys']['dlc_keys'], 8)

        # Recipient wallet (Retailer) should now have 6 - 4 = 2 keys
        recipient_wallet = resp.data['recipient_wallet']
        self.assertEqual(recipient_wallet['user_id'], self.retailer.id)
        self.assertEqual(recipient_wallet['total_available_keys'], 2)
        self.assertEqual(recipient_wallet['available_keys']['dlc_keys'], 2)

        # Database ownership check
        dist_a_keys = DeviceKey.objects.filter(current_owner=self.distributor_a, status=KeyStatus.AVAILABLE).count()
        self.assertEqual(dist_a_keys, 8)
        ret_keys = DeviceKey.objects.filter(current_owner=self.retailer, status=KeyStatus.AVAILABLE).count()
        self.assertEqual(ret_keys, 2)

    def test_distributor_cannot_reclaim_more_keys_than_originally_allocated(self):
        """Distributor cannot reclaim more keys than they originally transferred to the retailer."""
        # Distributor A originally transferred 6 keys to Retailer. Requesting 7 must fail.
        resp = self.dist_a_client.post('/api/keys/reclaim/', {
            'target_user_id': self.retailer.id,
            'device_type': 'DLC',
            'quantity': 7,
        }, format='json')

        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('only has 6 available DLC keys originally allocated by you', resp.data['detail'])

    def test_distributor_cannot_reclaim_keys_from_unrelated_retailer(self):
        """Distributor B cannot reclaim keys from Retailer (downline of Distributor A)."""
        resp = self.dist_b_client.post('/api/keys/reclaim/', {
            'target_user_id': self.retailer.id,
            'device_type': 'DLC',
            'quantity': 1,
        }, format='json')

        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn('within your own hierarchy', resp.data['detail'])

    def test_admin_can_reclaim_keys_from_any_distributor(self):
        """Super Admin can reclaim keys from any authorized distributor."""
        resp = self.admin_client.post('/api/keys/reclaim/', {
            'target_user_id': self.distributor_a.id,
            'device_type': 'DLC',
            'quantity': 2,
            'reason': 'Admin recall'
        }, format='json')

        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.data['success'])
        self.assertTrue(resp.data['transaction_id'].startswith('TXN-REC-'))
        # Admin had 10 available, now 10 + 2 = 12
        self.assertEqual(resp.data['sender_wallet']['total_available_keys'], 12)
        # Distributor A had 4 available, now 4 - 2 = 2
        self.assertEqual(resp.data['recipient_wallet']['total_available_keys'], 2)

    def test_recipients_endpoint_search_and_reclaimable_count(self):
        """Recipients endpoint returns search matches, parent details, and reclaimable keys count."""
        # Query recipients as Distributor A
        resp = self.dist_a_client.get('/api/keys/recipients/?role=RETAILER&search=reclaim_retailer')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIn('recipients', resp.data)
        self.assertEqual(len(resp.data['recipients']), 1)
        ret_info = resp.data['recipients'][0]
        self.assertEqual(ret_info['id'], self.retailer.id)
        self.assertEqual(ret_info['current_available_keys'], 6)
        self.assertEqual(ret_info['reclaimable_keys_from_you'], 6)
        self.assertEqual(ret_info['parent']['id'], self.distributor_a.id)



