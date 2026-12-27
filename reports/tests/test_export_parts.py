"""نسخ الإغلاق: تقسيم المدارس الكبيرة، والتنزيل المباشر، ونسخة المعلم، والمتابعة."""
from __future__ import annotations

import json
import uuid
import zipfile
from contextlib import ExitStack
from datetime import timedelta
from io import BytesIO
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from personal.models import PersonalReport, PersonalWorkspace
from reports.direct_download import private_download_response
from reports.export_batches import latest_batch
from reports.generated_exports import (
    dispatch_waiting_exports,
    recover_stale_generated_exports,
    retry_export_part,
    start_personal_year_export,
    start_school_export,
    start_teacher_export,
)
from reports.models import (
    Document,
    GeneratedExportJob,
    Notification,
    NotificationRecipient,
    Report,
    ReportEvidence,
    School,
    SchoolMembership,
    SchoolSubscription,
    SchoolYearArchive,
    SubscriptionPlan,
    Teacher,
    Ticket,
)
from reports.school_export_parts import (
    ExportBudget,
    ExportBudgetExceeded,
    ExportDiskFull,
    merged_records,
    plan_export_parts,
    split_records,
)
from reports.school_exports_overview import school_export_rows
from reports.services_export import build_school_export_zip_file
from reports.services_generated_exports import build_generated_export_job

Kind = GeneratedExportJob.Kind
Status = GeneratedExportJob.Status
YEARS = ("1446-1447", "1447-1448")


@override_settings(ALLOWED_HOSTS=["testserver"], RATELIMIT_ENABLE=False)
class ExportPartsBase(TestCase):
    def setUp(self):
        cache.clear()
        media = TemporaryDirectory()
        self.addCleanup(media.cleanup)
        override = override_settings(MEDIA_ROOT=media.name)
        override.enable()
        self.addCleanup(override.disable)
        # الباني الرسمي للـ PDF مختبر في مكانه؛ هنا يكفي أن يُعرف لأي تقرير هو.
        patches = ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(
            patch(
                "reports.pdf_report.generate_report_pdf",
                side_effect=lambda *, request, report: (f"%PDF-{report.pk}".encode(), "r.pdf"),
            )
        )
        for renderer in ("generate_ticket_archive_pdf", "generate_notification_archive_pdf"):
            patches.enter_context(
                patch(f"reports.pdf_archive_records.{renderer}", return_value=b"%PDF-record")
            )
        connection_cleanup = patch(
            "django.db.backends.base.base.BaseDatabaseWrapper.close_if_unusable_or_obsolete"
        )
        patches.enter_context(connection_cleanup)
        self.school = School.objects.create(name="مدرسة الأجزاء", code="parts-school")
        plan = SubscriptionPlan.objects.create(
            name="خطة", price=100, days_duration=365, max_teachers=20
        )
        SchoolSubscription.objects.create(school=self.school, plan=plan)
        self.manager = self._member("0550444001", "manager")
        self.teacher = self._member("0550444002", "teacher")

    def _member(self, phone, role, school=None):
        user = Teacher.objects.create_user(phone=phone, name=f"مستخدم {phone}", password="pass")
        SchoolMembership.objects.create(school=school or self.school, teacher=user, role_type=role)
        return user

    def _report(self, year, title, *, teacher=None, school=None, image=None, **extra):
        report = Report.objects.create(
            school=school or self.school, teacher=teacher or self.teacher, title=title,
            academic_year=year, report_date=timezone.localdate(), **extra,
        )
        if image:
            ReportEvidence.objects.create(
                report=report, image=SimpleUploadedFile(f"{title}.png", image)
            )
        return report

    def _populate(self):
        for year in YEARS:
            for number in range(3):
                self._report(year, f"{year}-{number}", image=f"image-{year}-{number}".encode())
        trashed = self._report(YEARS[0], "محذوف", trashed_at=timezone.now())
        trashed.image1.save("trash.png", ContentFile(b"trash-image"))
        # صور قديمة على تقرير له شواهد حديثة: لا يخرجها عرض السنة.
        legacy = Report.objects.filter(title=f"{YEARS[0]}-0").get()
        legacy.image2.save("legacy.png", ContentFile(b"legacy-image"))
        Document.objects.create(
            school=self.school, owner=self.manager, title="وثيقة", academic_year=YEARS[1],
            file=SimpleUploadedFile("doc.pdf", b"document-bytes"),
        )
        Ticket.objects.create(
            school=self.school, creator=self.teacher, title="طلب",
            attachment=SimpleUploadedFile("ticket.pdf", b"ticket-bytes"),
        )
        circular = Notification.objects.create(
            school=self.school, created_by=self.manager, title="تعميم", message="نص"
        )
        recipient = NotificationRecipient(notification=circular, teacher=self.teacher)
        recipient.signature_image.save("sign.png", ContentFile(b"signature-bytes"), save=False)
        recipient.save()
        saved = SchoolYearArchive(school=self.school, academic_year=YEARS[0], version=1)
        saved.archive_file.save("saved.zip", ContentFile(b"saved-archive"), save=False)
        saved.save()

    def _login(self, user, school=None):
        self.client.force_login(user)
        session = self.client.session
        session["active_school_id"] = (school or self.school).pk
        session.save()

    def _start(self, starter, **kwargs):
        with self.captureOnCommitCallbacks(execute=True):
            batch, _created = starter(**kwargs)
        return list(GeneratedExportJob.objects.filter(batch=batch).order_by("part_number", "pk"))

    def _packages(self, jobs):
        packages = []
        for job in jobs:
            job.refresh_from_db()
            self.assertEqual(job.status, Status.READY, job.error_message)
            with job.artifact_file.open("rb") as stream:
                packages.append(zipfile.ZipFile(BytesIO(stream.read())))
        return packages


