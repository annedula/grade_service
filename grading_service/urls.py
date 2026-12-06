from django.urls import path

from . import views

urlpatterns = [
    path("submit/", views.submit, name="grading-submit"),
    path("reviews/", views.list_reviews, name="grading-reviews"),
    path("results/<str:attempt_id>/", views.get_result, name="grading-result"),
    path(
        "results/<str:attempt_id>/questions/<str:question_id>/",
        views.manual_grade,
        name="grading-manual-grade",
    ),
    path("results/<str:attempt_id>/publish/", views.publish, name="grading-publish"),
]
