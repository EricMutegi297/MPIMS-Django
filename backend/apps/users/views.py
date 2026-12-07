import base64
import binascii
import hashlib
import hmac
import io
import logging
import secrets
from datetime import timedelta

import pyotp
import qrcode
from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from apps.common.mail import enqueue_email
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from apps.formations.models import Battalion
from rest_framework import status, generics, permissions
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.tokens import RefreshToken

from apps.common.client_ip import get_client_ip
from apps.notifications.models import Notification

from .models import EmailOTPLoginChallenge, LoginThrottle, TOTPDevice, TOTPLoginChallenge, User
from .tokens import revoke_user_sessions, user_credential_version
from .access import (
    has_global_read_access,
    is_admin_hqs,
    is_battalion_admin,
    is_company_command,
    is_company_user_manager,
    is_detachment_ic,
    is_detachment_user_manager,
    is_docus_clerk,
    is_hqs_admin,
    IC_CASES_ROLES,
)
from .serializers import (
    ChangePasswordSerializer,
    LoginSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
    UserCreateSerializer,
    UserSerializer,
)

logger = logging.getLogger(__name__)

# Roles a battalion admin can assign
BATTALION_ADMIN_ROLES = {
    "co",
    "company_cmd",
    "pltn_cmdr",
    "oc",
    "detachment",
    "ic_cases",
    "ic_cases_2ic",
    "det_cmdr",
    "pltn_cmdr",
    "det_2ic",
    "personnel",
    "investigator",
    "hob",
    "adj",
    "2ic",
    "order_nco",
    "docus_clerk",
}
COMPANY_MANAGER_ROLES = {
    User.Role.DETACHMENT,
    *IC_CASES_ROLES,
    User.Role.DET_CMD,
    User.Role.PLT_CMD,
    User.Role.DET_TWO_IC,
    User.Role.PERSONNEL,
    User.Role.INVESTIGATOR,
}
DETACHMENT_MANAGER_ROLES = {User.Role.PERSONNEL, User.Role.INVESTIGATOR}
DOCUS_CLERK_ROLES = {"adj", "co", "2ic", "commandant", "ci", "si"}
DOCUS_CLERK_CREATE_ROLES = DOCUS_CLERK_ROLES | {User.Role.PERSONNEL}
DOCUS_CLERK_PER_UNIT_LIMIT = 2
CORPS_COMMANDER_MANAGEMENT_ERROR = (
    "Corps Commander accounts can only be managed by a superuser or HQS Admin."
)


def can_manage_corps_commander_account(user):
    return bool(user and user.is_authenticated and (user.is_superuser or is_hqs_admin(user)))


def enforce_docus_clerk_unit_limit(unit, actor=None, exclude_user_id=None):
    if not unit:
        raise PermissionDenied("Select the accused unit for the Docus Clerk account.")
    qs = User.objects.filter(role=User.Role.DOCUS_CLERK, unit=unit)
    if exclude_user_id:
        qs = qs.exclude(pk=exclude_user_id)
    if qs.count() >= DOCUS_CLERK_PER_UNIT_LIMIT and not getattr(actor, "is_superuser", False):
        raise PermissionDenied(
            f"{unit.name} already has {DOCUS_CLERK_PER_UNIT_LIMIT} Docus Clerk accounts. A third account requires superuser approval."
        )


def battalion_admin_can_assign_unit(actor, unit):
    if not unit:
        return True
    if unit.battalion_id and unit.battalion_id == actor.battalion_id:
        return True

    from apps.cases.models import Case

    return Case.objects.filter(
        Q(tasked_battalion_id=actor.battalion_id) | Q(tasked_detachment__company__battalion_id=actor.battalion_id),
    ).filter(
        Q(accused_unit=unit) | Q(accused_entries__unit=unit)
    ).exists()


def password_setup_url(user):
    frontend_url = getattr(settings, "FRONTEND_URL", "http://localhost:3000").rstrip("/")
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    return f"{frontend_url}/reset-password/{uid}/{token}"


def send_password_setup_email(user, subject, intro):
    setup_url = password_setup_url(user)
    message = (
        f"Dear {user.rank + ' ' if user.rank else ''}{user.name},\n\n"
        f"{intro}\n\n"
        f"Service number: {user.service_number}\n"
        f"Set password link: {setup_url}\n\n"
        "Open the link and choose your password. If you did not expect this message, contact your MPIMS administrator."
    )
    try:
        return bool(enqueue_email(
            subject=subject,
            message=message,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[user.email],
            fail_silently=False,
        ))
    except Exception:
        logger.exception("Failed to send password setup email for user id %s.", user.pk)
        return False


def email_delivery_mode():
    backend = str(getattr(settings, "EMAIL_BACKEND", ""))
    if backend.endswith("console.EmailBackend"):
        return "console"
    return "email"


def totp_required_for_user(user):
    return bool(user and not user.is_superuser)


def email_otp_required_for_user(user):
    return bool(user and user.is_superuser)


def email_otp_lifetime():
    minutes = int(getattr(settings, "EMAIL_OTP_LIFETIME_MINUTES", 10))
    return timedelta(minutes=max(2, minutes))


def email_otp_code_length():
    try:
        return min(8, max(6, int(getattr(settings, "EMAIL_OTP_CODE_LENGTH", 6))))
    except (TypeError, ValueError):
        return 6


def email_otp_resend_seconds_remaining(user):
    cooldown = max(30, positive_int_setting("EMAIL_OTP_RESEND_COOLDOWN_SECONDS", 60))
    recent_challenge = EmailOTPLoginChallenge.objects.filter(user=user).order_by("-created_at").first()
    if not recent_challenge:
        return 0
    elapsed = (timezone.now() - recent_challenge.created_at).total_seconds()
    return max(0, cooldown - int(elapsed))


def totp_issuer_name():
    return getattr(settings, "TOTP_ISSUER_NAME", "MPIMS")


def totp_code_window():
    return max(0, int(getattr(settings, "TOTP_CODE_WINDOW", 1)))


def totp_setup_lifetime():
    minutes = int(getattr(settings, "TOTP_SETUP_TOKEN_LIFETIME_MINUTES", 30))
    return timedelta(minutes=max(5, minutes))


def totp_lockout_minutes():
    try:
        return max(1, int(getattr(settings, "TOTP_LOCKOUT_MINUTES", 15)))
    except (TypeError, ValueError):
        return 15


def totp_lockout_duration():
    return timedelta(minutes=totp_lockout_minutes())


def totp_lockout_message():
    return f"Too many wrong codes. Try again after {totp_lockout_minutes()} minutes."


def get_totp_device(user):
    try:
        return user.totp_device
    except TOTPDevice.DoesNotExist:
        return None


def get_confirmed_totp_device(user):
    device = get_totp_device(user)
    if device and device.confirmed:
        return device
    return None


def user_has_confirmed_totp(user):
    return get_confirmed_totp_device(user) is not None