def original_bytes(package) -> list[bytes]:
    manifest = json.loads(package.read("تقرير-الاكتمال.json"))
    return [package.read(row["path"]) for row in manifest["original_files"]]


def report_pdfs(package) -> list[bytes]:
    return [package.read(name) for name in package.namelist() if name.endswith("/التقرير.pdf")]


@override_settings(SCHOOL_EXPORT_PART_UNITS=2)
class SplitCompletenessTests(ExportPartsBase):
    def test_parts_together_equal_the_single_file_with_nothing_repeated(self):
        self._populate()
        stream, _metadata = build_school_export_zip_file(self.school, return_metadata=True)
        self.addCleanup(stream.close)
        whole = zipfile.ZipFile(stream)

        jobs = self._start(start_school_export, school=self.school, requested_by=self.manager)
        packages = self._packages(jobs)

        self.assertGreater(len(jobs), 5)
        self.assertCountEqual(
            [data for package in packages for data in original_bytes(package)],
            original_bytes(whole),
        )
        self.assertCountEqual(
            [data for package in packages for data in report_pdfs(package)], report_pdfs(whole)
        )
        for expected in (b"trash-image", b"legacy-image", b"signature-bytes", b"saved-archive"):
            self.assertIn(expected, original_bytes(whole))
        for name in ("البيانات/Report.json", "ملخص-البيانات.xlsx"):
            self.assertEqual(sum(name in package.namelist() for package in packages), 1, name)
        for package in packages:
            manifest = json.loads(package.read("تقرير-الاكتمال.json"))
            self.assertFalse(
                manifest["is_partial"], package.read("الفهرس-والتحقق.txt").decode()
            )
        self.assertEqual(len({job.filename for job in jobs}), len(jobs))

    def test_records_added_or_moved_after_planning_are_not_lost(self):
        self._populate()
        with patch("reports.generated_exports.dispatch_waiting_exports"):
            jobs = self._start(start_school_export, school=self.school, requested_by=self.manager)
        late = self._report(YEARS[0], "تقرير متأخر", image=b"late-image")
        moved = Report.objects.get(title=f"{YEARS[0]}-1")
        Report.objects.filter(pk=moved.pk).update(academic_year=YEARS[1])

        for job in jobs:
            build_generated_export_job(job.pk)
        packages = self._packages(jobs)

        pdfs = [data for package in packages for data in report_pdfs(package)]
        self.assertEqual(pdfs.count(f"%PDF-{late.pk}".encode()), 1)
        self.assertEqual(pdfs.count(f"%PDF-{moved.pk}".encode()), 1)
        originals = [data for package in packages for data in original_bytes(package)]
        self.assertEqual(originals.count(b"late-image"), 1)

    def test_part_that_exceeds_its_time_is_split_and_still_completes(self):
        self._populate()
        with patch("reports.generated_exports.dispatch_waiting_exports"):
            jobs = self._start(start_school_export, school=self.school, requested_by=self.manager)
        job = next(row for row in jobs if len((row.parameters.get("only") or {}).get("reports", [])) == 2)
        before = merged_records([job.parameters["only"]])
        with patch(
            "reports.services_export.build_school_export_zip_file",
            side_effect=ExportBudgetExceeded("المهلة"),
        ):
            self.assertFalse(build_generated_export_job(job.pk))

        halves = GeneratedExportJob.objects.filter(batch=job.batch, part_number=job.part_number)
        self.assertEqual(halves.count(), 2)
        self.assertEqual({row.status for row in halves}, {Status.QUEUED})
        self.assertEqual(merged_records(row.parameters["only"] for row in halves), before)


