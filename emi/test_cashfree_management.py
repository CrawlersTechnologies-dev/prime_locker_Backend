from datetime import timedelta
from decimal import Decimal
import io

from django.test import TestCase, override_settings
from django.utils import timezone
from openpyxl import load_workbook
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Role, User
from devices.models import Device, DeviceLockStatus, LockProvider, OSType
from emi.models import (
    CashfreeSettlement,
    CashfreeWebhookEvent,
    CustomerEMIContract,
    EMIDebitTransaction,
    EMIDebitTransactionStatus,
    EMIInstallment,
    EMIPlanTemplate,
    InstallmentStatus,
    SettlementStatus,
)


class CashfreeCompleteManagementTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='cf_admin', email='cf_admin@test.com', password='Password@123'
        )
        self.dist = User.objects.create_user(
            username='cf_dist', email='cf_dist@test.com', password='Password@123',
            role=Role.DISTRIBUTOR, mobile_number='+919400000101', business_name='CF Dist'
        )
        self.retailer = User.objects.create_user(
            username='cf_ret', email='cf_ret@test.com', password='Password@123',
            role=Role.RETAILER, parent=self.dist, mobile_number='+919400000102', business_name='CF Store'
        )
        self.customer = User.objects.create_user(
            username='cf_cust', email='cf_cust@test.com', password='Password@123',
            role=Role.CUSTOMER, parent=self.retailer, mobile_number='+919400000103', first_name='Kiran'
        )
        self.device = Device.objects.create(
            imei='867770000000111',
            os_type=OSType.ANDROID,
            lock_provider=LockProvider.PARTNER_MDM,
            customer=self.customer,
            retailer=self.retailer,
            status=DeviceLockStatus.LOCKED,
            is_activated=True,
        )
        self.plan = EMIPlanTemplate.objects.create(name='CF 4M', tenure_months=4, created_by=self.admin)
        today = timezone.localdate()
        self.contract = CustomerEMIContract.objects.create(
            customer=self.customer,
            retailer=self.retailer,
            plan_template=self.plan,
            loan_account_number='LN-CF-001',
            device_name='Oppo F25',
            device_imei=self.device.imei,
            lock_device=self.device,
            product_price=Decimal('10000.00'),
            total_amount=Decimal('10000.00'),
            down_payment=Decimal('2000.00'),
            financed_amount=Decimal('8000.00'),
            tenure_months=4,
            monthly_emi_amount=Decimal('2000.00'),
            first_emi_date=today - timedelta(days=10),
            mandate_id='CF_MND_001',
            mandate_umrn='UMRN0001',
            mandate_status='ACTIVE',
            mandate_upi_id='kiran@upi',
            max_mandate_amount=Decimal('4000.00'),
            mandate_created_at=timezone.now(),
            mandate_approved_at=timezone.now(),
        )
        self.inst_overdue = EMIInstallment.objects.create(
            contract=self.contract,
            installment_number=1,
            due_date=today - timedelta(days=10),
            amount=Decimal('2000.00'),
            status=InstallmentStatus.OVERDUE,
        )
        self.inst_today = EMIInstallment.objects.create(
            contract=self.contract,
            installment_number=2,
            due_date=today,
            amount=Decimal('2000.00'),
            status=InstallmentStatus.DUE,
        )

        self.admin_client = APIClient()
        self.admin_client.force_authenticate(user=self.admin)
        self.ret_client = APIClient()
        self.ret_client.force_authenticate(user=self.retailer)
        self.anon_client = APIClient()

    def test_cashfree_dashboard_mandates_dues_and_timeline(self):
        dash = self.admin_client.get('/api/emi/cashfree/dashboard/')
        self.assertEqual(dash.status_code, status.HTTP_200_OK)
        kpis = dash.data['kpis']
        self.assertEqual(kpis['total_registered_customers'], 1)
        self.assertEqual(kpis['total_upi_mandates_created'], 1)
        self.assertEqual(kpis['active_upi_mandates'], 1)
        self.assertEqual(kpis['today_scheduled_emi_debits']['count'], 1)

        m_list = self.admin_client.get('/api/emi/cashfree/mandates/?status=ACTIVE')
        self.assertEqual(m_list.status_code, status.HTTP_200_OK)
        self.assertEqual(m_list.data['count'], 1)

        dues = self.admin_client.get('/api/emi/cashfree/dues/')
        self.assertEqual(dues.status_code, status.HTTP_200_OK)
        self.assertEqual(dues.data['category_summary']['due_today']['count'], 1)
        self.assertEqual(dues.data['category_summary']['overdue_8_15']['count'], 1)

        # Timeline returns created contract + mandate approval
        tl = self.ret_client.get(f'/api/emi/cashfree/contracts/{self.contract.id}/timeline/')
        self.assertEqual(tl.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(len(tl.data['timeline']), 3)

    @override_settings(CASHFREE_SIMULATION=True, CASHFREE_CONFIG={'APP_ID': '', 'SECRET_KEY': ''})
    def test_debit_initiate_reconcile_settlement_and_auto_unlock_sync(self):
        init_resp = self.admin_client.post('/api/emi/cashfree/debits/initiate/', {
            'contract_id': self.contract.id,
            'installment_id': self.inst_overdue.id,
        }, format='json')
        self.assertEqual(init_resp.status_code, status.HTTP_201_CREATED)
        debit_id = init_resp.data['debit']['id']

        # Reconcile debit as SUCCESS -> marks installment paid, auto-unlocks device, updates last_unlock_method
        rec_resp = self.admin_client.post(f'/api/emi/cashfree/debits/{debit_id}/reconcile/', {
            'status': 'SUCCESS',
            'cf_payment_id': 'PAY_CF_9991',
            'bank_utr': 'UTR9991',
        }, format='json')
        self.assertEqual(rec_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(rec_resp.data['debit']['status'], EMIDebitTransactionStatus.SUCCESS)

        self.inst_overdue.refresh_from_db()
        self.assertEqual(self.inst_overdue.status, InstallmentStatus.PAID)

        self.device.refresh_from_db()
        self.assertEqual(self.device.status, DeviceLockStatus.ACTIVE)
        self.assertEqual(self.device.last_unlock_method, 'EMI Auto-Unlock')
        self.assertEqual(self.device.last_unlock_status, 'SUCCESS')

        # Create Cashfree settlement batch & reconcile
        stl_resp = self.admin_client.post('/api/emi/cashfree/settlements/', {
            'settlement_id': 'STL_CF_001',
            'settlement_amount': '1960.00',
            'gross_collection': '2000.00',
            'applicable_fees': '34.00',
            'gst_on_fees': '6.00',
            'net_settlement_amount': '1960.00',
            'settlement_date': str(timezone.localdate()),
            'settlement_utr': 'SETUTR001',
            'status': SettlementStatus.SETTLED,
            'related_payment_ids': ['PAY_CF_9991'],
        }, format='json')
        self.assertEqual(stl_resp.status_code, status.HTTP_201_CREATED)
        stl_id = stl_resp.data['settlement']['id']

        stl_rec = self.admin_client.post(f'/api/emi/cashfree/settlements/{stl_id}/reconcile/', {}, format='json')
        self.assertEqual(stl_rec.status_code, status.HTTP_200_OK)
        self.assertEqual(stl_rec.data['settlement']['reconciliation_status'], 'RECONCILED')

    def _post_signed_webhook(self, payload):
        import base64
        import hashlib
        import hmac
        import json as _json
        from emi.services.cashfree_service import CashfreeService

        raw_body = _json.dumps(payload).encode('utf-8')
        ts = str(int(timezone.now().timestamp()))
        secret = CashfreeService.get_config().get('SECRET_KEY') or ''
        headers = {}
        if secret:
            sig = base64.b64encode(
                hmac.new(secret.encode('utf-8'), ts.encode('utf-8') + raw_body, hashlib.sha256).digest()
            ).decode('utf-8')
            headers['HTTP_X_WEBHOOK_TIMESTAMP'] = ts
            headers['HTTP_X_WEBHOOK_SIGNATURE'] = sig
        return self.anon_client.post('/api/emi/webhook/cashfree/', data=raw_body, content_type='application/json', **headers)

    def test_cashfree_webhook_idempotency_failure_and_settlement(self):
        # 1. Duplicate webhook with identical payload/idempotency key is deduplicated safely
        payload = {
            'type': 'PAYMENT_FAILED_WEBHOOK',
            'data': {
                'order': {'order_id': 'CF_FAIL_ORDER_1', 'order_tags': {'installment_id': str(self.inst_today.id), 'contract_id': str(self.contract.id)}},
                'payment': {'cf_payment_id': 'PAY_FAIL_1', 'payment_message': 'Insufficient Balance'},
            },
        }
        w1 = self._post_signed_webhook(payload)
        self.assertEqual(w1.status_code, status.HTTP_200_OK)
        self.assertEqual(EMIDebitTransaction.objects.filter(cf_payment_id='PAY_FAIL_1', status=EMIDebitTransactionStatus.FAILED).count(), 1)

        w2 = self._post_signed_webhook(payload)
        self.assertEqual(w2.status_code, status.HTTP_200_OK)
        self.assertEqual(w2.data.get('status'), 'duplicate_ignored')

        # 2. Settlement webhook creates CashfreeSettlement record
        stl_wh = self._post_signed_webhook({
            'type': 'SETTLEMENT_SUCCESS',
            'data': {
                'settlement': {
                    'settlement_id': 'STL_WH_002',
                    'settlement_amount': 1950,
                    'net_settlement_amount': 1950,
                    'settlement_utr': 'WHUTR002',
                }
            },
        })
        self.assertEqual(stl_wh.status_code, status.HTTP_200_OK)
        self.assertTrue(CashfreeSettlement.objects.filter(settlement_id='STL_WH_002').exists())
        self.assertGreaterEqual(CashfreeWebhookEvent.objects.count(), 2)

    def test_all_9_cashfree_reports_excel_and_pdf_exports(self):
        report_types = [
            'upi_mandates',
            'daily_collection',
            'monthly_collection',
            'auto_debit_success',
            'auto_debit_failed',
            'emi_overdue',
            'settlement',
            'reconciliation',
            'retailer_wise_emi',
        ]
        for rtype in report_types:
            xlsx_resp = self.admin_client.get(f'/api/emi/cashfree/reports/?report_type={rtype}&export_format=xlsx')
            self.assertEqual(xlsx_resp.status_code, status.HTTP_200_OK)
            wb = load_workbook(io.BytesIO(xlsx_resp.content))
            self.assertGreaterEqual(len(wb.sheetnames), 1)

            pdf_resp = self.admin_client.get(f'/api/emi/cashfree/reports/?report_type={rtype}&export_format=pdf')
            self.assertEqual(pdf_resp.status_code, status.HTTP_200_OK)
            self.assertTrue(pdf_resp.content.startswith(b'%PDF'))
