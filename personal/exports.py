"""نسخة سنة من المساحة الشخصية: تقارير PDF مقروءة، والشواهد الأصلية، وبيان JSON."""
from __future__ import annotations

import json
import shutil
from tempfile import SpooledTemporaryFile
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZipFile

from reports.school_export_parts import ExportBudget, export_temp_dir

from .models import PersonalAcademicYear, PersonalWorkspace
from .services import personal_evidence_for_year


def personal_year_filename(value: str) -> str:
    return f"personal-work-{value}.zip"


def exportable_workspace(workspace_id, user) -> PersonalWorkspace:
    """المساحة إن كان طالب النسخة مالكها، أو مشرف منصة طلبها أثناء جلسة دعم."""
    workspace = PersonalWorkspace.objects.select_related("owner").filter(pk=workspace_id).first()
    if workspace is None or user is None or not user.is_active:
        raise ValueError("المساحة الشخصية لم تعد متاحة لطالب النسخة.")
    if workspace.owner_id != user.pk and not user.is_superuser:
        raise ValueError("المساحة الشخصية لم تعد متاحة لطالب النسخة.")
    return workspace


def printable_personal_report(report):
    """التقرير الشخصي بأسماء الحقول التي يقرؤها نموذج الطباعة الرسمي."""
    return SimpleNamespace(
        id=report.pk, pk=report.pk, title=report.title,
        report_date=report.report_date, academic_year=report.academic_year,
        day_name="", category=SimpleNamespace(name=report.category) if report.category else None,
        teacher_name=report.teacher_name,
        show_goal=report.show_goals and bool(report.goals), goal=report.goals,
        show_details=report.show_details and bool(report.description), idea=report.description,
        show_implementation=report.show_implementation and bool(report.implementation),
        implementation_method=report.implementation,
        show_results=report.show_results and bool(report.results), results=report.results,
        show_recommendations=report.show_recommendations and bool(report.recommendations),
        recommendations=report.recommendations,
        show_beneficiaries=report.show_beneficiaries,
        beneficiaries_count=report.beneficiaries_count,
    )


def personal_report_pdf(report) -> bytes:
    from reports.pdf_report import _generate_report_pdf_fallback

    printable = printable_personal_report(report)
    printable.school = SimpleNamespace(name=report.school_name)
    evidence = (
        personal_evidence_for_year(report.workspace, report.academic_year)
        .filter(report=report, show_in_print=True)
        .order_by("order", "id")
    )
    images = [item for item in evidence if item.is_image]
    return _generate_report_pdf_fallback(
        printable,
        context={
            "SCHOOL_PRINCIPAL": report.principal_name,
            "EVIDENCE_ITEMS": [
                {"number": number, "field": item.file, "description": item.report_caption or item.title}
                for number, item in enumerate(images, 1)
            ],
        },
    )


def _report_path(report) -> str:
    from reports.services_export import _safe_segment

    folder = "التقارير/سلة المحذوفات" if report.trashed_at else "التقارير"
    name = _safe_segment(f"{report.report_date:%Y-%m-%d} - {report.title}", fallback="تقرير")
    return f"{folder}/{name} - {report.pk}.pdf"