class PlanTests(ExportPartsBase):
    def test_small_school_stays_in_one_file(self):
        self._populate()
        self.assertIsNone(plan_export_parts(self.school))
        jobs = self._start(start_school_export, school=self.school, requested_by=self.manager)
        self.assertEqual(len(jobs), 1)
        self._packages(jobs)
        self.assertEqual(jobs[0].filename, "مدرسة الأجزاء.zip")

    @override_settings(SCHOOL_EXPORT_PART_UNITS=2)
    def test_parts_are_named_by_year(self):
        self._populate()
        titles = [part.title for part in plan_export_parts(self.school)]
        self.assertEqual(titles[0], "السنة 1447-1448 (1)")
        self.assertIn("الطلبات والتعاميم", titles)
        self.assertEqual(titles[-1], "السجلات العامة والفهرس")

    def test_single_record_cannot_be_split(self):
        self.assertIsNone(split_records({"reports": [5]}))
        self.assertEqual(split_records({"reports": [1, 2, 3]}), ({"reports": [1]}, {"reports": [2, 3]}))


class DiskAndReadFailureTests(ExportPartsBase):
    def test_full_disk_fails_the_build_instead_of_delivering_a_damaged_file(self):
        self._populate()
        with patch("zipfile._ZipWriteFile.write", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                build_school_export_zip_file(self.school)

    def test_unreadable_original_is_reported_and_leaves_no_empty_entry(self):
        Document.objects.create(
            school=self.school, owner=self.manager, title="ناقصة", file="missing/none.pdf"
        )
        stream, metadata = build_school_export_zip_file(self.school, return_metadata=True)
        self.addCleanup(stream.close)
        self.assertEqual(metadata["missing_file_count"], 1)
        self.assertFalse(any("ناقصة" in name for name in zipfile.ZipFile(stream).namelist()))

    def test_budget_stops_before_filling_the_shared_disk(self):
        with TemporaryDirectory() as directory, override_settings(EXPORT_TEMP_DIR=directory):
            with patch("reports.school_export_parts.shutil.disk_usage") as usage:
                usage.return_value.free = 10 * 1024 * 1024
                with self.assertRaises(ExportDiskFull):
                    ExportBudget().check()
        with self.assertRaises(ExportBudgetExceeded):
            ExportBudget(-1).check()


@override_settings(HEAVY_EXPORT_ASYNC_ENABLED=True, SCHOOL_EXPORT_PART_UNITS=2)
class DispatchTests(ExportPartsBase):
    def setUp(self):
        super().setUp()
        self._populate()
        self.sent = patch("reports.generated_exports.enqueue_named_task").start()
        self.addCleanup(patch.stopall)

    def _sent_jobs(self):
        return [call.kwargs["args"][0] for call in self.sent.call_args_list]

    def test_one_part_at_a_time_and_repeated_requests_reuse_the_running_copy(self):
        jobs = self._start(start_school_export, school=self.school, requested_by=self.manager)
        again = self._start(start_school_export, school=self.school, requested_by=self.manager)
        self.assertEqual([job.pk for job in jobs], [job.pk for job in again])
        self.assertEqual(self._sent_jobs(), [jobs[0].pk])
        GeneratedExportJob.objects.filter(pk=jobs[0].pk).update(status=Status.READY)
        dispatch_waiting_exports()
        self.assertEqual(self._sent_jobs(), [jobs[0].pk, jobs[1].pk])

    def test_small_school_and_teacher_do_not_wait_for_every_part_of_a_large_one(self):
        large = self._start(start_school_export, school=self.school, requested_by=self.manager)
        small = School.objects.create(name="مدرسة صغيرة", code="small-parts")
        manager = self._member("0550444010", "manager", school=small)
        small_job = self._start(start_school_export, school=small, requested_by=manager)[0]
        teacher_job = self._start(start_teacher_export, teacher=self.teacher, schools=[self.school])[0]
        for finished in (large[0], teacher_job):
            GeneratedExportJob.objects.filter(pk=finished.pk).update(status=Status.READY)
            GeneratedExportJob.objects.filter(
                batch=teacher_job.batch
            ).exclude(pk=teacher_job.pk).delete()
            dispatch_waiting_exports()
        self.assertEqual(self._sent_jobs(), [large[0].pk, teacher_job.pk, small_job.pk])

    def test_broker_failure_keeps_the_part_waiting(self):
        self.sent.side_effect = ConnectionError("broker down")
        jobs = self._start(start_school_export, school=self.school, requested_by=self.manager)
        jobs[0].refresh_from_db()
        self.assertEqual(jobs[0].status, Status.QUEUED)
        self.assertIsNone(jobs[0].dispatched_at)
        self.sent.side_effect = None
        self.assertEqual(dispatch_waiting_exports(), 1)

    def test_recovery_ignores_parts_that_are_waiting_their_turn(self):
        jobs = self._start(start_school_export, school=self.school, requested_by=self.manager)
        old = timezone.now() - timedelta(hours=3)
        GeneratedExportJob.objects.filter(batch=jobs[0].batch).update(created_at=old)
        with patch("reports.generated_exports.build_generated_export_job") as build:
            self.assertEqual(recover_stale_generated_exports(), 0)
            build.assert_not_called()
            GeneratedExportJob.objects.filter(pk=jobs[0].pk).update(dispatched_at=old)
            self.assertEqual(recover_stale_generated_exports(), 1)
            build.assert_called_once_with(jobs[0].pk)

    def test_retry_rebuilds_only_the_failed_part(self):
        jobs = self._start(start_school_export, school=self.school, requested_by=self.manager)
        GeneratedExportJob.objects.filter(batch=jobs[0].batch).update(status=Status.READY)
        GeneratedExportJob.objects.filter(pk=jobs[1].pk).update(status=Status.FAILED)
        jobs[0].refresh_from_db()
        jobs[1].refresh_from_db()
        self.assertFalse(retry_export_part(jobs[0]))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(retry_export_part(jobs[1]))
        self.assertEqual(self._sent_jobs()[-1], jobs[1].pk)


class SchoolCopyPageTests(ExportPartsBase):
    def setUp(self):
        super().setUp()
        self._populate()
        enabled = patch("reports.views.exports.school_archive_enabled", return_value=True)
        enabled.start()
        self.addCleanup(enabled.stop)
        self.page = reverse("reports:school_data_export")
        self.zip_url = reverse("reports:school_data_export_zip")

    def _ready(self, **settings_kwargs):
        with override_settings(**settings_kwargs):
            jobs = self._start(start_school_export, school=self.school, requested_by=self.manager)
        self._packages(jobs)
        return jobs

    @override_settings(HEAVY_EXPORT_ASYNC_ENABLED=True)
    def test_request_starts_the_copy_and_page_refreshes_until_it_is_ready(self):
        self._login(self.manager)
        with patch("reports.generated_exports.enqueue_named_task"):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.get(self.zip_url)
        self.assertRedirects(response, f"{self.page}#exportFiles", fetch_redirect_response=False)
        self.assertContains(self.client.get(self.page), 'http-equiv="refresh"')
        GeneratedExportJob.objects.update(status=Status.FAILED, error_message="SECRET internal path")
        failed = self.client.get(self.page)
        self.assertNotContains(failed, 'http-equiv="refresh"')
        self.assertNotContains(failed, "SECRET")
        self.assertContains(failed, "إعادة التجهيز")

    def test_files_stay_seven_days_and_expire_together(self):
        jobs = self._ready(SCHOOL_EXPORT_PART_UNITS=2)
        expiries = {GeneratedExportJob.objects.get(pk=job.pk).expires_at for job in jobs}
        self.assertEqual(len(expiries), 1)
        remaining = expiries.pop() - timezone.now()
        self.assertGreater(remaining, timedelta(days=6, hours=23))
        self.assertLessEqual(remaining, timedelta(days=7))

    def test_every_part_must_be_downloaded_before_the_copy_counts(self):
        jobs = self._ready(SCHOOL_EXPORT_PART_UNITS=2)
        self._login(self.manager)
        for job in jobs[:-1]:
            response = self.client.get(self.zip_url, {"job": job.pk})
            self.assertEqual(response.status_code, 200)
            response.close()
        self.assertEqual(latest_batch(school=self.school).state, "ready")
        self.client.get(self.zip_url, {"job": jobs[-1].pk}).close()
        self.assertEqual(latest_batch(school=self.school).state, "downloaded")

    def test_replacement_manager_can_download_but_a_teacher_cannot(self):
        job = self._ready()[0]
        SchoolMembership.objects.filter(teacher=self.manager).update(is_active=False)
        replacement = self._member("0550444020", "manager")
        self._login(replacement)
        response = self.client.get(self.zip_url, {"job": job.pk})
        self.assertEqual(response.status_code, 200)
        response.close()
        self._login(self.teacher)
        self.assertNotEqual(self.client.get(self.zip_url, {"job": job.pk}).status_code, 200)
        self.assertEqual(
            self.client.get(reverse("reports:my_data_files"), {"job": job.pk}).status_code, 404
        )

    def test_retry_is_limited_to_the_managers_own_school(self):
        other = School.objects.create(name="مدرسة أخرى", code="other-parts")
        foreign = GeneratedExportJob.objects.create(
            school=other, kind=Kind.SCHOOL_ZIP, status=Status.FAILED,
            batch="00000000-0000-0000-0000-000000000001",
        )
        self._login(self.manager)
        url = reverse("reports:school_data_export_retry", args=[foreign.pk])
        self.assertEqual(self.client.post(url).status_code, 404)
        self.assertEqual(self.client.get(url).status_code, 405)


class DirectDownloadTests(SimpleTestCase):
    def _field(self, **options):
        from storages.backends.s3 import S3Storage

        storage = S3Storage(
            access_key="test-access", secret_key="test-secret", bucket_name="private-bucket",
            endpoint_url="https://storage.example.test", region_name="auto",
            signature_version="s3v4", addressing_style="path", **options,
        )

        class Field:
            name = "schools/key/exports/file.zip"

        field = Field()
        field.storage = storage
        return field

    def test_large_file_is_served_by_storage_with_a_signed_short_lived_link(self):
        # نطاق عام مضبوط: لا يجوز أن يخرج الرابط بلا توقيع.
        field = self._field(custom_domain="public.example.test", querystring_auth=False, location="media")
        with patch.object(type(field.storage), "exists", return_value=True):
            response = private_download_response(field, filename="مدرسة.zip")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response["Location"].startswith(
                "https://storage.example.test/private-bucket/media/schools/key/exports/file.zip?"
            )
        )
        for expected in ("X-Amz-Signature=", "X-Amz-Expires=3600", "response-content-disposition="):
            self.assertIn(expected, response["Location"])
        self.assertEqual(response["Cache-Control"], "private, no-store")

    def test_missing_file_is_an_error_not_a_broken_link(self):
        field = self._field()
        with patch.object(type(field.storage), "exists", return_value=False):
            with self.assertRaises(FileNotFoundError):
                private_download_response(field, filename="x.zip")