def issue_auth_tokens(user, *, mfa_pending=False, mfa_method=None):
    refresh = RefreshToken.for_user(user)
    refresh["auth_version"] = user.auth_token_version
    refresh["credential_version"] = user_credential_version(user)
    if mfa_method:
        refresh["mfa_method"] = mfa_method
    if mfa_pending:
        refresh["mfa_pending"] = True
        refresh["mfa_reason"] = "totp_setup"
        refresh.set_exp(lifetime=totp_setup_lifetime())
        access = refresh.access_token
        access["mfa_pending"] = True
        access["mfa_reason"] = "totp_setup"
        if mfa_method:
            access["mfa_method"] = mfa_method
        access.set_exp(lifetime=totp_setup_lifetime())
        return {
            "access": str(access),
            "refresh": str(refresh),
        }
    return {
        "access": str(refresh.access_token),
        "refresh": str(refresh),
    }


def authenticated_payload(user, *, mfa_pending=False, mfa_method=None):
    setup_required = totp_required_for_user(user) and not user_has_confirmed_totp(user)
    return {
        "user": UserSerializer(user).data,
        "mustChangePassword": user.must_change_password,
        "requiresTotp": False,
        "requiresEmailOtp": False,
        "totpSetupRequired": setup_required,
        **issue_auth_tokens(user, mfa_pending=mfa_pending, mfa_method=mfa_method),
    }


def client_ip(request):
    return get_client_ip(request)


def positive_int_setting(name, default):
    try:
        return max(1, int(getattr(settings, name, default)))
    except (TypeError, ValueError):
        return default


def login_failure_limit(scope):
    if scope == LoginThrottle.Scope.IP:
        return positive_int_setting("LOGIN_IP_FAILURE_LIMIT", 25)
    return positive_int_setting("LOGIN_FAILURE_LIMIT", 5)


def login_failure_window():
    return timedelta(minutes=positive_int_setting("LOGIN_FAILURE_WINDOW_MINUTES", 15))


def login_lockout_duration():
    return timedelta(minutes=positive_int_setting("LOGIN_LOCKOUT_MINUTES", 15))


def normalize_login_service_number(value):
    return str(value or "").strip().lower()


def login_throttle_hash(scope, value):
    secret = str(getattr(settings, "SECRET_KEY", "mpims")).encode("utf-8")
    payload = f"{scope}:{value}".encode("utf-8")
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()


def login_throttle_targets(service_number, ip_address, *, reset_after_success=False):
    service_key = normalize_login_service_number(service_number)
    service_label = str(service_number or "").strip()
    ip_label = str(ip_address or "").strip()
    targets = []

    if service_key:
        targets.append({
            "scope": LoginThrottle.Scope.ACCOUNT,
            "key": service_key,
            "label": f"service number {service_label}",
        })
    if ip_label and not reset_after_success:
        targets.append({
            "scope": LoginThrottle.Scope.IP,
            "key": ip_label,
            "label": f"IP {ip_label}",
        })
    if service_key and ip_label:
        targets.append({
            "scope": LoginThrottle.Scope.ACCOUNT_IP,
            "key": f"{service_key}|{ip_label}",
            "label": f"service number {service_label} from IP {ip_label}",
        })

    for target in targets:
        target["key_hash"] = login_throttle_hash(target["scope"], target["key"])
        target["limit"] = login_failure_limit(target["scope"])
    return targets


def current_login_lockout(service_number, ip_address):
    now = timezone.now()
    locked_until = None
    for target in login_throttle_targets(service_number, ip_address):
        try:
            throttle = LoginThrottle.objects.get(scope=target["scope"], key_hash=target["key_hash"])
        except LoginThrottle.DoesNotExist:
            continue

        if throttle.locked_until and throttle.locked_until <= now:
            throttle.failed_attempts = 0
            throttle.first_failed_at = None
            throttle.locked_until = None
            throttle.save(update_fields=["failed_attempts", "first_failed_at", "locked_until", "updated_at"])
            continue

        if throttle.locked_until and (locked_until is None or throttle.locked_until > locked_until):
            locked_until = throttle.locked_until
    return locked_until


