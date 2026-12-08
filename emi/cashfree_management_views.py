import uuid
from datetime import datetime
from decimal import Decimal

from django.db import models, transaction
from django.db.models import Q, Sum, Count
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import User, Role as UserRole, is_company_user, AuditLog
from devices.models import Device, DeviceCommand
from reports.utils import (
    generate_csv_response,
    generate_excel_response,
    generate_pdf_response,
)
from .models import (
    CustomerEMIContract,
    EMIInstallment,
    EMIDebitTransaction,
    CashfreeSettlement,
    InstallmentStatus,
    EMIContractStatus,
    EMIDebitTransactionStatus,
    SettlementStatus,
)
from .serializers import (
    EMIDebitTransactionSerializer,
    CashfreeSettlementSerializer,
    CustomerMandateDetailSerializer,
)
from .services.cashfree_service import CashfreeService


def _scope_contracts_for_user(user, request=None):
    """Returns CustomerEMIContract queryset scoped cleanly by hierarchy + query params."""
    qs = CustomerEMIContract.objects.select_related('customer', 'retailer', 'retailer__parent', 'lock_device')
    if is_company_user(user):
        pass
    elif user.role == UserRole.SUPER_DISTRIBUTOR:
        qs = qs.filter(Q(retailer__parent=user) | Q(retailer__parent__parent=user))
    elif user.role == UserRole.DISTRIBUTOR:
        qs = qs.filter(retailer__parent=user)
    elif user.role == UserRole.RETAILER:
        qs = qs.filter(retailer=user)
    elif user.role == UserRole.CUSTOMER:
        qs = qs.filter(customer=user)
    else:
        return qs.none()

    if request is not None:
        retailer_id = request.query_params.get('retailer_id')
        distributor_id = request.query_params.get('distributor_id')
        if retailer_id:
            qs = qs.filter(retailer_id=retailer_id)
        if distributor_id:
            qs = qs.filter(Q(retailer__parent_id=distributor_id) | Q(retailer__parent__parent_id=distributor_id))
    return qs


def _parse_date(val):
    if not val:
        return None
    try:
        return datetime.strptime(str(val).strip()[:10], '%Y-%m-%d').date()
    except ValueError:
        return None


