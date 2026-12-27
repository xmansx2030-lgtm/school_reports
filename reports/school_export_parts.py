"""تقسيم نسخة المدرسة الكبيرة إلى ملفات يكتمل كلٌّ منها ضمن مهلة العامل.

**كيف لا يضيع سجل بين جزأين.** كل جزء يحمل **قائمة صريحة** بالسجلات التي
يخصّها، لا نطاق تواريخ ولا أرقام. والجزء الأخير ليس قائمة أخرى بل المتمّم: كل ما
في المدرسة عدا ما ورد في قوائم إخوته. فالسجل الذي أُضيف بعد التقسيم، أو تغيّرت
سنته أثناء التجهيز، يقع في الجزء الأخير بدل أن يسقط.

**كيف يُقدَّر الحجم.** بعدد السجلات لا بالبايتات: قراءة أحجام آلاف الملفات من
التخزين السحابي أبطأ من التجهيز نفسه. والوحدة الواحدة تقارب تقريرًا واحدًا بصوره.
"""
from __future__ import annotations

import os
import shutil
import time
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from django.conf import settings
from django.db.models import Count, Q

FAMILIES = (
    "reports",
    "achievements",
    "leadership",
    "documents",
    "tickets",
    "notifications",
    "archives",
)
REST_TITLE = "السجلات العامة والفهرس"
COMPLETE_TITLE = "النسخة الكاملة"

# كل 4 ميجابايت من أرشيف سنوي محفوظ تعادل تقريرًا واحدًا في زمن النقل.
_ARCHIVE_BYTES_PER_UNIT = 4 * 1024 * 1024


class ExportBudgetExceeded(RuntimeError):
    """المهلة قاربت الانتهاء. يُعاد التجهيز على جزأين أصغر."""


class ExportDiskFull(RuntimeError):
    """المساحة المؤقتة لا تكفي. يفشل التجهيز كله ولا يُسلَّم ملف ناقص."""


@dataclass(frozen=True)
class ExportPart:
    """نطاق ملف واحد. الفارغ هو النسخة الكاملة في ملف واحد."""

    only: Mapping[str, list[int]] | None = None
    excluding: Mapping[str, list[int]] = field(default_factory=dict)
    title: str = ""

    @property
    def holds_rest(self) -> bool:
        return self.only is None

    def select(self, queryset, family: str, *, lookup: str = "pk"):
        if self.only is not None:
            return queryset.filter(**{f"{lookup}__in": self.only.get(family, [])})
        excluded = self.excluding.get(family)
        if excluded:
            return queryset.exclude(**{f"{lookup}__in": excluded})
        return queryset

    def rest(self, queryset):
        return queryset if self.holds_rest else queryset.none()


WHOLE = ExportPart()


@dataclass(frozen=True)
class PlannedPart:
    title: str
    only: dict[str, list[int]] | None

    def parameters(self) -> dict:
        if self.only is None:
            return {"rest": True}
        return {"only": self.only}


class ExportBudget:
    """يوقف التجهيز بخطأ واضح قبل أن تقتله مهلة العامل أو امتلاء القرص.

    حلقات توليد PDF تلتقط كل ``Exception`` كي لا يُسقط سجلٌ معطوب النسخة كلها،
    فتبتلع معها إشارة ``SoftTimeLimitExceeded``. لذلك يُفحص الحدّ بين السجلات،
    خارج تلك الحلقات.
    """

    def __init__(self, seconds: float | None = None) -> None:
        self._deadline = time.monotonic() + seconds if seconds else None

    def check(self) -> None:
        if self._deadline is not None and time.monotonic() >= self._deadline:
            raise ExportBudgetExceeded("تجاوز تجهيز هذا الجزء المهلة المتاحة.")
        directory = export_temp_dir()
        if directory is None:
            return
        reserve = int(getattr(settings, "EXPORT_MIN_FREE_DISK_MB", 2048)) * 1024 * 1024
        if shutil.disk_usage(directory).free < reserve:
            raise ExportDiskFull("المساحة المؤقتة على الخادم لا تكفي لتجهيز النسخة الآن.")


def export_temp_dir() -> str | None:
    """قرص التجهيز. من دونه تُكتب الملفات في ``/tmp``، وهي ذاكرة ضيقة في الإنتاج."""
    directory = (getattr(settings, "EXPORT_TEMP_DIR", "") or "").strip()
    return directory if directory and os.path.isdir(directory) else None


def part_unit_limit() -> int:
    return max(1, int(getattr(settings, "SCHOOL_EXPORT_PART_UNITS", 150) or 150))


