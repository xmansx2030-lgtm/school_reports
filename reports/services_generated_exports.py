"""Business service for building and persisting generated export artifacts."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.core.files import File
from django.db import transaction
from django.utils import timezone

from core import opmetrics
from core.observability import report_degraded as _degraded, soft_fail

from .cache_utils import redis_cache_lock
from .models import GeneratedExportJob, School, SchoolYearArchive, Teacher
from .school_export_parts import (
    WHOLE,
    ExportBudgetExceeded,
    ExportPart,
    merged_records,
    split_records,
)

logger = logging.getLogger(__name__)


def locked_generated_export_job(job_id: int) -> GeneratedExportJob | None:
    """Lock only the job row; nullable joins make PostgreSQL reject FOR UPDATE."""
    return GeneratedExportJob.objects.select_for_update().filter(pk=job_id).first()


def _job_part(job: GeneratedExportJob) -> ExportPart:
    parameters = job.parameters or {}
    if parameters.get("only"):
        return ExportPart(only=parameters["only"], title=job.part_title)
    if parameters.get("rest"):
        siblings = GeneratedExportJob.objects.filter(
            batch=job.batch, school_id=job.school_id
        ).values_list("parameters", flat=True)
        return ExportPart(
            excluding=merged_records((row or {}).get("only") or {} for row in siblings),
            title=job.part_title,
        )
    return WHOLE


def _part_filename(job: GeneratedExportJob, filename: str) -> str:
    parameters = job.parameters or {}
    if not (parameters.get("only") or parameters.get("rest")):
        return filename
    from .services_export import _safe_segment

    stem = filename.removesuffix(".zip")
    title = job.part_title.removeprefix(f"{job.school.name} — ")
    return f"{stem} - {job.part_number:02d} - {_safe_segment(title)}.zip"


def _split_part(job: GeneratedExportJob) -> bool:
    """يقسم جزءًا تجاوز مهلته نصفين. إعادةُ المحاولة به كما هو تفشل بالطريقة نفسها."""
    parameters = dict(job.parameters or {})
    halves = split_records(parameters.get("only") or {})
    if halves is None:
        return False
    parameters = {
        key: value for key, value in parameters.items() if not key.startswith("core_recovery_")
    }
    with transaction.atomic():
        GeneratedExportJob.objects.filter(pk=job.pk).update(
            parameters={**parameters, "only": halves[0]},
            status=GeneratedExportJob.Status.QUEUED,
            started_at=None,
            dispatched_at=None,
        )
        GeneratedExportJob.objects.create(
            school_id=job.school_id,
            requested_by_id=job.requested_by_id,
            kind=job.kind,
            batch=job.batch,
            part_number=job.part_number,
            part_title=f"{job.part_title[:140]} - تتمة",
            parameters={**parameters, "only": halves[1]},
        )
    logger.warning("Export part exceeded its budget and was split job=%s", job.pk)
    return True


def build_generated_export_job(job_id: int) -> bool:
    """Build a ZIP and persist its durable export-job state."""
    from .services_archive import (
        archive_snapshot_capacity_error,
        sync_school_archive_storage_usage,
    )
    from .services_export import (
        archive_zip_filename,
        build_school_export_zip_file,
        export_zip_filename,
    )
    from .permissions import is_school_manager

    def require_school_export_permission(user: Teacher | None, school: School) -> None:
        if user is None or not (
            user.is_active
            and (user.is_superuser or is_school_manager(user, active_school=school))
        ):
            raise ValueError("لم تعد صلاحية تصدير المدرسة متاحة لطالب النسخة.")

    with redis_cache_lock(
        f"generated-export:build:{int(job_id)}",
        timeout=31 * 60,
    ) as acquired:
        if not acquired:
            logger.info(
                "Generated export already owned by another worker job=%s",
                job_id,
            )
            return True

        with transaction.atomic():
            job = locked_generated_export_job(job_id)
            if job is None:
                return False
            if job.status == GeneratedExportJob.Status.READY:
                return True
            if job.status == GeneratedExportJob.Status.EXPIRED:
                return False
            job.status = GeneratedExportJob.Status.RUNNING
            job.started_at = timezone.now()
            job.error_message = ""
            job.save(update_fields=["status", "started_at", "error_message"])

        zip_file: Any | None = None
        archive: SchoolYearArchive | None = None
        metadata: dict[str, Any] | None = None
        try:
            school = School.objects.filter(pk=job.school_id).first()
            requested_by = Teacher.objects.filter(pk=job.requested_by_id).first()
            params = dict(job.parameters or {})

            budget_seconds = getattr(settings, "GENERATED_EXPORT_BUILD_SECONDS", 1380)

            if job.kind == GeneratedExportJob.Kind.PERSONAL_YEAR_ZIP:
                from personal.exports import (
                    build_personal_year_zip,
                    exportable_workspace,
                    personal_year_filename,
                )

                academic_year = str(params.get("academic_year") or "")
                workspace = exportable_workspace(params.get("workspace"), requested_by)
                zip_file, metadata = build_personal_year_zip(
                    workspace, academic_year, time_budget_seconds=budget_seconds
                )
                filename = personal_year_filename(academic_year)
            elif school is None:
                raise ValueError("المدرسة المرتبطة بالنسخة لم تعد موجودة.")
            elif job.kind == GeneratedExportJob.Kind.SCHOOL_ZIP:
                require_school_export_permission(requested_by, school)
                zip_file, metadata = build_school_export_zip_file(
                    school,
                    request=None,
                    return_metadata=True,
                    part=_job_part(job),
                    time_budget_seconds=budget_seconds,
                )
                filename = _part_filename(job, export_zip_filename(school))
            elif job.kind == GeneratedExportJob.Kind.TEACHER_ZIP:
                if requested_by is None or not requested_by.is_active:
                    raise ValueError("حساب صاحب النسخة لم يعد نشطًا.")
                zip_file, metadata = build_school_export_zip_file(
                    school,
                    teacher=requested_by,
                    school_wide=False,
                    request=None,
                    return_metadata=True,
                    part=_job_part(job),
                    time_budget_seconds=budget_seconds,
                )
                filename = _part_filename(job, f"أعمالي - {export_zip_filename(school)}")
            else:
                academic_year = str(params.get("academic_year") or "").strip()
                if not academic_year:
                    raise ValueError("السنة الدراسية مطلوبة لإنشاء الأرشيف.")
                school_wide = bool(params.get("school_wide", True))
                zip_file, metadata = build_school_export_zip_file(
                    school,
                    academic_year=academic_year,
                    teacher=requested_by,
                    school_wide=school_wide,
                    request=None,
                    return_metadata=True,
                    time_budget_seconds=budget_seconds,
                )
                filename = archive_zip_filename(school, academic_year)

            try:
                zip_file.seek(0, 2)
                size_bytes = int(zip_file.tell())
                zip_file.seek(0)
            except Exception:
                size_bytes = int((metadata or {}).get("archive_size_bytes") or 0)

            if job.kind == GeneratedExportJob.Kind.ARCHIVE_SNAPSHOT:
                if metadata is None:
                    raise RuntimeError("Archive export metadata is missing.")
                capacity_error = archive_snapshot_capacity_error(school, size_bytes)
                if capacity_error:
                    raise ValueError(capacity_error)

                academic_year = str(params.get("academic_year") or "").strip()
                with transaction.atomic():
                    School.objects.select_for_update().get(pk=school.pk)
                    locked_job = GeneratedExportJob.objects.select_for_update().get(
                        pk=job.pk
                    )
                    if locked_job.status == GeneratedExportJob.Status.READY:
                        return True
                    latest_version = (
                        SchoolYearArchive.objects.filter(
                            school=school,
                            academic_year=academic_year,
                        )
                        .order_by("-version")
                        .values_list("version", flat=True)
                        .first()
                        or 0
                    )
                    archive = SchoolYearArchive(
                        school=school,
                        academic_year=academic_year,
                        version=int(latest_version) + 1,
                        status=(
                            SchoolYearArchive.Status.PARTIAL
                            if metadata["is_partial"]
                            else SchoolYearArchive.Status.READY
                        ),
                        archive_sha256=metadata["archive_sha256"],
                        file_count=metadata["file_count"],
                        missing_file_count=metadata["missing_file_count"],
                        failed_pdf_count=metadata["failed_pdf_count"],
                        report_count=metadata["report_count"],
                        achievement_count=metadata["achievement_count"],
                        leadership_count=metadata["leadership_count"],
                        ticket_count=metadata["ticket_count"],
                        circular_count=metadata["circular_count"],
                        notification_count=metadata["notification_count"],
                        assignment_count=int(
                            metadata.get("assignment_count") or 0
                        ),
                        plan_count=int(metadata.get("plan_count") or 0),
                        initiative_count=int(metadata.get("initiative_count") or 0),
                        lab_asset_count=int(metadata.get("lab_asset_count") or 0),
                        lab_handover_count=int(
                            metadata.get("lab_handover_count") or 0
                        ),
                        lab_experiment_count=int(
                            metadata.get("lab_experiment_count") or 0
                        ),
                        notes=metadata["notes"],
                        created_by=requested_by,
                    )
                    archive.archive_file.save(filename, File(zip_file), save=False)
                    archive.save()
                    locked_job.status = GeneratedExportJob.Status.READY
                    locked_job.archive = archive
                    locked_job.filename = filename
                    locked_job.size_bytes = size_bytes
                    locked_job.completed_at = timezone.now()
                    locked_job.expires_at = None
                    locked_job.save(
                        update_fields=[
                            "status",
                            "archive",
                            "filename",
                            "size_bytes",
                            "completed_at",
                            "expires_at",
                        ]
                    )
                sync_school_archive_storage_usage(school)
            else:
                if job.kind == GeneratedExportJob.Kind.SCHOOL_ZIP:
                    # The IO-heavy build may take minutes. A removed manager
                    # must not acquire a new durable export after losing access.
                    requested_by = Teacher.objects.filter(pk=job.requested_by_id).first()
                    require_school_export_permission(requested_by, school)
                    current_status = GeneratedExportJob.objects.filter(pk=job.pk).values_list("status", flat=True).first()
                    if current_status != GeneratedExportJob.Status.RUNNING:
                        return False
                job.artifact_file.save(filename, File(zip_file), save=False)
                job.status = GeneratedExportJob.Status.READY
                job.filename = filename
                job.content_type = "application/zip"
                job.size_bytes = size_bytes
                job.completed_at = timezone.now()
                job.issue_count = int((metadata or {}).get("missing_file_count") or 0) + int(
                    (metadata or {}).get("failed_pdf_count") or 0
                )
                job.expires_at = timezone.now() + timedelta(
                    days=max(1, int(getattr(settings, "GENERATED_EXPORT_RETENTION_DAYS", 7) or 7))
                )
                job.save(
                    update_fields=[
                        "artifact_file",
                        "status",
                        "filename",
                        "content_type",
                        "size_bytes",
                        "completed_at",
                        "expires_at",
                        "issue_count",
                    ]
                )
                if job.batch:
                    # تنتهي الأجزاء معًا: جزء أول ينتهي قبل اكتمال الأخير يُفسد النسخة.
                    GeneratedExportJob.objects.filter(
                        batch=job.batch, status=GeneratedExportJob.Status.READY
                    ).update(expires_at=job.expires_at)

            opmetrics.increment(f"generated_export.success.{job.kind}")
            logger.info(
                "Generated export ready job=%s kind=%s school=%s bytes=%s",
                job.pk,
                job.kind,
                job.school_id,
                size_bytes,
            )
            return True
        except Exception as exc:
            if isinstance(exc, (ExportBudgetExceeded, SoftTimeLimitExceeded)) and _split_part(job):
                opmetrics.increment("generated_export.split")
                return False
            logger.exception("Generated export failed job=%s", job_id)
            GeneratedExportJob.objects.filter(pk=job_id).update(
                status=GeneratedExportJob.Status.FAILED,
                error_message=str(exc)[:500],
                completed_at=timezone.now(),
            )
            opmetrics.increment("generated_export.failed")
            if archive is not None and archive.archive_file.name:
                try:
                    persisted = bool(
                        archive.pk
                        and SchoolYearArchive.objects.filter(pk=archive.pk).exists()
                    )
                    if not persisted:
                        archive.archive_file.delete(save=False)
                except Exception:
                    # ملفٌ يتيم في R2 يُحتسب على حصة المدرسة إلى الأبد.
                    _degraded(
                        "storage.orphan_archive_cleanup",
                        archive_id=getattr(archive, "pk", None),
                    )
            if (
                job.kind != GeneratedExportJob.Kind.ARCHIVE_SNAPSHOT
                and getattr(job.artifact_file, "name", "")
            ):
                with soft_fail("storage.orphan_export_cleanup", job_id=job.pk):
                    job.artifact_file.delete(save=False)
            raise
        finally:
            if zip_file is not None:
                with soft_fail("export.close_zip_handle"):
                    zip_file.close()
