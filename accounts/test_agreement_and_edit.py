import base64
from unittest.mock import patch
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import AuditLog, CustomerAgreement, Role, User
from devices.models import Device, DeviceLockStatus, LockProvider, OSType
from keys.models import DeviceKey, KeyStatus


# Minimal valid 1x1 PNG
TINY_PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='
)


class CustomerAgreementAndAdminEditTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='agr_admin', email='agr_admin@test.com', password='Password@123'
        )
        self.staff_ops = User.objects.create_user(
            username='agr_ops', email='agr_ops@test.com', password='Password@123',
            role=Role.STAFF_OPERATIONS, mobile_number='+919600000001'
        )
        self.staff_viewer = User.objects.create_user(
            username='agr_view', email='agr_view@test.com', password='Password@123',
            role=Role.STAFF_VIEWER, mobile_number='+919600000002'
        )
        self.dist = User.objects.create_user(
            username='agr_dist', email='agr_dist@test.com', password='Password@123',
            role=Role.DISTRIBUTOR, mobile_number='+919600000003', business_name='Dist Plaza'
        )
        self.retailer = User.objects.create_user(
            username='agr_ret', email='agr_ret@test.com', password='Password@123',
            role=Role.RETAILER, parent=self.dist, mobile_number='+919600000004',
            business_name='Ambika Mobile', city='Savadatti', state='Karnataka', pincode='591126'
        )

        self.admin_client = APIClient()
        self.admin_client.force_authenticate(user=self.admin)
        self.ops_client = APIClient()
        self.ops_client.force_authenticate(user=self.staff_ops)
        self.viewer_client = APIClient()
        self.viewer_client.force_authenticate(user=self.staff_viewer)
        self.dist_client = APIClient()
        self.dist_client.force_authenticate(user=self.dist)
        self.ret_client = APIClient()
        self.ret_client.force_authenticate(user=self.retailer)

    def test_auto_agreement_pdf_generated_on_enrollment_and_consent_signature(self):
        DeviceKey.objects.create(
            key_string='AND-AGR-0001', device_type='ANDROID', status=KeyStatus.AVAILABLE, current_owner=self.retailer
        )
        sig_b64 = 'data:image/png;base64,' + base64.b64encode(TINY_PNG).decode('utf-8')
        with patch('devices.services.partner_mdm_service.PartnerMDMService.enroll_device', return_value={
            'success': True, 'provider_device_id': 'PM-AGR-1', 'provider_status': 'ENROLLED', 'qr_code_url': '', 'qr_codes': {},
        }):
            resp = self.ret_client.post('/api/customers/enroll/', {
                'full_name': 'Xyzzz Kumar',
                'mobile_number': '+919546484678',
                'imei': '864546484986584',
                'os_type': 'ANDROID',
                'lock_provider': 'PARTNER_MDM',
                'consent_accepted': True,
                'customer_signature': sig_b64,
            }, format='json')
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        cust_id = resp.data['customer']['id']
        self.assertIn('agreement', resp.data)
        agr_num = resp.data['agreement']['agreement_number']
        self.assertTrue(agr_num.startswith('PLP-AGR-'))
        self.assertTrue(resp.data['agreement']['consent_accepted'])

        # Permanently stored in CustomerAgreement & surfaced in Customer documents without EMI contract
        agr = CustomerAgreement.objects.get(customer_id=cust_id)
        self.assertTrue(bool(agr.agreement_pdf))

        cust_detail = self.admin_client.get(f'/api/customers/{cust_id}/')
        self.assertEqual(cust_detail.status_code, status.HTTP_200_OK)
        self.assertEqual(cust_detail.data['documents']['agreement_number'], agr_num)
        self.assertIsNotNone(cust_detail.data['documents']['agreement_pdf_url'])

        # Admin can view JSON and download valid PDF directly
        pdf_resp = self.admin_client.get(f'/api/customers/{cust_id}/agreement-pdf/')
        self.assertEqual(pdf_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(pdf_resp['Content-Type'], 'application/pdf')
        self.assertTrue(pdf_resp.content.startswith(b'%PDF'))

        # Post-enrollment digital signature re-sign works cleanly
        sign_resp = self.ret_client.post(f'/api/customers/{cust_id}/sign-agreement/', {
            'consent_accepted': True,
            'customer_signature': sig_b64,
        }, format='json')
        self.assertEqual(sign_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(sign_resp.data['agreement_number'], agr_num)

    def test_admin_only_edit_customer_details_after_enrollment_and_device_enrollment_status(self):
        cust = User.objects.create_user(
            username='cust_edit', email='cust_edit@test.com', password='Password@123',
            role=Role.CUSTOMER, parent=self.retailer, mobile_number='+919700000011',
            first_name='OldName', last_name='Patel', alternate_mobile_number='+919700000012'
        )
        dev = Device.objects.create(
            imei='867000000000111',
            os_type=OSType.ANDROID,
            lock_provider=LockProvider.PARTNER_MDM,
            customer=cust,
            retailer=self.retailer,
            status=DeviceLockStatus.ACTIVE,
            is_activated=True,
            provider_status='ENROLLED',
        )

        # Device API exposes enrollment_status and supports ?enrollment_status=ENROLLED filter
        dev_resp = self.admin_client.get('/api/devices/?enrollment_status=ENROLLED')
        self.assertEqual(dev_resp.status_code, status.HTTP_200_OK)
        rows = dev_resp.data['results'] if isinstance(dev_resp.data, dict) else dev_resp.data
        matched = next((d for d in rows if d['id'] == dev.id), None)
        self.assertIsNotNone(matched)
        self.assertEqual(matched['enrollment_status'], 'ENROLLED')
        self.assertEqual(matched['enrollment_status_display'], 'Enrolled')

        # Retailer (400 after activation), Distributor (403), and Staff Viewer (403) CANNOT edit after enrollment
        for cli in (self.ret_client, self.dist_client, self.viewer_client):
            forged = cli.patch(f'/api/customers/{cust.id}/', {'first_name': 'Hack'}, format='json')
            self.assertIn(forged.status_code, (status.HTTP_400_BAD_REQUEST, status.HTTP_403_FORBIDDEN))
            forged2 = cli.patch(f'/api/customers/{cust.id}/admin-edit/', {'full_name': 'Hack'}, format='json')
            self.assertEqual(forged2.status_code, status.HTTP_403_FORBIDDEN)

        # Super Admin edits Name, Mobile, Alternate Mobile, and Photo cleanly + records AuditLog diff
        photo_file = SimpleUploadedFile('new_face.png', TINY_PNG, content_type='image/png')
        edit_resp = self.admin_client.patch(f'/api/customers/{cust.id}/admin-edit/', {
            'full_name': 'Updated Name',
            'mobile_number': '+919700000099',
            'alternate_mobile_number': '+919700000088',
            'customer_photo': photo_file,
        }, format='multipart')
        self.assertEqual(edit_resp.status_code, status.HTTP_200_OK, edit_resp.data)
        self.assertEqual(edit_resp.data['customer']['first_name'], 'Updated')
        self.assertEqual(edit_resp.data['customer']['last_name'], 'Name')
        self.assertEqual(edit_resp.data['customer']['mobile_number'], '+919700000099')
        self.assertEqual(edit_resp.data['customer']['alternate_mobile_number'], '+919700000088')
        self.assertIsNotNone(edit_resp.data['customer']['customer_photo'])
        self.assertTrue(AuditLog.objects.filter(action='ADMIN_EDITED_CUSTOMER_DETAILS', details__customer_id=cust.id).exists())

        # Staff Operations can also edit
        ops_resp = self.ops_client.patch(f'/api/customers/{cust.id}/', {'alternate_mobile_number': '+919700000077'}, format='json')
        self.assertEqual(ops_resp.status_code, status.HTTP_200_OK)

    def test_multiple_customers_can_share_same_mobile_number_option_a(self):
        from accounts.views import _find_user_by_identifier
        shared_mobile = '+919600000004'  # Also happens to match self.retailer.mobile_number

        DeviceKey.objects.create(
            key_string='AND-DUP-0001', device_type='ANDROID', status=KeyStatus.AVAILABLE, current_owner=self.retailer
        )
        DeviceKey.objects.create(
            key_string='AND-DUP-0002', device_type='ANDROID', status=KeyStatus.AVAILABLE, current_owner=self.retailer
        )

        with patch('devices.services.partner_mdm_service.PartnerMDMService.enroll_device', return_value={
            'success': True, 'provider_device_id': 'PM-DUP-1', 'provider_status': 'ENROLLED', 'qr_code_url': '', 'qr_codes': {},
        }):
            r1 = self.ret_client.post('/api/customers/enroll/', {
                'full_name': 'First Shared Customer',
                'mobile_number': shared_mobile,
                'imei': '864546484980001',
                'os_type': 'ANDROID',
                'lock_provider': 'PARTNER_MDM',
            }, format='json')
            r2 = self.ret_client.post('/api/customers/enroll/', {
                'full_name': 'Second Shared Customer',
                'mobile_number': shared_mobile,
                'imei': '864546484980002',
                'os_type': 'ANDROID',
                'lock_provider': 'PARTNER_MDM',
            }, format='json')

        self.assertEqual(r1.status_code, status.HTTP_201_CREATED, r1.data)
        self.assertEqual(r2.status_code, status.HTTP_201_CREATED, r2.data)
        c1_id = r1.data['customer']['id']
        c2_id = r2.data['customer']['id']
        self.assertNotEqual(c1_id, c2_id)
        self.assertNotEqual(c1_id, self.retailer.id)
        self.assertNotEqual(c2_id, self.retailer.id)

        # POST /api/customers/ also creates another Customer with the same mobile_number
        c3_resp = self.ret_client.post('/api/customers/', {
            'full_name': 'Third Direct Customer',
            'mobile_number': shared_mobile,
        }, format='json')
        self.assertEqual(c3_resp.status_code, status.HTTP_201_CREATED, c3_resp.data)
        self.assertNotIn(c3_resp.data['id'], (c1_id, c2_id, self.retailer.id))

        # Admin edit can also set an existing customer's mobile_number to a shared number
        edit_resp = self.admin_client.patch(f"/api/customers/{c3_resp.data['id']}/admin-edit/", {
            'mobile_number': '+919555555555',
        }, format='json')
        self.assertEqual(edit_resp.status_code, status.HTTP_200_OK, edit_resp.data)
        edit_back = self.admin_client.patch(f"/api/customers/{c3_resp.data['id']}/admin-edit/", {
            'mobile_number': shared_mobile,
        }, format='json')
        self.assertEqual(edit_back.status_code, status.HTTP_200_OK, edit_back.data)

        # Partners/Retailers/Staff still enforce uniqueness against other non-CUSTOMER accounts
        dup_ret = self.admin_client.post('/api/retailers/', {
            'full_name': 'Dup Retailer',
            'email': 'dupret@test.com',
            'mobile_number': shared_mobile,
            'business_name': 'Dup Store',
            'state': 'Karnataka',
            'city': 'Hubli',
            'pincode': '580020',
            'address': 'MG Road',
            'password': 'Password@123',
            'confirm_password': 'Password@123',
        }, format='json')
        self.assertEqual(dup_ret.status_code, status.HTTP_400_BAD_REQUEST)

        # Identifier lookup prioritizes the Retailer over Customer records sharing the mobile number
        resolved = _find_user_by_identifier(shared_mobile)
        self.assertEqual(resolved.id, self.retailer.id)
