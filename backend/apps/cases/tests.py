import json
import shutil
import tempfile
from unittest.mock import MagicMock, patch

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.test import APIClient

from apps.formations.models import Battalion, Company, Detachment, Formation, Unit
from apps.notifications.models import Notification
from apps.users.models import User
from mpims.health import readiness_check
from .models import (
    Case,
    CaseAttachment,
    CaseBrief,
    CaseComment,
    CaseNumberSequence,
    InvestigationTeam,
)
from .uploads import UploadScanUnavailable, validate_case_upload


class ReadinessCheckTests(SimpleTestCase):
    def test_ready_when_database_and_cache_are_available(self):
        stored_values = {}

        with (
            patch("mpims.health.connection.ensure_connection"),
            patch(
                "mpims.health.cache.set",
                side_effect=lambda key, value, timeout: stored_values.__setitem__(key, value),
            ),
            patch(
                "mpims.health.cache.get",
                side_effect=lambda key: stored_values.get(key),
            ),
        ):
            response = readiness_check(RequestFactory().get("/api/health/ready/"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content), {
            "status": "ok",
            "checks": {"database": "ok", "cache": "ok"},
        })

    def test_not_ready_when_a_dependency_is_unavailable(self):
        with (
            patch(
                "mpims.health.connection.ensure_connection",
                side_effect=OSError("database unavailable"),
            ),
            patch("mpims.health.cache.set", return_value=True),
            patch("mpims.health.cache.get", return_value="not-the-probe-token"),
            self.assertLogs("mpims.health", level="ERROR"),
        ):
            response = readiness_check(RequestFactory().get("/api/health/ready/"))

        self.assertEqual(response.status_code, 503)
        self.assertEqual(json.loads(response.content)["status"], "unavailable")
        self.assertEqual(
            json.loads(response.content)["checks"]["database"],
            "unavailable",
        )


class CaseUploadValidationTests(SimpleTestCase):
    @override_settings(CASE_DOCUMENT_MAX_UPLOAD_BYTES=1024, CASE_UPLOAD_CLAMAV_ENABLED=False)
    def test_accepts_pdf_signature_and_normalizes_filename(self):
        upload = SimpleUploadedFile(
            "sensitive name.pdf",
            b"%PDF-1.7\nvalid test content",
            content_type="application/pdf",
        )

        validate_case_upload(upload, field_name="file", allowed_extensions={".pdf"})

        self.assertEqual(upload.name, "sensitive-name.pdf")

    @override_settings(CASE_DOCUMENT_MAX_UPLOAD_BYTES=1024, CASE_UPLOAD_CLAMAV_ENABLED=False)
    def test_rejects_extension_signature_mismatch(self):
        upload = SimpleUploadedFile(
            "payload.pdf",
            b"not a PDF",
            content_type="application/pdf",
        )

        with self.assertRaises(serializers.ValidationError):
            validate_case_upload(upload, field_name="file", allowed_extensions={".pdf"})

    @override_settings(CASE_DOCUMENT_MAX_UPLOAD_BYTES=1024, CASE_UPLOAD_CLAMAV_ENABLED=False)
    def test_rejects_mismatched_mime_type(self):
        upload = SimpleUploadedFile(
            "document.pdf",
            b"%PDF-1.7\nvalid test content",
            content_type="image/png",
        )

        with self.assertRaises(serializers.ValidationError):
            validate_case_upload(upload, field_name="file", allowed_extensions={".pdf"})

    @override_settings(CASE_DOCUMENT_MAX_UPLOAD_BYTES=1024, CASE_UPLOAD_CLAMAV_ENABLED=False)
    def test_rejects_extension_outside_field_allowlist(self):
        upload = SimpleUploadedFile(
            "document.png",
            b"%PDF-1.7\nvalid test content",
            content_type="application/pdf",
        )

        with self.assertRaises(serializers.ValidationError):
            validate_case_upload(upload, field_name="file", allowed_extensions={".pdf"})

    @override_settings(CASE_DOCUMENT_MAX_UPLOAD_BYTES=8, CASE_UPLOAD_CLAMAV_ENABLED=False)
    def test_rejects_oversized_upload(self):
        upload = SimpleUploadedFile(
            "large.pdf",
            b"%PDF-1.4\ncontent",
            content_type="application/pdf",
        )

        with self.assertRaises(serializers.ValidationError):
            validate_case_upload(upload, field_name="file", allowed_extensions={".pdf"})

    @override_settings(
        CASE_DOCUMENT_MAX_UPLOAD_BYTES=1024,
        CASE_UPLOAD_CLAMAV_ENABLED=True,
        CASE_UPLOAD_CLAMAV_HOST="localhost",
        CASE_UPLOAD_CLAMAV_PORT=3310,
        CASE_UPLOAD_CLAMAV_TIMEOUT=1,
    )
    @patch("apps.cases.uploads.socket.create_connection")
    def test_rejects_malware_reported_by_clamav(self, create_connection):
        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.recv.return_value = b"stream: Eicar-Test-Signature FOUND\0"
        create_connection.return_value = connection
        upload = SimpleUploadedFile(
            "document.pdf",
            b"%PDF-1.7\nvalid test content",
            content_type="application/pdf",
        )

        with self.assertRaises(serializers.ValidationError):
            validate_case_upload(upload, field_name="file", allowed_extensions={".pdf"})

    @override_settings(
        CASE_DOCUMENT_MAX_UPLOAD_BYTES=1024,
        CASE_UPLOAD_CLAMAV_ENABLED=True,
        CASE_UPLOAD_CLAMAV_HOST="localhost",
        CASE_UPLOAD_CLAMAV_PORT=3310,
        CASE_UPLOAD_CLAMAV_TIMEOUT=1,
    )
    @patch("apps.cases.uploads.socket.create_connection", side_effect=OSError("offline"))
    def test_rejects_upload_when_configured_scanner_is_unavailable(self, _create_connection):
        upload = SimpleUploadedFile(
            "document.pdf",
            b"%PDF-1.7\nvalid test content",
            content_type="application/pdf",
        )

        with self.assertRaises(UploadScanUnavailable):
            validate_case_upload(upload, field_name="file", allowed_extensions={".pdf"})


class CaseApiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.formation = Formation.objects.create(name="1st Formation")
        cls.battalion = Battalion.objects.create(
            name="HQS Battalion",
            battalion_type=Battalion.BattalionType.HQS,
            formation=cls.formation,
        )
        cls.unit = Unit.objects.create(
            name="1 KR BN",
            battalion=cls.battalion,
            formation=cls.formation,
            service=Unit.Service.KA,
        )
        cls.special_battalion = Battalion.objects.create(
            name="Special Investigation Battalion",
            battalion_type=Battalion.BattalionType.SPECIAL,
            formation=cls.formation,
        )
        cls.special_admin = User.objects.create_user(
            service_number="200001",
            password="testpass",
            name="Special Admin",
            rank="Major",
            role=User.Role.ADMIN,
            battalion=cls.special_battalion,
        )
        cls.investigator = User.objects.create_user(
            service_number="200002",
            password="testpass",
            name="Case Investigator",
            rank="Captain",
            role=User.Role.INVESTIGATOR,
            battalion=cls.special_battalion,
        )
        cls.team_member = User.objects.create_user(
            service_number="200003",
            password="testpass",
            name="Team Member",
            rank="Sergeant",
            role=User.Role.INVESTIGATOR,
            battalion=cls.special_battalion,
        )
        cls.team = InvestigationTeam.objects.create(
            name="Alpha Team",
            battalion=cls.special_battalion,
            team_ic=cls.team_member,
        )
        cls.team.members.set([cls.team_member])
        cls.superuser = User.objects.create_superuser(
            service_number="000001",
            password="testpass",
            name="Super User",
        )
        cls.corps_commander = User.objects.create_user(
            service_number="100001",
            password="testpass",
            name="Corps Commander",
            rank="Brigadier",
            role=User.Role.CORPS_CMD,
        )

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(user=self.superuser)

    def test_co_comment_notifies_scoped_recipients_and_allows_replies(self):
        company = Company.objects.create(
            battalion=self.battalion,
            company=Company.Company.A,
            name="Comment Company",
        )
        other_company = Company.objects.create(
            battalion=self.battalion,
            company=Company.Company.B,
            name="Other Comment Company",
        )
        co = User.objects.create_user(
            "410001",
            "test-password",
            name="Battalion CO",
            role=User.Role.CO,
            battalion=self.battalion,
        )
        battalion_admin = User.objects.create_user(
            "410002",
            "test-password",
            name="Battalion Admin",
            role=User.Role.ADMIN,
            battalion=self.battalion,
        )
        company_ic_cases = User.objects.create_user(
            "410003",
            "test-password",
            name="Company IC Cases",
            role=User.Role.IC_CASES,
            battalion=self.battalion,
            company=company,
        )
        company_oc = User.objects.create_user(
            "410004",
            "test-password",
            name="Company OC",
            role=User.Role.OC,
            battalion=self.battalion,
            company=company,
        )
        battalion_two_ic = User.objects.create_user(
            "410005",
            "test-password",
            name="Battalion 2IC",
            role=User.Role.TWO_IC,
            battalion=self.battalion,
        )
        other_company_oc = User.objects.create_user(
            "410006",
            "test-password",
            name="Other Company OC",
            role=User.Role.OC,
            battalion=self.battalion,
            company=other_company,
        )
        investigator = User.objects.create_user(
            "410007",
            "test-password",
            name="Assigned Investigator",
            role=User.Role.INVESTIGATOR,
            battalion=self.battalion,
            company=company,
        )
        case = Case.objects.create(
            title="Company comment case",
            tasked_company=company,
            assigned_to=investigator,
            status=Case.Status.PENDING,
            created_by=co,
        )
        url = reverse("case-command-comments", args=[case.pk])

        self.client.force_authenticate(user=co)
        response = self.client.post(url, {"body": "Review the outstanding evidence."}, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        comment = CaseComment.objects.get(case=case)
        self.assertEqual(comment.author_id, co.pk)
        self.assertEqual(comment.body, "Review the outstanding evidence.")

        self.assertSetEqual(
            set(
                Notification.objects.filter(related_model="case_comment", related_id=comment.pk)
                .values_list("recipient_id", flat=True)
            ),
            {battalion_admin.pk, company_ic_cases.pk, company_oc.pk, investigator.pk},
        )
        notification = Notification.objects.get(recipient=company_oc, related_id=comment.pk)
        self.assertEqual(notification.related_case_id, case.pk)

        self.client.force_authenticate(user=company_oc)
        thread_response = self.client.get(url)
        self.assertEqual(thread_response.status_code, status.HTTP_200_OK)
        self.assertEqual(thread_response.data["comments"][0]["body"], comment.body)
        self.assertFalse(thread_response.data["can_create"])
        reply_response = self.client.post(
            url,
            {"body": "The company has started the evidence review.", "parent": comment.pk},
            format="json",
        )
        self.assertEqual(reply_response.status_code, status.HTTP_201_CREATED, reply_response.data)
        reply_notification = Notification.objects.get(
            recipient=co,
            related_model="case_comment_reply",
            related_id=reply_response.data["id"],
        )
        self.assertEqual(reply_notification.related_case_id, case.pk)

        original_notification = Notification.objects.get(
            recipient=company_oc,
            related_model="case_comment",
            related_id=comment.pk,
        )
        mark_read_response = self.client.post(
            reverse("notification-mark-read", args=[original_notification.pk])
        )
        self.assertEqual(mark_read_response.status_code, status.HTTP_200_OK)
        original_notification.refresh_from_db()
        self.assertTrue(original_notification.is_read)
        self.assertIsNotNone(original_notification.read_at)

        self.client.force_authenticate(user=co)
        co_thread_response = self.client.get(url)
        self.assertEqual(co_thread_response.status_code, status.HTTP_200_OK)
        co_comment = next(
            item for item in co_thread_response.data["comments"]
            if item["id"] == comment.pk
        )
        receipt = next(
            item for item in co_comment["read_receipts"]
            if item["recipient"] == "Company OC"
        )
        self.assertTrue(receipt["is_read"])
        self.assertIsNotNone(receipt["read_at"])

        self.client.force_authenticate(user=other_company_oc)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_404_NOT_FOUND)

        self.client.force_authenticate(user=investigator)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_200_OK)
        case.status = Case.Status.CLOSED
        case.save(update_fields=["status"])
        self.assertEqual(self.client.get(url).status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(user=battalion_two_ic)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_403_FORBIDDEN)

    def test_detachment_comment_scope_and_cross_case_reply_are_restricted(self):
        company = Company.objects.create(
            battalion=self.battalion,
            company=Company.Company.A,
            name="Detachment Comment Company",
        )
        detachment = Detachment.objects.create(company=company, name="Comment Detachment")
        co = User.objects.create_user(
            "420001",
            "test-password",
            name="Comment Battalion CO",
            role=User.Role.CO,
            battalion=self.battalion,
        )
        detachment_ic = User.objects.create_user(
            "420002",
            "test-password",
            name="Detachment IC",
            role=User.Role.DETACHMENT,
            battalion=self.battalion,
            detachment=detachment,
        )
        detachment_commander = User.objects.create_user(
            "420003",
            "test-password",
            name="Detachment Commander",
            role=User.Role.DET_CMD,
            battalion=self.battalion,
            detachment=detachment,
        )
        detachment_ic_cases = User.objects.create_user(
            "420005",
            "test-password",
            name="Detachment IC Cases",
            role=User.Role.IC_CASES,
            battalion=self.battalion,
            detachment=detachment,
        )
        company_oc = User.objects.create_user(
            "420004",
            "test-password",
            name="Parent Company OC",
            role=User.Role.OC,
            battalion=self.battalion,
            company=company,
        )
        case = Case.objects.create(
            title="Detachment comment case",
            tasked_company=company,
            tasked_detachment=detachment,
            status=Case.Status.TASKED,
            created_by=co,
        )
        other_case = Case.objects.create(title="Different case", created_by=co)
        other_comment = CaseComment.objects.create(
            case=other_case,
            author=co,
            body="A different case thread.",
        )
        url = reverse("case-command-comments", args=[case.pk])

        self.client.force_authenticate(user=co)
        comment_response = self.client.post(
            url,
            {"body": "Detachment-specific direction."},
            format="json",
        )
        self.assertEqual(comment_response.status_code, status.HTTP_201_CREATED, comment_response.data)
        comment = CaseComment.objects.get(pk=comment_response.data["id"])

        self.client.force_authenticate(user=detachment_ic)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_200_OK)
        reply_response = self.client.post(
            url,
            {"body": "Acknowledged.", "parent": comment.pk},
            format="json",
        )
        self.assertEqual(reply_response.status_code, status.HTTP_201_CREATED, reply_response.data)
        recipients = set(
            Notification.objects.filter(
                related_model="case_comment",
                related_id=comment.pk,
            ).values_list("recipient_id", flat=True)
        )
        self.assertIn(detachment_ic_cases.pk, recipients)
        self.assertIn(detachment_ic.pk, recipients)
        self.assertIn(detachment_commander.pk, recipients)
        self.assertNotIn(company_oc.pk, recipients)

        self.client.force_authenticate(user=detachment_commander)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_200_OK)

        self.client.force_authenticate(user=detachment_ic_cases)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_200_OK)

        self.client.force_authenticate(user=company_oc)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(user=detachment_ic)
        cross_case_reply = self.client.post(
            url,
            {"body": "Cross-case reply.", "parent": other_comment.pk},
            format="json",
        )
        self.assertEqual(cross_case_reply.status_code, status.HTTP_400_BAD_REQUEST)

        self.client.force_authenticate(user=company_oc)
        unauthorized_top_level = self.client.post(
            url,
            {"body": "A company user cannot create a CO comment."},
            format="json",
        )
        self.assertEqual(unauthorized_top_level.status_code, status.HTTP_403_FORBIDDEN)

    def test_battalion_comment_reaches_hob_and_battalion_command_roles(self):
        co = User.objects.create_user(
            "430001",
            "test-password",
            name="Battalion Comment CO",
            role=User.Role.CO,
            battalion=self.battalion,
        )
        case = Case.objects.create(
            title="Battalion-level comment case",
            tasked_battalion=self.battalion,
            status=Case.Status.TASKED,
            created_by=co,
        )
        url = reverse("case-command-comments", args=[case.pk])
        self.client.force_authenticate(user=co)
        post_response = self.client.post(
            url,
            {"body": "Battalion direction."},
            format="json",
        )
        self.assertEqual(post_response.status_code, status.HTTP_201_CREATED, post_response.data)

        for index, role in enumerate(
            [User.Role.TWO_IC, User.Role.ADJ, User.Role.HOB, User.Role.OC],
            start=1,
        ):
            command_user = User.objects.create_user(
                f"43000{index + 1}",
                "test-password",
                name=f"Battalion {role} User",
                role=role,
                battalion=self.battalion,
            )
            self.client.force_authenticate(user=command_user)
            response = self.client.get(url)
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
            self.assertEqual(len(response.data["comments"]), 1)

    def test_case_list_filters_status_and_criminal_offence_type(self):
        Case.objects.create(
            title="Court Martial case",
            status=Case.Status.NEW,
            criminal_offence_type=Case.CriminalOffenceType.COURT_MARTIAL,
            created_by=self.superuser,
        )
        Case.objects.create(
            title="DCI pending case",
            status=Case.Status.PENDING,
            criminal_offence_type=Case.CriminalOffenceType.DCI_CIV,
            created_by=self.superuser,
        )
        Case.objects.create(
            title="DCI new case",
            status=Case.Status.NEW,
            criminal_offence_type=Case.CriminalOffenceType.DCI_CIV,
            created_by=self.superuser,
        )

        pending_response = self.client.get(
            reverse("case-list"),
            {"status": Case.Status.PENDING, "page_size": 1},
        )
        court_martial_response = self.client.get(
            reverse("case-list"),
            {"criminal_offence_type": Case.CriminalOffenceType.COURT_MARTIAL, "page_size": 1},
        )
        combined_response = self.client.get(
            reverse("case-list"),
            {
                "status": Case.Status.NEW,
                "criminal_offence_type": Case.CriminalOffenceType.DCI_CIV,
                "page_size": 1,
            },
        )

        self.assertEqual(pending_response.status_code, status.HTTP_200_OK)
        self.assertEqual(pending_response.data["count"], 1)
        self.assertEqual(court_martial_response.data["count"], 1)
        self.assertEqual(combined_response.data["count"], 1)

    def test_unit_viewer_can_see_cases_submitted_by_their_unit(self):
        submitted_case = Case.objects.create(
            title="Served case submitted by unit",
            status=Case.Status.SERVED,
            submitting_unit=self.unit,
            tasked_battalion=self.special_battalion,
            created_by=self.superuser,
        )
        unrelated_unit = Unit.objects.create(
            name="2 KR BN",
            battalion=self.battalion,
            formation=self.formation,
            service=Unit.Service.KA,
        )
        unrelated_case = Case.objects.create(
            title="Case assigned to another accused unit",
            status=Case.Status.SERVED,
            submitting_unit=self.unit,
            accused_unit=unrelated_unit,
            tasked_battalion=self.special_battalion,
            created_by=self.superuser,
        )
        unit_viewer = User.objects.create_user(
            "300003",
            "test-password",
            name="Docus Clerk",
            role=User.Role.DOCUS_CLERK,
            unit=self.unit,
        )
        self.client.force_authenticate(user=unit_viewer)

        response = self.client.get(reverse("case-list"), {"status": Case.Status.SERVED})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(
            [case["id"] for case in response.data["results"]],
            [submitted_case.id],
        )
        self.assertNotIn(unrelated_case.id, [case["id"] for case in response.data["results"]])
        self.assertEqual(response.data["results"][0]["accused_unit_name"], self.unit.name)

    def test_detachment_ic_can_see_cases_tasked_to_their_detachment_only(self):
        company = Company.objects.create(
            battalion=self.battalion,
            company=Company.Company.A,
            name="A Company",
        )
        other_company = Company.objects.create(
            battalion=self.battalion,
            company=Company.Company.B,
            name="B Company",
        )
        detachment = Detachment.objects.create(company=company, name="Alpha Detachment")
        user = User.objects.create_user(
            "300004",
            "test-password",
            name="Detachment IC",
            role=User.Role.DETACHMENT,
            battalion=self.battalion,
            detachment=detachment,
        )
        own_detachment_case = Case.objects.create(
            title="Case tasked to own detachment",
            tasked_company=company,
            tasked_detachment=detachment,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        company_case = Case.objects.create(
            title="Company-level case",
            tasked_company=company,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        sibling_detachment = Detachment.objects.create(company=company, name="Bravo Detachment")
        sibling_detachment_case = Case.objects.create(
            title="Sibling-detachment case",
            tasked_company=company,
            tasked_detachment=sibling_detachment,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        unrelated_case = Case.objects.create(
            title="Other-company case",
            tasked_company=other_company,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=user)

        response = self.client.get(reverse("case-list"))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["id"], own_detachment_case.id)
        visible_ids = [case["id"] for case in response.data["results"]]
        self.assertNotIn(company_case.id, visible_ids)
        self.assertNotIn(sibling_detachment_case.id, visible_ids)
        self.assertNotIn(unrelated_case.id, visible_ids)

    def test_company_command_can_see_company_and_child_detachment_cases(self):
        company = Company.objects.create(
            battalion=self.battalion,
            company=Company.Company.A,
            name="A Company",
        )
        other_company = Company.objects.create(
            battalion=self.battalion,
            company=Company.Company.B,
            name="B Company",
        )
        own_detachment = Detachment.objects.create(company=company, name="Alpha Detachment")
        child_detachment = Detachment.objects.create(company=company, name="Bravo Detachment")
        other_detachment = Detachment.objects.create(company=other_company, name="Other Detachment")
        company_commander = User.objects.create_user(
            "300005",
            "test-password",
            name="Company Commander",
            role=User.Role.COMPANY_CMD,
            battalion=self.battalion,
            detachment=own_detachment,
        )
        company_case = Case.objects.create(
            title="Company-level case",
            tasked_company=company,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        child_case = Case.objects.create(
            title="Child-detachment case",
            tasked_company=company,
            tasked_detachment=child_detachment,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        unrelated_case = Case.objects.create(
            title="Other-company case",
            tasked_company=other_company,
            tasked_detachment=other_detachment,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=company_commander)

        response = self.client.get(reverse("case-list"))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        visible_ids = {case["id"] for case in response.data["results"]}
        self.assertEqual(response.data["count"], 2)
        self.assertEqual(visible_ids, {company_case.id, child_case.id})
        self.assertNotIn(unrelated_case.id, visible_ids)

    def test_company_ic_cases_can_view_and_assign_only_company_cases(self):
        company = Company.objects.create(
            battalion=self.battalion,
            company=Company.Company.A,
            name="IC Cases Company",
        )
        other_company = Company.objects.create(
            battalion=self.battalion,
            company=Company.Company.B,
            name="Other IC Cases Company",
        )
        ic_cases_user = User.objects.create_user(
            "300006",
            "test-password",
            name="Company IC Cases",
            role=User.Role.IC_CASES,
            battalion=self.battalion,
            company=company,
        )
        investigator = User.objects.create_user(
            "300007",
            "test-password",
            name="Company Investigator",
            role=User.Role.INVESTIGATOR,
            battalion=self.battalion,
            company=company,
        )
        company_case = Case.objects.create(
            title="IC Cases company case",
            tasked_company=company,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        unrelated_case = Case.objects.create(
            title="Other company case",
            tasked_company=other_company,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=ic_cases_user)

        list_response = self.client.get(reverse("case-list"))
        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        self.assertEqual(list_response.data["count"], 1)
        self.assertEqual(list_response.data["results"][0]["id"], company_case.id)

        assign_response = self.client.patch(
            reverse("case-detail", args=[company_case.id]),
            {
                "assigned_to": investigator.id,
                "tasking_letter": SimpleUploadedFile(
                    "company-assignment.pdf",
                    b"%PDF-1.4\ncompany assignment",
                    content_type="application/pdf",
                ),
                "tasking_no": "COMPANY/001/2026",
                "tasking_date": timezone.now().isoformat(),
            },
            format="multipart",
        )
        self.assertEqual(assign_response.status_code, status.HTTP_200_OK, assign_response.data)
        company_case.refresh_from_db()
        self.assertEqual(company_case.assigned_to_id, investigator.id)

        unrelated_response = self.client.patch(
            reverse("case-detail", args=[unrelated_case.id]),
            {"assigned_to": investigator.id},
            format="json",
        )
        self.assertEqual(unrelated_response.status_code, status.HTTP_404_NOT_FOUND)

    def test_ic_cases_2ic_can_task_normal_battalion_case_to_company_with_documents(self):
        normal_battalion = Battalion.objects.create(
            name="Normal Tasking Battalion",
            battalion_type=Battalion.BattalionType.NORMAL,
            formation=self.formation,
        )
        company = Company.objects.create(
            battalion=normal_battalion,
            company=Company.Company.A,
            name="Tasking Company",
        )
        ic_cases_2ic = User.objects.create_user(
            "300008",
            "test-password",
            name="2IC Cases",
            role=User.Role.IC_CASES_2IC,
            battalion=normal_battalion,
        )
        case = Case.objects.create(
            title="Normal battalion company tasking",
            tasked_battalion=normal_battalion,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=ic_cases_2ic)

        response = self.client.patch(
            reverse("case-detail", args=[case.pk]),
            {
                "tasked_company": str(company.pk),
                "tasking_letter": SimpleUploadedFile(
                    "company-tasking.pdf",
                    b"%PDF-1.4\ncompany tasking",
                    content_type="application/pdf",
                ),
                "tasking_no": "COMPANY/002/2026",
                "tasking_date": timezone.now().isoformat(),
                "status": Case.Status.TASKED,
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        case.refresh_from_db()
        self.assertEqual(case.tasked_company_id, company.pk)

    def test_ic_cases_2ic_cannot_task_company_without_tasking_documents(self):
        normal_battalion = Battalion.objects.create(
            name="Normal Battalion Missing Docs",
            battalion_type=Battalion.BattalionType.NORMAL,
            formation=self.formation,
        )
        company = Company.objects.create(
            battalion=normal_battalion,
            company=Company.Company.A,
            name="Missing Docs Company",
        )
        ic_cases_2ic = User.objects.create_user(
            "300009",
            "test-password",
            name="2IC Cases Missing Docs",
            role=User.Role.IC_CASES_2IC,
            battalion=normal_battalion,
        )
        case = Case.objects.create(
            title="Normal battalion tasking requires documents",
            tasked_battalion=normal_battalion,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=ic_cases_2ic)

        response = self.client.patch(
            reverse("case-detail", args=[case.pk]),
            {"tasked_company": str(company.pk)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("tasking_letter", response.data)
        self.assertIn("tasking_no", response.data)
        self.assertIn("tasking_date", response.data)

    def test_company_ic_cases_2ic_can_update_only_own_company_cases(self):
        company = Company.objects.create(
            battalion=self.special_battalion,
            company=Company.Company.A,
            name="2IC Cases A Company",
        )
        other_company = Company.objects.create(
            battalion=self.special_battalion,
            company=Company.Company.B,
            name="2IC Cases B Company",
        )
        user = User.objects.create_user(
            "300012",
            "test-password",
            name="Company 2IC Cases",
            role=User.Role.IC_CASES_2IC,
            battalion=self.special_battalion,
            company=company,
        )
        own_investigator = User.objects.create_user(
            "300014",
            "test-password",
            name="A Company Investigator",
            role=User.Role.INVESTIGATOR,
            battalion=self.special_battalion,
            company=company,
        )
        other_investigator = User.objects.create_user(
            "300015",
            "test-password",
            name="B Company Investigator",
            role=User.Role.INVESTIGATOR,
            battalion=self.special_battalion,
            company=other_company,
        )
        own_case = Case.objects.create(
            title="A company case",
            tasked_company=company,
            assigned_to=own_investigator,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        other_case = Case.objects.create(
            title="B company case",
            tasked_company=other_company,
            assigned_to=other_investigator,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        cross_assigned_case = Case.objects.create(
            title="B company case assigned to A company investigator",
            tasked_company=other_company,
            assigned_to=own_investigator,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=user)

        own_response = self.client.patch(
            reverse("case-detail", args=[own_case.pk]),
            {"remarks": "Updated by company 2IC Cases."},
            format="json",
        )
        other_response = self.client.patch(
            reverse("case-detail", args=[other_case.pk]),
            {"remarks": "Should not be permitted."},
            format="json",
        )
        cross_assigned_response = self.client.patch(
            reverse("case-detail", args=[cross_assigned_case.pk]),
            {"remarks": "Should not be permitted."},
            format="json",
        )

        self.assertEqual(own_response.status_code, status.HTTP_200_OK, own_response.data)
        self.assertEqual(other_response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(cross_assigned_response.status_code, status.HTTP_404_NOT_FOUND)

    def test_battalion_ic_cases_2ic_cannot_update_other_battalion_cases(self):
        own_battalion = Battalion.objects.create(
            name="Own Normal Battalion",
            battalion_type=Battalion.BattalionType.NORMAL,
            formation=self.formation,
        )
        other_battalion = Battalion.objects.create(
            name="Other Normal Battalion",
            battalion_type=Battalion.BattalionType.NORMAL,
            formation=self.formation,
        )
        own_investigator = User.objects.create_user(
            "300016",
            "test-password",
            name="Own Battalion Investigator",
            role=User.Role.INVESTIGATOR,
            battalion=own_battalion,
        )
        other_investigator = User.objects.create_user(
            "300017",
            "test-password",
            name="Other Battalion Investigator",
            role=User.Role.INVESTIGATOR,
            battalion=other_battalion,
        )
        user = User.objects.create_user(
            "300013",
            "test-password",
            name="Battalion 2IC Cases",
            role=User.Role.IC_CASES_2IC,
            battalion=own_battalion,
        )
        own_case = Case.objects.create(
            title="Own battalion case",
            tasked_battalion=own_battalion,
            assigned_to=own_investigator,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        other_case = Case.objects.create(
            title="Other battalion case",
            tasked_battalion=other_battalion,
            assigned_to=other_investigator,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        cross_assigned_case = Case.objects.create(
            title="Other battalion case assigned to own battalion investigator",
            tasked_battalion=other_battalion,
            assigned_to=own_investigator,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=user)

        own_response = self.client.patch(
            reverse("case-detail", args=[own_case.pk]),
            {"remarks": "Updated by battalion 2IC Cases."},
            format="json",
        )
        other_response = self.client.patch(
            reverse("case-detail", args=[other_case.pk]),
            {"remarks": "Should not be permitted."},
            format="json",
        )
        cross_assigned_response = self.client.patch(
            reverse("case-detail", args=[cross_assigned_case.pk]),
            {"remarks": "Should not be permitted."},
            format="json",
        )

        self.assertEqual(own_response.status_code, status.HTTP_200_OK, own_response.data)
        self.assertEqual(other_response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(cross_assigned_response.status_code, status.HTTP_404_NOT_FOUND)

    def test_ic_cases_2ic_can_assign_special_battalion_case_with_tasking_documents(self):
        ic_cases_2ic = User.objects.create_user(
            "300010",
            "test-password",
            name="Special 2IC Cases",
            role=User.Role.IC_CASES_2IC,
            battalion=self.special_battalion,
        )
        case = Case.objects.create(
            title="Special battalion direct assignment",
            tasked_battalion=self.special_battalion,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=ic_cases_2ic)

        response = self.client.patch(
            reverse("case-detail", args=[case.pk]),
            {
                "assigned_to": str(self.investigator.pk),
                "tasking_letter": SimpleUploadedFile(
                    "special-assignment.pdf",
                    b"%PDF-1.4\nspecial assignment",
                    content_type="application/pdf",
                ),
                "tasking_no": "SPECIAL/001/2026",
                "tasking_date": timezone.now().isoformat(),
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        case.refresh_from_db()
        self.assertEqual(case.assigned_to_id, self.investigator.pk)

        team_case = Case.objects.create(
            title="Special battalion team assignment",
            tasked_battalion=self.special_battalion,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        team_response = self.client.patch(
            reverse("case-detail", args=[team_case.pk]),
            {
                "assigned_team": str(self.team.pk),
                "tasking_letter": SimpleUploadedFile(
                    "special-team-tasking.pdf",
                    b"%PDF-1.4\nspecial team assignment",
                    content_type="application/pdf",
                ),
                "tasking_no": "SPECIAL/002/2026",
                "tasking_date": timezone.now().isoformat(),
            },
            format="multipart",
        )
        self.assertEqual(team_response.status_code, status.HTTP_200_OK, team_response.data)
        team_case.refresh_from_db()
        self.assertEqual(team_case.assigned_team_id, self.team.pk)

    def test_so1_ops_has_hqs_case_visibility_and_tasking_permissions(self):
        ops_user = User.objects.create_user(
            "300011",
            "test-password",
            name="SO1 OPs",
            role=User.Role.SO1_OPS,
            battalion=self.battalion,
        )
        case = Case.objects.create(
            title="SO1 OPs HQ tasking",
            status=Case.Status.NEW,
            created_by=self.superuser,
        )
        another_case = Case.objects.create(
            title="SO1 OPs global visibility",
            tasked_battalion=self.special_battalion,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=ops_user)

        list_response = self.client.get(reverse("case-list"))
        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        visible_ids = {item["id"] for item in list_response.data["results"]}
        self.assertEqual(visible_ids, {case.pk, another_case.pk})

        task_response = self.client.patch(
            reverse("case-detail", args=[case.pk]),
            {
                "tasked_battalion": str(self.special_battalion.pk),
                "tasking_letter": SimpleUploadedFile(
                    "ops-tasking.pdf",
                    b"%PDF-1.4\nops tasking",
                    content_type="application/pdf",
                ),
                "tasking_no": "OPS/001/2026",
                "tasking_date": timezone.now().isoformat(),
            },
            format="multipart",
        )
        self.assertEqual(task_response.status_code, status.HTTP_200_OK, task_response.data)

    def test_brief_forwarding_chain_scopes_company_and_battalion_roles(self):
        company = Company.objects.create(
            battalion=self.battalion,
            company=Company.Company.A,
            name="Forwarding Company",
        )
        other_company = Company.objects.create(
            battalion=self.battalion,
            company=Company.Company.B,
            name="Other Forwarding Company",
        )
        detachment = Detachment.objects.create(company=company, name="Forwarding Detachment")
        investigator = User.objects.create_user(
            "300020",
            "test-password",
            name="Brief Investigator",
            role=User.Role.INVESTIGATOR,
            battalion=self.battalion,
            detachment=detachment,
        )
        company_ic_cases = User.objects.create_user(
            "300021",
            "test-password",
            name="Company IC Cases",
            role=User.Role.IC_CASES,
            battalion=self.battalion,
            company=company,
        )
        battalion_ic_cases = User.objects.create_user(
            "300026",
            "test-password",
            name="Battalion IC Cases",
            role=User.Role.IC_CASES,
            battalion=self.battalion,
        )
        company_two_ic = User.objects.create_user(
            "300022",
            "test-password",
            name="Company 2IC",
            role=User.Role.TWO_IC,
            battalion=self.battalion,
            company=company,
        )
        battalion_two_ic = User.objects.create_user(
            "300023",
            "test-password",
            name="Battalion 2IC",
            role=User.Role.TWO_IC,
            battalion=self.battalion,
        )
        commanding_officer = User.objects.create_user(
            "300024",
            "test-password",
            name="Commanding Officer",
            role=User.Role.CO,
            battalion=self.battalion,
        )
        corps_commander = User.objects.create_user(
            "300025",
            "test-password",
            name="Corps Commander",
            role=User.Role.CORPS_CMD,
        )
        case = Case.objects.create(
            title="Direct company-tasked brief",
            tasked_company=company,
            assigned_to=investigator,
            status=Case.Status.UNDER_INVESTIGATION,
            created_by=self.superuser,
        )
        unrelated_case = Case.objects.create(
            title="Other-company brief",
            tasked_company=other_company,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )

        media_root = tempfile.mkdtemp()
        try:
            with override_settings(MEDIA_ROOT=media_root):
                brief = CaseBrief.objects.create(
                    case=case,
                    file=ContentFile(b"%PDF-1.4\nbrief", name="forwarding-brief.pdf"),
                    attached_by=investigator,
                )
                CaseBrief.objects.create(
                    case=unrelated_case,
                    file=ContentFile(b"%PDF-1.4\nother", name="other-brief.pdf"),
                    attached_by=investigator,
                )

                self.client.force_authenticate(user=investigator)
                response = self.client.patch(
                    reverse("case-brief", args=[case.id]),
                    {"forwarded_to_role": CaseBrief.ForwardRole.IC_CASES},
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

                self.client.force_authenticate(user=battalion_ic_cases)
                battalion_ic_briefs = self.client.get(reverse("case-briefs"))
                self.assertEqual(battalion_ic_briefs.status_code, status.HTTP_200_OK)
                self.assertIn(case.id, {item["id"] for item in battalion_ic_briefs.data})

                self.client.force_authenticate(user=company_ic_cases)
                company_briefs = self.client.get(reverse("case-briefs"))
                self.assertEqual(company_briefs.status_code, status.HTTP_200_OK)
                self.assertEqual(
                    {item["id"] for item in company_briefs.data},
                    {case.id},
                )
                response = self.client.patch(
                    reverse("case-brief", args=[case.id]),
                    {"forwarded_to_role": CaseBrief.ForwardRole.COMPANY_TWO_IC},
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

                self.client.force_authenticate(user=company_two_ic)
                response = self.client.patch(
                    reverse("case-brief", args=[case.id]),
                    {"forwarded_to_role": CaseBrief.ForwardRole.TWO_IC},
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

                self.client.force_authenticate(user=battalion_two_ic)
                battalion_briefs = self.client.get(reverse("case-briefs"))
                self.assertEqual(battalion_briefs.status_code, status.HTTP_200_OK)
                self.assertIn(case.id, {item["id"] for item in battalion_briefs.data})
                self.assertNotIn(unrelated_case.id, {item["id"] for item in battalion_briefs.data})
                response = self.client.patch(
                    reverse("case-brief", args=[case.id]),
                    {"forwarded_to_role": CaseBrief.ForwardRole.CO},
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

                self.client.force_authenticate(user=commanding_officer)
                response = self.client.patch(
                    reverse("case-brief", args=[case.id]),
                    {"forwarded_to_role": CaseBrief.ForwardRole.CORPS_CMD},
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

                brief.refresh_from_db()
                self.assertEqual(brief.forwarded_to_role, CaseBrief.ForwardRole.CORPS_CMD)
                self.assertEqual(brief.forward_history.count(), 5)
        finally:
            shutil.rmtree(media_root, ignore_errors=True)

    def test_company_commander_can_view_and_attach_briefs_within_company_scope(self):
        company = Company.objects.create(
            battalion=self.battalion,
            company=Company.Company.A,
            name="Briefs Company",
        )
        other_company = Company.objects.create(
            battalion=self.battalion,
            company=Company.Company.B,
            name="Other Briefs Company",
        )
        own_detachment = Detachment.objects.create(company=company, name="HQ Detachment")
        child_detachment = Detachment.objects.create(company=company, name="Child Detachment")
        other_detachment = Detachment.objects.create(company=other_company, name="Other Detachment")
        commander = User.objects.create_user(
            "300006",
            "test-password",
            name="Briefs Company Commander",
            role=User.Role.COMPANY_CMD,
            battalion=self.battalion,
            detachment=own_detachment,
        )
        company_case = Case.objects.create(
            title="Company brief case",
            tasked_company=company,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        child_case = Case.objects.create(
            title="Child detachment brief case",
            tasked_company=company,
            tasked_detachment=child_detachment,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        unrelated_case = Case.objects.create(
            title="Unrelated brief case",
            tasked_company=other_company,
            tasked_detachment=other_detachment,
            status=Case.Status.TASKED,
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=commander)

        briefable_response = self.client.get(reverse("case-briefable-cases"))
        self.assertEqual(briefable_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            {case["id"] for case in briefable_response.data},
            {company_case.id, child_case.id},
        )

        media_root = tempfile.mkdtemp()
        try:
            with override_settings(MEDIA_ROOT=media_root, CASE_UPLOAD_CLAMAV_ENABLED=False):
                upload_response = self.client.post(
                    reverse("case-brief", args=[child_case.id]),
                    {
                        "summary": "Company commander brief",
                        "file": SimpleUploadedFile(
                            "brief.pdf",
                            b"%PDF-1.4\nbrief content",
                            content_type="application/pdf",
                        ),
                    },
                    format="multipart",
                )

                self.assertEqual(upload_response.status_code, status.HTTP_200_OK)
                self.assertEqual(upload_response.data["attached_by"], commander.pk)

                detail_response = self.client.get(reverse("case-detail", args=[child_case.id]))
                self.assertEqual(detail_response.status_code, status.HTTP_200_OK)
                self.assertIsNotNone(detail_response.data["brief"])

                file_response = self.client.get(upload_response.data["file"])
                self.assertEqual(file_response.status_code, status.HTTP_200_OK)

                briefs_response = self.client.get(reverse("case-briefs"))
                self.assertEqual(briefs_response.status_code, status.HTTP_200_OK)
                self.assertEqual(
                    {case["id"] for case in briefs_response.data},
                    {child_case.id},
                )

                unrelated_response = self.client.get(
                    reverse("case-brief", args=[unrelated_case.id])
                )
                self.assertEqual(unrelated_response.status_code, status.HTTP_404_NOT_FOUND)
        finally:
            shutil.rmtree(media_root, ignore_errors=True)

    def test_clearance_certificate_uses_existing_unit_service_access_policy(self):
        unit_user = User.objects.create_user(
            service_number="300001",
            password="test-password",
            name="Unit Officer",
            role=User.Role.CI,
            unit=self.unit,
        )
        case = Case.objects.create(
            title="DCI case with unit access",
            criminal_offence_type=Case.CriminalOffenceType.DCI_CIV,
            accused_unit=self.unit,
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=unit_user)

        response = self.client.post(
            reverse("case-clearance-certificate", args=[case.id]),
            {},
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            response.data["detail"],
            "Only the accused unit can attach a clearance certificate.",
        )

    def test_attachment_upload_uses_existing_attachment_access_policy(self):
        unit_user = User.objects.create_user(
            service_number="300002",
            password="test-password",
            name="Unit Officer",
            role=User.Role.CI,
            unit=self.unit,
        )
        case = Case.objects.create(
            title="Unit case attachment access",
            accused_unit=self.unit,
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=unit_user)

        response = self.client.post(
            reverse("case-attachments", args=[case.id]),
            {},
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            response.data["detail"],
            "Only authorised Company or Detachment command users can upload case attachments.",
        )

    def test_document_download_requires_case_access_and_sets_private_headers(self):
        media_root = tempfile.mkdtemp()
        try:
            with override_settings(MEDIA_ROOT=media_root):
                case = Case.objects.create(title="Protected document test", created_by=self.superuser)
                case.rfi_document.save(
                    "protected.pdf",
                    ContentFile(b"%PDF-1.4\nprotected"),
                    save=True,
                )
                download_url = f"/api/cases/{case.pk}/documents/field-rfi_document/download/"

                response = self.client.get(download_url)

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response["X-Content-Type-Options"], "nosniff")
                self.assertIn("no-store", response["Cache-Control"])
                self.assertIn("attachment", response["Content-Disposition"])
                self.assertEqual(b"".join(response.streaming_content), b"%PDF-1.4\nprotected")

                foreign_case = Case.objects.create(
                    title="Foreign document owner",
                    created_by=self.superuser,
                )
                foreign_attachment = CaseAttachment.objects.create(
                    case=foreign_case,
                    file=ContentFile(b"%PDF-1.4\nforeign", name="foreign.pdf"),
                )
                wrong_owner_url = (
                    f"/api/cases/{case.pk}/documents/{foreign_attachment.pk}/download/"
                )
                self.assertEqual(
                    self.client.get(wrong_owner_url).status_code,
                    status.HTTP_404_NOT_FOUND,
                )

                self.client.force_authenticate(user=self.investigator)
                denied_response = self.client.get(download_url)
                self.assertEqual(denied_response.status_code, status.HTTP_404_NOT_FOUND)
        finally:
            shutil.rmtree(media_root, ignore_errors=True)

    def test_create_case_without_accused_or_rfi_allows_hqs_admin(self):
        url = reverse("case-list")
        payload = {
            "description": "HQS case without accused or RFI attachment",
            "offence": "Theft",
            "offence_type": Case.OffenceType.SERVICE,
            "service_offence_severity": Case.ServiceOffenceSeverity.SERIOUS,
            "date_of_offence": "2026-06-28",
            "place_of_offence": "Kahawa Barracks",
            "submitting_unit": str(self.unit.id),
        }

        response = self.client.post(url, payload, format="multipart")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIn("case_number", response.data)
        self.assertEqual(Case.objects.filter(case_number=response.data["case_number"]).count(), 1)

    def test_create_case_requires_core_fields_but_not_title_accused_or_rfi(self):
        response = self.client.post(reverse("case-list"), {}, format="multipart")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        for field in [
            "offence",
            "offence_type",
            "submitting_unit",
            "date_of_offence",
            "place_of_offence",
            "description",
        ]:
            self.assertIn(field, response.data)
        self.assertNotIn("title", response.data)
        self.assertNotIn("accused_entries", response.data)
        self.assertNotIn("rfi_document", response.data)

    def test_create_case_with_rfi_attachment_requires_rfi_no_and_date(self):
        payload = {
            "description": "Case with RFI file but missing reference metadata",
            "offence": "Theft",
            "offence_type": Case.OffenceType.SERVICE,
            "service_offence_severity": Case.ServiceOffenceSeverity.SERIOUS,
            "date_of_offence": "2026-06-28",
            "place_of_offence": "Kahawa Barracks",
            "submitting_unit": str(self.unit.id),
            "rfi_document": SimpleUploadedFile("rfi.pdf", b"%PDF-1.4\n", content_type="application/pdf"),
        }

        response = self.client.post(reverse("case-list"), payload, format="multipart")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("rfi_no", response.data)
        self.assertIn("rfi_date", response.data)

    def test_create_case_with_multipart_json_accused_entries_creates_duplicate_cases(self):
        url = reverse("case-list")
        accused_data = [
            {
                "name": "Salin",
                "rank": "Senior Sergeant",
                "service_number": "154",
                "service": "KA",
                "unit": self.unit.id,
            },
            {
                "name": "Gallao",
                "rank": "Corporal",
                "service_number": "133566",
                "service": "KN",
                "unit": self.unit.id,
            },
        ]
        payload = {
            "title": "HQS multipart create",
            "description": "HQS multipart create",
            "offence": "Theft",
            "offence_type": Case.OffenceType.SERVICE,
            "service_offence_severity": Case.ServiceOffenceSeverity.SERIOUS,
            "date_of_offence": "2026-06-28",
            "place_of_offence": "Embakasi Barracks",
            "submitting_unit": str(self.unit.id),
            "accused_entries": json.dumps(accused_data),
        }

        response = self.client.post(url, payload, format="multipart")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(response.data["case_number"].endswith("A"))
        self.assertEqual(len(response.data.get("accused_entries", [])), 1)
        self.assertEqual(response.data["accused_entries"][0]["name"], "Salin")

        base_number = response.data["case_number"][:-1]
        suffix_b = f"{base_number}B"

        self.assertTrue(Case.objects.filter(case_number=suffix_b).exists())
        case_b = Case.objects.get(case_number=suffix_b)
        self.assertEqual(case_b.accused_entries.count(), 1)
        self.assertEqual(case_b.accused_entries.first().name, "Gallao")
        self.assertEqual(Case.objects.filter(case_number__startswith=base_number).count(), 2)

    def test_corps_commander_notified_when_case_tasked_to_battalion(self):
        case = Case.objects.create(
            title="Battalion Tasking Notification",
            offence="Theft",
            status=Case.Status.NEW,
            created_by=self.superuser,
        )

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "tasked_battalion": str(self.special_battalion.id),
                "tasking_letter": SimpleUploadedFile(
                    "tasking.pdf",
                    b"%PDF-1.4\n",
                    content_type="application/pdf",
                ),
                "tasking_no": "TASK/001/2026",
                "tasking_date": timezone.now().isoformat(),
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_notification_message(case, "tasked to Special Investigation Battalion")

    @patch(
        "apps.cases.views.case_workflows.CaseWorkflowsMixin._send_tasking_notification",
        side_effect=RuntimeError("notification failure"),
    )
    def test_tasking_update_succeeds_when_notification_fails(self, notification_mock):
        case = Case.objects.create(
            title="Tasking notification failure",
            offence="Theft",
            status=Case.Status.NEW,
            created_by=self.superuser,
        )

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "tasked_battalion": str(self.special_battalion.id),
                "tasking_letter": SimpleUploadedFile(
                    "tasking.pdf",
                    b"%PDF-1.4\n",
                    content_type="application/pdf",
                ),
                "tasking_no": "TASK/002/2026",
                "tasking_date": timezone.now().isoformat(),
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        case.refresh_from_db()
        self.assertEqual(case.tasked_battalion_id, self.special_battalion.id)
        self.assertEqual(case.status, Case.Status.TASKED)
        notification_mock.assert_called_once()

    def test_tasking_case_requires_tasking_no(self):
        case = Case.objects.create(
            title="Tasking number required",
            offence="Theft",
            status=Case.Status.NEW,
            created_by=self.superuser,
        )

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "tasked_battalion": str(self.special_battalion.id),
                "tasking_letter": SimpleUploadedFile(
                    "tasking.pdf",
                    b"%PDF-1.4\n",
                    content_type="application/pdf",
                ),
                "tasking_date": timezone.now().isoformat(),
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("tasking_no", response.data)

    def test_corps_commander_notified_when_case_served(self):
        case = Case.objects.create(
            title="Served Notification",
            offence="Theft",
            status=Case.Status.UNDER_INVESTIGATION,
            tasked_battalion=self.special_battalion,
            assigned_to=self.investigator,
            created_by=self.superuser,
        )

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {"status": Case.Status.SERVED},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_notification_message(case, "has been served")

    def test_corps_commander_notified_when_case_closed_with_action_taken(self):
        case = Case.objects.create(
            title="Closed Notification",
            offence="Theft",
            status=Case.Status.SERVED,
            tasked_battalion=self.special_battalion,
            assigned_to=self.investigator,
            rfi_document="cases/rfi.pdf",
            chargesheet="cases/chargesheet.pdf",
            created_by=self.superuser,
        )
        CaseAttachment.objects.create(
            case=case,
            label="Judgment",
            document_type=CaseAttachment.DocumentType.JUDGMENT,
            file="cases/judgment.pdf",
            uploaded_by=self.superuser,
        )
        action_taken = "Charges processed and final warning issued."

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "status": Case.Status.CLOSED,
                "closure_basis": Case.ClosureBasis.CANCELLATION_LETTER,
                "action_taken": action_taken,
                "chargesheet": SimpleUploadedFile(
                    "cancellation.pdf",
                    b"%PDF-1.4\n",
                    content_type="application/pdf",
                ),
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_notification_message(case, action_taken)

    def test_close_case_requires_closure_basis_and_verdict(self):
        case = Case.objects.create(
            title="Close Validation",
            offence="Theft",
            status=Case.Status.SERVED,
            tasked_battalion=self.special_battalion,
            assigned_to=self.investigator,
            rfi_document="cases/rfi.pdf",
            chargesheet="cases/closure.pdf",
            created_by=self.superuser,
        )
        CaseAttachment.objects.create(
            case=case,
            label="Judgment",
            document_type=CaseAttachment.DocumentType.JUDGMENT,
            file="cases/judgment.pdf",
            uploaded_by=self.superuser,
        )

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {"status": Case.Status.CLOSED},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("closure_basis", response.data)
        self.assertIn("action_taken", response.data)

    def test_part_ii_orders_close_requires_serial_no_and_date(self):
        case = Case.objects.create(
            title="Part II Validation",
            offence="Theft",
            status=Case.Status.SERVED,
            tasked_battalion=self.special_battalion,
            assigned_to=self.investigator,
            rfi_document="cases/rfi.pdf",
            created_by=self.superuser,
        )
        CaseAttachment.objects.create(
            case=case,
            label="Judgment",
            document_type=CaseAttachment.DocumentType.JUDGMENT,
            file="cases/judgment.pdf",
            uploaded_by=self.superuser,
        )

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "status": Case.Status.CLOSED,
                "closure_basis": Case.ClosureBasis.PART_II_ORDERS,
                "action_taken": "Convicted and punished.",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("part_ii_order_serial_no", response.data)
        self.assertIn("part_ii_order_date", response.data)

    def test_cancellation_letter_close_requires_pdf(self):
        case = Case.objects.create(
            title="Cancellation Close",
            offence="Theft",
            status=Case.Status.SERVED,
            tasked_battalion=self.special_battalion,
            assigned_to=self.investigator,
            rfi_document="cases/rfi.pdf",
            created_by=self.superuser,
        )
        CaseAttachment.objects.create(
            case=case,
            label="Judgment",
            document_type=CaseAttachment.DocumentType.JUDGMENT,
            file="cases/judgment.pdf",
            uploaded_by=self.superuser,
        )

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "status": Case.Status.CLOSED,
                "closure_basis": Case.ClosureBasis.CANCELLATION_LETTER,
                "action_taken": "Cancelled by competent authority.",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("chargesheet", response.data)

    def test_cancellation_letter_close_requires_new_pdf_even_if_previous_file_exists(self):
        case = Case.objects.create(
            title="Cancellation Close Existing File",
            offence="Theft",
            status=Case.Status.SERVED,
            tasked_battalion=self.special_battalion,
            assigned_to=self.investigator,
            rfi_document="cases/rfi.pdf",
            chargesheet="cases/old-closure.pdf",
            created_by=self.superuser,
        )
        CaseAttachment.objects.create(
            case=case,
            label="Judgment",
            document_type=CaseAttachment.DocumentType.JUDGMENT,
            file="cases/judgment.pdf",
            uploaded_by=self.superuser,
        )

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "status": Case.Status.CLOSED,
                "closure_basis": Case.ClosureBasis.CANCELLATION_LETTER,
                "action_taken": "Cancelled by competent authority.",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("chargesheet", response.data)

    def test_part_ii_orders_close_does_not_require_pdf(self):
        case = Case.objects.create(
            title="Part II Close",
            offence="Theft",
            status=Case.Status.SERVED,
            tasked_battalion=self.special_battalion,
            assigned_to=self.investigator,
            rfi_document="cases/rfi.pdf",
            created_by=self.superuser,
        )
        CaseAttachment.objects.create(
            case=case,
            label="Judgment",
            document_type=CaseAttachment.DocumentType.JUDGMENT,
            file="cases/judgment.pdf",
            uploaded_by=self.superuser,
        )

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "status": Case.Status.CLOSED,
                "closure_basis": Case.ClosureBasis.PART_II_ORDERS,
                "part_ii_order_serial_no": "P2/001/2026",
                "part_ii_order_date": "2026-09-02",
                "action_taken": "Convicted and sentenced.",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_part_ii_orders_close_does_not_require_rfi_or_judgment_files(self):
        case = Case.objects.create(
            title="Part II Close Without RFI",
            offence="Theft",
            status=Case.Status.SERVED,
            tasked_battalion=self.special_battalion,
            assigned_to=self.investigator,
            created_by=self.superuser,
        )

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "status": Case.Status.CLOSED,
                "closure_basis": Case.ClosureBasis.PART_II_ORDERS,
                "part_ii_order_serial_no": "P2/002/2026",
                "part_ii_order_date": "2026-09-02",
                "action_taken": "Convicted and sentenced.",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_close_rta_requires_traffic_accident_report(self):
        case = Case.objects.create(
            title="RTA Report Required",
            offence="Road Traffic Accident",
            case_type=Case.CaseType.RTA,
            status=Case.Status.SERVED,
            tasked_battalion=self.special_battalion,
            assigned_to=self.investigator,
            created_by=self.superuser,
        )

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "status": Case.Status.CLOSED,
                "action_taken": "Reviewed and closed.",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("traffic_accident_report", response.data)

    def test_close_rta_without_damage_does_not_require_authority(self):
        case = Case.objects.create(
            title="RTA No Damage",
            offence="Road Traffic Accident",
            case_type=Case.CaseType.RTA,
            status=Case.Status.SERVED,
            tasked_battalion=self.special_battalion,
            assigned_to=self.investigator,
            traffic_accident_report="cases/traffic-report.pdf",
            rta_service_vehicle_damaged=False,
            created_by=self.superuser,
        )

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "status": Case.Status.CLOSED,
                "action_taken": "Traffic Accident Report reviewed. No service vehicle damage.",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_close_damaged_rta_requires_authority_source_and_pdf(self):
        case = Case.objects.create(
            title="RTA Damage",
            offence="Road Traffic Accident",
            case_type=Case.CaseType.RTA,
            status=Case.Status.SERVED,
            tasked_battalion=self.special_battalion,
            assigned_to=self.investigator,
            traffic_accident_report="cases/traffic-report.pdf",
            rta_service_vehicle_damaged=True,
            created_by=self.superuser,
        )

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "status": Case.Status.CLOSED,
                "action_taken": "Damage case reviewed.",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("rta_damage_authority_source", response.data)
        self.assertIn("rta_damage_authority", response.data)

    def test_close_damaged_rta_with_authority_succeeds(self):
        case = Case.objects.create(
            title="RTA Damage With Authority",
            offence="Road Traffic Accident",
            case_type=Case.CaseType.RTA,
            status=Case.Status.SERVED,
            tasked_battalion=self.special_battalion,
            assigned_to=self.investigator,
            traffic_accident_report="cases/traffic-report.pdf",
            rta_service_vehicle_damaged=True,
            created_by=self.superuser,
        )

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "status": Case.Status.CLOSED,
                "action_taken": "Authority reviewed and case closed.",
                "rta_damage_authority_source": Case.RtaDamageAuthoritySource.HQ_KA_MOVES,
                "rta_damage_authority": SimpleUploadedFile(
                    "authority.pdf",
                    b"%PDF-1.4\n",
                    content_type="application/pdf",
                ),
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_upload_rta_report_marks_case_served_and_requests_close(self):
        case = Case.objects.create(
            title="RTA Upload Report",
            offence="Road Traffic Accident",
            case_type=Case.CaseType.RTA,
            status=Case.Status.UNDER_INVESTIGATION,
            tasked_battalion=self.special_battalion,
            assigned_to=self.investigator,
            created_by=self.superuser,
        )

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "traffic_accident_report": SimpleUploadedFile(
                    "traffic-report.pdf",
                    b"%PDF-1.4\n",
                    content_type="application/pdf",
                ),
                "rta_service_vehicle_damaged": "false",
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        case.refresh_from_db()
        self.assertEqual(case.status, Case.Status.SERVED)
        self.assertTrue(case.close_requested)

    def test_upload_rta_report_requires_io_or_team_assignment(self):
        case = Case.objects.create(
            title="RTA Unassigned Report",
            offence="Road Traffic Accident",
            case_type=Case.CaseType.RTA,
            status=Case.Status.UNDER_INVESTIGATION,
            tasked_battalion=self.special_battalion,
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=self.special_admin)

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "traffic_accident_report": SimpleUploadedFile(
                    "traffic-report.pdf",
                    b"%PDF-1.4\n",
                    content_type="application/pdf",
                ),
                "rta_service_vehicle_damaged": "false",
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("traffic_accident_report", response.data)

    def assert_notification_message(self, case, expected):
        notifications = Notification.objects.filter(
            recipient=self.corps_commander,
            related_model="case",
            related_id=case.id,
        )
        self.assertTrue(any(expected in notification.message for notification in notifications))

    def test_assign_case_to_single_io_clears_team_and_moves_under_investigation(self):
        case = Case.objects.create(
            title="Direct IO Assignment",
            offence="Theft",
            status=Case.Status.TASKED,
            tasked_battalion=self.special_battalion,
            tasking_letter="cases/test-tasking.pdf",
            tasking_date=timezone.now(),
            assigned_team=self.team,
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=self.special_admin)

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "assigned_to": self.investigator.id,
                "investigation_deadline": "2026-08-15",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        case.refresh_from_db()
        self.assertEqual(case.assigned_to_id, self.investigator.id)
        self.assertIsNone(case.assigned_team_id)
        self.assertEqual(case.status, Case.Status.UNDER_INVESTIGATION)
        self.assertIsNotNone(case.team_assigned_at)
        self.assertEqual(response.data["assigned_to"], self.investigator.id)
        self.assertIsNone(response.data["assigned_team"])

    @override_settings(CASE_UPLOAD_CLAMAV_ENABLED=False)
    def test_ic_cases_2ic_can_serve_in_scope_case_with_investigation_report(self):
        ic_cases_2ic = User.objects.create_user(
            service_number="200010",
            password="testpass",
            name="Cases 2IC",
            role=User.Role.IC_CASES_2IC,
            battalion=self.special_battalion,
        )
        case = Case.objects.create(
            title="Investigation Report Service",
            offence="Theft",
            status=Case.Status.UNDER_INVESTIGATION,
            tasked_battalion=self.special_battalion,
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=ic_cases_2ic)

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "served_investigation_report": SimpleUploadedFile(
                    "investigation-report.pdf",
                    b"%PDF-1.4\nReport",
                    content_type="application/pdf",
                )
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        case.refresh_from_db()
        self.assertEqual(case.status, Case.Status.SERVED)
        self.assertTrue(case.served_investigation_report)
        self.assertFalse(case.served_abstract)

    @override_settings(CASE_UPLOAD_CLAMAV_ENABLED=False)
    def test_normal_battalion_admin_can_serve_case_in_own_battalion(self):
        normal_battalion = Battalion.objects.create(
            name="Normal Service Battalion",
            battalion_type=Battalion.BattalionType.NORMAL,
            formation=self.formation,
        )
        battalion_admin = User.objects.create_user(
            service_number="200011",
            password="testpass",
            name="Normal Battalion Admin",
            role=User.Role.ADMIN,
            battalion=normal_battalion,
        )
        case = Case.objects.create(
            title="Battalion Admin Service",
            offence="Theft",
            status=Case.Status.UNDER_INVESTIGATION,
            tasked_battalion=normal_battalion,
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=battalion_admin)

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "served_abstract": SimpleUploadedFile(
                    "abstract.pdf",
                    b"%PDF-1.4\nAbstract",
                    content_type="application/pdf",
                )
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        case.refresh_from_db()
        self.assertEqual(case.status, Case.Status.SERVED)
        self.assertTrue(case.served_abstract)

    @override_settings(FRONTEND_URL="https://mpims.example.test")
    @patch("apps.cases.views.case_access.enqueue_email")
    def test_io_assignment_email_shows_assigner_role_battalion_and_professional_details(self, enqueue_email):
        self.investigator.email = "investigator@example.test"
        self.investigator.save(update_fields=["email"])
        case = Case.objects.create(
            title="<b>Investigation email case</b>",
            offence="Theft",
            status=Case.Status.TASKED,
            tasked_battalion=self.special_battalion,
            tasking_letter="cases/test-tasking.pdf",
            tasking_date=timezone.now(),
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=self.special_admin)

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "assigned_to": self.investigator.id,
                "investigation_deadline": "2026-08-15",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        enqueue_email.assert_called_once()
        email = enqueue_email.call_args.kwargs
        self.assertEqual(
            email["subject"],
            f"[MPIMS] Investigation assignment — Case {case.case_number}",
        )
        self.assertIn("Admin — Special Investigation Battalion (Major Special Admin)", email["message"])
        self.assertIn("Investigation deadline: 2026-08-15", email["message"])
        self.assertIn("Admin — Special Investigation Battalion", email["html_message"])
        self.assertIn("Major Special Admin", email["html_message"])
        self.assertIn(
            f"https://mpims.example.test/dashboard/cases?case={case.pk}",
            email["message"],
        )
        self.assertIn(
            f'href="https://mpims.example.test/dashboard/cases?case={case.pk}"',
            email["html_message"],
        )
        self.assertIn("&lt;b&gt;Investigation email case&lt;/b&gt;", email["html_message"])
        self.assertNotIn("<b>Investigation email case</b>", email["html_message"])

    def test_assign_dci_civ_case_to_single_io_moves_under_investigation(self):
        case = Case.objects.create(
            title="DCI Direct IO Assignment",
            offence="Fatal",
            status=Case.Status.TASKED,
            criminal_offence_type=Case.CriminalOffenceType.DCI_CIV,
            tasked_battalion=self.special_battalion,
            tasking_letter="cases/test-tasking.pdf",
            tasking_date=timezone.now(),
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=self.special_admin)

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "assigned_to": self.investigator.id,
                "investigation_deadline": "2026-08-15",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        case.refresh_from_db()
        self.assertEqual(case.assigned_to_id, self.investigator.id)
        self.assertEqual(case.status, Case.Status.UNDER_INVESTIGATION)
        self.assertEqual(response.data["status"], Case.Status.UNDER_INVESTIGATION)

    def test_assign_dci_civ_case_to_team_moves_under_investigation(self):
        case = Case.objects.create(
            title="DCI Team Assignment",
            offence="Fatal",
            status=Case.Status.TASKED,
            criminal_offence_type=Case.CriminalOffenceType.DCI_CIV,
            tasked_battalion=self.special_battalion,
            tasking_letter="cases/test-tasking.pdf",
            tasking_date=timezone.now(),
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=self.special_admin)

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "assigned_team": self.team.id,
                "investigation_deadline": "2026-08-15",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        case.refresh_from_db()
        self.assertEqual(case.assigned_team_id, self.team.id)
        self.assertEqual(case.status, Case.Status.UNDER_INVESTIGATION)
        self.assertEqual(response.data["status"], Case.Status.UNDER_INVESTIGATION)

    def test_dci_close_request_keeps_assigned_case_under_investigation(self):
        case = Case.objects.create(
            title="DCI Close Request",
            offence="Fatal",
            status=Case.Status.TASKED,
            criminal_offence_type=Case.CriminalOffenceType.DCI_CIV,
            tasked_battalion=self.special_battalion,
            tasking_letter="cases/test-tasking.pdf",
            tasking_date=timezone.now(),
            assigned_to=self.investigator,
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=self.investigator)

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {"close_requested": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        case.refresh_from_db()
        self.assertTrue(case.close_requested)
        self.assertIsNotNone(case.close_requested_at)
        self.assertEqual(case.status, Case.Status.UNDER_INVESTIGATION)
        self.assertEqual(response.data["status"], Case.Status.UNDER_INVESTIGATION)

    def test_cannot_assign_case_to_io_and_team_at_once(self):
        case = Case.objects.create(
            title="Conflicting Assignment",
            offence="Theft",
            status=Case.Status.TASKED,
            tasked_battalion=self.special_battalion,
            tasking_letter="cases/test-tasking.pdf",
            tasking_date=timezone.now(),
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=self.special_admin)

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "assigned_to": self.investigator.id,
                "assigned_team": self.team.id,
                "investigation_deadline": "2026-08-15",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("assignment", response.data)

    def test_directly_assigned_io_can_see_case(self):
        case = Case.objects.create(
            title="Visible Direct Assignment",
            offence="Theft",
            status=Case.Status.UNDER_INVESTIGATION,
            tasked_battalion=self.special_battalion,
            assigned_to=self.investigator,
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=self.investigator)

        response = self.client.get(reverse("case-detail", args=[case.id]))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["id"], case.id)

    def test_closed_case_rejects_extra_attachment_upload(self):
        case = Case.objects.create(
            title="Closed Attachment Lock",
            offence="Theft",
            status=Case.Status.CLOSED,
            assigned_to=self.investigator,
            created_by=self.superuser,
        )
        self.client.force_authenticate(user=self.investigator)

        response = self.client.post(
            reverse("case-attachments", args=[case.id]),
            {
                "label": "Late attachment",
                "file": SimpleUploadedFile("late.pdf", b"%PDF-1.4\n", content_type="application/pdf"),
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("case", response.data)

    def test_closed_case_rejects_case_file_field_update(self):
        case = Case.objects.create(
            title="Closed Case File Lock",
            offence="Theft",
            status=Case.Status.CLOSED,
            created_by=self.superuser,
        )

        response = self.client.patch(
            reverse("case-detail", args=[case.id]),
            {
                "rfi_document": SimpleUploadedFile("late-rfi.pdf", b"%PDF-1.4\n", content_type="application/pdf"),
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("rfi_document", response.data)

    def test_protected_file_streams_case_media_for_authorized_user(self):
        media_root = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(media_root, ignore_errors=True))
        with override_settings(MEDIA_ROOT=media_root):
            case = Case.objects.create(
                title="Protected Tasking Letter",
                offence="Theft",
                status=Case.Status.TASKED,
                tasking_letter=SimpleUploadedFile(
                    "tasking.pdf",
                    b"%PDF-1.4\nprotected-tasking\n",
                    content_type="application/pdf",
                ),
                created_by=self.superuser,
            )

            response = self.client.get(
                reverse("case-protected-file"),
                {"path": f"/media/{case.tasking_letter.name}"},
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn(b"protected-tasking", b"".join(response.streaming_content))

    def test_protected_file_hides_case_media_from_unauthorized_user(self):
        media_root = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(media_root, ignore_errors=True))
        with override_settings(MEDIA_ROOT=media_root):
            case = Case.objects.create(
                title="Hidden Tasking Letter",
                offence="Theft",
                status=Case.Status.TASKED,
                tasking_letter=SimpleUploadedFile(
                    "hidden-tasking.pdf",
                    b"%PDF-1.4\nhidden-tasking\n",
                    content_type="application/pdf",
                ),
                created_by=self.superuser,
            )
            path = f"/media/{case.tasking_letter.name}"

            self.client.force_authenticate(user=self.investigator)
            response = self.client.get(reverse("case-protected-file"), {"path": path})

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class CaseNumberSequenceTests(TestCase):
    def test_case_numbers_increment_from_the_locked_yearly_sequence(self):
        year = timezone.now().year
        CaseNumberSequence.objects.create(year=year, last_number=40)

        first_case = Case.objects.create(title="First generated case")
        second_case = Case.objects.create(title="Second generated case")

        self.assertEqual(first_case.case_number, f"CASE/{year}/0041")
        self.assertEqual(second_case.case_number, f"CASE/{year}/0042")
        self.assertEqual(
            CaseNumberSequence.objects.get(year=year).last_number,
            42,
        )
