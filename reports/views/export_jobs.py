from __future__ import annotations

import logging

from django.conf import settings
from django.contrib import messages
from django.db.models import Q
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django_ratelimit.core import is_ratelimited

from ..direct_download import private_download_response
from ..models import GeneratedExportJob

logger = logging.getLogger(__name__)


def export_creation_is_limited(request, *, group: str, rate: str) -> bool:
    """Rate-limit new builds while allowing lightweight status polling."""
    return bool(
        is_ratelimited(
            request,
            group=group,
            key="user",
            rate=rate,
            method="GET",
            increment=True,
        )
    )


def generated_export_job_response(
    request, *, job_id, fallback_url: str, expected_school=None, expected_kind=None,
    expected_workspace=None, base_template: str = "base.html",
) -> HttpResponse:
    """Authorised status/download response reused by existing export URLs."""
    try:
        # نسخة المدرسة لإدارتها لا لمن طلبها: يتسلّمها المدير الجديد إن تغيّر
        # المدير، وصلاحيته على المدرسة تُفحص أدناه.
        job = GeneratedExportJob.objects.select_related("archive", "school").get(
            Q(requested_by=request.user) | Q(kind=GeneratedExportJob.Kind.SCHOOL_ZIP),
            pk=int(job_id),
        )
    except (GeneratedExportJob.DoesNotExist, TypeError, ValueError):
        raise Http404("مهمة التصدير غير موجودة") from None

    if (
        (expected_school is not None and job.school_id != expected_school.pk)
        or (expected_kind is not None and job.kind != expected_kind)
    ):
        raise Http404("مهمة التصدير غير موجودة")

    if job.kind == GeneratedExportJob.Kind.PERSONAL_YEAR_ZIP and (
        expected_workspace is None
        or (job.parameters or {}).get("workspace") != expected_workspace.pk
    ):
        raise Http404("مهمة التصدير غير موجودة")

    if job.kind == GeneratedExportJob.Kind.SCHOOL_ZIP:
        from ..permissions import is_school_manager
        from ._helpers import _get_active_school

        active_school = expected_school or _get_active_school(request)
        if active_school is None or active_school.pk != job.school_id or not (
            request.user.is_superuser
            or is_school_manager(request.user, active_school=job.school)
        ):
            raise Http404("مهمة التصدير غير موجودة")

    if (
        job.status == GeneratedExportJob.Status.READY
        and job.expires_at
        and job.expires_at <= timezone.now()
    ):
        try:
            if getattr(job.artifact_file, "name", ""):
                job.artifact_file.delete(save=False)
        finally:
            GeneratedExportJob.objects.filter(pk=job.pk).update(
                artifact_file="",
                status=GeneratedExportJob.Status.EXPIRED,
            )
            job.status = GeneratedExportJob.Status.EXPIRED

    if job.status == GeneratedExportJob.Status.READY:
        if job.archive_id:
            messages.success(request, "اكتمل إنشاء نسخة الأرشيف وحُفظت بصورة دائمة.")
            return redirect(
                f"{reverse('reports:school_archive')}?year={job.archive.academic_year}&snapshot={job.archive_id}"
            )
        if getattr(job.artifact_file, "name", ""):
            try:
                response = private_download_response(
                    job.artifact_file,
                    filename=job.filename or "export.zip",
                    content_type=job.content_type or "application/zip",
                )
            except Exception:
                logger.exception("Generated export download failed job=%s", job.pk)
                messages.error(request, "تعذر فتح الملف الجاهز. أعد إنشاء التصدير.")
                return redirect(fallback_url)
            GeneratedExportJob.objects.filter(pk=job.pk, downloaded_at__isnull=True).update(
                downloaded_at=timezone.now()
            )
            logger.info(
                "Generated export downloaded job=%s kind=%s user_id=%s",
                job.pk, job.kind, request.user.pk,
            )
            return response

    if job.status in {GeneratedExportJob.Status.FAILED, GeneratedExportJob.Status.EXPIRED}:
        message = (
            "انتهت صلاحية ملف التصدير؛ أنشئ نسخة جديدة."
            if job.status == GeneratedExportJob.Status.EXPIRED
            else "تعذر إنشاء ملف التصدير. حاول مرة أخرى."
        )
        messages.error(request, message)
        return redirect(fallback_url)

    now = timezone.now()
    is_waiting_turn = bool(
        job.batch and job.status == GeneratedExportJob.Status.QUEUED and job.dispatched_at is None
    )
    waiting_since = job.dispatched_at or job.created_at
    waiting_seconds = max(0, int((now - waiting_since).total_seconds()))
    stale_after = max(
        30,
        int(getattr(settings, "GENERATED_EXPORT_QUEUE_STALE_SECONDS", 120) or 120),
    )
    recovery_enqueued = bool(
        (job.parameters or {}).get("core_recovery_enqueued_at")
    )

    return render(
        request,
        "reports/generated_export_status.html",
        {
            "job": job,
            "refresh_url": request.get_full_path(),
            "fallback_url": fallback_url,
            "waiting_seconds": waiting_seconds,
            "is_delayed": (
                job.status == GeneratedExportJob.Status.QUEUED
                and not is_waiting_turn
                and waiting_seconds >= stale_after
            ),
            "is_waiting_turn": is_waiting_turn,
            "base_template": base_template,
            "recovery_enqueued": recovery_enqueued,
        },
        status=202,
    )
