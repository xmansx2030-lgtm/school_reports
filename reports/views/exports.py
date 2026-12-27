# reports/views/exports.py
# -*- coding: utf-8 -*-
"""تصدير بيانات المدرسة الكاملة (مدير المدرسة)."""
from __future__ import annotations

from django.http import HttpResponse, FileResponse

from ._helpers import *
from ._helpers import _get_active_school, _user_manager_schools

from ..services_export import (
    build_school_export_bytes,
    build_school_export_zip_file,
    export_filename,
    export_zip_filename,
    export_summary_counts,
)
from ..services_archive import school_archive_enabled
from ..export_batches import latest_batch
from ..generated_exports import async_exports_enabled, retry_export_part, start_school_export
from ..models import GeneratedExportJob
from ..sales_policy import purchases_closed
from .export_jobs import export_creation_is_limited, generated_export_job_response

_XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _require_manager_school(request: HttpRequest, *, require_addon=True):
    active_school = _get_active_school(request)
    if School.objects.filter(is_active=True).exists():
        if active_school is None:
            messages.error(request, "فضلاً اختر مدرسة أولاً.")
            return active_school, redirect("reports:select_school")
        if (not request.user.is_superuser) and active_school not in _user_manager_schools(request.user):
            messages.error(request, "ليست لديك صلاحية على هذه المدرسة.")
            return active_school, redirect("reports:select_school")
    if active_school is None:
        messages.error(request, "لا توجد مدرسة نشطة للتصدير.")
        return active_school, redirect("reports:admin_dashboard")
    # التصدير الكامل مرتبط باشتراك الأرشفة: غير مفعّل للمدارس غير المشتركة.
    # وبعد إيقاف الشراء لا سبيل إلى الإضافة، فيُتاح التصدير لكل مدرسة: بياناتها لها.
    if (
        require_addon
        and not school_archive_enabled(active_school)
        and not purchases_closed()
    ):
        messages.error(request, "ميزة التصدير مرتبطة باشتراك الأرشفة وغير مفعّلة لهذه المدرسة. فعّل الاشتراك أولاً.")
        return active_school, redirect("reports:my_subscription")
    return active_school, None


@login_required(login_url="reports:login")
@role_required({"manager"})
@require_http_methods(["GET"])
def school_data_export(request: HttpRequest) -> HttpResponse:
    """صفحة معاينة التصدير: تعرض ملخص ما سيُصدَّر مع زر التنزيل."""
    active_school, redirect_resp = _require_manager_school(request)
    if redirect_resp is not None:
        return redirect_resp

    counts = export_summary_counts(active_school)
    from ..school_export_snapshot import EXCLUDED_CONTENT, school_record_querysets

    record_counts = {name: queryset.count() for name, queryset in school_record_querysets(active_school)}
    return render(
        request,
        "reports/school_data_export.html",
        {
            "active_school": active_school,
            "counts": counts,
            "record_total": sum(record_counts.values()),
            "record_model_count": len(record_counts),
            "archive_filename": export_zip_filename(active_school),
            "archive_exclusions": EXCLUDED_CONTENT,
            "batch": latest_batch(
                school=active_school, kind=GeneratedExportJob.Kind.SCHOOL_ZIP
            ),
            "retention_days": settings.GENERATED_EXPORT_RETENTION_DAYS,
        },
    )


@login_required(login_url="reports:login")
@role_required({"manager"})
@ratelimit(key="user", rate="10/h", method="GET", block=True)
@require_http_methods(["GET"])
def school_data_export_download(request: HttpRequest) -> HttpResponse:
    """تنزيل ملف Excel لبيانات المدرسة الكاملة."""
    active_school, redirect_resp = _require_manager_school(request)
    if redirect_resp is not None:
        return redirect_resp

    try:
        content = build_school_export_bytes(active_school)
    except Exception:
        logger.exception("school_data_export_download failed school_id=%s", getattr(active_school, "id", None))
        messages.error(request, "تعذّر إنشاء ملف التصدير. حاول لاحقًا.")
        return redirect("reports:school_data_export")

    response = HttpResponse(content, content_type=_XLSX_CONTENT_TYPE)
    response["Content-Disposition"] = f'attachment; filename="{export_filename(active_school)}"'
    response["Content-Length"] = str(len(content))
    logger.info(
        "School data exported (xlsx) school_id=%s user_id=%s bytes=%s",
        getattr(active_school, "id", None),
        getattr(request.user, "id", None),
        len(content),
    )
    return response