class CashfreeAdminDashboardView(APIView):
    """
    GET /api/emi/cashfree/dashboard/
    Complete Cashfree Payment Management Admin KPIs (all 13 metrics).
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        if not (is_company_user(user) or user.role in [UserRole.SUPER_DISTRIBUTOR, UserRole.DISTRIBUTOR, UserRole.RETAILER]):
            return Response({"error": "Access denied."}, status=status.HTTP_403_FORBIDDEN)

        today = timezone.localdate()
        contracts = _scope_contracts_for_user(user, request)
        date_from = _parse_date(request.query_params.get('date_from'))
        date_to = _parse_date(request.query_params.get('date_to'))

        contract_ids = list(contracts.values_list('id', flat=True))
        installments = EMIInstallment.objects.filter(contract_id__in=contract_ids)
        debits = EMIDebitTransaction.objects.filter(contract_id__in=contract_ids)

        if date_from:
            contracts = contracts.filter(created_at__date__gte=date_from)
            installments = installments.filter(due_date__gte=date_from)
            debits = debits.filter(initiated_at__date__gte=date_from)
        if date_to:
            contracts = contracts.filter(created_at__date__lte=date_to)
            installments = installments.filter(due_date__lte=date_to)
            debits = debits.filter(initiated_at__date__lte=date_to)

        total_registered_customers = contracts.values('customer_id').distinct().count()
        mandate_qs = contracts.exclude(Q(mandate_id__isnull=True) | Q(mandate_id=''))
        total_upi_mandates_created = mandate_qs.count()
        active_upi_mandates = mandate_qs.filter(mandate_status__in=['ACTIVE', 'COMPLETED']).count()
        pending_upi_mandates = mandate_qs.filter(mandate_status__in=['CREATED', 'PENDING', 'IN_PROGRESS', 'INITIATED']).count()
        failed_or_cancelled_mandates = mandate_qs.filter(
            mandate_status__in=['FAILED', 'CANCELLED', 'REJECTED', 'REVOKED', 'EXPIRED']
        ).count()

        scheduled_agg = installments.aggregate(
            total_scheduled=Sum('amount'),
            total_collected=Sum('paid_amount'),
        )
        total_emi_to_collect = scheduled_agg['total_scheduled'] or Decimal('0.00')
        total_emi_collected = scheduled_agg['total_collected'] or Decimal('0.00')
        pending_emi_agg = installments.exclude(status=InstallmentStatus.PAID).aggregate(
            amt=Sum('amount'),
            paid=Sum('paid_amount'),
        )
        pending_emi_amount = (pending_emi_agg['amt'] or Decimal('0.00')) - (pending_emi_agg['paid'] or Decimal('0.00'))

        today_sched_qs = installments.filter(due_date=today)
        today_scheduled_count = today_sched_qs.count()
        today_scheduled_amount = today_sched_qs.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')

        today_success_qs = debits.filter(
            status=EMIDebitTransactionStatus.SUCCESS,
        ).filter(Q(confirmed_at__date=today) | Q(confirmed_at__isnull=True, initiated_at__date=today))
        today_failed_qs = debits.filter(
            status=EMIDebitTransactionStatus.FAILED,
            initiated_at__date=today,
        )

        # Settlements are gateway-level; scope strictly for admin, or filter related debits for hierarchy
        settlements_qs = CashfreeSettlement.objects.all()
        if not is_company_user(user):
            settlements_qs = settlements_qs.filter(related_debits__contract_id__in=contract_ids).distinct()
        if date_from:
            settlements_qs = settlements_qs.filter(settlement_date__gte=date_from)
        if date_to:
            settlements_qs = settlements_qs.filter(settlement_date__lte=date_to)

        settled_total = settlements_qs.filter(status=SettlementStatus.SETTLED).aggregate(
            total=Sum('net_settlement_amount')
        )['total'] or Decimal('0.00')

        settled_debit_ids = settlements_qs.filter(status=SettlementStatus.SETTLED).values_list('related_debits__id', flat=True)
        pending_from_batches = settlements_qs.filter(status__in=[SettlementStatus.PENDING, SettlementStatus.PROCESSED]).aggregate(
            total=Sum('net_settlement_amount')
        )['total'] or Decimal('0.00')
        unbatched_success = debits.filter(status=EMIDebitTransactionStatus.SUCCESS).exclude(
            id__in=[did for did in settled_debit_ids if did]
        ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')

        return Response({
            "date": str(today),
            "kpis": {
                "total_registered_customers": total_registered_customers,
                "total_upi_mandates_created": total_upi_mandates_created,
                "active_upi_mandates": active_upi_mandates,
                "pending_upi_mandates": pending_upi_mandates,
                "failed_or_cancelled_mandates": failed_or_cancelled_mandates,
                "total_emi_amount_to_be_collected": float(total_emi_to_collect),
                "total_emi_collected": float(total_emi_collected),
                "pending_emi_amount": float(max(Decimal('0.00'), pending_emi_amount)),
                "today_scheduled_emi_debits": {
                    "count": today_scheduled_count,
                    "amount": float(today_scheduled_amount),
                },
                "today_successful_debits": {
                    "count": today_success_qs.count(),
                    "amount": float(today_success_qs.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')),
                },
                "today_failed_debits": {
                    "count": today_failed_qs.count(),
                    "amount": float(today_failed_qs.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')),
                },
                "total_settled_amount": float(settled_total),
                "pending_settlement_amount": float(pending_from_batches + unbatched_success),
            },
        })


class CashfreeMandateManagementView(APIView):
    """
    GET /api/emi/cashfree/mandates/
    GET /api/emi/cashfree/mandates/<pk>/
    POST /api/emi/cashfree/mandates/<pk>/sync/
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk=None):
        qs = _scope_contracts_for_user(request.user, request).exclude(Q(mandate_id__isnull=True) | Q(mandate_id=''))
        if pk is not None:
            contract = get_object_or_404(_scope_contracts_for_user(request.user, request), pk=pk)
            return Response(CustomerMandateDetailSerializer(contract).data)

        status_filter = request.query_params.get('status') or request.query_params.get('mandate_status')
        if status_filter and status_filter.upper() != 'ALL':
            qs = qs.filter(mandate_status=status_filter.upper())

        date_from = _parse_date(request.query_params.get('date_from'))
        date_to = _parse_date(request.query_params.get('date_to'))
        if date_from:
            qs = qs.filter(created_at__date__gte=date_from)
        if date_to:
            qs = qs.filter(created_at__date__lte=date_to)

        search = (request.query_params.get('search') or '').strip()
        if search:
            qs = qs.filter(
                Q(mandate_id__icontains=search)
                | Q(mandate_umrn__icontains=search)
                | Q(loan_account_number__icontains=search)
                | Q(customer__first_name__icontains=search)
                | Q(customer__mobile_number__icontains=search)
                | Q(device_imei__icontains=search)
            )

        serializer = CustomerMandateDetailSerializer(qs.order_by('-updated_at', '-id'), many=True)
        return Response({
            "count": len(serializer.data),
            "results": serializer.data,
        })

    def post(self, request, pk=None):
        """Sync mandate status with Cashfree or update from verified payload."""
        if pk is None:
            return Response({"error": "Contract ID is required."}, status=status.HTTP_400_BAD_REQUEST)
        contract = get_object_or_404(_scope_contracts_for_user(request.user), pk=pk)
        if not contract.mandate_id:
            return Response({"error": "No Cashfree mandate registered for this contract."}, status=status.HTTP_400_BAD_REQUEST)

        override_status = request.data.get('mandate_status')
        if override_status and is_company_user(request.user):
            new_status = CashfreeService.normalize_customer_mandate_status(override_status)
            contract.mandate_status = new_status
            if new_status == 'ACTIVE' and not contract.mandate_approved_at:
                contract.mandate_approved_at = timezone.now()
            if new_status in ['CANCELLED', 'REVOKED']:
                contract.mandate_cancelled_at = contract.mandate_cancelled_at or timezone.now()
                contract.mandate_cancellation_reason = request.data.get('reason', contract.mandate_cancellation_reason)
            contract.save()
            return Response({
                "message": f"Mandate synced to {new_status}.",
                "mandate": CustomerMandateDetailSerializer(contract).data,
            })

        try:
            cf_data = CashfreeService.get_mandate_status(contract.mandate_id)
            raw_status = cf_data.get('subscription_status') or cf_data.get('status') or contract.mandate_status
            contract.mandate_status = CashfreeService.normalize_customer_mandate_status(raw_status)
            if cf_data.get('umrn'):
                contract.mandate_umrn = cf_data['umrn']
            contract.save()
            return Response({
                "message": "Mandate synced from Cashfree.",
                "mandate": CustomerMandateDetailSerializer(contract).data,
                "gateway": cf_data,
            })
        except Exception as exc:
            return Response({"error": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)


class CashfreeDebitManagementView(APIView):
    """
    GET /api/emi/cashfree/debits/
    POST /api/emi/cashfree/debits/initiate/
    POST /api/emi/cashfree/debits/<pk>/reconcile/
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk=None):
        contracts = _scope_contracts_for_user(request.user, request)
        qs = EMIDebitTransaction.objects.filter(contract__in=contracts).select_related(
            'contract', 'contract__customer', 'contract__retailer', 'installment'
        ).prefetch_related('settlements')

        if pk is not None:
            debit = get_object_or_404(qs, pk=pk)
            return Response(EMIDebitTransactionSerializer(debit).data)

        status_filter = request.query_params.get('status') or request.query_params.get('payment_status')
        if status_filter and status_filter.upper() != 'ALL':
            qs = qs.filter(status=status_filter.upper())

        contract_id = request.query_params.get('contract_id')
        if contract_id:
            qs = qs.filter(contract_id=contract_id)

        date_from = _parse_date(request.query_params.get('date_from'))
        date_to = _parse_date(request.query_params.get('date_to'))
        if date_from:
            qs = qs.filter(initiated_at__date__gte=date_from)
        if date_to:
            qs = qs.filter(initiated_at__date__lte=date_to)

        search = (request.query_params.get('search') or '').strip()
        if search:
            qs = qs.filter(
                Q(transaction_ref__icontains=search)
                | Q(cf_order_id__icontains=search)
                | Q(cf_payment_id__icontains=search)
                | Q(bank_utr__icontains=search)
                | Q(contract__customer__first_name__icontains=search)
                | Q(contract__customer__mobile_number__icontains=search)
            )

        data = EMIDebitTransactionSerializer(qs, many=True).data
        return Response({
            "count": len(data),
            "results": data,
        })

    def post(self, request, pk=None, action_name=None):
        if not (is_company_user(request.user) or request.user.role == UserRole.RETAILER):
            return Response({"error": "Only Admin or authorized Retailer can trigger debit operations."}, status=status.HTTP_403_FORBIDDEN)

        if pk is None or action_name == 'initiate':
            contract_id = request.data.get('contract_id')
            installment_id = request.data.get('installment_id')
            if not contract_id or not installment_id:
                return Response({"error": "contract_id and installment_id are required."}, status=status.HTTP_400_BAD_REQUEST)

            contract = get_object_or_404(_scope_contracts_for_user(request.user), pk=contract_id)
            installment = get_object_or_404(EMIInstallment, pk=installment_id, contract=contract)
            if installment.status == InstallmentStatus.PAID:
                return Response({"error": "Installment is already paid."}, status=status.HTTP_400_BAD_REQUEST)

            res = CashfreeService.raise_mandate_debit(
                contract=contract,
                installment=installment,
                amount=request.data.get('amount'),
                remarks=request.data.get('remarks'),
                schedule_date=request.data.get('schedule_date'),
                user=request.user,
            )
            if not res.get('success'):
                err_code = res.get('status_code') or 400
                http_status = status.HTTP_502_BAD_GATEWAY if err_code >= 500 else status.HTTP_400_BAD_REQUEST
                payload_out = {"error": res.get('error', 'Failed to initiate EMI auto-debit.')}
                if res.get('details') is not None:
                    payload_out["details"] = res['details']
                if res.get('debit') is not None:
                    payload_out["debit"] = EMIDebitTransactionSerializer(res['debit']).data
                return Response(payload_out, status=http_status)

            debit = res['debit']
            return Response({
                "message": res.get('message') or "EMI auto-debit initiated.",
                "debit": EMIDebitTransactionSerializer(debit).data,
                "cf_payment_id": res.get('cf_payment_id') or debit.cf_payment_id,
                "payment_status": res.get('payment_status') or debit.status,
                "simulation": bool(res.get('simulation')),
            }, status=status.HTTP_201_CREATED)

        # Reconcile an existing debit (Admin only)
        if not is_company_user(request.user):
            return Response({"error": "Only Admin/Operations can reconcile debit transactions."}, status=status.HTTP_403_FORBIDDEN)

        debit = get_object_or_404(EMIDebitTransaction, pk=pk)
        new_status = str(request.data.get('status') or '').upper()
        if new_status == EMIDebitTransactionStatus.SUCCESS:
            payment_id = request.data.get('cf_payment_id') or debit.cf_payment_id or f"CF_PAY_{debit.id}"
            bank_utr = request.data.get('bank_utr') or debit.bank_utr or f"UTR{uuid.uuid4().hex[:10].upper()}"
            debit.bank_utr = bank_utr
            debit.cf_payment_id = payment_id
            debit.save(update_fields=['bank_utr', 'cf_payment_id'])
            if debit.installment:
                CashfreeService.mark_installment_paid(
                    installment=debit.installment,
                    amount=debit.amount,
                    payment_id=payment_id,
                    notes=f"Reconciled via Cashfree Debit {debit.transaction_ref} (UTR: {bank_utr})",
                    user=request.user,
                )
            else:
                debit.status = EMIDebitTransactionStatus.SUCCESS
                debit.confirmed_at = timezone.now()
                debit.save(update_fields=['status', 'confirmed_at'])
        elif new_status == EMIDebitTransactionStatus.FAILED:
            reason = request.data.get('failure_reason') or 'Debit bounced / rejected by bank'
            CashfreeService.mark_debit_failed(
                contract=debit.contract,
                installment=debit.installment,
                order_id=debit.cf_order_id,
                payment_id=debit.cf_payment_id,
                failure_reason=reason,
                raw_payload=request.data,
            )
        else:
            return Response({"error": "status must be SUCCESS or FAILED."}, status=status.HTTP_400_BAD_REQUEST)

        debit.refresh_from_db()
        return Response({
            "message": f"Debit reconciled as {debit.status}.",
            "debit": EMIDebitTransactionSerializer(debit).data,
        })


class CashfreeSettlementManagementView(APIView):
    """
    GET/POST /api/emi/cashfree/settlements/
    GET /api/emi/cashfree/settlements/<pk>/
    POST /api/emi/cashfree/settlements/<pk>/reconcile/
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk=None):
        if not (is_company_user(request.user) or request.user.role in [UserRole.SUPER_DISTRIBUTOR, UserRole.DISTRIBUTOR, UserRole.RETAILER]):
            return Response({"error": "Access denied."}, status=status.HTTP_403_FORBIDDEN)

        qs = CashfreeSettlement.objects.prefetch_related('related_debits').select_related('reconciled_by')
        if not is_company_user(request.user):
            contracts = _scope_contracts_for_user(request.user, request)
            qs = qs.filter(related_debits__contract__in=contracts).distinct()

        if pk is not None:
            settlement = get_object_or_404(qs, pk=pk)
            return Response(CashfreeSettlementSerializer(settlement).data)

        status_filter = request.query_params.get('status')
        if status_filter and status_filter.upper() != 'ALL':
            qs = qs.filter(status=status_filter.upper())

        recon_filter = request.query_params.get('reconciliation_status')
        if recon_filter and recon_filter.upper() != 'ALL':
            qs = qs.filter(reconciliation_status=recon_filter.upper())

        date_from = _parse_date(request.query_params.get('date_from'))
        date_to = _parse_date(request.query_params.get('date_to'))
        if date_from:
            qs = qs.filter(settlement_date__gte=date_from)
        if date_to:
            qs = qs.filter(settlement_date__lte=date_to)

        search = (request.query_params.get('search') or '').strip()
        if search:
            qs = qs.filter(Q(settlement_id__icontains=search) | Q(settlement_utr__icontains=search))

        serializer = CashfreeSettlementSerializer(qs, many=True)
        return Response({
            "count": len(serializer.data),
            "results": serializer.data,
        })

    def post(self, request, pk=None):
        if not is_company_user(request.user):
            return Response({"error": "Only Admin/Operations can manage settlements."}, status=status.HTTP_403_FORBIDDEN)

        if pk is not None:
            # Reconcile settlement against linked EMIDebitTransactions
            settlement = get_object_or_404(CashfreeSettlement, pk=pk)
            linked_total = settlement.related_debits.filter(
                status=EMIDebitTransactionStatus.SUCCESS
            ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
            expected_net = linked_total - settlement.refund_amount - settlement.applicable_fees - settlement.gst_on_fees
            variance = abs(settlement.net_settlement_amount - expected_net)

            requested_status = str(request.data.get('reconciliation_status') or '').upper()
            if requested_status in ['RECONCILED', 'MISMATCH', 'MANUAL_RESOLVED']:
                settlement.reconciliation_status = requested_status
            else:
                settlement.reconciliation_status = 'RECONCILED' if (linked_total > 0 and variance <= Decimal('1.00')) else 'MISMATCH'

            settlement.reconciled_by = request.user
            settlement.reconciled_at = timezone.now()
            if 'notes' in request.data:
                settlement.notes = request.data.get('notes', '')
            settlement.save()

            return Response({
                "message": f"Settlement reconciliation updated to {settlement.reconciliation_status}.",
                "expected_net_from_debits": float(expected_net),
                "variance": float(variance),
                "settlement": CashfreeSettlementSerializer(settlement).data,
            })

        s_id = request.data.get('settlement_id')
        s_amt = request.data.get('settlement_amount')
        if not s_id or s_amt is None:
            return Response({"error": "settlement_id and settlement_amount are required."}, status=status.HTTP_400_BAD_REQUEST)
        settlement = CashfreeService.record_settlement_event(
            settlement_id=s_id,
            settlement_amount=s_amt,
            settlement_date=_parse_date(request.data.get('settlement_date')),
            settlement_utr=request.data.get('settlement_utr'),
            status=request.data.get('status', 'SETTLED'),
            gross_collection=request.data.get('gross_collection'),
            refund_amount=request.data.get('refund_amount', 0),
            applicable_fees=request.data.get('applicable_fees', 0),
            gst_on_fees=request.data.get('gst_on_fees', 0),
            net_settlement_amount=request.data.get('net_settlement_amount'),
            settlement_bank_masked=request.data.get('settlement_bank_masked', ''),
            payment_ids=request.data.get('related_payment_ids') or [],
            notes=request.data.get('notes', ''),
        )
        return Response({
            "message": "Settlement recorded successfully.",
            "settlement": CashfreeSettlementSerializer(settlement).data,
        }, status=status.HTTP_201_CREATED)


class CashfreeEMIDueManagementView(APIView):
    """
    GET /api/emi/cashfree/dues/
    EMI Due & Overdue Management across all 6 overdue categories.
    """
    permission_classes = [permissions.IsAuthenticated]

    CATEGORIES = (
        'due_today',
        'overdue_1_7',
        'overdue_8_15',
        'overdue_16_30',
        'overdue_30_plus',
        'mandate_failed',
    )

    def get(self, request):
        today = timezone.localdate()
        contracts = _scope_contracts_for_user(request.user, request)
        installments = EMIInstallment.objects.filter(
            contract__in=contracts
        ).select_related(
            'contract',
            'contract__customer',
            'contract__retailer',
            'contract__retailer__parent',
            'contract__lock_device',
        )

        payment_status = request.query_params.get('payment_status')
        if payment_status and payment_status.upper() != 'ALL':
            installments = installments.filter(status=payment_status.upper())
        else:
            installments = installments.exclude(status=InstallmentStatus.PAID)

        date_from = _parse_date(request.query_params.get('date_from'))
        date_to = _parse_date(request.query_params.get('date_to'))
        if date_from:
            installments = installments.filter(due_date__gte=date_from)
        if date_to:
            installments = installments.filter(due_date__lte=date_to)

        category_summary = {
            cat: {"count": 0, "amount": 0.0} for cat in self.CATEGORIES
        }

        requested_cat = (request.query_params.get('overdue_category') or '').strip().lower()
        search = (request.query_params.get('search') or '').strip().lower()

        items = []
        for inst in installments.order_by('due_date', 'id'):
            c = inst.contract
            days_over = max(0, (today - inst.due_date).days)
            mandate_failed = (c.mandate_status or '').upper() in ['FAILED', 'CANCELLED', 'REJECTED', 'REVOKED', 'EXPIRED']

            matched_cats = []
            if inst.due_date == today:
                matched_cats.append('due_today')
            elif 1 <= days_over <= 7:
                matched_cats.append('overdue_1_7')
            elif 8 <= days_over <= 15:
                matched_cats.append('overdue_8_15')
            elif 16 <= days_over <= 30:
                matched_cats.append('overdue_16_30')
            elif days_over > 30:
                matched_cats.append('overdue_30_plus')
            if mandate_failed:
                matched_cats.append('mandate_failed')

            outstanding = float(max(Decimal('0.00'), (inst.amount or Decimal('0.00')) - (inst.paid_amount or Decimal('0.00'))))
            for cat in matched_cats:
                category_summary[cat]['count'] += 1
                category_summary[cat]['amount'] += outstanding

            if requested_cat and requested_cat not in matched_cats:
                continue

            cust = c.customer
            cust_name = (cust.get_full_name() or cust.username) if cust else ''
            cust_mobile = (cust.mobile_number or '') if cust else ''
            ret = c.retailer
            ret_name = (ret.business_name or ret.get_full_name() or ret.username) if ret else ''
            if search and search not in cust_name.lower() and search not in cust_mobile.lower() and search not in (c.device_imei or '').lower():
                continue

            dev = c.target_lock_device
            items.append({
                "installment_id": inst.id,
                "contract_id": c.id,
                "loan_account_number": c.loan_account_number,
                "installment_number": inst.installment_number,
                "customer_id": c.customer_id,
                "customer_name": cust_name,
                "customer_mobile": cust_mobile,
                "retailer_id": c.retailer_id,
                "retailer_name": ret_name,
                "device_imei": c.device_imei,
                "device_status": dev.status if dev else c.status,
                "due_date": str(inst.due_date),
                "amount": float(inst.amount),
                "paid_amount": float(inst.paid_amount),
                "outstanding_amount": outstanding,
                "days_overdue": days_over,
                "payment_status": inst.status,
                "mandate_id": c.mandate_id,
                "mandate_status": c.mandate_status,
                "categories": matched_cats,
            })

        return Response({
            "as_of": str(today),
            "category_summary": category_summary,
            "count": len(items),
            "results": items,
        })


class CashfreePaymentTimelineView(APIView):
    """
    GET /api/emi/cashfree/contracts/<pk>/timeline/
    Customer Payment & Auto-Debit Timeline synchronized across Customer, Retailer, Admin.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk):
        contract = get_object_or_404(_scope_contracts_for_user(request.user), pk=pk)
        events = []

        events.append({
            "timestamp": contract.created_at.isoformat(),
            "event_type": "EMI_CONTRACT_CREATED",
            "title": "EMI Schedule Created",
            "description": f"Loan {contract.loan_account_number or contract.id} for ₹{contract.financed_amount} ({contract.tenure_months} EMIs).",
            "status": contract.status,
        })

        if contract.mandate_created_at:
            events.append({
                "timestamp": contract.mandate_created_at.isoformat(),
                "event_type": "MANDATE_CREATED",
                "title": "UPI Mandate Created",
                "description": f"Mandate ID {contract.mandate_id} initiated.",
                "status": contract.mandate_status,
            })
        if contract.mandate_approved_at:
            events.append({
                "timestamp": contract.mandate_approved_at.isoformat(),
                "event_type": "MANDATE_APPROVED",
                "title": "UPI Mandate Approved",
                "description": f"UPI Mandate authorized ({contract.mandate_upi_id or contract.mandate_id}).",
                "status": "ACTIVE",
            })
        if contract.mandate_cancelled_at:
            events.append({
                "timestamp": contract.mandate_cancelled_at.isoformat(),
                "event_type": "MANDATE_CANCELLED",
                "title": "UPI Mandate Cancelled / Revoked",
                "description": contract.mandate_cancellation_reason or "Customer cancelled mandate.",
                "status": contract.mandate_status,
            })

        for d in contract.debit_transactions.all():
            ts = (d.confirmed_at or d.initiated_at).isoformat()
            events.append({
                "timestamp": ts,
                "event_type": f"DEBIT_{d.status}",
                "title": f"EMI #{d.installment_number} Debit {d.status}",
                "description": d.failure_reason or f"Ref {d.transaction_ref} | Payment ID {d.cf_payment_id or '-'} | UTR {d.bank_utr or '-'}",
                "amount": float(d.amount),
                "status": d.status,
            })

        for inst in contract.installments.filter(status=InstallmentStatus.PAID, collection_date__isnull=False):
            events.append({
                "timestamp": inst.collection_date.isoformat(),
                "event_type": "INSTALLMENT_PAID",
                "title": f"Installment #{inst.installment_number} Paid ({inst.payment_mode})",
                "description": f"Collected ₹{inst.paid_amount} (Ref: {inst.transaction_ref or 'N/A'})",
                "amount": float(inst.paid_amount),
                "status": "PAID",
            })

        dev = contract.target_lock_device
        if dev:
            for cmd in DeviceCommand.objects.filter(device=dev).order_by('-created_at')[:15]:
                events.append({
                    "timestamp": (cmd.executed_at or cmd.created_at).isoformat(),
                    "event_type": f"DEVICE_{cmd.command_type}",
                    "title": f"Device {cmd.command_type} ({cmd.status})",
                    "description": (cmd.parameters or {}).get('reason', ''),
                    "status": cmd.status,
                })

        events.sort(key=lambda e: e['timestamp'], reverse=True)
        return Response({
            "contract_id": contract.id,
            "loan_account_number": contract.loan_account_number,
            "customer_name": contract.customer.get_full_name() or contract.customer.username,
            "retailer_name": contract.retailer.business_name or contract.retailer.get_full_name(),
            "mandate_status": contract.mandate_status,
            "device_status": dev.status if dev else None,
            "timeline": events,
        })


class CashfreeReportsExportView(APIView):
    """
    GET /api/emi/cashfree/reports/?report_type=<type>&export_format=json|xlsx|pdf|csv
    Supports all 9 Cashfree EMI & Reconciliation Reports.
    """
    permission_classes = [permissions.IsAuthenticated]

    SUPPORTED_REPORTS = {
        'upi_mandates': 'Customer-wise UPI Mandate Report',
        'daily_collection': 'Daily EMI Collection Report',
        'monthly_collection': 'Monthly EMI Collection Summary',
        'auto_debit_success': 'Auto-Debit Success Report',
        'auto_debit_failed': 'Failed Debit & Bounce Report',
        'emi_overdue': 'Overdue / Defaulter Customer Report',
        'settlement': 'Cashfree Settlement Report',
        'reconciliation': 'Cashfree Settlement Reconciliation Report',
        'retailer_wise_emi': 'Retailer-wise Customer EMI Performance Report',
    }

    def get(self, request):
        user = request.user
        if not (is_company_user(user) or user.role in [UserRole.SUPER_DISTRIBUTOR, UserRole.DISTRIBUTOR, UserRole.RETAILER]):
            return Response({"error": "Access denied."}, status=status.HTTP_403_FORBIDDEN)

        report_type = (request.query_params.get('report_type') or 'upi_mandates').strip().lower()
        if report_type not in self.SUPPORTED_REPORTS:
            return Response({
                "error": f"Invalid report_type. Choose from: {', '.join(self.SUPPORTED_REPORTS.keys())}"
            }, status=status.HTTP_400_BAD_REQUEST)

        export_format = (request.query_params.get('export_format') or request.query_params.get('format') or 'json').strip().lower()
        date_from = _parse_date(request.query_params.get('date_from'))
        date_to = _parse_date(request.query_params.get('date_to'))

        contracts = _scope_contracts_for_user(user, request)
        headers, rows = self._build_report_data(report_type, contracts, date_from, date_to, request)
        title = self.SUPPORTED_REPORTS[report_type]

        if export_format in ['xlsx', 'excel']:
            return generate_excel_response(
                filename=f"{report_type}_{timezone.localdate()}",
                headers=headers,
                rows=rows,
                sheet_title=title[:31],
            )
        if export_format == 'pdf':
            return generate_pdf_response(
                filename=f"{report_type}_{timezone.localdate()}",
                title=title,
                headers=headers,
                rows=rows,
            )
        if export_format == 'csv':
            return generate_csv_response(
                filename=f"{report_type}_{timezone.localdate()}",
                headers=headers,
                rows=rows,
            )

        return Response({
            "report_type": report_type,
            "title": title,
            "supported_reports": self.SUPPORTED_REPORTS,
            "headers": headers,
            "count": len(rows),
            "rows": [dict(zip(headers, r)) for r in rows],
        })

    def _build_report_data(self, report_type, contracts, date_from, date_to, request):
        if report_type == 'upi_mandates':
            qs = contracts.exclude(Q(mandate_id__isnull=True) | Q(mandate_id=''))
            if date_from:
                qs = qs.filter(created_at__date__gte=date_from)
            if date_to:
                qs = qs.filter(created_at__date__lte=date_to)
            headers = ['Contract ID', 'Loan No', 'Customer Name', 'Mobile', 'Retailer', 'Mandate ID', 'UMRN', 'UPI ID', 'Status', 'Max Amount', 'Start Date']
            rows = [
                [
                    c.id,
                    c.loan_account_number or '',
                    c.customer.get_full_name() or c.customer.username,
                    c.customer.mobile_number,
                    c.retailer.business_name or c.retailer.username,
                    c.mandate_id or '',
                    c.mandate_umrn or '',
                    c.mandate_upi_id or '',
                    c.mandate_status,
                    float(c.max_mandate_amount or c.monthly_emi_amount),
                    str(c.mandate_start_date or c.first_emi_date),
                ]
                for c in qs
            ]
            return headers, rows

        if report_type in ['daily_collection', 'monthly_collection']:
            paid_qs = EMIInstallment.objects.filter(contract__in=contracts, status=InstallmentStatus.PAID).select_related('contract', 'contract__customer', 'contract__retailer')
            if date_from:
                paid_qs = paid_qs.filter(collection_date__date__gte=date_from)
            if date_to:
                paid_qs = paid_qs.filter(collection_date__date__lte=date_to)
            if report_type == 'daily_collection':
                headers = ['Installment ID', 'Collection Date', 'Customer', 'Retailer', 'EMI #', 'Paid Amount', 'Mode', 'Txn Ref']
                rows = [
                    [
                        i.id,
                        str(i.collection_date.date() if i.collection_date else i.due_date),
                        i.contract.customer.get_full_name() or i.contract.customer.username,
                        i.contract.retailer.business_name or i.contract.retailer.username,
                        i.installment_number,
                        float(i.paid_amount),
                        i.payment_mode or '',
                        i.transaction_ref or '',
                    ]
                    for i in paid_qs.order_by('-collection_date')
                ]
                return headers, rows

            # Monthly summary grouped by YYYY-MM
            from django.db.models.functions import TruncMonth
            monthly = (
                paid_qs.annotate(month=TruncMonth('collection_date'))
                .values('month')
                .annotate(count=Count('id'), total_collected=Sum('paid_amount'), admin_fee=Sum('admin_commission'), retailer_net=Sum('retailer_share'))
                .order_by('-month')
            )
            headers = ['Month', 'Installments Paid', 'Total Collected', 'Admin Fee', 'Retailer Share']
            rows = [
                [
                    m['month'].strftime('%Y-%m') if m['month'] else 'Unscheduled',
                    m['count'],
                    float(m['total_collected'] or 0),
                    float(m['admin_fee'] or 0),
                    float(m['retailer_net'] or 0),
                ]
                for m in monthly
            ]
            return headers, rows

        if report_type in ['auto_debit_success', 'auto_debit_failed']:
            target_status = EMIDebitTransactionStatus.SUCCESS if report_type == 'auto_debit_success' else EMIDebitTransactionStatus.FAILED
            qs = EMIDebitTransaction.objects.filter(contract__in=contracts, status=target_status).select_related('contract', 'contract__customer', 'contract__retailer')
            if date_from:
                qs = qs.filter(initiated_at__date__gte=date_from)
            if date_to:
                qs = qs.filter(initiated_at__date__lte=date_to)
            headers = ['Txn Ref', 'CF Order ID', 'CF Payment ID', 'Customer', 'Mobile', 'EMI #', 'Amount', 'Status', 'Bank UTR', 'Reason', 'Initiated At']
            rows = [
                [
                    d.transaction_ref,
                    d.cf_order_id or '',
                    d.cf_payment_id or '',
                    d.contract.customer.get_full_name() or d.contract.customer.username,
                    d.contract.customer.mobile_number,
                    d.installment_number,
                    float(d.amount),
                    d.status,
                    d.bank_utr or '',
                    d.failure_reason or '',
                    d.initiated_at.strftime('%Y-%m-%d %H:%M'),
                ]
                for d in qs
            ]
            return headers, rows

        if report_type == 'emi_overdue':
            today = timezone.localdate()
            qs = EMIInstallment.objects.filter(
                contract__in=contracts,
                due_date__lt=today,
            ).exclude(status=InstallmentStatus.PAID).select_related('contract', 'contract__customer', 'contract__retailer')
            headers = ['Contract ID', 'Customer', 'Mobile', 'Retailer', 'IMEI', 'EMI #', 'Due Date', 'Days Overdue', 'Outstanding Amount', 'Mandate Status']
            rows = [
                [
                    i.contract_id,
                    i.contract.customer.get_full_name() or i.contract.customer.username,
                    i.contract.customer.mobile_number,
                    i.contract.retailer.business_name or i.contract.retailer.username,
                    i.contract.device_imei,
                    i.installment_number,
                    str(i.due_date),
                    max(0, (today - i.due_date).days),
                    float((i.amount or Decimal('0.00')) - (i.paid_amount or Decimal('0.00'))),
                    i.contract.mandate_status,
                ]
                for i in qs.order_by('due_date')
            ]
            return headers, rows

        if report_type in ['settlement', 'reconciliation']:
            qs = CashfreeSettlement.objects.all()
            if not is_company_user(request.user):
                qs = qs.filter(related_debits__contract__in=contracts).distinct()
            if date_from:
                qs = qs.filter(settlement_date__gte=date_from)
            if date_to:
                qs = qs.filter(settlement_date__lte=date_to)
            headers = ['Settlement ID', 'Date', 'UTR', 'Gross Collection', 'Refunds', 'Fees + GST', 'Net Settled', 'Status', 'Reconciliation Status', 'Bank']
            rows = [
                [
                    s.settlement_id,
                    str(s.settlement_date),
                    s.settlement_utr or '',
                    float(s.gross_collection),
                    float(s.refund_amount),
                    float((s.applicable_fees or Decimal('0.00')) + (s.gst_on_fees or Decimal('0.00'))),
                    float(s.net_settlement_amount),
                    s.status,
                    s.reconciliation_status,
                    s.settlement_bank_masked or '',
                ]
                for s in qs
            ]
            return headers, rows

        # retailer_wise_emi
        ret_ids = list(contracts.values_list('retailer_id', flat=True).distinct())
        retailers = User.objects.filter(id__in=ret_ids)
        headers = ['Retailer ID', 'Business Name', 'Mobile', 'Total Contracts', 'Active Mandates', 'Total Financed', 'Total Collected', 'Overdue Installments']
        today = timezone.localdate()
        rows = []
        for r in retailers:
            r_contracts = contracts.filter(retailer=r)
            r_insts = EMIInstallment.objects.filter(contract__in=r_contracts)
            rows.append([
                r.id,
                r.business_name or r.get_full_name() or r.username,
                r.mobile_number,
                r_contracts.count(),
                r_contracts.filter(mandate_status__in=['ACTIVE', 'COMPLETED']).count(),
                float(r_contracts.aggregate(total=Sum('financed_amount'))['total'] or 0),
                float(r_insts.filter(status=InstallmentStatus.PAID).aggregate(total=Sum('paid_amount'))['total'] or 0),
                r_insts.filter(due_date__lt=today).exclude(status=InstallmentStatus.PAID).count(),
            ])
        return headers, rows
