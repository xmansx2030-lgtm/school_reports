# reports/views/data_rights.py
# -*- coding: utf-8 -*-
"""شاشة «بياناتي»: النسخة المقروءة وطلب الإتلاف.

سياسة الخصوصية تَعِد بحقوق نظام حماية البيانات الشخصية، وكان الوفاء بها يمرّ
بنموذج شكاوى ومعالجة يدوية. هذه الشاشة تجعل حق الوصول فورياً، وتجعل طلب
الإتلاف مسجَّلاً ومُتتبَّعاً بدل بريدٍ قد لا يُردّ عليه.

**النطاق مثبَّت في الكود لا في الطلب.** كل استعلام هنا يبدأ من ``request.user``؛
فليس في المسار معامل يمكن التلاعب به لتنزيل نسخة شخصٍ آخر. راجع
``reports/tests/test_data_rights.py`` حيث يُفحص ذلك صراحةً.
"""
from __future__ import annotations

import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from django_ratelimit.decorators import ratelimit

from ..export_batches import latest_batch
from ..generated_exports import retry_export_part, start_teacher_export
from ..models import (
    Document,
    ErasureRequest,
    GeneratedExportJob,
    Report,
    School,
    TeacherAchievementFile,
)
from ..data_rights_notifications import notify_erasure_received
from ..services_data_rights import SECTIONS, build_personal_data_export, build_readable_sections
from .export_jobs import generated_export_job_response


def _schools_with_my_work(user) -> list[School]:
    """كل مدرسة للمستخدم فيها تقرير أو ملف إنجاز أو وثيقة، ولو انتقل منها."""
    owned = (
        Report.objects.filter(teacher=user),
        TeacherAchievementFile.objects.filter(teacher=user),
        Document.objects.filter(owner=user),
    )
    school_ids = {
        school_id
        for queryset in owned
        for school_id in queryset.order_by().values_list("school_id", flat=True).distinct()
        if school_id
    }
    return list(School.objects.filter(pk__in=school_ids).order_by("name"))


@login_required(login_url="reports:login")
@require_http_methods(["GET"])
def my_data(request: HttpRequest) -> HttpResponse:
    """صفحة الحقوق: ما نحتفظ به، وكيف تأخذ نسخة، وكيف تطلب الإتلاف."""
    open_request = (
        ErasureRequest.objects.filter(teacher=request.user)
        .order_by("-created_at", "-id")
        .first()
    )
    return render(
        request,
        "reports/my_data.html",
        {
            "active": "my_data",
            "erasure_request": open_request,
            "covered_sections_count": len(SECTIONS),
            "file_schools": _schools_with_my_work(request.user),
            "files_batch": latest_batch(
                requested_by=request.user, kind=GeneratedExportJob.Kind.TEACHER_ZIP
            ),
        },
    )


