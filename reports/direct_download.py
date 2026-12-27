"""تنزيل الملفات الخاصة الكبيرة من التخزين السحابي مباشرة.

كان الخادم يقرأ الملف كاملًا في ذاكرته قبل إرساله، فتكفي نسخة مدرسة واحدة كبيرة
لإبطاء الموقع أو إيقافه. الآن يتحقق الخادم من الصلاحية ثم يحوّل المتصفح إلى رابط
موقّع قصير العمر، فيُنزَّل الملف من التخزين ويمكن استئنافه إن انقطع.
"""
from __future__ import annotations

from django.conf import settings
from django.http import FileResponse, HttpResponseRedirect
from django.utils.http import content_disposition_header


def private_download_response(field, *, filename: str, content_type: str = "application/zip"):
    """يرفع ``FileNotFoundError`` إن لم يعد الملف في التخزين."""
    storage = field.storage
    if not storage.exists(field.name):
        raise FileNotFoundError(field.name)
    url = _signed_url(storage, field.name, filename=filename, content_type=content_type)
    if url:
        response = HttpResponseRedirect(url)
        # الرابط يفتح الملف لمن يحمله، فلا يُخزَّن ولا يُمرَّر إلى موقع آخر.
        response["Referrer-Policy"] = "no-referrer"
    else:
        field.open("rb")
        response = FileResponse(
            field, as_attachment=True, filename=filename, content_type=content_type
        )
    response["Cache-Control"] = "private, no-store"
    return response


def _signed_url(storage, name: str, *, filename: str, content_type: str) -> str:
    """رابط موقّع دائمًا، ولو كان ``storage.url`` يعيد نطاقًا عامًا بلا توقيع."""
    bucket = getattr(storage, "bucket", None)
    if bucket is None:
        return ""
    # ``location`` يُضاف بالدالة نفسها التي تستعملها المكتبة عند الحفظ والقراءة.
    key = storage._normalize_name(name.replace("\\", "/"))
    return bucket.meta.client.generate_presigned_url(
        "get_object",
        Params={
            "Bucket": bucket.name,
            "Key": key,
            "ResponseContentDisposition": content_disposition_header(True, filename),
            "ResponseContentType": content_type,
        },
        ExpiresIn=int(getattr(settings, "PRIVATE_DOWNLOAD_URL_SECONDS", 3600)),
    )