class TeacherCopyTests(ExportPartsBase):
    def setUp(self):
        super().setUp()
        self.colleague = self._member("0550444030", "teacher")
        self.mine = self._report(YEARS[0], "تقريري", image=b"my-image")
        self._report(YEARS[1], "تقرير زميلي", teacher=self.colleague, image=b"colleague-image")
        for owner, data in ((self.teacher, b"my-document"), (self.colleague, b"colleague-document")):
            Document.objects.create(
                school=self.school, owner=owner, title="وثيقة", file=SimpleUploadedFile("d.pdf", data)
            )
        self.previous = School.objects.create(name="مدرستي السابقة", code="previous-parts")
        self._report(YEARS[0], "تقرير قديم", school=self.previous, image=b"old-school-image")
        self.url = reverse("reports:my_data_files")

    def _request(self):
        self._login(self.teacher)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertRedirects(
                self.client.post(self.url), reverse("reports:my_data") + "#myFiles",
                fetch_redirect_response=False,
            )
        return list(GeneratedExportJob.objects.filter(kind=Kind.TEACHER_ZIP).order_by("part_number"))

    def test_copy_holds_own_reports_images_and_documents_from_every_school_only(self):
        jobs = self._request()
        self.assertEqual({job.school_id for job in jobs}, {self.school.pk, self.previous.pk})
        packages = self._packages(jobs)
        contents = [package.read(name) for package in packages for name in package.namelist()]
        for expected in (b"my-image", b"my-document", b"old-school-image", f"%PDF-{self.mine.pk}".encode()):
            self.assertIn(expected, contents)
        for forbidden in (b"colleague-image", b"colleague-document"):
            self.assertNotIn(forbidden, contents)
        names = [name for package in packages for name in package.namelist()]
        # ملخص المدرسة يحمل بيانات كل منسوبيها، فلا مكان له في نسخة معلم.
        self.assertNotIn("ملخص-البيانات.xlsx", names)
        self.assertFalse(any(name.startswith("البيانات/") for name in names))
        self.assertFalse(any("زميلي" in name for name in names))

    def test_index_lists_only_the_teachers_own_rows(self):
        from openpyxl import load_workbook

        package = self._packages(
            [job for job in self._request() if job.school_id == self.school.pk]
        )[0]
        workbook = load_workbook(BytesIO(package.read("فهرس-أعمالي.xlsx")))
        text = "\n".join(
            str(value) for sheet in workbook for row in sheet.iter_rows(values_only=True) for value in row
        )
        self.assertIn("تقريري", text)
        self.assertIn("كل السنوات", text)
        self.assertNotIn("تقرير زميلي", text)
        self.assertNotIn(self.colleague.name, text)

    def test_download_and_retry_belong_to_the_requesting_teacher(self):
        job = self._request()[0]
        page = self.client.get(reverse("reports:my_data"))
        self.assertContains(page, f"{self.url}?job={job.pk}")
        response = self.client.get(self.url, {"job": job.pk})
        self.assertEqual(response.status_code, 200)
        response.close()
        self._login(self.colleague)
        self.assertEqual(self.client.get(self.url, {"job": job.pk}).status_code, 404)
        self.assertEqual(
            self.client.post(reverse("reports:my_data_file_retry", args=[job.pk])).status_code, 404
        )

    @override_settings(SCHOOL_EXPORT_PART_UNITS=1)
    def test_split_teacher_copy_keeps_the_same_boundary(self):
        self._report(YEARS[1], "تقريري الثاني", image=b"my-second-image")
        contents = [
            package.read(name)
            for package in self._packages(self._request())
            for name in package.namelist()
        ]
        self.assertEqual(contents.count(b"my-image"), 1)
        self.assertEqual(contents.count(b"my-second-image"), 1)
        self.assertNotIn(b"colleague-image", contents)


