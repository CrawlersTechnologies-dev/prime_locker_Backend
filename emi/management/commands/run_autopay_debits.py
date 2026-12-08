"""
Management command to trigger Cashfree AutoPay recurring debits for due/overdue
EMI installments on contracts with an ACTIVE UPI AutoPay / eNACH mandate.
Usage: python manage.py run_autopay_debits
"""
from django.core.management.base import BaseCommand
from django.utils import timezone

from emi.models import (
    CustomerEMIContract,
    EMIDebitTransaction,
    EMIDebitTransactionStatus,
    EMIInstallment,
    InstallmentStatus,
)
from emi.services.cashfree_service import CashfreeService


class Command(BaseCommand):
    help = "Triggers Cashfree AutoPay subscription debits for due/overdue installments with ACTIVE mandates."

    def handle(self, *args, **options):
        today = timezone.localdate()
        self.stdout.write(f"Running Cashfree AutoPay debits for {today}...")

        due_installments = (
            EMIInstallment.objects.filter(
                contract__mandate_status='ACTIVE',
                due_date__lte=today,
                status__in=[InstallmentStatus.UPCOMING, InstallmentStatus.DUE, InstallmentStatus.OVERDUE],
            )
            .exclude(contract__mandate_id__isnull=True)
            .exclude(contract__mandate_id='')
            .select_related('contract')
            .order_by('due_date', 'installment_number')
        )

        initiated_count = 0
        skipped_count = 0
        failed_count = 0

        for inst in due_installments:
            already_attempted_today = EMIDebitTransaction.objects.filter(
                installment=inst,
                initiated_at__date=today,
                status__in=[
                    EMIDebitTransactionStatus.INITIATED,
                    EMIDebitTransactionStatus.PROCESSING,
                    EMIDebitTransactionStatus.PENDING,
                    EMIDebitTransactionStatus.SUCCESS,
                ],
            ).exists()
            if already_attempted_today:
                skipped_count += 1
                continue

            res = CashfreeService.raise_mandate_debit(
                contract=inst.contract,
                installment=inst,
                remarks=f"Scheduled AutoPay EMI #{inst.installment_number} ({today})",
            )
            if res.get('success'):
                initiated_count += 1
            else:
                failed_count += 1
                self.stderr.write(
                    f"AutoPay debit failed for contract={inst.contract_id} inst={inst.id}: {res.get('error')}"
                )

        self.stdout.write(
            self.style.SUCCESS(
                f"AutoPay run complete: initiated={initiated_count}, skipped={skipped_count}, failed={failed_count}."
            )
        )
