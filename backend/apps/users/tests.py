import re
from unittest.mock import patch

import pyotp
from django.core import mail
from django.contrib.auth.tokens import default_token_generator
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework import status
from rest_framework.test import APITestCase

from apps.cases.models import Case
from apps.formations.models import Battalion, Company, Detachment, Unit
from apps.notifications.models import Notification

from .models import EmailOTPLoginChallenge, LoginThrottle, TOTPDevice, User
from .serializers import UserSerializer
from .views import issue_auth_tokens


class UserSerializerOrganizationTests(TestCase):
    def test_company_code_is_exposed_for_company_and_detachment_scopes(self):
        battalion = Battalion.objects.create(name="2 MP BN")
        company = Company.objects.create(battalion=battalion, company="B", name="Bravo Company")
        detachment = Detachment.objects.create(company=company, name="Main Det")
        company_user = User.objects.create_user(
            service_number="000020",
            name="Company User",
            company=company,
            battalion=battalion,
        )
        detachment_user = User.objects.create_user(
            service_number="000021",
            name="Detachment User",
            detachment=detachment,
            battalion=battalion,
        )

        self.assertEqual(UserSerializer(company_user).data["company_code"], "B")
        self.assertEqual(UserSerializer(detachment_user).data["company_code"], "B")


@override_settings(
    TOTP_REQUIRED=False,
    LOGIN_FAILURE_LIMIT=5,
    LOGIN_IP_FAILURE_LIMIT=25,
    LOGIN_FAILURE_WINDOW_MINUTES=15,
    LOGIN_LOCKOUT_MINUTES=15,
)
class LoginThrottleTests(APITestCase):
    def setUp(self):
        self.login_url = reverse("login")
        self.user = User.objects.create_user(
            service_number="000001",
            password="CorrectPass123!",
            name="Test User",
            rank="Sgt",
            must_change_password=False,
        )
        self.security_admin = User.objects.create_superuser(
            service_number="999999",
            password="AdminPass123!",
            name="Security Admin",
        )

    def post_login(self, password, ip_address="10.10.10.10"):
        return self.client.post(
            self.login_url,
            {"service_number": self.user.service_number, "password": password},
            format="json",
            REMOTE_ADDR=ip_address,
        )

    def test_bad_password_locks_account_after_five_attempts(self):
        for _ in range(4):
            response = self.post_login("WrongPass123!")
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        response = self.post_login("WrongPass123!")
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertIn("Too many failed login attempts", response.data["detail"])

        account_throttle = LoginThrottle.objects.get(scope=LoginThrottle.Scope.ACCOUNT)
        self.assertEqual(account_throttle.failed_attempts, 5)
        self.assertIsNotNone(account_throttle.locked_until)

        response = self.post_login("CorrectPass123!")
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

        self.assertTrue(
            Notification.objects.filter(
                recipient=self.security_admin,
                notification_type=Notification.Type.ALERT,
                related_model="LoginThrottle",
            ).exists()
        )

    def test_successful_login_resets_account_failure_counter(self):
        for _ in range(4):
            response = self.post_login("WrongPass123!")
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        response = self.post_login("CorrectPass123!")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        account_throttle = LoginThrottle.objects.get(scope=LoginThrottle.Scope.ACCOUNT)
        self.assertEqual(account_throttle.failed_attempts, 0)
        self.assertIsNone(account_throttle.locked_until)

        for _ in range(4):
            response = self.post_login("WrongPass123!")
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        response = self.post_login("CorrectPass123!")
        self.assertEqual(response.status_code, status.HTTP_200_OK)


