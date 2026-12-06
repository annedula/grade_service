from decimal import Decimal, InvalidOperation
from urllib.parse import quote
from .results_client import publish_result, publish_result_async
import requests
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET
from rest_framework.decorators import api_view
from rest_framework.response import Response

from .models import Grading, QuestionGrade

# Question types that are graded automatically. Anything else needs a human.
OBJECTIVE_TYPES = {"MULTIPLE_CHOICE", "TRUE_FALSE", "IDENTIFICATION"}
REVIEWER_ROLES = {"INSTRUCTOR", "ADMIN"}
ALL_ROLES = REVIEWER_ROLES | {"STUDENT"}


@require_GET
def health_check(request):
    return JsonResponse(
        {
            "status": "UP",
            "service": "grading_service",
            "timestamp": timezone.now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        status=200,
    )


# ---------------------------------------------------------------- helpers


def error(message, code):
    return Response({"error": message}, status=code)


def to_decimal(value):
    """Valid score/points value (0 to 9999.99, 2 decimals) or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        return None
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number < 0 or number >= 10000:
            return None
        return number.quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def normalize_key(items):
    """Internal answer-key format:
    {question_id: {"type": str, "correct": any, "points": Decimal}}
    Raises ValueError if the list is malformed."""
    if not isinstance(items, list) or not items:
        raise ValueError("exam_key must be a non-empty list")
    key = {}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Each exam_key item must be an object")  # noqa: TRY004
        qid = item.get("question_id")
        qtype = str(item.get("type", "")).upper()
        points = to_decimal(item.get("points"))
        if not isinstance(qid, str) or not qid or len(qid) > 64 or qid in key:
            raise ValueError("exam_key needs a unique string question_id per item")
        if points is None:
            raise ValueError(f"Invalid points for {qid}")
        if qtype in OBJECTIVE_TYPES and item.get("correct_answer") in (None, ""):
            raise ValueError(f"Missing correct_answer for {qid}")
        key[qid] = {
            "type": qtype,
            "correct": item.get("correct_answer"),
            "points": points,
        }
    return key


def load_exam_key(exam_id, payload):
    """Get the answer key in the internal format.

    EXAM_KEY_SOURCE="payload"      -> local testing: key comes from the request body.
    EXAM_KEY_SOURCE="exam_service" -> production: key comes from the Exam Service.
    Raises ValueError (bad request body) or LookupError (Exam Service problem).
    """
    if settings.EXAM_KEY_SOURCE == "payload":
        return normalize_key(payload.get("exam_key"))
    try:
        response = requests.get(
            f"{settings.EXAM_SERVICE_URL}/api/v1/exam/{quote(exam_id, safe='')}/answer-key",
            headers={"Authorization": f"Bearer {settings.EXAM_SERVICE_TOKEN}"},
            timeout=10,
        )
        response.raise_for_status()
        return normalize_key(response.json().get("questions"))
    except (requests.RequestException, ValueError, AttributeError) as exc:
        raise LookupError("Could not get the answer key from the Exam Service") from exc


def question_json(qg):
    data = {
        "question_id": qg.question_id,
        "points_earned": float(qg.points_earned),
        "points_possible": float(qg.points_possible),
        "status": qg.status,
    }
    if qg.feedback:
        data["feedback"] = qg.feedback
    return data


# -------------------------------------------------------------- endpoint 1


@api_view(["POST"])
def submit(request):
    if request.user_role not in settings.SUBMIT_ALLOWED_ROLES:
        return error("Forbidden", 403)

    data = request.data
    if not isinstance(data, dict):
        return error("Body must be a JSON object", 400)

    ids = {k: data.get(k) for k in ("attempt_id", "exam_id", "student_id")}
    if any(
        not isinstance(v, str) or not v.strip() or len(v) > 64 for v in ids.values()
    ):
        return error(
            "attempt_id, exam_id and student_id must be non-empty strings (max 64 chars)",
            400,
        )
    ids = {k: v.strip() for k, v in ids.items()}

    answers = data.get("answers")
    if not isinstance(answers, list):
        return error("answers must be a list", 400)
    submitted = {}
    for a in answers:
        if (
            not isinstance(a, dict)
            or not isinstance(a.get("question_id"), str)
            or a["question_id"] in submitted
        ):
            return error("Each answer needs a unique string question_id", 400)
        submitted[a["question_id"]] = a.get("answer")

    if Grading.objects.filter(attempt_id=ids["attempt_id"]).exists():
        return error("This attempt has already been graded", 409)

    try:
        key = load_exam_key(ids["exam_id"], data)
    except ValueError as exc:
        return error(str(exc), 400)
    except LookupError as exc:
        return error(str(exc), 502)

    unknown = sorted(set(submitted) - set(key))
    if unknown:
        return error(f"Unknown question_id: {unknown}", 400)

    # Grade every question in the key; unanswered ones score 0.
    rows = []
    for qid, q in key.items():
        answer = submitted.get(qid)
        if answer is None or str(answer).strip() == "":
            status, earned = QuestionGrade.Status.AUTO_GRADED, Decimal("0.00")
        elif q["type"] in OBJECTIVE_TYPES:
            correct = str(answer).strip().lower() == str(q["correct"]).strip().lower()
            status = QuestionGrade.Status.AUTO_GRADED
            earned = q["points"] if correct else Decimal("0.00")
        else:  # essay / textual: a human decides
            status, earned = QuestionGrade.Status.NEEDS_REVIEW, Decimal("0.00")
        rows.append(
            QuestionGrade(
                question_id=qid,
                student_answer=answer,
                points_possible=q["points"],
                points_earned=earned,
                status=status,
                graded_by=""
                if status == QuestionGrade.Status.NEEDS_REVIEW
                else "system",
            )
        )

        needs_review = any(r.status == QuestionGrade.Status.NEEDS_REVIEW for r in rows)

    raw_meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    meta = {
        "instructor_id": raw_meta.get("instructor_id"),
        "passing_percent": raw_meta.get("passing_percent"),
        "submitted_at": raw_meta.get("submitted_at"),
        "time_accumulated_seconds": raw_meta.get("time_accumulated_seconds"),
        "question_types": {qid: q["type"] for qid, q in key.items()},
    }
    try:
        with transaction.atomic():
            grading = Grading.objects.create(
                **ids,
                status=Grading.Status.PENDING_REVIEW
                if needs_review
                else Grading.Status.GRADED,
                total_points_earned=sum(r.points_earned for r in rows),
                total_points_possible=sum(r.points_possible for r in rows),
                meta=meta,
            )
            for r in rows:
                r.grading = grading
            QuestionGrade.objects.bulk_create(rows)
    except IntegrityError:  # two requests for the same attempt at the same time
        return error("This attempt has already been graded", 409)

    # Fully auto-graded exams go straight to the Results Service.
    if grading.status == Grading.Status.GRADED:
        publish_result_async(grading.attempt_id)

    return Response(
        {
            "grading_id": grading.grading_id,
            "attempt_id": grading.attempt_id,
            "status": grading.status,
            "total_points_earned": float(grading.total_points_earned),
            "total_points_possible": float(grading.total_points_possible),
            "percentage": float(grading.percentage),
        },
        status=201,
    )


# -------------------------------------------------------------- endpoint 2


@api_view(["GET"])
def get_result(request, attempt_id):
    if request.user_role not in ALL_ROLES:
        return error("Forbidden", 403)

    grading = Grading.objects.filter(attempt_id=attempt_id).first()
    # Students only see their own result (404 so we don't reveal other attempts exist).
    if grading is None or (
        request.user_role == "STUDENT"
        and grading.student_id not in (request.user_id, request.user_code)
    ):
        return error("Grading result not found", 404)

    data = {
        "grading_id": grading.grading_id,
        "attempt_id": grading.attempt_id,
        "status": grading.status,
        "total_points_earned": float(grading.total_points_earned),
        "total_points_possible": float(grading.total_points_possible),
        "percentage": float(grading.percentage),
    }
    if "question_grades" in request.query_params.get("include", "").split(","):
        data["question_grades"] = [
            question_json(q) for q in grading.question_grades.all()
        ]
    return Response(data)


# -------------------------------------------------------------- endpoint 3


@api_view(["GET"])
def list_reviews(request):
    if request.user_role not in REVIEWER_ROLES:
        return error("Forbidden", 403)

    status_map = {
        "pending": QuestionGrade.Status.NEEDS_REVIEW,
        "reviewed": QuestionGrade.Status.MANUALLY_GRADED,
    }
    status_value = request.query_params.get("status", "pending")
    if status_value not in status_map:
        return error("status must be 'pending' or 'reviewed'", 400)

    queryset = QuestionGrade.objects.filter(
        status=status_map[status_value]
    ).select_related("grading")
    exam_id = request.query_params.get("exam_id")
    if exam_id:
        queryset = queryset.filter(grading__exam_id=exam_id)

    results = [
        {
            "question_grade_id": f"qg-{q.id}",
            "attempt_id": q.grading.attempt_id,  # needed to call the PATCH endpoint
            "exam_id": q.grading.exam_id,
            "question_id": q.question_id,
            "student_answer": q.student_answer,
            "points_possible": float(q.points_possible),
            "suggested_points": None
            if q.suggested_points is None
            else float(q.suggested_points),
        }
        for q in queryset
    ]
    return Response({"count": len(results), "results": results})


# -------------------------------------------------------------- endpoint 4


@api_view(["PATCH"])
def manual_grade(request, attempt_id, question_id):
    if request.user_role not in REVIEWER_ROLES:
        return error("Forbidden", 403)

    data = request.data
    if not isinstance(data, dict):
        return error("Body must be a JSON object", 400)
    earned = to_decimal(data.get("points_earned"))
    if earned is None:
        return error("points_earned must be a number between 0 and 9999.99", 400)
    if not all(isinstance(data.get(f, ""), str) for f in ("feedback", "reason")):
        return error("feedback and reason must be text", 400)

    with transaction.atomic():
        # Lock the grading row so two instructors can't corrupt the totals.
        grading = (
            Grading.objects.select_for_update().filter(attempt_id=attempt_id).first()
        )
        qg = (
            grading.question_grades.filter(question_id=question_id).first()
            if grading
            else None
        )
        if qg is None:
            return error("Question grade not found", 404)
        if earned > qg.points_possible:
            return error(f"points_earned cannot be more than {qg.points_possible}", 400)

        qg.points_earned = earned
        qg.status = QuestionGrade.Status.MANUALLY_GRADED
        qg.graded_by = request.user_id
        qg.feedback = data.get("feedback", qg.feedback)
        qg.reason = data.get("reason", qg.reason)
        qg.save()

        all_grades = grading.question_grades
        grading.total_points_earned = all_grades.aggregate(t=Sum("points_earned"))["t"]
        still_pending = all_grades.filter(
            status=QuestionGrade.Status.NEEDS_REVIEW
        ).exists()
        grading.status = (
            Grading.Status.PENDING_REVIEW if still_pending else Grading.Status.GRADED
        )
        grading.save(update_fields=["total_points_earned", "status"])
        if grading.status == Grading.Status.GRADED:  # NEW
            transaction.on_commit(lambda: publish_result_async(attempt_id))  # NEW

    return Response(
        {
            "question_id": qg.question_id,
            "points_earned": float(qg.points_earned),
            "status": qg.status,
            "grading_status": grading.status,
            "total_points_earned": float(grading.total_points_earned),
            "percentage": float(grading.percentage),
        }
    )

@api_view(["POST"])
def publish(request, attempt_id):
    """Send (or re-send) a fully graded attempt to the Results Service."""
    if request.user_role not in REVIEWER_ROLES | {"SERVICE"}:
        return error("Forbidden", 403)
    ok, message = publish_result(attempt_id)
    return Response(
        {"attempt_id": attempt_id, "published": ok, "detail": message},
        status=200 if ok else 502,
    )