def build_personal_year_zip(workspace, value: str, *, time_budget_seconds=None):
    """يعيد ``(الملف، البيانات الوصفية)``. ما تعذّر منه يُذكر في ``manifest.json``."""
    budget = ExportBudget(time_budget_seconds)
    budget.check()
    year_record = (
        PersonalAcademicYear.objects.filter(workspace=workspace, value=value).first()
        or PersonalAcademicYear(workspace=workspace, value=value)
    )
    reports = list(workspace.reports.filter(academic_year=value).order_by("id"))
    initiatives = list(workspace.initiatives.filter(academic_year=value).order_by("id"))
    courses = list(workspace.courses.filter(academic_year=value).order_by("id"))
    evidence = list(workspace.evidence.filter(academic_year=value).order_by("id"))
    report_ids = {row.pk for row in reports}
    initiative_ids = {row.pk for row in initiatives}
    evidence_ids = {row.pk for row in evidence}
    sections = list(workspace.portfolio_sections.filter(academic_year=value).prefetch_related(
        "linked_reports", "linked_evidence"
    ))
    manifest = {
        "academic_year": value,
        "owner": workspace.owner.name,
        "portfolio_profile": {
            "qualifications": year_record.qualifications,
            "professional_experience": year_record.professional_experience,
            "specialization": year_record.specialization,
            "teaching_load": year_record.teaching_load,
            "subjects_taught": year_record.subjects_taught,
            "contact_info": year_record.contact_info,
        },
        "reports": [],
        "initiatives": [{
            "id": row.pk, "title": row.title, "summary": row.summary,
            "impact": row.impact, "status": row.status,
            "is_best_practice": row.is_best_practice,
        } for row in initiatives],
        "courses": [{
            "id": row.pk, "title": row.title, "provider": row.provider,
            "start_date": row.start_date.isoformat(),
            "completion_date": row.completion_date.isoformat() if row.completion_date else None,
            "hours": str(row.hours), "description": row.description,
            "certificate_evidence_id": row.certificate_id if row.certificate_id in evidence_ids else None,
        } for row in courses],
        "evidence": [],
        "portfolio_sections": [{
            "code": section.code, "title": section.get_code_display(),
            "teacher_notes": section.teacher_notes,
            "report_ids": [link.report_id for link in section.linked_reports.all() if link.report_id in report_ids],
            "evidence_ids": [link.evidence_id for link in section.linked_evidence.all() if link.evidence_id in evidence_ids],
        } for section in sections],
    }
    missing_files = failed_pdfs = 0
    archive = SpooledTemporaryFile(max_size=8 * 1024 * 1024, dir=export_temp_dir())
    try:
        with ZipFile(archive, "w", compression=ZIP_DEFLATED) as bundle:
            for row in reports:
                budget.check()
                entry = _report_entry(row)
                try:
                    pdf = personal_report_pdf(row)
                except Exception:
                    entry["pdf_failed"] = True
                    failed_pdfs += 1
                else:
                    entry["pdf"] = _report_path(row)
                    bundle.writestr(entry["pdf"], pdf)
                manifest["reports"].append(entry)
            for item in evidence:
                budget.check()
                entry = _evidence_entry(item, report_ids, initiative_ids)
                if item.file:
                    suffix = item.file.name.rsplit(".", 1)[-1].lower()
                    suffix = suffix if suffix in {"pdf", "jpg", "jpeg", "png", "webp"} else "bin"
                    filename = f"evidence/{item.pk}.{suffix}"
                    try:
                        source = item.file.open("rb")
                        first_chunk = source.read(1024 * 1024)
                    except Exception:
                        entry["file_missing"] = True
                        missing_files += 1
                    else:
                        with source, bundle.open(filename, "w") as target:
                            target.write(first_chunk)
                            shutil.copyfileobj(source, target)
                        entry["file"] = filename
                manifest["evidence"].append(entry)
            bundle.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    except BaseException:
        archive.close()
        raise
    archive.seek(0)
    return archive, {"missing_file_count": missing_files, "failed_pdf_count": failed_pdfs}


def _report_entry(row) -> dict:
    return {
        "id": row.pk, "title": row.title, "category": row.category,
        "date": row.report_date.isoformat(), "description": row.description,
        "goals": row.goals, "implementation": row.implementation,
        "results": row.results, "recommendations": row.recommendations,
        "show_goals": row.show_goals, "show_implementation": row.show_implementation,
        "show_details": row.show_details,
        "show_results": row.show_results, "show_recommendations": row.show_recommendations,
        "show_beneficiaries": row.show_beneficiaries,
        "beneficiaries_count": row.beneficiaries_count,
        "teacher_name": row.teacher_name, "school_name": row.school_name,
        "principal_name": row.principal_name,
        "status": row.status,
        "trashed_at": row.trashed_at.isoformat() if row.trashed_at else None,
    }


def _evidence_entry(item, report_ids, initiative_ids) -> dict:
    return {
        "id": item.pk, "title": item.title, "description": item.description,
        "report_id": item.report_id if item.report_id in report_ids else None,
        "initiative_id": item.initiative_id if item.initiative_id in initiative_ids else None,
        "source_url": item.source_url,
        "order": item.order, "display_size": item.display_size,
        "fit_mode": item.fit_mode, "show_in_print": item.show_in_print,
    }