def login_lockout_response(locked_until):
    remaining_seconds = max(1, int((locked_until - timezone.now()).total_seconds())) if locked_until else 1
    remaining_minutes = max(1, (remaining_seconds + 59) // 60)
    return Response(
        {
            "detail": f"Too many failed login attempts. Try again after {remaining_minutes} minutes.",
            "retry_after_seconds": remaining_seconds,
        },
        status=status.HTTP_429_TOO_MANY_REQUESTS,
    )


def record_login_failure(service_number, ip_address):
    now = timezone.now()
    window_start = now - login_failure_window()
    newly_locked_until = None

    with transaction.atomic():
        for target in login_throttle_targets(service_number, ip_address):
            try:
                throttle = LoginThrottle.objects.select_for_update().get(
                    scope=target["scope"],
                    key_hash=target["key_hash"],
                )
            except LoginThrottle.DoesNotExist:
                throttle = LoginThrottle(scope=target["scope"], key_hash=target["key_hash"])

            if throttle.locked_until and throttle.locked_until > now:
                continue

            throttle.label = target["label"]
            if not throttle.first_failed_at or throttle.first_failed_at < window_start:
                throttle.failed_attempts = 1
                throttle.first_failed_at = now
                throttle.locked_until = None
            else:
                throttle.failed_attempts = min(99, int(throttle.failed_attempts or 0) + 1)

            throttle.last_failed_at = now
            if throttle.failed_attempts >= target["limit"]:
                throttle.locked_until = now + login_lockout_duration()
                if newly_locked_until is None or throttle.locked_until > newly_locked_until:
                    newly_locked_until = throttle.locked_until
            throttle.save()

    return newly_locked_until


def reset_login_failures(service_number, ip_address):
    now = timezone.now()
    for target in login_throttle_targets(service_number, ip_address, reset_after_success=True):
        LoginThrottle.objects.filter(
            scope=target["scope"],
            key_hash=target["key_hash"],
        ).update(
            failed_attempts=0,
            first_failed_at=None,
            locked_until=None,
            last_success_at=now,
            updated_at=now,
        )


def current_throttle_lockout(targets):
    now = timezone.now()
    locked_until = None
    for target in targets:
        try:
            throttle = LoginThrottle.objects.get(scope=target["scope"], key_hash=target["key_hash"])
        except LoginThrottle.DoesNotExist:
            continue

        if throttle.locked_until and throttle.locked_until <= now:
            throttle.failed_attempts = 0
            throttle.first_failed_at = None
            throttle.locked_until = None
            throttle.save(update_fields=["failed_attempts", "first_failed_at", "locked_until", "updated_at"])
            continue

        if throttle.locked_until and (locked_until is None or throttle.locked_until > locked_until):
            locked_until = throttle.locked_until
    return locked_until


def record_throttle_attempt(targets, *, window, lockout_duration, lock_when_exceeded=False):
    now = timezone.now()
    window_start = now - window
    newly_locked_until = None

    with transaction.atomic():
        for target in targets:
            try:
                throttle = LoginThrottle.objects.select_for_update().get(
                    scope=target["scope"],
                    key_hash=target["key_hash"],
                )
            except LoginThrottle.DoesNotExist:
                throttle = LoginThrottle(scope=target["scope"], key_hash=target["key_hash"])

            if throttle.locked_until and throttle.locked_until > now:
                continue

            throttle.label = target["label"]
            if not throttle.first_failed_at or throttle.first_failed_at < window_start:
                throttle.failed_attempts = 1
                throttle.first_failed_at = now
                throttle.locked_until = None
            else:
                throttle.failed_attempts = min(99, int(throttle.failed_attempts or 0) + 1)

            throttle.last_failed_at = now
            if lock_when_exceeded:
                over_limit = throttle.failed_attempts > target["limit"]
            else:
                over_limit = throttle.failed_attempts >= target["limit"]
            if over_limit:
                throttle.locked_until = now + lockout_duration
                if newly_locked_until is None or throttle.locked_until > newly_locked_until:
                    newly_locked_until = throttle.locked_until
            throttle.save()

    return newly_locked_until


def reset_throttle_attempts(targets):
    now = timezone.now()
    for target in targets:
        LoginThrottle.objects.filter(
            scope=target["scope"],
            key_hash=target["key_hash"],
        ).update(
            failed_attempts=0,
            first_failed_at=None,
            locked_until=None,
            last_success_at=now,
            updated_at=now,
        )


def throttle_lockout_response(message, locked_until):
    remaining_seconds = max(1, int((locked_until - timezone.now()).total_seconds())) if locked_until else 1
    remaining_minutes = max(1, (remaining_seconds + 59) // 60)
    response = Response(
        {
            "detail": f"{message} Try again after {remaining_minutes} minutes.",
            "retry_after_seconds": remaining_seconds,
        },
        status=status.HTTP_429_TOO_MANY_REQUESTS,
    )
    response["Retry-After"] = str(remaining_seconds)
    return response


def normalize_password_reset_identifier(value):
    return str(value or "").strip().lower()


def password_reset_request_limit(scope):
    if scope == LoginThrottle.Scope.PASSWORD_RESET_IP:
        return positive_int_setting("PASSWORD_RESET_IP_RATE_LIMIT", 10)
    return positive_int_setting("PASSWORD_RESET_RATE_LIMIT", 3)


def password_reset_request_window():
    return timedelta(minutes=positive_int_setting("PASSWORD_RESET_RATE_WINDOW_MINUTES", 15))


def password_reset_request_lockout_duration():
    return timedelta(minutes=positive_int_setting("PASSWORD_RESET_LOCKOUT_MINUTES", 15))


def password_reset_request_targets(identifier, ip_address):
    identifier_key = normalize_password_reset_identifier(identifier)
    identifier_label = str(identifier or "").strip()
    ip_label = str(ip_address or "").strip()
    targets = []

    if identifier_key:
        targets.append({
            "scope": LoginThrottle.Scope.PASSWORD_RESET_EMAIL,
            "key": identifier_key,
            "label": f"password reset identifier {identifier_label}",
        })
    if ip_label:
        targets.append({
            "scope": LoginThrottle.Scope.PASSWORD_RESET_IP,
            "key": ip_label,
            "label": f"password reset IP {ip_label}",
        })

    for target in targets:
        target["key_hash"] = login_throttle_hash(target["scope"], target["key"])
        target["limit"] = password_reset_request_limit(target["scope"])
    return targets


def current_password_reset_request_lockout(identifier, ip_address):
    return current_throttle_lockout(password_reset_request_targets(identifier, ip_address))


def record_password_reset_request(identifier, ip_address):
    return record_throttle_attempt(
        password_reset_request_targets(identifier, ip_address),
        window=password_reset_request_window(),
        lockout_duration=password_reset_request_lockout_duration(),
        lock_when_exceeded=True,
    )


def password_reset_confirm_limit(scope):
    if scope == LoginThrottle.Scope.PASSWORD_RESET_CONFIRM_IP:
        return positive_int_setting("PASSWORD_RESET_CONFIRM_IP_FAILURE_LIMIT", 50)
    return positive_int_setting("PASSWORD_RESET_CONFIRM_FAILURE_LIMIT", 10)


def password_reset_confirm_window():
    return timedelta(minutes=positive_int_setting("PASSWORD_RESET_CONFIRM_WINDOW_MINUTES", 15))


def password_reset_confirm_lockout_duration():
    return timedelta(minutes=positive_int_setting("PASSWORD_RESET_CONFIRM_LOCKOUT_MINUTES", 15))


def normalize_password_reset_uid(value):
    return str(value or "").strip().lower()


def password_reset_confirm_targets(uid, ip_address):
    uid_key = normalize_password_reset_uid(uid)
    uid_label = str(uid or "").strip()[:120]
    ip_label = str(ip_address or "").strip()
    targets = []

    if uid_key:
        targets.append({
            "scope": LoginThrottle.Scope.PASSWORD_RESET_CONFIRM_UID,
            "key": uid_key,
            "label": f"password reset UID {uid_label}",
        })
    if ip_label:
        targets.append({
            "scope": LoginThrottle.Scope.PASSWORD_RESET_CONFIRM_IP,
            "key": ip_label,
            "label": f"password reset confirm IP {ip_label}",
        })

    for target in targets:
        target["key_hash"] = login_throttle_hash(target["scope"], target["key"])
        target["limit"] = password_reset_confirm_limit(target["scope"])
    return targets


def current_password_reset_confirm_lockout(uid, ip_address):
    return current_throttle_lockout(password_reset_confirm_targets(uid, ip_address))


def record_password_reset_confirm_failure(uid, ip_address):
    return record_throttle_attempt(
        password_reset_confirm_targets(uid, ip_address),
        window=password_reset_confirm_window(),
        lockout_duration=password_reset_confirm_lockout_duration(),
    )


def reset_password_reset_confirm_failures(uid, ip_address):
    reset_throttle_attempts(password_reset_confirm_targets(uid, ip_address))


def security_alert_recipients():
    return User.objects.filter(is_active=True).filter(
        Q(is_superuser=True)
        | Q(
            role__in=[
                User.Role.MPC_HQS,
                User.Role.SO1_OPS,
                User.Role.SO2_OPS,
                User.Role.ADMIN,
            ],
            battalion__battalion_type="hqs",
        )
    ).distinct()


def notify_login_lockout(service_number, ip_address, locked_until):
    recipients = list(security_alert_recipients())
    if not recipients:
        return

    remaining_seconds = max(1, int((locked_until - timezone.now()).total_seconds())) if locked_until else 1
    remaining_minutes = max(1, (remaining_seconds + 59) // 60)
    service_label = str(service_number or "").strip() or "unknown service number"
    ip_label = str(ip_address or "").strip() or "unknown IP"
    message = (
        "Security alert: repeated failed login attempts temporarily locked sign-in "
        f"for {service_label} from {ip_label} for {remaining_minutes} minutes."
    )
    Notification.objects.bulk_create([
        Notification(
            recipient=recipient,
            message=message,
            notification_type=Notification.Type.ALERT,
            related_model="LoginThrottle",
        )
        for recipient in recipients
    ])


def notify_totp_lockout(user, ip_address, locked_until):
    recipients = list(security_alert_recipients())
    if not recipients:
        return

    remaining_seconds = max(1, int((locked_until - timezone.now()).total_seconds())) if locked_until else 1
    remaining_minutes = max(1, (remaining_seconds + 59) // 60)
    service_label = getattr(user, "service_number", "") or "unknown service number"
    ip_label = str(ip_address or "").strip() or "unknown IP"
    message = (
        "Security alert: repeated wrong Google Authenticator codes temporarily locked MFA "
        f"for {service_label} from {ip_label} for {remaining_minutes} minutes."
    )
    Notification.objects.bulk_create([
        Notification(
            recipient=recipient,
            message=message,
            notification_type=Notification.Type.ALERT,
            related_model="User",
            related_id=getattr(user, "id", None),
        )
        for recipient in recipients
    ])


def create_totp_login_challenge(user):
    TOTPLoginChallenge.objects.filter(
        user=user,
        consumed_at__isnull=True,
        expires_at__lte=timezone.now(),
    ).delete()
    return TOTPLoginChallenge.objects.create(
        user=user,
        challenge_id=secrets.token_urlsafe(32),
        expires_at=timezone.now() + timedelta(minutes=5),
    )


def get_usable_totp_challenge(challenge_id):
    try:
        challenge = TOTPLoginChallenge.objects.select_related("user").get(challenge_id=challenge_id)
    except (TypeError, ValueError, TOTPLoginChallenge.DoesNotExist):
        return None
    if not challenge.is_usable or challenge.attempts >= 5:
        return None
    return challenge


def normalize_email_otp_code(value):
    return "".join(ch for ch in str(value or "") if ch.isdigit())[:email_otp_code_length()]


def email_otp_hash(user, challenge_id, code):
    secret = str(getattr(settings, "SECRET_KEY", "mpims")).encode("utf-8")
    payload = f"email-otp:{user.pk}:{challenge_id}:{code}".encode("utf-8")
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()


def create_email_otp_login_challenge(user):
    EmailOTPLoginChallenge.objects.filter(
        user=user,
        consumed_at__isnull=True,
    ).delete()
    code = f"{secrets.randbelow(10 ** email_otp_code_length()):0{email_otp_code_length()}d}"
    challenge_id = secrets.token_urlsafe(32)
    challenge = EmailOTPLoginChallenge.objects.create(
        user=user,
        challenge_id=challenge_id,
        code_hash=email_otp_hash(user, challenge_id, code),
        sent_to=user.email,
        expires_at=timezone.now() + email_otp_lifetime(),
    )
    return challenge, code


def send_email_otp_login_code(user, code):
    minutes = max(1, int(email_otp_lifetime().total_seconds() // 60))
    message = (
        f"Dear {user.rank + ' ' if user.rank else ''}{user.name},\n\n"
        f"Your MPIMS login verification code is: {code}\n\n"
        f"This code expires in {minutes} minutes. If you did not try to sign in, contact your MPIMS administrator."
    )
    try:
        return bool(enqueue_email(
            subject="MPIMS Login Verification Code",
            message=message,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[user.email],
            fail_silently=False,
        ))
    except Exception:
        logger.exception("Failed to send email OTP login code for user id %s.", user.pk)
        return False


def get_usable_email_otp_challenge(challenge_id):
    try:
        challenge = EmailOTPLoginChallenge.objects.select_related("user").get(challenge_id=challenge_id)
    except (TypeError, ValueError, EmailOTPLoginChallenge.DoesNotExist):
        return None
    if not challenge.is_usable or challenge.attempts >= 5:
        return None
    return challenge


def masked_email(value):
    text = str(value or "")
    if "@" not in text:
        return text
    name, domain = text.split("@", 1)
    if len(name) <= 2:
        visible = name[:1]
    else:
        visible = f"{name[:2]}***{name[-1:]}"
    return f"{visible}@{domain}"


def normalize_totp_code(value):
    return "".join(ch for ch in str(value or "") if ch.isdigit())[:6]


def totp_counter_for_time(moment):
    return int(moment.timestamp()) // 30


def totp_provisioning_uri(user, secret):
    account = f"{user.service_number} - {user.name}".strip()
    return pyotp.TOTP(secret).provisioning_uri(name=account, issuer_name=totp_issuer_name())


def truthy_request_value(value):
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def totp_setup_payload(user, device):
    uri = totp_provisioning_uri(user, device.secret)
    return {
        "issuer": totp_issuer_name(),
        "account": f"{user.service_number} - {user.name}".strip(),
        "secret": device.secret,
        "provisioning_uri": uri,
        "qr_code": qr_data_uri(uri),
    }


def qr_data_uri(text):
    image = qrcode.make(text)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def mark_totp_failure(device):
    was_locked = device.is_locked
    device.failed_attempts = min(99, int(device.failed_attempts or 0) + 1)
    fields = ["failed_attempts"]
    newly_locked = False
    if device.failed_attempts >= 5:
        device.locked_until = timezone.now() + totp_lockout_duration()
        fields.append("locked_until")
        newly_locked = not was_locked
    device.save(update_fields=fields)
    return newly_locked


def verify_totp_device(device, code, request=None):
    code = normalize_totp_code(code)
    if device.is_locked:
        return False, totp_lockout_message()
    if len(code) != 6:
        if mark_totp_failure(device):
            notify_totp_lockout(device.user, client_ip(request) if request else None, device.locked_until)
            return False, totp_lockout_message()
        return False, "Enter the 6-digit code from Google Authenticator."

    try:
        totp = pyotp.TOTP(device.secret)
        now = timezone.now()
        current_counter = totp_counter_for_time(now)
        matched_counter = None
        for offset in range(-totp_code_window(), totp_code_window() + 1):
            counter = current_counter + offset
            expected = totp.at(counter * 30)
            if secrets.compare_digest(expected, code):
                matched_counter = counter
                break
    except (binascii.Error, TypeError, ValueError):
        logger.exception("Invalid TOTP secret for user id %s.", device.user_id)
        return False, "Authenticator setup is invalid. Ask a superuser to reset MFA for this account."

    if matched_counter is None:
        if mark_totp_failure(device):
            notify_totp_lockout(device.user, client_ip(request) if request else None, device.locked_until)
            return False, totp_lockout_message()
        return False, "Invalid authenticator code."
    if device.last_verified_counter is not None and matched_counter <= device.last_verified_counter:
        if mark_totp_failure(device):
            notify_totp_lockout(device.user, client_ip(request) if request else None, device.locked_until)
            return False, totp_lockout_message()
        return False, "This authenticator code has already been used."

    device.failed_attempts = 0
    device.locked_until = None
    device.last_verified_counter = matched_counter
    device.last_used_at = timezone.now()
    device.last_used_ip = client_ip(request) if request else None
    device.save(update_fields=[
        "failed_attempts", "locked_until", "last_verified_counter",
        "last_used_at", "last_used_ip",
    ])
    return True, ""


@api_view(["POST"])
@authentication_classes([])
@permission_classes([permissions.AllowAny])
def login_view(request):
    service_number = str(request.data.get("service_number") or "").strip()
    ip_address = client_ip(request)
    locked_until = current_login_lockout(service_number, ip_address)
    if locked_until:
        return login_lockout_response(locked_until)

    serializer = LoginSerializer(data=request.data)
    if not serializer.is_valid():
        newly_locked_until = record_login_failure(service_number, ip_address)
        if newly_locked_until:
            notify_login_lockout(service_number, ip_address, newly_locked_until)
            return login_lockout_response(newly_locked_until)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    user = serializer.validated_data["user"]
    reset_login_failures(service_number, ip_address)

    if email_otp_required_for_user(user):
        if not user.email:
            return Response(
                {"detail": "An email address is required for superuser email verification. Contact an administrator."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        retry_after = email_otp_resend_seconds_remaining(user)
        if retry_after:
            return Response(
                {
                    "detail": "A verification code was sent recently. Please wait before requesting another.",
                    "retry_after_seconds": retry_after,
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        challenge, code = create_email_otp_login_challenge(user)
        if not send_email_otp_login_code(user, code):
            challenge.delete()
            return Response(
                {"detail": "Could not send the email verification code. Please try again later."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response({
            "requiresTotp": False,
            "requiresEmailOtp": True,
            "totpSetupRequired": False,
            "emailOtpChallenge": {
                "challenge_id": challenge.challenge_id,
                "expires_at": challenge.expires_at,
                "sent_to": masked_email(user.email),
            },
        })

    totp_required = totp_required_for_user(user)
    device = get_confirmed_totp_device(user)

    if totp_required and device:
        challenge = create_totp_login_challenge(user)
        return Response({
            "user": UserSerializer(user).data,
            "mustChangePassword": user.must_change_password,
            "requiresTotp": True,
            "requiresEmailOtp": False,
            "totpSetupRequired": False,
            "totpChallenge": {
                "challenge_id": challenge.challenge_id,
                "expires_at": challenge.expires_at,
            },
        })

    return Response(authenticated_payload(
        user,
        mfa_pending=totp_required and not device,
    ))


@api_view(["POST"])
@authentication_classes([])
@permission_classes([permissions.AllowAny])
def logout_view(request):
    refresh_token = str(request.data.get("refresh") or "").strip()
    if not refresh_token:
        return Response(
            {"detail": "A refresh token is required to log out."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        refresh = RefreshToken(refresh_token)
        user_id = refresh.get(api_settings.USER_ID_CLAIM)
        user = User.objects.get(**{api_settings.USER_ID_FIELD: user_id})
    except TokenError:
        return Response(
            {"detail": "The refresh token is invalid or expired."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    except (User.DoesNotExist, TypeError, ValueError):
        return Response(
            {"detail": "The refresh token is invalid or expired."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if not user.is_active or refresh.get("auth_version") != user.auth_token_version:
        return Response(
            {"detail": "The refresh token is invalid or expired."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    refresh.blacklist()
    revoke_user_sessions(user)
    return Response({"detail": "Logged out successfully."})


@api_view(["GET"])
def me(request):
    return Response(UserSerializer(request.user).data)


@api_view(["POST"])
def change_password(request):
    serializer = ChangePasswordSerializer(data=request.data, context={"request": request})
    serializer.is_valid(raise_exception=True)
    request.user.set_password(serializer.validated_data["new_password"])
    request.user.must_change_password = False
    request.user.save(update_fields=["password", "must_change_password"])
    revoke_user_sessions(request.user)
    mfa_pending = totp_required_for_user(request.user) and not user_has_confirmed_totp(request.user)
    mfa_method = request.auth.get("mfa_method") if request.auth else None
    if request.user.is_superuser and not mfa_method:
        mfa_method = "email_otp"
    return Response({
        "detail": "Password changed successfully.",
        **authenticated_payload(request.user, mfa_pending=mfa_pending, mfa_method=mfa_method),
    })


@api_view(["POST"])
@authentication_classes([])
@permission_classes([permissions.AllowAny])
def password_reset_request(request):
    serializer = PasswordResetRequestSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    identifier = serializer.validated_data["identifier"].strip()
    ip_address = client_ip(request)
    locked_until = current_password_reset_request_lockout(identifier, ip_address)
    if locked_until:
        return throttle_lockout_response("Too many password reset requests.", locked_until)

    newly_locked_until = record_password_reset_request(identifier, ip_address)
    if newly_locked_until:
        return throttle_lockout_response("Too many password reset requests.", newly_locked_until)

    users = User.objects.filter(is_active=True).filter(
        Q(email__iexact=identifier) | Q(service_number__iexact=identifier)
    ).exclude(email="").distinct()
    for user in users:
        send_password_setup_email(
            user,
            subject="MPIMS Password Reset",
            intro="A password reset was requested for your MPIMS account.",
        )

    return Response({
        "detail": "If that email or service number belongs to an active MPIMS account, password reset instructions have been sent."
    })


@api_view(["POST"])
@authentication_classes([])
@permission_classes([permissions.AllowAny])
def password_reset_confirm(request):
    uid = str(request.data.get("uid") or "").strip()
    ip_address = client_ip(request)
    locked_until = current_password_reset_confirm_lockout(uid, ip_address)
    if locked_until:
        return throttle_lockout_response("Too many invalid password reset attempts.", locked_until)

    serializer = PasswordResetConfirmSerializer(data=request.data)
    if not serializer.is_valid():
        if "uid" in serializer.errors or "token" in serializer.errors:
            newly_locked_until = record_password_reset_confirm_failure(uid, ip_address)
            if newly_locked_until:
                return throttle_lockout_response("Too many invalid password reset attempts.", newly_locked_until)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    user = serializer.validated_data["user"]
    user.set_password(serializer.validated_data["new_password"])
    user.must_change_password = False
    user.save(update_fields=["password", "must_change_password"])
    revoke_user_sessions(user)
    reset_password_reset_confirm_failures(uid, ip_address)
    return Response({"detail": "Password reset successfully. You can now sign in."})


@api_view(["GET"])
def totp_status(request):
    device = get_totp_device(request.user)
    return Response({
        "required": totp_required_for_user(request.user),
        "mfa_exempt": False,
        "email_otp_enabled": False,
        "email_otp_required": email_otp_required_for_user(request.user),
        "configured": bool(device and device.confirmed),
        "pending": bool(device and not device.confirmed),
        "locked_until": device.locked_until if device else None,
        "last_used_at": device.last_used_at if device else None,
    })


@api_view(["POST"])
def totp_setup(request):
    if not totp_required_for_user(request.user):
        return Response(
            {"detail": "Google Authenticator is not required for this account."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    existing = get_totp_device(request.user)
    if existing and existing.confirmed:
        return Response(
            {"detail": "Google Authenticator is already configured for this account."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    regenerate = truthy_request_value(request.data.get("regenerate")) or truthy_request_value(
        request.query_params.get("regenerate")
    )
    if existing and not regenerate:
        return Response(totp_setup_payload(request.user, existing))

    secret = pyotp.random_base32()
    device, _ = TOTPDevice.objects.update_or_create(
        user=request.user,
        defaults={
            "secret": secret,
            "confirmed": False,
            "failed_attempts": 0,
            "locked_until": None,
            "last_verified_counter": None,
        },
    )
    return Response(totp_setup_payload(request.user, device))


@api_view(["POST"])
def totp_setup_confirm(request):
    if not totp_required_for_user(request.user):
        return Response(
            {"detail": "Google Authenticator is not required for this account."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    device = get_totp_device(request.user)
    if not device:
        return Response({"detail": "Start authenticator setup first."}, status=status.HTTP_400_BAD_REQUEST)

    ok, message = verify_totp_device(device, request.data.get("code"), request)
    if not ok:
        return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)

    device.confirmed = True
    device.confirmed_at = timezone.now()
    device.save(update_fields=["confirmed", "confirmed_at"])
    return Response({
        "detail": "Google Authenticator configured successfully.",
        **authenticated_payload(request.user, mfa_pending=False),
    })


@api_view(["POST"])
@authentication_classes([])
@permission_classes([permissions.AllowAny])
def totp_login_verify(request):
    challenge = get_usable_totp_challenge(request.data.get("challenge_id"))
    if not challenge:
        return Response({"detail": "Authenticator login expired. Please sign in again."}, status=status.HTTP_400_BAD_REQUEST)

    device = get_confirmed_totp_device(challenge.user)
    if not device:
        return Response({"detail": "Google Authenticator is not configured for this account."}, status=status.HTTP_400_BAD_REQUEST)

    ok, message = verify_totp_device(device, request.data.get("code"), request)
    if not ok:
        challenge.attempts = min(99, int(challenge.attempts or 0) + 1)
        challenge.save(update_fields=["attempts"])
        return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)

    challenge.consume()
    return Response({
        "detail": "Authenticator code verified.",
        **authenticated_payload(challenge.user, mfa_pending=False),
    })


@api_view(["POST"])
@authentication_classes([])
@permission_classes([permissions.AllowAny])
def email_otp_login_verify(request):
    challenge = get_usable_email_otp_challenge(request.data.get("challenge_id"))
    if not challenge:
        return Response({"detail": "Email verification expired. Please sign in again."}, status=status.HTTP_400_BAD_REQUEST)

    user = challenge.user
    if not user.is_active or not email_otp_required_for_user(user):
        return Response({"detail": "Email OTP is not enabled for this account."}, status=status.HTTP_400_BAD_REQUEST)

    code = normalize_email_otp_code(request.data.get("code"))
    expected_hash = email_otp_hash(user, challenge.challenge_id, code)
    if len(code) != email_otp_code_length() or not secrets.compare_digest(expected_hash, challenge.code_hash):
        challenge.attempts = min(99, int(challenge.attempts or 0) + 1)
        challenge.save(update_fields=["attempts"])
        return Response({"detail": "Invalid email verification code."}, status=status.HTTP_400_BAD_REQUEST)

    challenge.consume()
    return Response({
        "detail": "Email verification code accepted.",
        **authenticated_payload(user, mfa_pending=False, mfa_method="email_otp"),
    })


@api_view(["POST"])
def user_totp_reset(request, pk):
    actor = request.user
    if not (actor.is_superuser or is_hqs_admin(actor)):
        raise PermissionDenied("Only Superuser or HQS Admin can reset Google Authenticator.")

    try:
        user = User.objects.get(pk=pk)
    except User.DoesNotExist:
        return Response({"detail": "User not found."}, status=status.HTTP_404_NOT_FOUND)

    TOTPDevice.objects.filter(user=user).delete()
    TOTPLoginChallenge.objects.filter(user=user).delete()
    revoke_user_sessions(user)
    return Response({"detail": "Google Authenticator reset. The user will set it up at next login."})


class UserListCreateView(generics.ListCreateAPIView):
    serializer_class = UserSerializer

    def get_queryset(self):
        actor = self.request.user
        qs = User.objects.select_related(
            "unit", "battalion", "formation", "detachment__company", "company"
        ).all()

        # Scope by actor's access level
        if has_global_read_access(actor):
            pass  # full access
        elif is_battalion_admin(actor):
            qs = qs.filter(
                Q(battalion_id=actor.battalion_id)
                | Q(unit__battalion_id=actor.battalion_id)
                | Q(detachment__company__battalion_id=actor.battalion_id)
                | Q(company__battalion_id=actor.battalion_id)
            )
        elif getattr(actor, "role", None) == User.Role.DOCUS_CLERK:
            qs = qs.filter(unit_id=actor.unit_id) if actor.unit_id else qs.none()
        elif is_company_user_manager(actor):
            qs = qs.filter(
                Q(company_id=actor.detachment.company_id)
                | Q(detachment__company_id=actor.detachment.company_id)
            )
        elif is_detachment_user_manager(actor):
            qs = qs.filter(detachment_id=actor.detachment_id)
        elif is_company_command(actor):
            qs = qs.filter(detachment__company_id=actor.detachment.company_id)
        elif is_detachment_ic(actor):
            qs = qs.filter(detachment=actor.detachment)
        else:
            qs = qs.filter(battalion=actor.battalion) if actor.battalion else qs.none()

        # Additional filters from query params
        role = self.request.query_params.get("role")
        unit = self.request.query_params.get("unit")
        battalion = self.request.query_params.get("battalion")
        detachment = self.request.query_params.get("detachment")
        company = self.request.query_params.get("company")
        search = self.request.query_params.get("search")
        if role:
            qs = qs.filter(role=role)
        if unit:
            qs = qs.filter(unit_id=unit)
        if battalion:
            qs = qs.filter(battalion_id=battalion)
        if detachment:
            qs = qs.filter(detachment_id=detachment)
        if company:
            qs = qs.filter(Q(company_id=company) | Q(detachment__company_id=company))
        if search:
            qs = qs.filter(
                Q(name__icontains=search)
                | Q(service_number__icontains=search)
                | Q(unit__name__icontains=search)
                | Q(unit__code__icontains=search)
            )
        if is_company_user_manager(actor):
            qs = qs.filter(
                Q(company_id=actor.detachment.company_id)
                | Q(detachment__company_id=actor.detachment.company_id)
            )
        return qs.order_by("name")

    def get_serializer_class(self):
        if self.request.method == "POST":
            return UserCreateSerializer
        return UserSerializer

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = self.perform_create(serializer)
        activation_email_sent = send_password_setup_email(
            user,
            subject="MPIMS Account Activation",
            intro="An MPIMS account has been created for you.",
        )
        payload = UserSerializer(user, context=self.get_serializer_context()).data
        delivery_mode = email_delivery_mode() if activation_email_sent else "failed"
        payload["activation_email"] = user.email
        payload["activation_email_sent"] = activation_email_sent
        payload["activation_delivery"] = delivery_mode
        if delivery_mode == "console":
            payload["activation_setup_url"] = password_setup_url(user)
            payload["detail"] = f"Account created. Activation link printed in the backend terminal for {user.email}."
        elif delivery_mode == "email":
            payload["detail"] = f"Account created. Activation email sent to {user.email}."
        else:
            payload["activation_setup_url"] = password_setup_url(user)
            payload["detail"] = f"Account created, but activation email could not be sent to {user.email}."
        headers = self.get_success_headers(payload)
        return Response(payload, status=status.HTTP_201_CREATED, headers=headers)

    def perform_create(self, serializer):
        actor = self.request.user
        new_role = serializer.validated_data.get("role", "")
        detachment = serializer.validated_data.get("detachment")
        company = serializer.validated_data.get("company")

        if detachment and not is_battalion_admin(actor):
            raise PermissionDenied(
                "Detachment Commander and detachment user accounts can only be created by the admin of the owning battalion."
            )
        if company and not (actor.is_superuser or is_hqs_admin(actor) or is_battalion_admin(actor)):
            raise PermissionDenied(
                "Direct company assignments can only be created by a superuser, HQS Admin, or the owning Battalion Admin."
            )
        if new_role == User.Role.DETACHMENT and not is_battalion_admin(actor):
            raise PermissionDenied(
                "Detachment Commander accounts can only be created by the admin of the owning battalion."
            )
        if new_role == User.Role.COMPANY_CMD and not detachment:
            raise ValidationError({"detachment": "Select the company for the Company Commander account."})
        if new_role in IC_CASES_ROLES and company and company.battalion_id != serializer.validated_data.get("battalion", actor.battalion).id:
            raise ValidationError({"company": "Company must belong to the selected battalion."})

        if new_role in {User.Role.SO1_OPS, User.Role.SO2_OPS}:
            if not (actor.is_superuser or is_admin_hqs(actor)):
                raise PermissionDenied("SO 1 OPs and SO 2 OPs accounts can only be created by a superuser or HQS Admin.")
            if getattr(serializer.validated_data.get("battalion"), "battalion_type", None) != Battalion.BattalionType.HQS:
                raise ValidationError({"battalion": "SO 1 OPs and SO 2 OPs accounts must belong to an HQS battalion."})
        if new_role == User.Role.CORPS_CMD and not can_manage_corps_commander_account(actor):
            raise PermissionDenied(CORPS_COMMANDER_MANAGEMENT_ERROR)

        if actor.is_superuser or is_hqs_admin(actor):
            if new_role == User.Role.DOCUS_CLERK:
                enforce_docus_clerk_unit_limit(serializer.validated_data.get("unit"), actor)
            return serializer.save()
        if is_battalion_admin(actor):
            if new_role not in BATTALION_ADMIN_ROLES:
                raise PermissionDenied(f"Battalion admin cannot create users with role '{new_role}'.")
            unit = serializer.validated_data.get("unit")
            if new_role == User.Role.DOCUS_CLERK:
                enforce_docus_clerk_unit_limit(unit, actor)
            if unit and not battalion_admin_can_assign_unit(actor, unit):
                raise PermissionDenied("Battalion admin can only assign users to their battalion units or accused units in tasked cases.")
            if detachment and detachment.company.battalion_id != actor.battalion_id:
                raise PermissionDenied("Battalion admin can only create detachment users in their battalion.")
            if company and company.battalion_id != actor.battalion_id:
                raise PermissionDenied("Battalion admin can only create company users in their battalion.")
            return serializer.save(battalion=actor.battalion)
        if is_docus_clerk(actor):
            if new_role not in DOCUS_CLERK_CREATE_ROLES:
                raise PermissionDenied(
                    "Docus Clerk can only create personnel or unit command accounts."
                )
            unit = serializer.validated_data.get("unit")
            if unit and unit.id != actor.unit_id:
                raise PermissionDenied("Docus Clerk can only create users for their assigned unit.")
            battalion = actor.unit.battalion if actor.unit_id and actor.unit.battalion_id else actor.battalion
            return serializer.save(unit=actor.unit, battalion=battalion)
        if is_detachment_ic(actor):
            raise PermissionDenied("IC Cases users cannot add users. Ask the battalion admin to create company users.")
        raise PermissionDenied("You do not have permission to create users.")


class UserDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset = User.objects.select_related(
        "unit", "battalion", "formation", "detachment__company", "company"
    ).all()
    serializer_class = UserSerializer

    def perform_update(self, serializer):
        actor = self.request.user
        was_active = serializer.instance.is_active
        current_role = getattr(serializer.instance, "role", "")
        new_role = serializer.validated_data.get("role", current_role)

        def save_user(**kwargs):
            updated_user = serializer.save(**kwargs)
            if was_active and not updated_user.is_active:
                revoke_user_sessions(updated_user)
            return updated_user

        if (
            (current_role == User.Role.CORPS_CMD or new_role == User.Role.CORPS_CMD)
            and not can_manage_corps_commander_account(actor)
        ):
            raise PermissionDenied(CORPS_COMMANDER_MANAGEMENT_ERROR)
        if new_role in {User.Role.SO1_OPS, User.Role.SO2_OPS}:
            if new_role != current_role and not (actor.is_superuser or is_admin_hqs(actor)):
                raise PermissionDenied("SO 1 OPs and SO 2 OPs accounts can only be assigned by a superuser or HQS Admin.")
            battalion = serializer.validated_data.get("battalion", serializer.instance.battalion)
            if getattr(battalion, "battalion_type", None) != Battalion.BattalionType.HQS:
                raise ValidationError({"battalion": "SO 1 OPs and SO 2 OPs accounts must belong to an HQS battalion."})

        mfa_policy_fields = {"mfa_exempt", "email_otp_enabled"}
        if mfa_policy_fields.intersection(serializer.validated_data) and not actor.is_superuser:
            raise PermissionDenied("Only the superuser can change MFA exemption or email OTP settings.")

        if actor.is_superuser or is_hqs_admin(actor):
            if new_role == User.Role.DOCUS_CLERK:
                unit = serializer.validated_data.get("unit", serializer.instance.unit)
                enforce_docus_clerk_unit_limit(unit, actor, exclude_user_id=serializer.instance.pk)
            if new_role == User.Role.COMPANY_CMD and not serializer.validated_data.get(
                "detachment", serializer.instance.detachment
            ):
                raise ValidationError({"detachment": "Select the company for the Company Commander account."})
            company = serializer.validated_data.get("company", serializer.instance.company)
            if company and new_role not in IC_CASES_ROLES:
                raise ValidationError({"company": "Direct company assignment is only supported for IC Cases accounts."})
            save_user()
            return

        if is_battalion_admin(actor):
            detachment = serializer.validated_data.get("detachment", serializer.instance.detachment)
            battalion = serializer.validated_data.get("battalion", serializer.instance.battalion)
            unit = serializer.validated_data.get("unit", serializer.instance.unit)
            if new_role == User.Role.DOCUS_CLERK:
                enforce_docus_clerk_unit_limit(unit, actor, exclude_user_id=serializer.instance.pk)
            if battalion and battalion != actor.battalion:
                raise PermissionDenied("Cannot move users outside your battalion.")
            if unit and not battalion_admin_can_assign_unit(actor, unit):
                raise PermissionDenied("Cannot move users outside your battalion units or accused units in tasked cases.")
            if detachment and detachment.company.battalion_id != actor.battalion_id:
                raise PermissionDenied("Battalion admin can only manage detachment users in their battalion.")
            company = serializer.validated_data.get("company", serializer.instance.company)
            if company and company.battalion_id != actor.battalion_id:
                raise PermissionDenied("Battalion admin can only manage company users in their battalion.")
            save_user(battalion=actor.battalion)
            return

        if is_company_user_manager(actor):
            company_id = actor.detachment.company_id
            detachment = serializer.validated_data.get("detachment", serializer.instance.detachment)
            company = serializer.validated_data.get("company", serializer.instance.company)
            battalion = serializer.validated_data.get("battalion", serializer.instance.battalion)
            unit = serializer.validated_data.get("unit", serializer.instance.unit)
            if (
                (detachment and detachment.company_id != company_id)
                or (company and company.id != company_id)
                or (not detachment and not company)
            ):
                raise PermissionDenied("You can only keep users assigned to your company.")
            if battalion != serializer.instance.battalion or unit != serializer.instance.unit:
                raise PermissionDenied("You cannot change a user's battalion or unit assignment.")
            if new_role != current_role and new_role not in COMPANY_MANAGER_ROLES:
                raise PermissionDenied("You cannot assign that role within your company.")
            save_user()
            return

        if is_detachment_user_manager(actor):
            detachment = serializer.validated_data.get("detachment", serializer.instance.detachment)
            battalion = serializer.validated_data.get("battalion", serializer.instance.battalion)
            unit = serializer.validated_data.get("unit", serializer.instance.unit)
            if detachment != actor.detachment:
                raise PermissionDenied("You can only keep users assigned to your detachment.")
            if battalion != serializer.instance.battalion or unit != serializer.instance.unit:
                raise PermissionDenied("You cannot change a user's battalion or unit assignment.")
            if new_role != current_role and new_role not in DETACHMENT_MANAGER_ROLES:
                raise PermissionDenied("You cannot assign that role within your detachment.")
            save_user()
            return

        if is_docus_clerk(actor):
            if new_role not in DOCUS_CLERK_ROLES:
                raise PermissionDenied("Docus Clerk can only manage unit command accounts.")
            unit = serializer.validated_data.get("unit", serializer.instance.unit)
            if unit and unit.id != actor.unit_id:
                raise PermissionDenied("Docus Clerk can only manage users in their assigned unit.")
            battalion = actor.unit.battalion if actor.unit_id and actor.unit.battalion_id else actor.battalion
            save_user(unit=actor.unit, battalion=battalion)
            return

        if is_detachment_ic(actor):
            detachment = serializer.validated_data.get("detachment", serializer.instance.detachment)
            battalion = serializer.validated_data.get("battalion", serializer.instance.battalion)
            if battalion and battalion != actor.battalion:
                raise PermissionDenied("Cannot move users outside your battalion.")
            if detachment and detachment != actor.detachment:
                raise PermissionDenied("Cannot move users outside your company.")

        save_user()

    def perform_destroy(self, instance):
        actor = self.request.user
        if instance.role == User.Role.CORPS_CMD and not can_manage_corps_commander_account(actor):
            raise PermissionDenied(CORPS_COMMANDER_MANAGEMENT_ERROR)
        instance.delete()

    def check_object_permissions(self, request, obj):
        super().check_object_permissions(request, obj)
        actor = request.user

        if has_global_read_access(actor):
            if actor.role == User.Role.CORPS_CMD and request.method not in permissions.SAFE_METHODS:
                raise PermissionDenied("Corps Commander has read-only command oversight access.")
            return

        if is_battalion_admin(actor):
            if not (
                obj.battalion_id == actor.battalion_id
                or obj.unit and obj.unit.battalion_id == actor.battalion_id
                or obj.detachment and obj.detachment.company.battalion_id == actor.battalion_id
                or obj.company and obj.company.battalion_id == actor.battalion_id
            ):
                raise PermissionDenied("Cannot manage users outside your battalion.")
            if request.method in ("PUT", "PATCH", "DELETE") and obj.role not in BATTALION_ADMIN_ROLES:
                raise PermissionDenied(f"Cannot manage users with role '{obj.role}'.")
        elif is_company_user_manager(actor):
            if not (
                obj.company_id == actor.detachment.company_id
                or obj.detachment_id and obj.detachment.company_id == actor.detachment.company_id
            ):
                raise PermissionDenied("Cannot manage users outside your company.")
            if request.method == "DELETE":
                raise PermissionDenied("Company and platoon commanders cannot delete user accounts.")
        elif getattr(actor, "role", None) == User.Role.DOCUS_CLERK:
            if not actor.unit_id or obj.unit_id != actor.unit_id:
                raise PermissionDenied("Cannot manage users outside your unit.")
            if request.method in ("PUT", "PATCH", "DELETE") and obj.role not in DOCUS_CLERK_ROLES:
                raise PermissionDenied(f"Cannot manage users with role '{obj.role}'.")
        elif is_detachment_user_manager(actor):
            if obj.detachment_id != actor.detachment_id:
                raise PermissionDenied("Cannot manage users outside your detachment.")
            if request.method == "DELETE":
                raise PermissionDenied("Detachment ICs and commanders cannot delete user accounts.")
        elif is_detachment_ic(actor) and request.method in permissions.SAFE_METHODS:
            if obj.detachment_id != actor.detachment_id:
                raise PermissionDenied("Cannot view users outside your detachment.")
        elif request.method in permissions.SAFE_METHODS and actor.battalion_id and obj.battalion_id == actor.battalion_id:
            return
        else:
            raise PermissionDenied("You do not have permission to manage users.")
