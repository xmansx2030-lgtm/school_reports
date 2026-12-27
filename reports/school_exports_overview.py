"""أي المدارس أخذت نسختها قبل الإغلاق، وأيها يحتاج إلى متابعة."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from django.db.models import Count, Max
from django.utils import timezone

from .export_batches import ExportBatch, group_batches
from .models import (
    Document,
    GeneratedExportJob,
    Report,
    School,
    SchoolMembership,
    SchoolSubscription,
    Teacher,
    TeacherAchievementFile,
)

# الترتيب ترتيب المتابعة: ما يعطّل الإغلاق أولًا.
STATES = {
    "blocked": ("لا أحد يستطيع التنزيل", "danger"),
    "failed": ("تعذر تجهيزها", "danger"),
    "expired": ("انتهت قبل التنزيل", "warning"),
    "none": ("لم تُطلب", "warning"),
    "ready": ("جاهزة ولم تُنزّل", "warning"),
    "outdated": ("أُضيفت تقارير بعدها", "warning"),
    "building": ("قيد التجهيز", "info"),
    "downloaded": ("نُزّلت", "success"),
    "empty": ("لا أعمال محفوظة", "info"),
}
SETTLED_STATES = frozenset({"downloaded", "empty"})


@dataclass(frozen=True)
class SchoolExportRow:
    school: School
    manager: Teacher | None
    subscription_end: date | None
    subscription_active: bool
    report_count: int
    batch: ExportBatch | None
    state: str

    @property
    def label(self) -> str:
        return STATES[self.state][0]

    @property
    def tone(self) -> str:
        return STATES[self.state][1]

    @property
    def needs_follow_up(self) -> bool:
        return self.state not in SETTLED_STATES


def _batches_by_school() -> dict[int, list[ExportBatch]]:
    jobs = GeneratedExportJob.objects.filter(
        kind=GeneratedExportJob.Kind.SCHOOL_ZIP, batch__isnull=False
    ).defer("parameters")
    by_school: dict[int, list[ExportBatch]] = defaultdict(list)
    for batch in group_batches(jobs):
        by_school[batch.parts[0].school_id].append(batch)
    return by_school


def _state(batches: list[ExportBatch], *, last_report_at, has_work: bool, reachable: bool):
    """النسخة المنزّلة تبقى هي الحكم، ولو طُلبت بعدها نسخة أحدث لم تكتمل."""
    downloaded = next((batch for batch in batches if batch.state == "downloaded"), None)
    if downloaded is not None:
        if last_report_at is None or last_report_at <= downloaded.created_at:
            return "downloaded", downloaded
        newest = batches[0]
        return ("outdated", downloaded) if newest is downloaded else (newest.state, newest)
    if not has_work:
        return "empty", None
    if not reachable:
        return "blocked", batches[0] if batches else None
    if not batches:
        return "none", None
    return batches[0].state, batches[0]


def school_export_rows() -> list[SchoolExportRow]:
    today = timezone.localdate()
    batches = _batches_by_school()
    reports = {
        row["school"]: row
        for row in Report.all_objects.order_by()
        .values("school")
        .annotate(total=Count("pk"), last=Max("created_at"))
    }
    with_files = set(
        TeacherAchievementFile.objects.order_by().values_list("school", flat=True).distinct()
    ) | set(Document.objects.order_by().values_list("school", flat=True).distinct())
    subscriptions = {row.school_id: row for row in SchoolSubscription.objects.all()}
    managers: dict[int, Teacher] = {}
    for membership in (
        SchoolMembership.objects.filter(
            role_type=SchoolMembership.RoleType.MANAGER, is_active=True, teacher__is_active=True
        )
        .select_related("teacher")
        .order_by("-id")
    ):
        managers.setdefault(membership.school_id, membership.teacher)

    rows = []
    for school in School.objects.order_by("name"):
        report = reports.get(school.pk, {})
        manager = managers.get(school.pk)
        subscription = subscriptions.get(school.pk)
        state, batch = _state(
            batches.get(school.pk, []),
            last_report_at=report.get("last"),
            has_work=bool(report) or school.pk in with_files,
            reachable=bool(school.is_active and manager),
        )
        rows.append(
            SchoolExportRow(
                school=school,
                manager=manager,
                subscription_end=subscription.end_date if subscription else None,
                subscription_active=bool(
                    subscription and subscription.is_active and subscription.end_date >= today
                ),
                report_count=report.get("total", 0),
                batch=batch,
                state=state,
            )
        )
    order = list(STATES)
    return sorted(rows, key=lambda row: order.index(row.state))