def _year_items(school, teacher) -> dict[str, list[tuple[str, int, float]]]:
    from .services_export import (
        _achievement_files_qs,
        _documents_qs,
        _leadership_portfolios_qs,
        _reports_qs,
    )

    school_wide = teacher is None
    years: dict[str, list[tuple[str, int, float]]] = defaultdict(list)
    achievements = (
        _achievement_files_qs(school, teacher=teacher, school_wide=school_wide)
        .annotate(
            image_total=Count("sections__evidence_images", distinct=True),
            report_total=Count("sections__evidence_reports", distinct=True),
        )
        .values_list("academic_year", "pk", "image_total", "report_total")
    )
    for year, pk, images, reports in achievements:
        years[year or ""].append(("achievements", pk, 3 + 0.3 * images + reports))
    if school_wide:
        portfolios = _leadership_portfolios_qs(school).annotate(
            image_total=Count("sections__evidence_images", distinct=True)
        )
        for year, pk, images in portfolios.values_list("academic_year", "pk", "image_total"):
            years[year or ""].append(("leadership", pk, 3 + 0.3 * images))
    documents = _documents_qs(school, owner=teacher).values_list("academic_year", "pk")
    for year, pk in documents:
        years[year or ""].append(("documents", pk, 0.5))
    reports_qs = _reports_qs(school, teacher=teacher, school_wide=school_wide)
    for year, pk in reports_qs.values_list("academic_year", "pk"):
        years[year or ""].append(("reports", pk, 1))
    return years


def _administrative_items(school) -> list[tuple[str, int, float]]:
    from .services_export import _notifications_qs, _tickets_qs

    items: list[tuple[str, int, float]] = []
    tickets = _tickets_qs(school).annotate(image_total=Count("images", distinct=True))
    for pk, images in tickets.values_list("pk", "image_total"):
        items.append(("tickets", pk, 0.5 + 0.2 * images))
    signed = Count("recipients", filter=~Q(recipients__signature_image=""), distinct=True)
    for pk, signatures in _notifications_qs(school).annotate(signed=signed).values_list("pk", "signed"):
        items.append(("notifications", pk, 0.5 + 0.1 * (signatures or 0)))
    return items


def _archive_items(school) -> list[tuple[str, int, float]]:
    from .models import SchoolYearArchive

    rows = SchoolYearArchive.objects.filter(school=school).exclude(archive_file="").order_by("pk")
    return [
        ("archives", pk, max(1, (size or 0) / _ARCHIVE_BYTES_PER_UNIT))
        for pk, size in rows.values_list("pk", "storage_bytes")
    ]


def _rest_weight(school) -> float:
    from .services_export import (
        _assignments_qs,
        _initiatives_qs,
        _lab_experiments_qs,
        _meetings_qs,
        _plans_qs,
    )

    querysets = (
        _assignments_qs(school),
        _initiatives_qs(school),
        _lab_experiments_qs(school),
        _meetings_qs(school),
        _plans_qs(school),
    )
    return 0.5 * sum(queryset.count() for queryset in querysets)


def _chunk(items: Iterable[tuple[str, int, float]], limit: float) -> list[dict[str, list[int]]]:
    chunks: list[dict[str, list[int]]] = []
    current: dict[str, list[int]] = defaultdict(list)
    used = 0.0
    for family, pk, weight in items:
        if current and used + weight > limit:
            chunks.append(dict(current))
            current, used = defaultdict(list), 0.0
        current[family].append(pk)
        used += weight
    if current:
        chunks.append(dict(current))
    return chunks


def _titled(title: str, chunks: list[dict[str, list[int]]]) -> list[PlannedPart]:
    if len(chunks) == 1:
        return [PlannedPart(title, chunks[0])]
    return [PlannedPart(f"{title} ({number})", chunk) for number, chunk in enumerate(chunks, 1)]


def plan_export_parts(school, *, teacher=None) -> list[PlannedPart] | None:
    """أجزاء النسخة، أو ``None`` إن كانت المدرسة تتّسع في ملف واحد."""
    limit = part_unit_limit()
    years = _year_items(school, teacher)
    administrative = _administrative_items(school) if teacher is None else []
    archives = _archive_items(school) if teacher is None else []
    total = sum(
        weight
        for group in (*years.values(), administrative, archives)
        for _family, _pk, weight in group
    )
    if teacher is None:
        total += _rest_weight(school)
    if total <= limit:
        return None

    parts: list[PlannedPart] = []
    for year in sorted(years, reverse=True):
        title = f"السنة {year}" if year else "أعمال غير مصنفة بسنة"
        parts += _titled(title, _chunk(years[year], limit))
    if administrative:
        parts += _titled("الطلبات والتعاميم", _chunk(administrative, limit))
    if archives:
        parts += _titled("النسخ السنوية المحفوظة", _chunk(archives, limit))
    parts.append(PlannedPart(REST_TITLE, None))
    return parts


def split_records(only: Mapping[str, list[int]]) -> tuple[dict, dict] | None:
    """نصفا جزء تجاوز المهلة، أو ``None`` إن كان سجلًا واحدًا لا يُقسم."""
    records = [(family, pk) for family in FAMILIES for pk in only.get(family, [])]
    if len(records) < 2:
        return None
    middle = len(records) // 2
    halves: list[dict[str, list[int]]] = []
    for half in (records[:middle], records[middle:]):
        grouped: dict[str, list[int]] = defaultdict(list)
        for family, pk in half:
            grouped[family].append(pk)
        halves.append(dict(grouped))
    return halves[0], halves[1]


def merged_records(scopes: Iterable[Mapping[str, list[int]]]) -> dict[str, list[int]]:
    merged: dict[str, set[int]] = defaultdict(set)
    for scope in scopes:
        for family, pks in scope.items():
            merged[family].update(pks)
    return {family: sorted(pks) for family, pks in merged.items()}
