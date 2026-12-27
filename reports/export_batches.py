"""حالة نسخة مؤلفة من جزء أو أكثر، كما تعرضها صفحة المدير والمعلم ومالك المنصة."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from django.utils import timezone

from .models import GeneratedExportJob

Status = GeneratedExportJob.Status


@dataclass(frozen=True)
class ExportBatch:
    parts: list[GeneratedExportJob]

    @property
    def created_at(self) -> datetime:
        return min(part.created_at for part in self.parts)

    @property
    def total(self) -> int:
        return len(self.parts)

    def _count(self, *statuses) -> int:
        return sum(part.status in statuses for part in self.parts)

    @property
    def ready_count(self) -> int:
        return sum(part_is_available(part) for part in self.parts)

    @property
    def failed_count(self) -> int:
        return self._count(Status.FAILED)

    @property
    def downloaded_count(self) -> int:
        return sum(part.downloaded_at is not None for part in self.parts)

    @property
    def issue_count(self) -> int:
        return sum(part.issue_count for part in self.parts)

    @property
    def size_bytes(self) -> int:
        return sum(part.size_bytes for part in self.parts)

    @property
    def expires_at(self) -> datetime | None:
        dates = [part.expires_at for part in self.parts if part.expires_at]
        return min(dates) if dates else None

    @property
    def downloaded_at(self) -> datetime | None:
        """متى طُلب آخر جزء، ولا تُعد النسخة منزّلة قبل طلب أجزائها كلها."""
        dates = [part.downloaded_at for part in self.parts]
        return max(dates) if all(dates) else None

    @property
    def state(self) -> str:
        if self.downloaded_count == self.total:
            return "downloaded"
        if self._count(Status.QUEUED, Status.RUNNING):
            return "building"
        if self.failed_count:
            return "failed"
        if self.ready_count < self.total:
            return "expired"
        return "ready"

    @property
    def is_building(self) -> bool:
        return bool(self._count(Status.QUEUED, Status.RUNNING))

    @property
    def has_files(self) -> bool:
        return self.ready_count > 0


def part_is_available(part: GeneratedExportJob) -> bool:
    return part.is_ready and not (part.expires_at and part.expires_at <= timezone.now())


def group_batches(jobs) -> list[ExportBatch]:
    """الأحدث أولًا، وأجزاء كل نسخة بترتيبها."""
    grouped: dict = {}
    for job in jobs:
        grouped.setdefault(job.batch, []).append(job)
    batches = [
        ExportBatch(sorted(parts, key=lambda part: (part.part_number, part.pk)))
        for parts in grouped.values()
    ]
    return sorted(batches, key=lambda batch: batch.created_at, reverse=True)


def latest_batch(**scope) -> ExportBatch | None:
    newest = (
        GeneratedExportJob.objects.filter(batch__isnull=False, **scope)
        .order_by("-created_at", "-id")
        .first()
    )
    if newest is None:
        return None
    return group_batches(
        GeneratedExportJob.objects.filter(batch=newest.batch).select_related("school")
    )[0]
