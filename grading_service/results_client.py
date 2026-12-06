import logging
import threading
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

import requests
from django.conf import settings
from django.db import connection

from .models import Grading
from .service_auth import service_headers

log = logging.getLogger(__name__)


def _passing_points(grading, percent):
    """exam passingScore is a percent; the Results Service wants points."""
    try:
        percent = Decimal(str(percent))
    except InvalidOperation:
        percent = Decimal("75")
    percent = min(max(percent, Decimal("0")), Decimal("100"))
    return float((grading.total_points_possible * percent / 100).quantize(Decimal("0.01")))


def _breakdown(grading):
    types = (grading.meta or {}).get("question_types", {})
    return [
        {
            "question_id": q.question_id,
            "question_type": types.get(q.question_id, "UNKNOWN"),
            "points_earned": float(q.points_earned),
            "points_possible": float(q.points_possible),
            "is_correct": q.points_earned >= q.points_possible,
            "feedback": q.feedback[:2000] or None,
        }
        for q in grading.question_grades.all()
    ]


def publish_result(attempt_id):
    """Create the result in the Results Service, or update it if it already exists.
    Returns (ok, message)."""
    base = (settings.RESULTS_SERVICE_URL or "").rstrip("/")
    if not base:
        return False, "RESULTS_SERVICE_URL is not set"

    grading = Grading.objects.filter(attempt_id=attempt_id).first()
    if grading is None:
        return False, "Grading record not found"
    if grading.status != Grading.Status.GRADED:
        return False, "Still waiting for manual review"

    meta = grading.meta or {}
    if not (meta.get("instructor_id") and meta.get("submitted_at")):
        return False, "Missing exam details (instructor_id / submitted_at)"

    seconds = meta.get("time_accumulated_seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds < 0:
        seconds = 0

    score = float(grading.total_points_earned)
    breakdown = _breakdown(grading)
    create_body = {
        "attempt_id": grading.attempt_id,
        "exam_id": grading.exam_id,
        "student_id": grading.student_id,
        "instructor_id": meta["instructor_id"],
        "score": score,
        "total_points_possible": float(grading.total_points_possible),
        "passing_score": _passing_points(grading, meta.get("passing_percent")),
        "time_accumulated_seconds": int(seconds),
        "submitted_at": meta["submitted_at"],
        "question_breakdown": breakdown,
    }
    url = f"{base}/api/v1/results/"
    message = ""

    for _ in range(2):  # one retry (the Results Service may be waking up)
        try:
            resp = requests.post(url, json=create_body, headers=service_headers(), timeout=40)
            if resp.status_code == 409:  # already exists -> sync the new scores
                resp = requests.patch(
                    f"{url}attempts/{quote(attempt_id, safe='')}/",
                    json={"score": score, "question_breakdown": breakdown},
                    headers=service_headers(),
                    timeout=40,
                )
            if resp.status_code in (200, 201):
                return True, "Saved to Results Service"
            message = f"HTTP {resp.status_code}: {resp.text[:200]}"
            if resp.status_code < 500:
                break
        except requests.RequestException as exc:
            message = str(exc)

    log.error("Publishing result for %s failed: %s", attempt_id, message)
    return False, message


def publish_result_async(attempt_id):
    def run():
        try:
            publish_result(attempt_id)
        except Exception:
            log.exception("Publishing crashed for %s", attempt_id)
        finally:
            connection.close()

    threading.Thread(target=run, daemon=True).start()