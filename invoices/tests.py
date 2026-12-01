from decimal import Decimal
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import PlatformSettings, Role, User
from invoices.models import Invoice, InvoiceCreditNote, InvoicePaymentStatus, InvoiceStatus


class InvoiceManagementSystemTests(TestCase):
    def setUp(self):
        ps = PlatformSettings.get_settings()
        ps.company_name = 'PRIME LOCKER PRO'
        ps.gstin = '29AAAAA0000A1Z5'
        ps.company_address = '100 MG Road, Bengaluru, Karnataka'
        ps.save()

        self.admin = User.objects.create_superuser(
            username='inv_admin', email='inv_admin@test.com', password='Password@123'
        )
        self.super_dist = User.objects.create_user(
            username='inv_sd', email='inv_sd@test.com', password='Password@123',
            role=Role.SUPER_DISTRIBUTOR, mobile_number='+919800000101',
            business_name='Mega Super Dist', state='Maharashtra', gst_number='27BBBBB1111B1Z2'
        )
        self.dist = User.objects.create_user(
            username='inv_dist', email='inv_dist@test.com', password='Password@123',
            role=Role.DISTRIBUTOR, parent=self.super_dist, mobile_number='+919800000102',
            business_name='KA Distributor', state='Karnataka', gst_number='29CCCCC2222C1Z3'
        )
        self.retailer = User.objects.create_user(
            username='inv_ret', email='inv_ret@test.com', password='Password@123',
            role=Role.RETAILER, parent=self.dist, mobile_number='+919800000103',
            business_name='Surya Mobiles', state='Karnataka', gst_number='29DDDDD3333D1Z4'
        )

        self.admin_client = APIClient()
        self.admin_client.force_authenticate(user=self.admin)
        self.ret_client = APIClient()
        self.ret_client.force_authenticate(user=self.retailer)

    def test_with_gst_intra_inter_state_sequential_number_and_immutability(self):
        # Non-admin retailer cannot create invoices (403)
        denied = self.ret_client.post('/api/finance/invoices/', {'recipient': self.retailer.id}, format='json')
        self.assertEqual(denied.status_code, status.HTTP_403_FORBIDDEN)

        # 1. Intra-state (Karnataka -> Karnataka) WITH GST (CGST 9% + SGST 9% = 18%)
        draft_resp = self.admin_client.post('/api/finance/invoices/', {
            'recipient': self.retailer.id,
            'is_gst_applicable': True,
            'supplier_state': 'Karnataka',
            'items': [
                {'product_category': 'DLC_KEYS', 'description': 'Google DLC Locker Keys', 'quantity': 10, 'rate': '100.00', 'discount': '0.00', 'gst_rate': '18.00'},
                {'product_category': 'ANDROID_KEYS', 'description': 'Android Locker Keys', 'quantity': 5, 'rate': '200.00', 'discount': '0.00', 'gst_rate': '18.00'},
            ],
        }, format='json')
        self.assertEqual(draft_resp.status_code, status.HTTP_201_CREATED, draft_resp.data)
        inv1_id = draft_resp.data['id']
        num1 = draft_resp.data['invoice_number']
        self.assertTrue(num1.startswith('PLP/'))
        self.assertTrue(num1.endswith('/0001'))
        self.assertEqual(draft_resp.data['gst_type'], 'INTRA_STATE')
        self.assertEqual(Decimal(draft_resp.data['cgst_total']), Decimal('180.00'))
        self.assertEqual(Decimal(draft_resp.data['sgst_total']), Decimal('180.00'))
        self.assertEqual(Decimal(draft_resp.data['igst_total']), Decimal('0.00'))
        self.assertEqual(Decimal(draft_resp.data['grand_total']), Decimal('2360.00'))
        self.assertIn('Two Thousand Three Hundred Sixty', draft_resp.data['amount_in_words'])

        # Edit Draft allowed before confirm
        edit_draft = self.admin_client.patch(f'/api/finance/invoices/{inv1_id}/', {
            'notes': 'Draft updated before finalizing',
            'items': [
                {'product_category': 'DLC_KEYS', 'description': 'Google DLC Locker Keys', 'quantity': 10, 'rate': '100.00', 'discount': '100.00', 'gst_rate': '18.00'},
            ],
        }, format='json')
        self.assertEqual(edit_draft.status_code, status.HTTP_200_OK)
        self.assertEqual(Decimal(edit_draft.data['taxable_amount']), Decimal('900.00'))
        self.assertEqual(Decimal(edit_draft.data['grand_total']), Decimal('1062.00'))

        # Confirm -> generates & saves permanent PDF
        conf_resp = self.admin_client.post(f'/api/finance/invoices/{inv1_id}/confirm/')
        self.assertEqual(conf_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(conf_resp.data['invoice']['status'], InvoiceStatus.CONFIRMED)

        inv1 = Invoice.objects.get(id=inv1_id)
        self.assertTrue(bool(inv1.pdf_file))

        # Editing finalized invoice is blocked (400)
        edit_final = self.admin_client.patch(f'/api/finance/invoices/{inv1_id}/', {'notes': 'illegal edit'}, format='json')
        self.assertEqual(edit_final.status_code, status.HTTP_400_BAD_REQUEST)

        # Retailer can view & download their own PDF & print HTML
        pdf_resp = self.ret_client.get(f'/api/finance/invoices/{inv1_id}/pdf/')
        self.assertEqual(pdf_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(pdf_resp.content.startswith(b'%PDF'))

        print_resp = self.ret_client.get(f'/api/finance/invoices/{inv1_id}/print/')
        self.assertEqual(print_resp.status_code, status.HTTP_200_OK)
        self.assertIn(num1, print_resp.content.decode('utf-8'))

        # 2. Inter-state (Karnataka -> Maharashtra) WITH GST (IGST 18%) -> sequential /0002
        inter_resp = self.admin_client.post('/api/finance/invoices/', {
            'recipient': self.super_dist.id,
            'is_gst_applicable': True,
            'supplier_state': 'Karnataka',
            'confirm': True,
            'items': [
                {'product_category': 'IOS_KEYS', 'description': 'iOS Locker Keys', 'quantity': 2, 'rate': '500.00', 'gst_rate': '18.00'},
            ],
        }, format='json')
        self.assertEqual(inter_resp.status_code, status.HTTP_201_CREATED)
        self.assertTrue(inter_resp.data['invoice_number'].endswith('/0002'))
        self.assertEqual(inter_resp.data['gst_type'], 'INTER_STATE')
        self.assertEqual(Decimal(inter_resp.data['igst_total']), Decimal('180.00'))
        self.assertEqual(Decimal(inter_resp.data['grand_total']), Decimal('1180.00'))

    def test_without_gst_invoice_payment_whatsapp_cancel_credit_note_and_dashboard(self):
        # Create & confirm WITHOUT GST invoice -> sequential invoice, 0 GST
        non_gst = self.admin_client.post('/api/finance/invoices/', {
            'recipient': self.dist.id,
            'is_gst_applicable': False,
            'confirm': True,
            'items': [
                {'product_category': 'ANDROID_KEYS', 'description': 'Android Keys Pack', 'quantity': 5, 'rate': '300.00', 'discount': '100.00', 'gst_rate': '18.00'},
            ],
        }, format='json')
        self.assertEqual(non_gst.status_code, status.HTTP_201_CREATED, non_gst.data)
        inv_id = non_gst.data['id']
        self.assertFalse(non_gst.data['is_gst_applicable'])
        self.assertEqual(non_gst.data['invoice_type'], 'NON_GST')
        self.assertEqual(non_gst.data['gst_type'], 'NONE')
        self.assertEqual(Decimal(non_gst.data['total_tax']), Decimal('0.00'))
        self.assertEqual(Decimal(non_gst.data['grand_total']), Decimal('1400.00'))

        # Non-GST PDF renders cleanly
        pdf_resp = self.admin_client.get(f'/api/finance/invoices/{inv_id}/pdf/')
        self.assertEqual(pdf_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(pdf_resp.content.startswith(b'%PDF'))

        # Partial payment -> PARTIALLY_PAID, then remaining -> PAID
        p1 = self.admin_client.post(f'/api/finance/invoices/{inv_id}/record-payment/', {
            'amount': '500.00', 'payment_mode': 'UPI', 'transaction_ref': 'UTR-INV-1'
        }, format='json')
        self.assertEqual(p1.status_code, status.HTTP_200_OK)
        self.assertEqual(p1.data['invoice']['payment_status'], InvoicePaymentStatus.PARTIALLY_PAID)

        p2 = self.admin_client.post(f'/api/finance/invoices/{inv_id}/record-payment/', {
            'amount': '900.00', 'payment_mode': 'NEFT', 'transaction_ref': 'UTR-INV-2'
        }, format='json')
        self.assertEqual(p2.status_code, status.HTTP_200_OK)
        self.assertEqual(p2.data['invoice']['payment_status'], InvoicePaymentStatus.PAID)

        # WhatsApp Share
        wa = self.admin_client.post(f'/api/finance/invoices/{inv_id}/share-whatsapp/', {}, format='json')
        self.assertEqual(wa.status_code, status.HTTP_200_OK)
        self.assertIn('wa.me', wa.data['whatsapp_url'])

        # Dashboard summarizes sales cleanly
        dash = self.admin_client.get('/api/finance/invoices/dashboard/')
        self.assertEqual(dash.status_code, status.HTTP_200_OK)
        self.assertEqual(dash.data['total_invoice_amount'], 1400.0)
        self.assertEqual(dash.data['total_paid_amount'], 1400.0)
        self.assertEqual(dash.data['total_outstanding'], 0.0)
        self.assertEqual(len(dash.data['distributor_wise_sales']), 1)

        # Cancel confirmed invoice -> issues Credit Note + preserves audit log
        cancel_resp = self.admin_client.post(f'/api/finance/invoices/{inv_id}/cancel/', {
            'reason': 'Order modified by distributor'
        }, format='json')
        self.assertEqual(cancel_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(cancel_resp.data['invoice']['status'], InvoiceStatus.CANCELLED)
        self.assertIsNotNone(cancel_resp.data['credit_note'])
        self.assertTrue(cancel_resp.data['credit_note']['credit_note_number'].startswith('PLP/CN/'))
        self.assertTrue(InvoiceCreditNote.objects.filter(invoice_id=inv_id).exists())
