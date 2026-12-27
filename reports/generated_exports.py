from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from collections.abc import Callable
from datetime import timedelta

from django.conf import settings
from django.db import models, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .cache_utils import redis_cache_lock
from .models import GeneratedExportJob
from .school_export_parts import COMPLETE_TITLE, plan_export_parts
from .services_generated_exports import build_generated_export_job
from .task_dispatch import enqueue_named_task
from .task_names import BUILD_GENERATED_EXPORT_TASK

logger = logging.getLogger(__name__)
CORE_RECOVERY_MODE = "inline-v1"


def async_exports_enabled() -> bool:
    return bool(getattr(settings, "HEAVY_EXPORT_ASYNC_ENABLED", True))


def _fingerprint(*, school_id: int, user_id: int | None, kind: str, parameters: dict) -> str:
    payload = json.dumps(
        {
            "school": int(school_id),
            "user": int(user_id or 0),
            "kind": str(kind),
            "parameters": parameters,
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def enqueue_generated_export(*, school, requested_by, kind: str, parameters: dict | None = None):
    """Create at most one active equivalent export and queue it after commit."""
    params = dict(parameters or {})
    fingerprint = _fingerprint(
        school_id=school.pk,
        user_id=getattr(requested_by, "pk", None),
        kind=kind,
        parameters=params,
    )
    params["fingerprint"] = fingerprint
    lock_key = f"generated-export:enqueue:{fingerprint}"

    with redis_cache_lock(lock_key, timeout=10):
        active = GeneratedExportJob.objects.filter(
            school=school,
            requested_by=requested_by,
            kind=kind,
            status__in=[GeneratedExportJob.Status.QUEUED, GeneratedExportJob.Status.RUNNING],
            parameters__fingerprint=fingerprint,
            created_at__gte=timezone.now() - timedelta(minutes=30),
        ).first()
        if active is not None:
            return active, False

        # If Redis is momentarily unavailable the database lookup above still
        # provides best-effort de-duplication; correctness does not depend on the
        # lock, only avoiding duplicate expensive work does.
        job = GeneratedExportJob.objects.create(
            school=school,
            requested_by=requested_by,
            kind=kind,
            parameters=params,
        )

        def _enqueue():
            try:
                enqueue_named_task(
                    BUILD_GENERATED_EXPORT_TASK,
                    args=[job.pk],
                    queue="images",
                )
            except Exception as exc:
                logger.exception("Unable to queue generated export job=%s", job.pk)
                GeneratedExportJob.objects.filter(pk=job.pk).update(
                    status=GeneratedExportJob.Status.FAILED,
                    error_message=str(exc)[:500],
                    completed_at=timezone.now(),
                )

        transaction.on_commit(_enqueue)
        return job, True


ACTIVE_STATUSES = (GeneratedExportJob.Status.QUEUED, GeneratedExportJob.Status.RUNNING)
# نسخ الأفراد صغيرة، فتتقدم على أجزاء المدارس التي قد تستغرق دقائق طويلة.
_LIGHT_KINDS = (GeneratedExportJob.Kind.TEACHER_ZIP, GeneratedExportJob.Kind.PERSONAL_YEAR_ZIP)


def start_export_batch(*, kind: str, requested_by, scope: str, parts: Callable[[], list[dict]]):
    """ينشئ مهام نسخة واحدة على أجزائها، أو يعيد النسخة التي ما زالت تُجهَّز.

    ``scope`` يعرّف النسخة (مدرسة، أو سنة في مساحة شخصية)، فلا يُطلق النقر
    المتكرر تجهيزين. و``parts`` دالة لا قائمة: التقسيم يقرأ سجلات المدرسة كلها،
    ولا حاجة إليه إن وُجدت نسخة قائمة.
    """
    active = GeneratedExportJob.objects.filter(
        kind=kind, parameters__scope=scope, status__in=ACTIVE_STATUSES, batch__isnull=False
    ).order_by("-created_at", "-id")
    with redis_cache_lock(f"generated-export:batch:{kind}:{scope}", timeout=60):
        running = active.first()
        if running is not None:
            return running.batch, False
        batch = uuid.uuid4()
        with transaction.atomic():
            for number, spec in enumerate(parts(), 1):
                GeneratedExportJob.objects.create(
                    school=spec.get("school"),
                    requested_by=requested_by,
                    kind=kind,
                    batch=batch,
                    part_number=number,
                    part_title=spec["title"][:150],
                    parameters={**spec.get("parameters", {}), "scope": scope},
                )
            transaction.on_commit(dispatch_waiting_exports)
    return batch, True


def start_school_export(*, school, requested_by):
    """نسخة المدرسة كاملة: ملف واحد، أو أجزاء إن كانت كبيرة."""

    def parts() -> list[dict]:
        planned = plan_export_parts(school)
        if planned is None:
            return [{"school": school, "title": COMPLETE_TITLE}]
        return [
            {"school": school, "title": part.title, "parameters": part.parameters()}
            for part in planned
        ]

    return start_export_batch(
        kind=GeneratedExportJob.Kind.SCHOOL_ZIP,
        requested_by=requested_by,
        scope=f"school:{school.pk}",
        parts=parts,
    )


def start_teacher_export(*, teacher, schools):
    """أعمال المعلم بملفاتها الأصلية من كل مدرسة عمل فيها."""

    def parts() -> list[dict]:
        specs: list[dict] = []
        for school in schools:
            planned = plan_export_parts(school, teacher=teacher)
            if planned is None:
                specs.append({"school": school, "title": school.name})
                continue
            specs += [
                {
                    "school": school,
                    "title": f"{school.name} — {part.title}",
                    "parameters": part.parameters(),
                }
                for part in planned
            ]
        return specs

    return start_export_batch(
        kind=GeneratedExportJob.Kind.TEACHER_ZIP,
        requested_by=teacher,
        scope=f"teacher:{teacher.pk}",
        parts=parts,
    )


def start_personal_year_export(*, workspace, academic_year: str, requested_by):
    return start_export_batch(
        kind=GeneratedExportJob.Kind.PERSONAL_YEAR_ZIP,
        requested_by=requested_by,
        # صاحب الطلب ضمن المفتاح: لا يتلقى المالك ملفًا طلبه الدعم، ولا العكس.
        scope=f"personal:{workspace.pk}:{academic_year}:{requested_by.pk}",
        parts=lambda: [
            {
                "title": academic_year,
                "parameters": {"workspace": workspace.pk, "academic_year": academic_year},
            }
        ],
    )


def retry_export_part(job: GeneratedExportJob) -> bool:
    """يعيد جزءًا فاشلًا وحده إلى الانتظار، وتبقى الأجزاء الجاهزة كما هي."""
    parameters = {
        key: value
        for key, value in (job.parameters or {}).items()
        if not key.startswith("core_recovery_")
    }
    updated = GeneratedExportJob.objects.filter(
        pk=job.pk, status=GeneratedExportJob.Status.FAILED, batch__isnull=False
    ).update(
        status=GeneratedExportJob.Status.QUEUED,
        parameters=parameters,
        dispatched_at=None,
        started_at=None,
        completed_at=None,
        error_message="",
    )
    if updated:
        transaction.on_commit(dispatch_waiting_exports)
    return bool(updated)


def dispatch_waiting_exports() -> int:
    """يرسل الجزء التالي إلى العامل متى خلا مكان.

    يُستدعى عند الطلب، وبعد كل تجهيز، وكل دقيقة من مهمة الاسترداد. فتعثّر
    الوسيط لا يُفشل الجزء: يبقى في الانتظار ويُرسل في الدقيقة التالية.
    """
    limit = max(1, int(getattr(settings, "GENERATED_EXPORT_MAX_ACTIVE", 1) or 1))
    waiting = GeneratedExportJob.objects.filter(
        batch__isnull=False, status=GeneratedExportJob.Status.QUEUED, dispatched_at__isnull=True
    )
    dispatched = 0
    with redis_cache_lock("generated-export:dispatch", timeout=60) as acquired:
        if not acquired:
            return 0
        while True:
            active = (
                GeneratedExportJob.objects.filter(batch__isnull=False, status__in=ACTIVE_STATUSES)
                .exclude(status=GeneratedExportJob.Status.QUEUED, dispatched_at__isnull=True)
                .count()
            )
            if active >= limit:
                return dispatched
            # الجزء الأول من كل مدرسة قبل الثاني من أي مدرسة: لا تنتظر مدرسة
            # صغيرة اكتمال عشرة أجزاء لمدرسة كبيرة سبقتها.
            job = waiting.order_by(
                models.Case(models.When(kind__in=_LIGHT_KINDS, then=0), default=1),
                "part_number",
                "created_at",
                "id",
            ).first()
            if job is None:
                return dispatched
            GeneratedExportJob.objects.filter(pk=job.pk).update(dispatched_at=timezone.now())
            if not async_exports_enabled():
                # بيئة تطوير بلا عامل: يُجهَّز الجزء ضمن الطلب نفسه.
                try:
                    build_generated_export_job(job.pk)
                except Exception:
                    logger.exception("Inline export build failed job=%s", job.pk)
                dispatched += 1
                continue
            try:
                enqueue_named_task(BUILD_GENERATED_EXPORT_TASK, args=[job.pk], queue="images")
            except Exception:
                logger.exception("Unable to dispatch export part job=%s", job.pk)
                waiting.model.objects.filter(
                    pk=job.pk, status=GeneratedExportJob.Status.QUEUED
                ).update(dispatched_at=None)
                return dispatched
            dispatched += 1


def wait_for_job_visibility(job_id: int, *, seconds: float = 0.5):
    """Tiny polling helper used only after a duplicate enqueue race."""
    deadline = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < deadline:
        job = GeneratedExportJob.objects.filter(pk=job_id).first()
        if job is not None:
            return job
        time.sleep(0.05)
    return None


def recover_stale_generated_exports(*, limit: int = 1) -> int:
    """Build exports abandoned by the media queue in the core worker once.

    The primary route remains the isolated ``images`` queue.  If that worker is
    unavailable, a durable job used to remain ``queued`` forever.  Beat runs this
    recovery *inside* the core worker, so execute one fallback build there instead
    of publishing another message that can itself remain stranded.  The build
    lock keeps a late media delivery and this fallback idempotent.
    """
    queued_after = max(
        30,
        int(getattr(settings, "GENERATED_EXPORT_QUEUE_STALE_SECONDS", 120) or 120),
    )
    running_after = max(
        300,
        int(
            getattr(settings, "GENERATED_EXPORT_RUNNING_STALE_SECONDS", 35 * 60)
            or 35 * 60
        ),
    )
    retry_after = max(
        60,
        int(getattr(settings, "GENERATED_EXPORT_RECOVERY_RETRY_SECONDS", 600) or 600),
    )
    max_attempts = max(
        1,
        int(getattr(settings, "GENERATED_EXPORT_RECOVERY_MAX_ATTEMPTS", 3) or 3),
    )
    now = timezone.now()
    candidates = list(
        GeneratedExportJob.objects.filter(
            status__in=[GeneratedExportJob.Status.QUEUED, GeneratedExportJob.Status.RUNNING]
        )
        .filter(
            models.Q(
                status=GeneratedExportJob.Status.QUEUED,
                batch__isnull=True,
                created_at__lte=now - timedelta(seconds=queued_after),
            )
            # جزءٌ لم يُرسل بعد ينتظر دوره، وليس متروكًا.
            | models.Q(
                status=GeneratedExportJob.Status.QUEUED,
                batch__isnull=False,
                dispatched_at__lte=now - timedelta(seconds=queued_after),
            )
            | models.Q(
                status=GeneratedExportJob.Status.RUNNING,
                started_at__lte=now - timedelta(seconds=running_after),
            )
        )
        .order_by("created_at", "id")[: max(1, int(limit or 1))]
    )

    recovered = 0
    for candidate in candidates:
        with transaction.atomic():
            job = GeneratedExportJob.objects.select_for_update().get(pk=candidate.pk)
            parameters = dict(job.parameters or {})
            attempts = int(parameters.get("core_recovery_attempts") or 0)
            recovery_mode = str(parameters.get("core_recovery_mode") or "")
            last_recovery = parse_datetime(
                str(parameters.get("core_recovery_enqueued_at") or "")
            )
            if (
                recovery_mode == CORE_RECOVERY_MODE
                and last_recovery
                and (now - last_recovery).total_seconds() < retry_after
            ):
                continue
            if attempts >= max_attempts:
                job.status = GeneratedExportJob.Status.FAILED
                job.error_message = (
                    "تعذر تشغيل عاملَي إنشاء الأرشيف بعد محاولات الاسترداد التلقائي."
                )
                job.completed_at = now
                job.save(update_fields=["status", "error_message", "completed_at"])
                logger.error("Generated export recovery exhausted job=%s", job.pk)
                continue
            parameters["core_recovery_enqueued_at"] = now.isoformat()
            parameters["core_recovery_mode"] = CORE_RECOVERY_MODE
            parameters["core_recovery_from_status"] = job.status
            parameters["core_recovery_attempts"] = attempts + 1
            job.parameters = parameters
            job.status = GeneratedExportJob.Status.QUEUED
            job.started_at = None
            job.error_message = ""
            job.save(
                update_fields=["parameters", "status", "started_at", "error_message"]
            )

        try:
            build_generated_export_job(job.pk)
        except Exception as exc:
            logger.exception("Unable to build recovered generated export job=%s", job.pk)
            GeneratedExportJob.objects.filter(pk=job.pk).update(
                status=GeneratedExportJob.Status.FAILED,
                error_message=str(exc)[:500],
                completed_at=timezone.now(),
            )
        else:
            recovered += 1
            logger.warning(
                "Built stale generated export in core worker job=%s previous_status=%s",
                job.pk,
                parameters["core_recovery_from_status"],
            )
    return recovered
