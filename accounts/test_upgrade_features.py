from datetime import timedelta
from django.test import TestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Role, User
from devices.models import Device, DeviceLockStatus, LockProvider, OSType
from emi.models import CustomerEMIContract, EMIPlanTemplate
from keys.models import DeviceKey, KeyAction, KeyStatus, KeyTransaction


class PrimeLockerProAccountUpgradeTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='acc_admin', email='acc_admin@test.com', password='Password@123'
        )
        self.super_dist = User.objects.create_user(
            username='acc_sd', email='acc_sd@test.com', password='Password@123',
            role=Role.SUPER_DISTRIBUTOR, mobile_number='+919300000101', business_name='SD Alpha'
        )
        self.dist = User.objects.create_user(
            username='acc_dist', email='acc_dist@test.com', password='Password@123',
            role=Role.DISTRIBUTOR, parent=self.super_dist, mobile_number='+919300000102', business_name='Dist Alpha'
        )
        self.ret_active = User.objects.create_user(
            username='acc_ret_active', email='acc_ra@test.com', password='Password@123',
            role=Role.RETAILER, parent=self.dist, mobile_number='+919300000103', business_name='Active Store', is_active=True
        )
        self.ret_inactive = User.objects.create_user(
            username='acc_ret_inactive', email='acc_ri@test.com', password='Password@123',
            role=Role.RETAILER, parent=self.dist, mobile_number='+919300000104', business_name='Inactive Store', is_active=False
        )
        self.cust_inactive = User.objects.create_user(
            username='acc_cust_inact', email='acc_ci@test.com', password='Password@123',
            role=Role.CUSTOMER, parent=self.ret_active, mobile_number='+919300000105', first_name='InactiveCust'
        )
        self.cust_active = User.objects.create_user(
            username='acc_cust_act', email='acc_ca@test.com', password='Password@123',
            role=Role.CUSTOMER, parent=self.ret_active, mobile_number='+919300000106', first_name='ActiveCust'
        )

        # Activated key today for Super Distributor -> Distributor -> Retailer -> Active Customer
        self.k_active = DeviceKey.objects.create(
            key_string='AND-ACT-1001',
            device_type='ANDROID',
            status=KeyStatus.ACTIVATED,
            current_owner=self.ret_active,
            activated_for_customer=self.cust_active,
            activated_on_device_id='865550000000101',
            activated_at=timezone.now(),
        )
        Device.objects.create(
            imei='865550000000101',
            os_type=OSType.ANDROID,
            lock_provider=LockProvider.PARTNER_MDM,
            customer=self.cust_active,
            retailer=self.ret_active,
            status=DeviceLockStatus.ACTIVE,
            is_activated=True,
            activated_at=timezone.now(),
        )

        # Activated key linked to inactive customer/device for refund test
        self.k_refund = DeviceKey.objects.create(
            key_string='AND-REF-1002',
            device_type='ANDROID',
            status=KeyStatus.ACTIVATED,
            current_owner=self.ret_active,
            activated_for_customer=self.cust_inactive,
            activated_on_device_id='865550000000102',
            activated_at=timezone.now() - timedelta(days=5),
        )
        Device.objects.create(
            imei='865550000000102',
            os_type=OSType.ANDROID,
            lock_provider=LockProvider.PARTNER_MDM,
            customer=self.cust_inactive,
            retailer=self.ret_active,
            status=DeviceLockStatus.INACTIVE,
            is_activated=False,
        )

        self.admin_client = APIClient()
        self.admin_client.force_authenticate(user=self.admin)
        self.sd_client = APIClient()
        self.sd_client.force_authenticate(user=self.super_dist)
        self.ret_client = APIClient()
        self.ret_client.force_authenticate(user=self.ret_active)

    def test_9_advanced_admin_dashboard_and_user_key_usage_analytics(self):
        dash = self.admin_client.get('/api/dashboard/?range=today')
        self.assertEqual(dash.status_code, status.HTTP_200_OK)
        self.assertIn('today_key_usage', dash.data)
        self.assertEqual(dash.data['today_key_usage']['total_keys_used_today'], 1)  # Only confirmed ACTIVATED today
        self.assertIn('business_network_stats', dash.data)
        self.assertIn('retailer', dash.data['business_network_stats'])
        self.assertEqual(dash.data['business_network_stats']['retailer']['active'], 1)
        self.assertEqual(dash.data['business_network_stats']['retailer']['inactive'], 1)
        self.assertIn('analytics', dash.data)

        yday = self.admin_client.get('/api/dashboard/?range=yesterday')
        self.assertEqual(yday.status_code, status.HTTP_200_OK)

        # Active/Inactive retailer filter
        ret_act_resp = self.admin_client.get('/api/retailers/?status=active')
        ret_act_list = ret_act_resp.data['results'] if isinstance(ret_act_resp.data, dict) else ret_act_resp.data
        self.assertEqual(len(ret_act_list), 1)
        ret_inact_resp = self.admin_client.get('/api/retailers/?status=inactive')
        ret_inact_list = ret_inact_resp.data['results'] if isinstance(ret_inact_resp.data, dict) else ret_inact_resp.data
        self.assertEqual(len(ret_inact_list), 1)

        # User-wise & global key usage reports
        u_rep = self.admin_client.get('/api/dashboard/user-key-usage/?role=RETAILER')
        self.assertEqual(u_rep.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(len(u_rep.data['report']), 1)

        k_rep = self.admin_client.get('/api/dashboard/key-usage-report/?range=today')
        self.assertEqual(k_rep.status_code, status.HTTP_200_OK)
        self.assertIn('daily_key_consumption', k_rep.data['analytics'])

    def test_10b_app_language_theme_8_languages(self):
        langs = self.ret_client.get('/api/auth/languages/')
        self.assertEqual(langs.status_code, status.HTTP_200_OK)
        codes = [x['code'] for x in langs.data['languages']]
        self.assertEqual(codes, ['EN', 'KN', 'HI', 'TE', 'TA', 'UR', 'MR', 'GU'])

        upd = self.ret_client.patch('/api/auth/language/', {'language': 'KN'}, format='json')
        self.assertEqual(upd.status_code, status.HTTP_200_OK)
        self.assertEqual(upd.data['preferred_language'], 'KN')

        me = self.ret_client.get('/api/auth/me/')
        self.assertEqual(me.data['preferred_language'], 'KN')

    def test_11_delete_inactive_customer_refunds_1_key_to_original_owner_safely(self):
        # Non-admin retailer cannot delete customers (RBAC 403)
        ret_del = self.ret_client.delete(f'/api/customers/{self.cust_inactive.id}/')
        self.assertEqual(ret_del.status_code, status.HTTP_403_FORBIDDEN)

        # Active customer cannot be deleted even by Admin
        act_del = self.admin_client.delete(f'/api/customers/{self.cust_active.id}/')
        self.assertEqual(act_del.status_code, status.HTTP_400_BAD_REQUEST)

        # Inactive customer with pending EMI contract is blocked too
        plan = EMIPlanTemplate.objects.create(name='EMI Block Plan', tenure_months=3, created_by=self.admin)
        contract = CustomerEMIContract.objects.create(
            customer=self.cust_inactive,
            retailer=self.ret_active,
            plan_template=plan,
            device_imei='865550000000102',
            total_amount=6000,
            product_price=6000,
            down_payment=0,
            financed_amount=6000,
            tenure_months=3,
            monthly_emi_amount=2000,
            first_emi_date=timezone.localdate() + timedelta(days=30),
        )
        blocked_del = self.admin_client.delete(f'/api/customers/{self.cust_inactive.id}/')
        self.assertEqual(blocked_del.status_code, status.HTTP_400_BAD_REQUEST)
        contract.delete()

        # Now Admin deletes inactive customer -> refunds 1 key back to ORIGINAL owner (ret_active), NOT admin
        before_avail = DeviceKey.objects.filter(current_owner=self.ret_active, status=KeyStatus.AVAILABLE).count()
        del_resp = self.admin_client.delete(f'/api/customers/{self.cust_inactive.id}/')
        self.assertEqual(del_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(del_resp.data['refunded_keys_count'], 1)
        self.assertEqual(del_resp.data['original_key_owner']['id'], self.ret_active.id)

        after_avail = DeviceKey.objects.filter(current_owner=self.ret_active, status=KeyStatus.AVAILABLE).count()
        self.assertEqual(after_avail, before_avail + 1)
        self.assertTrue(KeyTransaction.objects.filter(key=self.k_refund, action=KeyAction.REFUNDED).exists())

        # Double delete click -> 404 (cannot refund a second time)
        second_del = self.admin_client.delete(f'/api/customers/{self.cust_inactive.id}/')
        self.assertEqual(second_del.status_code, status.HTTP_404_NOT_FOUND)

    def test_14_super_distributor_dashboard_and_drill_down(self):
        now = timezone.localdate()
        sd_dash = self.sd_client.get(f'/api/dashboard/super-distributor/?month={now.month}&year={now.year}')
        self.assertEqual(sd_dash.status_code, status.HTTP_200_OK)
        self.assertEqual(sd_dash.data['active_retailers'], 1)
        self.assertEqual(sd_dash.data['inactive_retailers'], 1)
        self.assertEqual(sd_dash.data['todays_activations'], 1)
        self.assertEqual(sd_dash.data['monthly_activations'], 1)

        drill_url = sd_dash.data['drilldown_endpoints']['active_retailers_url']
        drill_act = self.sd_client.get(drill_url)
        self.assertEqual(drill_act.status_code, status.HTTP_200_OK)
        rows = drill_act.data['results'] if isinstance(drill_act.data, dict) else drill_act.data
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['id'], self.ret_active.id)