@override_settings(HEAVY_EXPORT_ASYNC_ENABLED=True)
class PersonalYearCopyTests(TestCase):
    def setUp(self):
        cache.clear()
        media = TemporaryDirectory()
        self.addCleanup(media.cleanup)
        override = override_settings(MEDIA_ROOT=media.name)
        override.enable()
        self.addCleanup(override.disable)
        self.owner, self.workspace = self._workspace("0550555001")
        self.other, self.other_workspace = self._workspace("0550555002")
        self.report = PersonalReport.objects.create(
            workspace=self.workspace, title="درس تطبيقي", report_date=timezone.localdate(),
            academic_year=YEARS[1], description="وصف النشاط", teacher_name="معلم", school_name="مدرسة",
        )

    def _workspace(self, phone):
        owner = Teacher.objects.create_user(phone=phone, name="معلم مستقل", password="pass")
        return owner, PersonalWorkspace.objects.create(owner=owner, school_name="مدرسة")

    def _job(self, requested_by=None, workspace=None):
        with patch("reports.generated_exports.enqueue_named_task"):
            with self.captureOnCommitCallbacks(execute=True):
                batch, _created = start_personal_year_export(
                    workspace=workspace or self.workspace, academic_year=YEARS[1],
                    requested_by=requested_by or self.owner,
                )
        return GeneratedExportJob.objects.get(batch=batch)

    def test_copy_contains_a_real_arabic_pdf_for_each_report(self):
        job = self._job()
        self.assertTrue(build_generated_export_job(job.pk))
        job.refresh_from_db()
        self.assertEqual(job.status, Status.READY)
        self.assertTrue(job.artifact_file.name.startswith("personal/exports/"))
        with job.artifact_file.open("rb") as stream:
            package = zipfile.ZipFile(BytesIO(stream.read()))
        manifest = json.loads(package.read("manifest.json"))
        self.assertIn("درس تطبيقي", manifest["reports"][0]["pdf"])
        self.assertTrue(package.read(manifest["reports"][0]["pdf"]).startswith(b"%PDF"))

    def test_only_the_owner_can_build_or_download(self):
        foreign = self._job(requested_by=self.other)
        with self.assertRaises(ValueError):
            build_generated_export_job(foreign.pk)
        job = self._job()
        build_generated_export_job(job.pk)
        url = reverse("personal:year_export", args=[YEARS[1]])
        with patch("personal.workspace_views.personal_year_values", return_value=list(YEARS)):
            self.client.force_login(self.owner)
            response = self.client.get(url, {"job": job.pk})
            self.assertEqual(response.status_code, 200)
            response.close()
            self.client.force_login(self.other)
            self.assertEqual(self.client.get(url, {"job": job.pk}).status_code, 404)

    def test_request_shows_a_status_page_inside_the_personal_space(self):
        self.client.force_login(self.owner)
        url = reverse("personal:year_export", args=[YEARS[1]])
        with patch("personal.workspace_views.personal_year_values", return_value=list(YEARS)):
            with patch("reports.generated_exports.enqueue_named_task"):
                response = self.client.get(url, follow=True)
        self.assertEqual(response.status_code, 202)
        self.assertContains(response, 'http-equiv="refresh"', status_code=202)
        self.assertTemplateUsed(response, "personal/base.html")