@login_required(login_url="reports:login")
# بناء النسخة يمرّ على أحد عشر جدولاً. حدٌّ منخفض عمداً: الحق فوري، لكنه ليس
# وسيلةً لإشغال القاعدة.
@ratelimit(key="user", rate="5/h", method="GET", block=True)
@require_http_methods(["GET"])
def my_data_download(request: HttpRequest) -> HttpResponse:
    """تنزيل نسخة البيانات الشخصية بصيغة JSON."""
    payload = build_personal_data_export(request.user)
    body = json.dumps(payload, ensure_ascii=False, indent=2)

    stamp = timezone.now().strftime("%Y%m%d")
    response = HttpResponse(body, content_type="application/json; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="tawtheeq-my-data-{stamp}.json"'
    # نسخةُ بياناتٍ شخصية: لا تُخزَّن في أي كاش مشترك ولا تُفهرَس.
    response["Cache-Control"] = "private, no-store"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


@login_required(login_url="reports:login")
@ratelimit(key="user", rate="5/h", method="GET", block=True)
@require_http_methods(["GET"])
def my_data_readable(request: HttpRequest) -> HttpResponse:
    """نسخة عربية مقروءة قابلة للطباعة، إلى جانب JSON التقني."""
    payload = build_personal_data_export(request.user)
    response = render(
        request,
        "reports/my_data_readable.html",
        {
            "payload": payload,
            "readable_sections": build_readable_sections(payload),
            "generated_at": timezone.now(),
        },
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


@login_required(login_url="reports:login")
@ratelimit(key="user", rate="5/h", method="POST", block=True)
@require_http_methods(["GET", "POST"])
def my_data_files(request: HttpRequest) -> HttpResponse:
    """تقارير المستخدم PDF مع صورها ووثائقه: يطلبها بـ POST وينزّلها بـ GET."""
    page = f"{reverse('reports:my_data')}#myFiles"
    if request.method == "GET":
        job_id = request.GET.get("job")
        if not job_id:
            return redirect(page)
        return generated_export_job_response(
            request,
            job_id=job_id,
            fallback_url=page,
            expected_kind=GeneratedExportJob.Kind.TEACHER_ZIP,
        )
    schools = _schools_with_my_work(request.user)
    if not schools:
        messages.info(request, "لا توجد لك تقارير أو ملفات محفوظة في مدرسة.")
        return redirect(page)
    _batch, created = start_teacher_export(teacher=request.user, schools=schools)
    if created:
        messages.info(request, "بدأ تجهيز ملفاتك. يمكنك مغادرة الصفحة والعودة إليها لاحقًا.")
    return redirect(page)


@login_required(login_url="reports:login")
@ratelimit(key="user", rate="30/h", method="POST", block=True)
@require_http_methods(["POST"])
def my_data_file_retry(request: HttpRequest, pk: int) -> HttpResponse:
    job = get_object_or_404(
        GeneratedExportJob,
        pk=pk,
        requested_by=request.user,
        kind=GeneratedExportJob.Kind.TEACHER_ZIP,
    )
    if retry_export_part(job):
        messages.info(request, "أُعيد الملف إلى قائمة التجهيز.")
    return redirect(f"{reverse('reports:my_data')}#myFiles")


@login_required(login_url="reports:login")
@ratelimit(key="user", rate="5/h", method="POST", block=True)
@require_http_methods(["POST"])
def request_erasure(request: HttpRequest) -> HttpResponse:
    """تسجيل طلب إتلاف بيانات.

    الطلب المفتوح واحدٌ لكل شخص — يحرسه قيدٌ في القاعدة — فإعادةُ الإرسال
    تُطمئن ولا تُنشئ صفاً ثانياً يُشتّت المعالجة.
    """
    existing = ErasureRequest.objects.filter(
        teacher=request.user,
        status__in=[ErasureRequest.Status.RECEIVED, ErasureRequest.Status.IN_REVIEW],
    ).first()

    if existing:
        messages.info(
            request,
            "لديك طلب إتلاف قائم قيد المعالجة. سنبلغك بالنتيجة ضمن المدد النظامية.",
        )
        return redirect("reports:my_data")

    if request.POST.get("acknowledge_review") != "yes":
        messages.error(
            request,
            "أكّد فهمك أن الطلب يخضع للمراجعة وأن بعض السجلات قد يلزم الاحتفاظ بها.",
        )
        return redirect("reports:my_data")

    try:
        with transaction.atomic():
            erasure_request = ErasureRequest.objects.create(
                teacher=request.user,
                reason=(request.POST.get("reason") or "").strip()[:2000],
            )
    except IntegrityError:
        # طلبان متزامنان قد يجتازان فحص ``existing`` معاً؛ قيد القاعدة هو
        # الحارس النهائي، ونحوّل السباق إلى نتيجة مطمئنة لا صفحة خطأ.
        messages.info(request, "لديك طلب إتلاف قائم بالفعل، ويمكنك متابعة حالته هنا.")
        return redirect("reports:my_data")
    notify_erasure_received(erasure_request)
    messages.success(
        request,
        "سُجّل طلب الإتلاف. سنراجعه ونبلغك بالنتيجة ضمن المدد النظامية، وقد "
        "يتعذّر إتلاف ما يوجب النظام الاحتفاظ به.",
    )
    return redirect("reports:my_data")
