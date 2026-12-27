"""صفحة مالك المنصة: متابعة تنزيل المدارس لنسخها قبل الإغلاق."""
from __future__ import annotations

from django.core.paginator import Paginator
from django.shortcuts import render
from django.views.decorators.http import require_GET

from ..school_exports_overview import school_export_rows
from ..view_access import platform_superuser_required

__all__ = ["platform_school_exports"]


@platform_superuser_required
@require_GET
def platform_school_exports(request):
    rows = school_export_rows()
    follow_up = [row for row in rows if row.needs_follow_up]
    show = request.GET.get("show")
    show = show if show in {"downloaded", "all"} else "follow"
    selected = {
        "follow": follow_up,
        "downloaded": [row for row in rows if row.state == "downloaded"],
        "all": rows,
    }[show]
    query = (request.GET.get("q") or "").strip()[:100]
    if query:
        selected = [
            row for row in selected if query in row.school.name or query in (row.school.code or "")
        ]
    return render(
        request,
        "reports/platform_school_exports.html",
        {
            "active": "platform_school_exports",
            "page_obj": Paginator(selected, 50).get_page(request.GET.get("page")),
            "show": show,
            "query": query,
            "summary": {
                "total": len(rows),
                "follow_up": len(follow_up),
                "downloaded": sum(row.state == "downloaded" for row in rows),
                "blocked": sum(row.state == "blocked" for row in rows),
            },
        },
    )