@login_required(login_url="reports:login")
@role_required({"manager"})
@ratelimit(key="user", rate="720/h", method="GET", block=True)
@require_http_methods(["GET"])
def school_data_export_zip(request: HttpRequest) -> HttpResponse:
    """تنزيل أرشيف ZIP يحوي ملفات المدرسة الفعلية + ملف Excel فهرس."""
    job_id = request.GET.get("job")
    if job_id:
        active_school, redirect_resp = _require_manager_school(request, require_addon=False)
        if redirect_resp is not None:
            return redirect_resp
        return generated_export_job_response(
            request,
            job_id=job_id,
            fallback_url=reverse("reports:school_data_export"),
            expected_school=active_school,
            expected_kind=GeneratedExportJob.Kind.SCHOOL_ZIP,
        )
    if export_creation_is_limited(
        request, group="school-data-export-create", rate="6/h"
    ):
        response = HttpResponse("تجاوزت حد إنشاء ملفات التصدير. حاول لاحقًا.", status=429)
        response["Retry-After"] = "3600"
        return response

    active_school, redirect_resp = _require_manager_school(request)
    if redirect_resp is not None:
        return redirect_resp

    if async_exports_enabled():
        _batch, created = start_school_export(school=active_school, requested_by=request.user)
        if created:
            messages.info(request, "بدأ تجهيز نسخة المدرسة. يمكنك مغادرة الصفحة والعودة إليها لاحقًا.")
        return redirect(f"{reverse('reports:school_data_export')}#exportFiles")

    try:
        zip_file, metadata = build_school_export_zip_file(
            active_school, request=request, return_metadata=True,
        )
    except Exception:
        logger.exception("school_data_export_zip failed school_id=%s", getattr(active_school, "id", None))
        messages.error(request, "تعذّر إنشاء أرشيف التصدير. حاول لاحقًا.")
        return redirect("reports:school_data_export")

    logger.info(
        "School files exported (zip) school_id=%s user_id=%s",
        getattr(active_school, "id", None),
        getattr(request.user, "id", None),
    )
    # FileResponse يبثّ الملف ويغلقه تلقائيًا (يدعم الأرشيفات الكبيرة المسكوبة للقرص)
    response = FileResponse(
        zip_file,
        as_attachment=True,
        filename=export_zip_filename(active_school),
        content_type="application/zip",
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Archive-Status"] = "partial" if metadata["is_partial"] else "complete"
    return response


@login_required(login_url="reports:login")
@role_required({"manager"})
@ratelimit(key="user", rate="30/h", method="POST", block=True)
@require_http_methods(["POST"])
def school_data_export_retry(request: HttpRequest, pk: int) -> HttpResponse:
    """يعيد تجهيز جزء فاشل وحده، ولا يمس الأجزاء الجاهزة."""
    active_school, redirect_resp = _require_manager_school(request, require_addon=False)
    if redirect_resp is not None:
        return redirect_resp
    job = get_object_or_404(
        GeneratedExportJob,
        pk=pk,
        school=active_school,
        kind=GeneratedExportJob.Kind.SCHOOL_ZIP,
    )
    # يبني العامل الأجزاء بصلاحية طالبها. فإن تغيّر المدير أثناء التجهيز انتقل
    # ما لم يكتمل منها إلى المدير الحالي.
    GeneratedExportJob.objects.filter(
        batch=job.batch,
        batch__isnull=False,
        status__in=(GeneratedExportJob.Status.FAILED, GeneratedExportJob.Status.QUEUED),
    ).update(requested_by=request.user)
    if retry_export_part(job):
        messages.info(request, "أُعيد الجزء إلى قائمة التجهيز.")
    return redirect(f"{reverse('reports:school_data_export')}#exportFiles")
