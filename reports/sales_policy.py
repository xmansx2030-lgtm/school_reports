# reports/sales_policy.py
# -*- coding: utf-8 -*-
"""إيقاف التسجيل الجديد والشراء تمهيدًا لإغلاق المنصة.

مفتاحان في ``PlatformSettings``، وهذه الوحدة هي المصدر الوحيد لقراءتهما:

* ``signups_closed`` — لا مدرسة جديدة ولا مساحة معلم جديدة ولا تجربة إضافية.
* ``purchases_closed`` — لا تجديد ولا ترقية ولا إضافات. ويُغلق التسجيل معه
  حتمًا: تجربةٌ لا يمكن الاشتراك بعدها وعدٌ لا يُوفى به.

**ما لا يتأثر عمدًا.** الاشتراكات السارية تكمل مدتها، واستدعاءات بوابات الدفع
والمطابقة الدورية تبقى عاملة: من دفع قبل الإيقاف يجب أن يُفعَّل اشتراكه. لذلك
يُفحص المفتاح عند **إنشاء** الطلب، لا عند تطبيق أثر دفعة محصّلة.

**قراءتان لا واحدة.** المنع يقرأ من القاعدة مباشرة ويترك الخطأ يظهر، فلا يُباع
شيء لأن القراءة تعثّرت. أما العرض فيُكمل كأن البيع مفتوح، فلا تسقط صفحة بسببه.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from django.db.models import Count, Max
from django.shortcuts import render
from django.utils import timezone

from core.observability import soft_call

DEFAULT_CLOSED_MESSAGE = (
    "أوقفت منصة توثيق استقبال الاشتراكات الجديدة والتجديد تمهيدًا لإغلاقها. "
    "تستمر الاشتراكات السارية حتى نهاية مدتها."
)
SIGNUPS_ONLY_CLOSED_MESSAGE = (
    "لا تستقبل منصة توثيق تسجيلات جديدة حاليًا. "
    "تستمر خدمة المشتركين الحاليين كالمعتاد."
)
OWNER_EXCEPTION_WARNING = (
    "البيع متوقف تمهيدًا لإغلاق المنصة. نُفّذ هذا الإجراء استثناءً إداريًا، "
    "وقد يؤخر تاريخ الإغلاق."
)

# ما يبقى متاحًا لمدرسة انتهى اشتراكها بعد إيقاف الشراء: لم يعد أمامها تجديدٌ
# تستعيد به الوصول، فحجبُ نسختها يعني فقدها.
DATA_TAKEOUT_VIEWS = frozenset(
    {
        "reports:my_data",
        "reports:my_data_download",
        "reports:my_data_readable",
        "reports:my_data_files",
        "reports:my_data_file_retry",
        "reports:request_erasure",
    }
)
MANAGER_DATA_TAKEOUT_VIEWS = frozenset(
    {
        "reports:school_data_export",
        "reports:school_data_export_download",
        "reports:school_data_export_zip",
        "reports:school_data_export_retry",
    }
)


@dataclass(frozen=True)
class SalesState:
    signups_closed: bool = False
    purchases_closed: bool = False
    message: str = DEFAULT_CLOSED_MESSAGE


def sales_state() -> SalesState:
    """الحالة الفعلية من القاعدة. تُستعمل في كل قرار منع."""
    from .models import PlatformSettings

    row = (
        PlatformSettings.objects.order_by("id")
        .values("signups_closed", "purchases_closed", "sales_closed_message")
        .first()
    )
    if row is None:
        return SalesState()
    purchases_closed = bool(row["purchases_closed"])
    default_message = (
        DEFAULT_CLOSED_MESSAGE if purchases_closed else SIGNUPS_ONLY_CLOSED_MESSAGE
    )
    return SalesState(
        signups_closed=bool(row["signups_closed"]) or purchases_closed,
        purchases_closed=purchases_closed,
        message=(row["sales_closed_message"] or "").strip() or default_message,
    )


def sales_state_for_display() -> SalesState:
    """للقوالب والنصوص فقط، لا لقرار منع."""
    return soft_call("sales.display_state", sales_state, default=SalesState())


def signups_closed() -> bool:
    return sales_state().signups_closed


def purchases_closed() -> bool:
    return sales_state().purchases_closed


def sales_closed_response(request, *, status: int = 403):
    """الصفحة العامة التي تحلّ محلّ التسجيل والأسعار بعد الإيقاف."""
    response = render(
        request,
        "reports/sales_closed.html",
        {"sales_message": sales_state_for_display().message},
        status=status,
    )
    response["Cache-Control"] = "no-store, private"
    response["CDN-Cache-Control"] = "no-store"
    response["Cloudflare-CDN-Cache-Control"] = "no-store"
    return response


@dataclass(frozen=True)
class ClosingOutlook:
    """ما يحتاجه مالك المنصة ليعرف متى يمكن الإغلاق وما الذي يعلّقه."""

    closing_date: date | None
    school_end: date | None
    school_count: int
    personal_end: date | None
    personal_count: int
    open_ended_personal_count: int
    archive_addon_end: date | None
    pending_payment_count: int


def closing_outlook() -> ClosingOutlook:
    """نهاية آخر اشتراك فعال للمدارس والمعلمين.

    التاريخ مشتقّ ولا يُخزَّن: إلغاءُ اشتراك أو استثناءٌ إداري يغيّره. والباقات
    الشخصية بلا تاريخ انتهاء تُعدّ وحدها، وإلا لما حلّ موعد الإغلاق أبدًا.
    """
    from personal.models import PersonalPayment, PersonalSubscription

    from .models import Payment, SchoolArchiveAddon, SchoolSubscription

    today = timezone.localdate()
    schools = SchoolSubscription.objects.filter(
        is_active=True, end_date__gte=today, school__is_active=True
    ).aggregate(end=Max("end_date"), count=Count("id"))
    active_personal = PersonalSubscription.objects.filter(
        is_active=True, workspace__owner__is_active=True
    )
    personal = active_personal.filter(end_date__gte=today).aggregate(
        end=Max("end_date"), count=Count("id")
    )
    archive = SchoolArchiveAddon.objects.filter(
        is_enabled=True, end_date__gte=today, paid_amount__gt=0, school__is_active=True
    ).aggregate(end=Max("end_date"))
    pending = (
        Payment.objects.filter(status=Payment.Status.PENDING).count()
        + PersonalPayment.objects.filter(status=PersonalPayment.Status.PENDING).count()
    )
    return ClosingOutlook(
        closing_date=max(filter(None, (schools["end"], personal["end"])), default=None),
        school_end=schools["end"],
        school_count=schools["count"],
        personal_end=personal["end"],
        personal_count=personal["count"],
        open_ended_personal_count=active_personal.filter(end_date__isnull=True).count(),
        archive_addon_end=archive["end"],
        pending_payment_count=pending,
    )