class FollowUpPageTests(ExportPartsBase):
    def _state(self, school=None):
        return next(row for row in school_export_rows() if row.school == (school or self.school)).state

    def _batch(self, *, status=Status.READY, downloaded=False, school=None, **extra):
        now = timezone.now()
        return GeneratedExportJob.objects.create(
            school=school or self.school, kind=Kind.SCHOOL_ZIP, status=status,
            batch=extra.pop("batch", None) or uuid.uuid4(),
            artifact_file="x.zip" if status == Status.READY else "",
            expires_at=now + timedelta(days=7), downloaded_at=now if downloaded else None, **extra,
        )

    def test_each_school_state(self):
        self.assertEqual(self._state(), "empty")
        self._report(YEARS[0], "تقرير")
        self.assertEqual(self._state(), "none")
        first = self._batch()
        self.assertEqual(self._state(), "ready")
        self._batch(batch=first.batch, status=Status.RUNNING, part_number=2)
        self.assertEqual(self._state(), "building")
        GeneratedExportJob.objects.filter(part_number=2).update(status=Status.FAILED)
        self.assertEqual(self._state(), "failed")
        GeneratedExportJob.objects.update(status=Status.EXPIRED, artifact_file="")
        self.assertEqual(self._state(), "expired")
        GeneratedExportJob.objects.update(downloaded_at=timezone.now())
        self.assertEqual(self._state(), "downloaded")
        # نسخة أحدث لم تكتمل لا تلغي ما نُزّل فعلًا.
        self._batch(status=Status.FAILED)
        self.assertEqual(self._state(), "downloaded")
        GeneratedExportJob.objects.filter(status=Status.FAILED).delete()
        self._report(YEARS[1], "بعد النسخة")
        self.assertEqual(self._state(), "outdated")

    def test_school_without_an_active_manager_is_flagged_first(self):
        self._report(YEARS[0], "تقرير")
        School.objects.create(name="أ فارغة", code="empty-parts")
        SchoolMembership.objects.filter(teacher=self.manager).update(is_active=False)
        rows = school_export_rows()
        self.assertEqual((rows[0].school, rows[0].state), (self.school, "blocked"))

    def test_page_is_for_the_platform_owner_only(self):
        self._report(YEARS[0], "تقرير")
        url = reverse("reports:platform_school_exports")
        self._login(self.manager)
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(
            Teacher.objects.create_superuser(phone="0550444099", name="المالك", password="pass")
        )
        page = self.client.get(url)
        self.assertContains(page, "مدرسة الأجزاء")
        self.assertContains(page, "لم تُطلب")
        self.assertNotContains(self.client.get(url, {"show": "downloaded"}), "مدرسة الأجزاء")
        self.assertNotContains(self.client.get(url, {"q": "لا وجود لها"}), "مدرسة الأجزاء")

    def test_query_count_does_not_grow_with_schools(self):
        self._report(YEARS[0], "تقرير")
        with self.assertNumQueries(7):
            school_export_rows()
        for number in range(5):
            school = School.objects.create(name=f"مدرسة {number}", code=f"n-{number}")
            self._report(YEARS[0], "تقرير", school=school)
        with self.assertNumQueries(7):
            school_export_rows()