@override_settings(
    TOTP_REQUIRED=False,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    FRONTEND_URL="http://frontend.test",
    PASSWORD_RESET_RATE_LIMIT=2,
    PASSWORD_RESET_IP_RATE_LIMIT=20,
    PASSWORD_RESET_RATE_WINDOW_MINUTES=15,
    PASSWORD_RESET_LOCKOUT_MINUTES=15,
    PASSWORD_RESET_CONFIRM_FAILURE_LIMIT=3,
    PASSWORD_RESET_CONFIRM_IP_FAILURE_LIMIT=20,
    PASSWORD_RESET_CONFIRM_WINDOW_MINUTES=15,
    PASSWORD_RESET_CONFIRM_LOCKOUT_MINUTES=15,
)
class PasswordResetTests(APITestCase):
    def setUp(self):
        self.reset_url = reverse("password-reset")
        self.confirm_url = reverse("password-reset-confirm")
        self.user = User.objects.create_user(
            service_number="000010",
            password="OldPass123!",
            name="Reset User",
            rank="Cpl",
            email="reset.user@example.test",
            must_change_password=True,
        )
        email_patcher = patch("apps.common.mail.deliver_email.apply_async")
        self.email_dispatcher = email_patcher.start()
        self.addCleanup(email_patcher.stop)
        commit_patcher = patch(
            "apps.common.mail.transaction.on_commit",
            side_effect=lambda callback: callback(),
        )
        commit_patcher.start()
        self.addCleanup(commit_patcher.stop)

    def queued_email(self):
        return self.email_dispatcher.call_args.kwargs["kwargs"]

    def post_reset(self, identifier="reset.user@example.test", ip_address="10.20.30.40"):
        return self.client.post(
            self.reset_url,
            {"identifier": identifier},
            format="json",
            REMOTE_ADDR=ip_address,
        )

    def post_reset_legacy_email(self, email="reset.user@example.test", ip_address="10.20.30.41"):
        return self.client.post(
            self.reset_url,
            {"email": email},
            format="json",
            REMOTE_ADDR=ip_address,
        )

    def reset_uid_and_token(self):
        return (
            urlsafe_base64_encode(force_bytes(self.user.pk)),
            default_token_generator.make_token(self.user),
        )

    def test_forgot_password_sends_reset_email(self):
        response = self.post_reset()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("password reset instructions", response.data["detail"])
        self.assertEqual(self.email_dispatcher.call_count, 1)
        self.assertIn("http://frontend.test/reset-password/", self.queued_email()["message"])

    def test_forgot_password_accepts_service_number(self):
        response = self.post_reset(self.user.service_number)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("password reset instructions", response.data["detail"])
        self.assertEqual(self.email_dispatcher.call_count, 1)
        self.assertIn("Service number: 000010", self.queued_email()["message"])

    def test_forgot_password_accepts_legacy_email_payload(self):
        response = self.post_reset_legacy_email()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.email_dispatcher.call_count, 1)

    def test_password_reset_link_sets_new_password(self):
        uid, token = self.reset_uid_and_token()
        tokens = issue_auth_tokens(self.user)

        response = self.client.post(
            self.confirm_url,
            {"uid": uid, "token": token, "new_password": "NewPass123!"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("NewPass123!"))
        self.assertFalse(self.user.must_change_password)
        self.assertEqual(
            self.client.post(
                reverse("token-refresh"),
                {"refresh": tokens["refresh"]},
                format="json",
            ).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
        self.assertEqual(self.client.get(reverse("me")).status_code, status.HTTP_401_UNAUTHORIZED)


    def test_forgot_password_is_rate_limited_by_email(self):
        self.assertEqual(self.post_reset().status_code, status.HTTP_200_OK)
        self.assertEqual(self.post_reset().status_code, status.HTTP_200_OK)

        response = self.post_reset()

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertIn("Too many password reset requests", response.data["detail"])
        self.assertEqual(self.email_dispatcher.call_count, 2)

        throttle = LoginThrottle.objects.get(scope=LoginThrottle.Scope.PASSWORD_RESET_EMAIL)
        self.assertEqual(throttle.failed_attempts, 3)
        self.assertIsNotNone(throttle.locked_until)

    def test_invalid_reset_tokens_are_rate_limited(self):
        uid, _ = self.reset_uid_and_token()
        for _ in range(2):
            response = self.client.post(
                self.confirm_url,
                {"uid": uid, "token": "bad-token", "new_password": "NewPass123!"},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        response = self.client.post(
            self.confirm_url,
            {"uid": uid, "token": "bad-token", "new_password": "NewPass123!"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertIn("Too many invalid password reset attempts", response.data["detail"])


@override_settings(
    TOTP_REQUIRED=False,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class UserManagementPermissionTests(APITestCase):
    def setUp(self):
        self.user_list_url = reverse("user-list")
        self.battalion = Battalion.objects.create(name="1 MP BN")
        self.other_battalion = Battalion.objects.create(name="2 MP BN")
        self.unit = Unit.objects.create(name="1 MP BN Unit", battalion=self.battalion)
        self.other_unit = Unit.objects.create(
            name="2 MP BN Unit",
            battalion=self.other_battalion,
        )
        self.company = Company.objects.create(
            battalion=self.battalion,
            company=Company.Company.A,
            name="A Coy",
        )
        self.company_detachment = Detachment.objects.create(
            company=self.company,
            name="A Coy HQ",
        )
        self.company_child_detachment = Detachment.objects.create(
            company=self.company,
            name="A Coy B",
        )
        self.other_same_battalion_company = Company.objects.create(
            battalion=self.battalion,
            company=Company.Company.B,
            name="B Coy",
        )
        self.other_same_battalion_detachment = Detachment.objects.create(
            company=self.other_same_battalion_company,
            name="B Coy HQ",
        )
        self.other_company = Company.objects.create(
            battalion=self.other_battalion,
            company=Company.Company.B,
            name="B Coy",
        )
        self.other_company_detachment = Detachment.objects.create(
            company=self.other_company,
            name="B Coy HQ",
        )
        self.battalion_admin = User.objects.create_user(
            service_number="700001",
            password="AdminPass123!",
            name="Battalion Admin",
            rank="Maj",
            email="bn.admin@example.test",
            role=User.Role.ADMIN,
            battalion=self.battalion,
            must_change_password=False,
        )
        self.company_ic = User.objects.create_user(
            service_number="700002",
            password="IcPass123!",
            name="Company IC",
            rank="Capt",
            email="ic@example.test",
            role=User.Role.DETACHMENT,
            battalion=self.battalion,
            detachment=self.company_detachment,
            must_change_password=False,
        )
        self.company_manager = User.objects.create_user(
            service_number="700003",
            password="TestPass123!",
            name="Company Commander",
            rank="Maj",
            email="company.commander@example.test",
            role=User.Role.COMPANY_CMD,
            battalion=self.battalion,
            detachment=self.company_detachment,
            must_change_password=False,
        )
        self.docus_clerk = User.objects.create_user(
            service_number="700004",
            password="test-password",
            name="Docus Clerk",
            rank="Sgt",
            email="docus@example.test",
            role=User.Role.DOCUS_CLERK,
            unit=self.unit,
            battalion=self.battalion,
            must_change_password=False,
        )

    def user_payload(self, service_number="700100", detachment=None):
        payload = {
            "service_number": service_number,
            "name": "New Personnel",
            "rank": "Cpl",
            "email": f"{service_number}@example.test",
            "role": User.Role.PERSONNEL,
        }
        if detachment:
            payload["detachment"] = detachment.id
        return payload

    def test_ic_coy_cannot_create_users(self):
        self.client.force_authenticate(self.company_ic)

        response = self.client.post(
            self.user_list_url,
            self.user_payload(detachment=self.company_detachment),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(User.objects.filter(service_number="700100").exists())

    def test_battalion_admin_can_create_user_for_own_company(self):
        self.client.force_authenticate(self.battalion_admin)

        response = self.client.post(
            self.user_list_url,
            self.user_payload(detachment=self.company_detachment),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        created = User.objects.get(service_number="700100")
        self.assertEqual(created.battalion, self.battalion)
        self.assertEqual(created.detachment, self.company_detachment)

    def test_battalion_admin_can_create_user_for_unit_accused_in_tasked_case(self):
        Case.objects.create(
            title="Case tasked to battalion",
            tasked_battalion=self.battalion,
            accused_unit=self.other_unit,
        )
        self.client.force_authenticate(self.battalion_admin)

        response = self.client.post(
            self.user_list_url,
            {
                **self.user_payload("700142"),
                "role": User.Role.DOCUS_CLERK,
                "unit": self.other_unit.id,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        created = User.objects.get(service_number="700142")
        self.assertEqual(created.unit, self.other_unit)
        self.assertEqual(created.battalion, self.battalion)

    def test_docus_clerk_can_create_personnel_in_assigned_unit(self):
        self.client.force_authenticate(self.docus_clerk)

        response = self.client.post(
            self.user_list_url,
            {
                **self.user_payload("700120"),
                "unit": self.unit.id,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        created = User.objects.get(service_number="700120")
        self.assertEqual(created.role, User.Role.PERSONNEL)
        self.assertEqual(created.unit, self.unit)
        self.assertEqual(created.battalion, self.battalion)

    def test_docus_clerk_cannot_create_personnel_outside_assigned_unit(self):
        self.client.force_authenticate(self.docus_clerk)

        response = self.client.post(
            self.user_list_url,
            {
                **self.user_payload("700121"),
                "unit": self.other_unit.id,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(User.objects.filter(service_number="700121").exists())

    def test_battalion_admin_can_create_company_scoped_ic_cases_user(self):
        self.client.force_authenticate(self.battalion_admin)

        response = self.client.post(
            self.user_list_url,
            {
                **self.user_payload("700110"),
                "role": User.Role.IC_CASES,
                "company": self.company.id,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        created = User.objects.get(service_number="700110")
        self.assertEqual(created.role, User.Role.IC_CASES)
        self.assertEqual(created.battalion, self.battalion)
        self.assertEqual(created.company, self.company)
        self.assertIsNone(created.detachment)

    def test_battalion_admin_can_create_company_scoped_ic_cases_2ic_user(self):
        self.client.force_authenticate(self.battalion_admin)

        response = self.client.post(
            self.user_list_url,
            {
                **self.user_payload("700133"),
                "role": User.Role.IC_CASES_2IC,
                "company": self.company.id,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        created = User.objects.get(service_number="700133")
        self.assertEqual(created.role, User.Role.IC_CASES_2IC)
        self.assertEqual(created.company, self.company)

    def test_hqs_admin_can_create_so1_ops_account(self):
        hqs_battalion = Battalion.objects.create(
            name="HQS OPs Battalion",
            battalion_type=Battalion.BattalionType.HQS,
        )
        hqs_admin = User.objects.create_user(
            service_number="700130",
            password="AdminPass123!",
            name="HQS Admin",
            role=User.Role.ADMIN,
            battalion=hqs_battalion,
        )
        self.client.force_authenticate(hqs_admin)

        response = self.client.post(
            self.user_list_url,
            {
                **self.user_payload("700131"),
                "role": User.Role.SO1_OPS,
                "battalion": hqs_battalion.id,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        created = User.objects.get(service_number="700131")
        self.assertEqual(created.role, User.Role.SO1_OPS)
        self.assertEqual(created.battalion_id, hqs_battalion.id)

    def test_battalion_admin_cannot_create_so1_ops_account(self):
        self.client.force_authenticate(self.battalion_admin)

        response = self.client.post(
            self.user_list_url,
            {
                **self.user_payload("700132"),
                "role": User.Role.SO1_OPS,
                "battalion": self.battalion.id,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(User.objects.filter(service_number="700132").exists())

    def test_hqs_admin_cannot_create_so1_ops_account_for_non_hqs_battalion(self):
        hqs_battalion = Battalion.objects.create(
            name="HQS OPs Creator Battalion",
            battalion_type=Battalion.BattalionType.HQS,
        )
        hqs_admin = User.objects.create_user(
            service_number="700136",
            password="AdminPass123!",
            name="HQS Admin",
            role=User.Role.ADMIN,
            battalion=hqs_battalion,
        )
        self.client.force_authenticate(hqs_admin)

        response = self.client.post(
            self.user_list_url,
            {
                **self.user_payload("700137"),
                "role": User.Role.SO1_OPS,
                "battalion": self.battalion.id,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("battalion", response.data)
        self.assertFalse(User.objects.filter(service_number="700137").exists())

    def test_so1_ops_cannot_create_so2_ops_account(self):
        hqs_battalion = Battalion.objects.create(
            name="HQS OPs Restriction Battalion",
            battalion_type=Battalion.BattalionType.HQS,
        )
        ops_user = User.objects.create_user(
            service_number="700134",
            password="AdminPass123!",
            name="SO1 OPs",
            role=User.Role.SO1_OPS,
            battalion=hqs_battalion,
        )
        self.client.force_authenticate(ops_user)

        response = self.client.post(
            self.user_list_url,
            {
                **self.user_payload("700135"),
                "role": User.Role.SO2_OPS,
                "battalion": hqs_battalion.id,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(User.objects.filter(service_number="700135").exists())

    def test_so1_ops_can_edit_existing_ops_account_without_reassigning_role(self):
        hqs_battalion = Battalion.objects.create(
            name="HQS OPs Edit Battalion",
            battalion_type=Battalion.BattalionType.HQS,
        )
        ops_user = User.objects.create_user(
            service_number="700138",
            password="AdminPass123!",
            name="SO1 OPs",
            role=User.Role.SO1_OPS,
            battalion=hqs_battalion,
        )
        target = User.objects.create_user(
            service_number="700139",
            password="AdminPass123!",
            name="SO2 OPs",
            role=User.Role.SO2_OPS,
            battalion=hqs_battalion,
        )
        self.client.force_authenticate(ops_user)

        response = self.client.patch(
            reverse("user-detail", args=[target.id]),
            {"name": "Updated SO2 OPs"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        target.refresh_from_db()
        self.assertEqual(target.name, "Updated SO2 OPs")
        self.assertEqual(target.role, User.Role.SO2_OPS)

    def test_so1_ops_cannot_assign_ops_role_to_existing_account(self):
        hqs_battalion = Battalion.objects.create(
            name="HQS OPs Role Assignment Battalion",
            battalion_type=Battalion.BattalionType.HQS,
        )
        ops_user = User.objects.create_user(
            service_number="700140",
            password="AdminPass123!",
            name="SO1 OPs",
            role=User.Role.SO1_OPS,
            battalion=hqs_battalion,
        )
        target = User.objects.create_user(
            service_number="700141",
            password="AdminPass123!",
            name="Personnel User",
            role=User.Role.PERSONNEL,
            battalion=hqs_battalion,
        )
        self.client.force_authenticate(ops_user)

        response = self.client.patch(
            reverse("user-detail", args=[target.id]),
            {"role": User.Role.SO2_OPS},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        target.refresh_from_db()
        self.assertEqual(target.role, User.Role.PERSONNEL)

    def test_battalion_admin_cannot_create_user_for_other_battalion_company(self):
        self.client.force_authenticate(self.battalion_admin)

        response = self.client.post(
            self.user_list_url,
            self.user_payload(detachment=self.other_company_detachment),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(User.objects.filter(service_number="700100").exists())

    def test_company_manager_lists_only_users_in_company_and_child_detachments(self):
        own_user = User.objects.create_user(
            service_number="700101",
            password="TestPass123!",
            name="Own Company User",
            rank="Cpl",
            role=User.Role.PERSONNEL,
            battalion=self.battalion,
            detachment=self.company_child_detachment,
        )
        other_user = User.objects.create_user(
            service_number="700102",
            password="TestPass123!",
            name="Other Company User",
            rank="Cpl",
            role=User.Role.PERSONNEL,
            battalion=self.other_battalion,
            detachment=self.other_company_detachment,
        )
        other_company_user = User.objects.create_user(
            service_number="700106",
            password="TestPass123!",
            name="Other Company User In Same Battalion",
            rank="Cpl",
            role=User.Role.PERSONNEL,
            battalion=self.battalion,
            detachment=self.other_same_battalion_detachment,
        )
        unassigned_user = User.objects.create_user(
            service_number="700107",
            password="TestPass123!",
            name="Unassigned Battalion User",
            rank="Cpl",
            role=User.Role.PERSONNEL,
            battalion=self.battalion,
        )
        self.client.force_authenticate(self.company_manager)

        response = self.client.get(self.user_list_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.data.get("results", response.data)
        listed_ids = {user["id"] for user in results}
        self.assertIn(own_user.id, listed_ids)
        self.assertNotIn(other_user.id, listed_ids)
        self.assertNotIn(other_company_user.id, listed_ids)
        self.assertNotIn(unassigned_user.id, listed_ids)

    def test_company_manager_cannot_move_users_outside_company_or_escalate_roles(self):
        target = User.objects.create_user(
            service_number="700103",
            password="TestPass123!",
            name="Own Company User",
            rank="Cpl",
            role=User.Role.PERSONNEL,
            battalion=self.battalion,
            detachment=self.company_child_detachment,
        )
        self.client.force_authenticate(self.company_manager)

        move_response = self.client.patch(
            reverse("user-detail", args=[target.id]),
            {"detachment": self.other_company_detachment.id},
            format="json",
        )
        self.assertEqual(move_response.status_code, status.HTTP_403_FORBIDDEN)
        target.refresh_from_db()
        self.assertEqual(target.detachment, self.company_child_detachment)

        role_response = self.client.patch(
            reverse("user-detail", args=[target.id]),
            {"role": User.Role.ADMIN},
            format="json",
        )
        self.assertEqual(role_response.status_code, status.HTTP_403_FORBIDDEN)

    def test_detachment_manager_cannot_edit_users_in_another_detachment(self):
        own_user = User.objects.create_user(
            service_number="700104",
            password="TestPass123!",
            name="Own Detachment User",
            rank="Cpl",
            role=User.Role.PERSONNEL,
            battalion=self.battalion,
            detachment=self.company_detachment,
        )
        other_user = User.objects.create_user(
            service_number="700105",
            password="TestPass123!",
            name="Other Detachment User",
            rank="Cpl",
            role=User.Role.PERSONNEL,
            battalion=self.battalion,
            detachment=self.company_child_detachment,
        )
        detachment_commander = User.objects.create_user(
            service_number="700006",
            password="TestPass123!",
            name="Detachment Commander",
            rank="Lt",
            role=User.Role.DET_CMD,
            battalion=self.battalion,
            detachment=self.company_detachment,
        )
        self.client.force_authenticate(detachment_commander)

        response = self.client.get(self.user_list_url)
        results = response.data.get("results", response.data)
        listed_ids = {user["id"] for user in results}
        self.assertIn(own_user.id, listed_ids)
        self.assertNotIn(other_user.id, listed_ids)

        update_response = self.client.patch(
            reverse("user-detail", args=[other_user.id]),
            {"name": "Unauthorized change"},
            format="json",
        )
        self.assertEqual(update_response.status_code, status.HTTP_403_FORBIDDEN)


@override_settings(TOTP_REQUIRED=False)
class MandatoryMfaPolicyTests(APITestCase):
    def setUp(self):
        self.login_url = reverse("login")
        self.user = User.objects.create_user(
            service_number="800001",
            password="CorrectPass123!",
            name="Email OTP User",
            rank="Cpl",
            email="email.otp@example.test",
            mfa_exempt=True,
            email_otp_enabled=True,
            must_change_password=False,
        )
        if hasattr(mail, "outbox"):
            mail.outbox.clear()

    def test_legacy_exempt_and_email_otp_flags_do_not_bypass_totp(self):
        response = self.client.post(
            self.login_url,
            {"service_number": self.user.service_number, "password": "CorrectPass123!"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["requiresEmailOtp"])
        self.assertTrue(response.data["totpSetupRequired"])
        self.assertIn("access", response.data)
        self.assertTrue(response.data["user"]["totp_required"])
        self.assertFalse(response.data["user"]["mfa_exempt"])
        self.assertFalse(response.data["user"]["email_otp_enabled"])

        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
        protected_response = self.client.get(reverse("case-list"))
        self.assertEqual(protected_response.status_code, status.HTTP_403_FORBIDDEN)

        setup_status = self.client.get(reverse("totp-status"))
        self.assertEqual(setup_status.status_code, status.HTTP_200_OK)
        self.assertTrue(setup_status.data["required"])


@override_settings(EMAIL_OTP_CODE_LENGTH=6, EMAIL_OTP_LIFETIME_MINUTES=10)
class SuperuserEmailOTPTests(APITestCase):
    def setUp(self):
        self.login_url = reverse("login")
        self.verify_url = reverse("email-otp-login-verify")
        self.user = User.objects.create_superuser(
            service_number="900001",
            password="CorrectPass123!",
            name="Superuser",
            email="superuser@example.test",
            must_change_password=False,
        )

    def begin_login(self, email="superuser@example.test"):
        self.user.email = email
        self.user.save(update_fields=["email"])
        sent_codes = []

        def capture_code(user, code):
            sent_codes.append(code)
            return True

        with patch("apps.users.views.send_email_otp_login_code", side_effect=capture_code):
            response = self.client.post(
                self.login_url,
                {"service_number": self.user.service_number, "password": "CorrectPass123!"},
                format="json",
            )
        return response, sent_codes

    def test_superuser_login_sends_email_code_without_issuing_tokens(self):
        response, sent_codes = self.begin_login()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["requiresEmailOtp"])
        self.assertFalse(response.data["requiresTotp"])
        self.assertFalse(response.data["totpSetupRequired"])
        self.assertNotIn("access", response.data)
        self.assertNotIn("refresh", response.data)
        self.assertNotIn("user", response.data)
        self.assertEqual(response.data["emailOtpChallenge"]["sent_to"], "su***r@example.test")
        self.assertEqual(len(sent_codes), 1)
        self.assertTrue(EmailOTPLoginChallenge.objects.filter(user=self.user).exists())
        self.assertFalse(TOTPDevice.objects.filter(user=self.user).exists())

    def test_superuser_with_totp_device_still_uses_email_code(self):
        TOTPDevice.objects.create(user=self.user, secret=pyotp.random_base32(), confirmed=True)

        response, _ = self.begin_login()

        self.assertTrue(response.data["requiresEmailOtp"])
        self.assertFalse(response.data["requiresTotp"])
        self.assertNotIn("totpChallenge", response.data)

    def test_superuser_otp_email_sends_are_rate_limited(self):
        first_response, first_codes = self.begin_login()
        second_response, second_codes = self.begin_login()

        self.assertEqual(first_response.status_code, status.HTTP_200_OK)
        self.assertEqual(second_response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(len(first_codes), 1)
        self.assertEqual(second_codes, [])
        self.assertEqual(EmailOTPLoginChallenge.objects.filter(user=self.user).count(), 1)

    def test_email_code_verification_issues_access_and_refresh_tokens(self):
        response, sent_codes = self.begin_login()
        challenge_id = response.data["emailOtpChallenge"]["challenge_id"]

        verified = self.client.post(
            self.verify_url,
            {"challenge_id": challenge_id, "code": sent_codes[0]},
            format="json",
        )

        self.assertEqual(verified.status_code, status.HTTP_200_OK)
        self.assertIn("access", verified.data)
        self.assertIn("refresh", verified.data)
        self.assertIsNotNone(
            EmailOTPLoginChallenge.objects.get(challenge_id=challenge_id).consumed_at
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {verified.data['access']}")
        self.assertEqual(self.client.get(reverse("me")).status_code, status.HTTP_200_OK)

        refreshed = self.client.post(
            reverse("token-refresh"),
            {"refresh": verified.data["refresh"]},
            format="json",
        )
        self.assertEqual(refreshed.status_code, status.HTTP_200_OK)

    def test_superuser_without_email_cannot_fall_back_to_totp_or_password_only(self):
        self.user.email = ""
        self.user.save(update_fields=["email"])

        response = self.client.post(
            self.login_url,
            {"service_number": self.user.service_number, "password": "CorrectPass123!"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertNotIn("access", response.data)
        self.assertFalse(EmailOTPLoginChallenge.objects.filter(user=self.user).exists())

    def test_unverified_superuser_token_cannot_access_protected_endpoints(self):
        tokens = issue_auth_tokens(self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")

        response = self.client.get(reverse("case-list"))

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_admin_login_requires_email_code_and_marks_verified_session(self):
        sent_codes = []

        def capture_code(user, code):
            sent_codes.append(code)
            return True

        with patch("apps.users.admin.send_email_otp_login_code", side_effect=capture_code):
            first_response = self.client.post(
                reverse("admin:login"),
                {
                    "username": self.user.service_number,
                    "password": "CorrectPass123!",
                },
            )
            self.assertEqual(first_response.status_code, status.HTTP_200_OK)
            self.assertEqual(len(sent_codes), 1)

            second_response = self.client.post(
                reverse("admin:login"),
                {
                    "username": self.user.service_number,
                    "password": "CorrectPass123!",
                    "email_otp_code": sent_codes[0],
                },
            )

        self.assertEqual(second_response.status_code, status.HTTP_302_FOUND)
        self.assertEqual(self.client.session.get("mfa_method"), "email_otp")
        self.assertEqual(self.client.get(reverse("me")).status_code, status.HTTP_200_OK)
        self.assertTrue(
            EmailOTPLoginChallenge.objects.filter(
                user=self.user,
                consumed_at__isnull=False,
            ).exists()
        )

        self.client.logout()
        self.client.force_login(self.user)
        blocked = self.client.get(reverse("admin:index"))
        self.assertEqual(blocked.status_code, status.HTTP_302_FOUND)
        self.assertTrue(blocked.url.endswith("/admin/login/"))
        self.assertNotIn("_auth_user_id", self.client.session)


@override_settings(
    TOTP_REQUIRED=True,
    TOTP_CODE_WINDOW=1,
    TOTP_LOCKOUT_MINUTES=15,
)
class TOTPSetupTests(APITestCase):
    def setUp(self):
        self.login_url = reverse("login")
        self.login_verify_url = reverse("totp-login-verify")
        self.setup_url = reverse("totp-setup")
        self.confirm_url = reverse("totp-setup-confirm")
        self.user = User.objects.create_user(
            service_number="000002",
            password="CorrectPass123!",
            name="MFA User",
            rank="Cpl",
            must_change_password=False,
        )

    def authenticate_for_setup(self):
        response = self.client.post(
            self.login_url,
            {"service_number": self.user.service_number, "password": "CorrectPass123!"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["totpSetupRequired"])
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
        return response

    def test_pending_setup_reuses_secret_until_regenerated(self):
        self.authenticate_for_setup()

        first = self.client.post(self.setup_url, {}, format="json")
        self.assertEqual(first.status_code, status.HTTP_200_OK)

        second = self.client.post(self.setup_url, {}, format="json")
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(second.data["secret"], first.data["secret"])

        regenerated = self.client.post(self.setup_url, {"regenerate": True}, format="json")
        self.assertEqual(regenerated.status_code, status.HTTP_200_OK)
        self.assertNotEqual(regenerated.data["secret"], first.data["secret"])

        device = TOTPDevice.objects.get(user=self.user)
        self.assertFalse(device.confirmed)
        self.assertEqual(device.failed_attempts, 0)

    def test_current_setup_code_confirms_totp_and_issues_full_tokens(self):
        self.authenticate_for_setup()
        setup = self.client.post(self.setup_url, {}, format="json")
        self.assertEqual(setup.status_code, status.HTTP_200_OK)

        code = pyotp.TOTP(setup.data["secret"]).now()
        response = self.client.post(self.confirm_url, {"code": code}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["totpSetupRequired"])
        self.assertTrue(response.data["user"]["totp_configured"])

        device = TOTPDevice.objects.get(user=self.user)
        self.assertTrue(device.confirmed)
        self.assertEqual(device.failed_attempts, 0)

    def test_invalid_totp_secret_returns_bad_request(self):
        TOTPDevice.objects.create(
            user=self.user,
            secret="not-valid-base32!",
            confirmed=True,
        )

        login = self.client.post(
            self.login_url,
            {"service_number": self.user.service_number, "password": "CorrectPass123!"},
            format="json",
        )
        self.assertEqual(login.status_code, status.HTTP_200_OK)

        response = self.client.post(
            self.login_verify_url,
            {
                "challenge_id": login.data["totpChallenge"]["challenge_id"],
                "code": "123456",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["detail"],
            "Authenticator setup is invalid. Ask a superuser to reset MFA for this account.",
        )


@override_settings(TOTP_REQUIRED=False)
class JWTSessionRevocationTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            service_number="000099",
            password="CorrectPass123!",
            name="Session User",
            rank="Sgt",
            must_change_password=False,
        )
        self.tokens = issue_auth_tokens(self.user)

    def test_logout_revokes_refresh_and_access_tokens(self):
        self.client.credentials()
        response = self.client.post(
            reverse("logout"),
            {"refresh": self.tokens["refresh"]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.client.post(
                reverse("token-refresh"),
                {"refresh": self.tokens["refresh"]},
                format="json",
            ).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.tokens['access']}")
        self.assertEqual(self.client.get(reverse("me")).status_code, status.HTTP_401_UNAUTHORIZED)

    def test_rotating_refresh_token_blacklists_the_previous_token(self):
        response = self.client.post(
            reverse("token-refresh"),
            {"refresh": self.tokens["refresh"]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("refresh", response.data)
        self.assertEqual(
            self.client.post(
                reverse("token-refresh"),
                {"refresh": self.tokens["refresh"]},
                format="json",
            ).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

    def test_password_change_invalidates_existing_tokens(self):
        self.user.set_password("UpdatedPass123!")
        self.user.save(update_fields=["password"])

        self.assertEqual(
            self.client.post(
                reverse("token-refresh"),
                {"refresh": self.tokens["refresh"]},
                format="json",
            ).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.tokens['access']}")
        self.assertEqual(self.client.get(reverse("me")).status_code, status.HTTP_401_UNAUTHORIZED)

    def test_administrator_mfa_reset_invalidates_existing_access_tokens(self):
        administrator = User.objects.create_superuser(
            service_number="000098",
            password="AdminPass123!",
            name="Security Administrator",
        )
        TOTPDevice.objects.create(user=self.user, secret="JBSWY3DPEHPK3PXP")
        self.client.force_authenticate(user=administrator)

        response = self.client.post(
            reverse("user-totp-reset", kwargs={"pk": self.user.pk}),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.client.force_authenticate(user=None)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.tokens['access']}")
        self.assertEqual(self.client.get(reverse("me")).status_code, status.HTTP_401_UNAUTHORIZED)
