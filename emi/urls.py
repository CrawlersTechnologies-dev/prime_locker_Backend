from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import (
    EMIPlanTemplateViewSet,
    CustomerEMIContractViewSet,
    EMIInstallmentViewSet,
    OverdueEMIsViewSet,
    CashfreeWebhookView,
    CashfreeMandateCheckoutView,
    PaymentViewSet,
    RetailerWalletViewSet,
    PayoutRequestViewSet,
    RevenueDashboardViewSet
)
from .cashfree_management_views import (
    CashfreeAdminDashboardView,
    CashfreeMandateManagementView,
    CashfreeDebitManagementView,
    CashfreeSettlementManagementView,
    CashfreeEMIDueManagementView,
    CashfreePaymentTimelineView,
    CashfreeReportsExportView,
)

router = DefaultRouter()
router.register(r'emi-plans', EMIPlanTemplateViewSet, basename='emi-plans')
router.register(r'emi-contracts', CustomerEMIContractViewSet, basename='emi-contracts')
router.register(r'emi-installments', EMIInstallmentViewSet, basename='emi-installments')
router.register(r'emi-overdue', OverdueEMIsViewSet, basename='emi-overdue')
router.register(r'payments', PaymentViewSet, basename='payments')
router.register(r'wallet', RetailerWalletViewSet, basename='wallet')
router.register(r'payouts', PayoutRequestViewSet, basename='payouts')
router.register(r'revenue', RevenueDashboardViewSet, basename='revenue')

urlpatterns = [
    path('', include(router.urls)),
    path('emi/webhook/cashfree/', CashfreeWebhookView.as_view(), name='cashfree-webhook'),
    path('emi/mandate/checkout/<str:mandate_id>/', CashfreeMandateCheckoutView.as_view(), name='cashfree-mandate-checkout'),
    path('emi/cashfree/dashboard/', CashfreeAdminDashboardView.as_view(), name='cashfree-admin-dashboard'),
    path('emi/cashfree/mandates/', CashfreeMandateManagementView.as_view(), name='cashfree-mandate-list'),
    path('emi/cashfree/mandates/<int:pk>/', CashfreeMandateManagementView.as_view(), name='cashfree-mandate-detail'),
    path('emi/cashfree/mandates/<int:pk>/sync/', CashfreeMandateManagementView.as_view(), name='cashfree-mandate-sync'),
    path('emi/cashfree/debits/', CashfreeDebitManagementView.as_view(), name='cashfree-debit-list'),
    path('emi/cashfree/debits/initiate/', CashfreeDebitManagementView.as_view(), {'action_name': 'initiate'}, name='cashfree-debit-initiate'),
    path('emi/cashfree/debits/<int:pk>/reconcile/', CashfreeDebitManagementView.as_view(), {'action_name': 'reconcile'}, name='cashfree-debit-reconcile'),
    path('emi/cashfree/settlements/', CashfreeSettlementManagementView.as_view(), name='cashfree-settlement-list'),
    path('emi/cashfree/settlements/<int:pk>/', CashfreeSettlementManagementView.as_view(), name='cashfree-settlement-detail'),
    path('emi/cashfree/settlements/<int:pk>/reconcile/', CashfreeSettlementManagementView.as_view(), name='cashfree-settlement-reconcile'),
    path('emi/cashfree/dues/', CashfreeEMIDueManagementView.as_view(), name='cashfree-emi-dues'),
    path('emi/cashfree/contracts/<int:pk>/timeline/', CashfreePaymentTimelineView.as_view(), name='cashfree-payment-timeline'),
    path('emi/cashfree/reports/', CashfreeReportsExportView.as_view(), name='cashfree-reports-export'),
]
