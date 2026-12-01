from django.urls import path, include
from rest_framework.routers import DefaultRouter
from rest_framework_simplejwt.views import TokenRefreshView
from .views import (
    CustomTokenObtainPairView,
    DeviceActivateAuthView,
    SuperDistributorViewSet,
    DistributorViewSet,
    SubDistributorViewSet,
    RetailerViewSet,
    CustomerViewSet,
    PasswordResetRequestView,
    PasswordResetVerifyOTPView,
    PasswordResetConfirmView,
    MPINSetupView,
    MPINLoginView,
    MPINForgotView,
    MPINVerifyOTPView,
    MPINResetView,
    LoginOTPSendView,
    LoginOTPVerifyView,
    DashboardView,
    AuditLogViewSet,
    CurrentUserView,
    LogoutView,
    ChangePasswordView,
    NotificationViewSet,
    StaffViewSet,
    PlatformSettingsView,
    SupportContactsView,
    RetailerTermsAndConditionsView,
    WhatsAppCampaignView,
    BannerViewSet,
    RetailerBankDetailsView,
    RetailerBankVerifyView,
    RetailerUPIMandateRegisterView,
    RetailerUPIMandateStatusView,
    UserRoleTransferView,
    UserParentReassignView,
    UserPasswordResetView,
    SuperDistributorDashboardView,
    UserKeyUsageReportView,
    KeyUsageReportView,
    SupportedLanguagesView,
    LanguageThemeView,
)

router = DefaultRouter()
router.register(r'super-distributors', SuperDistributorViewSet, basename='super-distributor')
router.register(r'distributors', DistributorViewSet, basename='distributor')
router.register(r'sub-distributors', SubDistributorViewSet, basename='sub-distributor')
router.register(r'retailers', RetailerViewSet, basename='retailer')
router.register(r'customers', CustomerViewSet, basename='customer')
router.register(r'audit-logs', AuditLogViewSet, basename='audit-logs')
router.register(r'notifications', NotificationViewSet, basename='notifications')
router.register(r'staff', StaffViewSet, basename='staff')
router.register(r'banners', BannerViewSet, basename='banners')

urlpatterns = [
    path('auth/login/', CustomTokenObtainPairView.as_view(), name='token_obtain_pair'),
    path('auth/device-activate/', DeviceActivateAuthView.as_view(), name='device_activate_auth'),
    path('auth/refresh/', TokenRefreshView.as_view(), name='token_refresh'),
    path('auth/me/', CurrentUserView.as_view(), name='current_user'),
    path('auth/logout/', LogoutView.as_view(), name='auth_logout'),
    path('auth/change-password/', ChangePasswordView.as_view(), name='auth_change_password'),
    path('auth/password-reset-request/', PasswordResetRequestView.as_view(), name='password_reset_request'),
    path('auth/password-reset-verify-otp/', PasswordResetVerifyOTPView.as_view(), name='password_reset_verify_otp'),
    path('auth/password-reset-confirm/', PasswordResetConfirmView.as_view(), name='password_reset_confirm'),
    path('auth/mpin/setup/', MPINSetupView.as_view(), name='mpin_setup'),
    path('auth/mpin/login/', MPINLoginView.as_view(), name='mpin_login'),
    path('auth/mpin/forgot/', MPINForgotView.as_view(), name='mpin_forgot'),
    path('auth/mpin/verify-otp/', MPINVerifyOTPView.as_view(), name='mpin_verify_otp'),
    path('auth/mpin/reset/', MPINResetView.as_view(), name='mpin_reset'),
    path('auth/login-otp/send/', LoginOTPSendView.as_view(), name='login_otp_send'),
    path('auth/login-otp/verify/', LoginOTPVerifyView.as_view(), name='login_otp_verify'),
    path('auth/otp/send/', LoginOTPSendView.as_view(), name='otp_send_alias'),
    path('auth/otp/login/', LoginOTPVerifyView.as_view(), name='otp_login_alias'),
    path('auth/languages/', SupportedLanguagesView.as_view(), name='auth_supported_languages'),
    path('auth/language/', LanguageThemeView.as_view(), name='auth_language_theme'),
    path('retailer/bank-details/', RetailerBankDetailsView.as_view(), name='retailer_bank_details'),
    path('retailer/bank-details/verify/', RetailerBankVerifyView.as_view(), name='retailer_bank_verify'),
    path('retailer/upi-mandate/register/', RetailerUPIMandateRegisterView.as_view(), name='retailer_upi_mandate_register'),
    path('retailer/upi-mandate/status/', RetailerUPIMandateStatusView.as_view(), name='retailer_upi_mandate_status'),
    path('dashboard/', DashboardView.as_view(), name='main-dashboard'),
    path('dashboard/super-distributor/', SuperDistributorDashboardView.as_view(), name='super_distributor_dashboard'),
    path('dashboard/user-key-usage/', UserKeyUsageReportView.as_view(), name='user_key_usage_report'),
    path('dashboard/key-usage-report/', KeyUsageReportView.as_view(), name='key_usage_report'),
    path('settings/', PlatformSettingsView.as_view(), name='platform_settings'),
    path('support-contacts/', SupportContactsView.as_view(), name='support_contacts'),
    path('settings/terms-and-conditions/', RetailerTermsAndConditionsView.as_view(), name='retailer_terms_and_conditions'),
    path('whatsapp/campaigns/', WhatsAppCampaignView.as_view(), name='whatsapp_campaigns'),
    path('users/<int:pk>/transfer-role/', UserRoleTransferView.as_view(), name='user_transfer_role'),
    path('users/<int:pk>/reassign-parent/', UserParentReassignView.as_view(), name='user_reassign_parent'),
    path('users/<int:pk>/eligible-parents/', UserParentReassignView.as_view(), name='user_eligible_parents'),
    path('users/<int:pk>/reset-password/', UserPasswordResetView.as_view(), name='user_reset_password_detail'),
    path('users/reset-password/', UserPasswordResetView.as_view(), name='user_reset_password_search'),
    path('', include(router.urls)),
]
