# PLACEMENT: backend/backend/counseling/urls.py   (NEW FILE)
# DEPLOY:    /app/shiksha-backend/counseling/urls.py
# Mounted at /api/counseling/ (see config/urls.py wiring in the README).

from django.urls import path

from .guide_views import (
    AdminGuideDetailView, AdminGuideListView, AdminGuidePublishView,
    AdminGuideReorderView, AdminGuideSectionListView, AdminSectionDetailView,
    GuideChapterDetailView, GuideDetailView, GuideListView, GuideViewCountView,
    GuideProgressListView, GuideProgressDetailView,
)
from .views import (
    ListSpecializationsView, CounselorDirectoryView, CounselorDetailView,
    CounselorSlotsView, PublicStatsView,
    IntakeView, MatchView,
    CreateAppointmentView, MyAppointmentsView, CancelAppointmentView,
    AssessmentView, SubmitAssessmentView, MyReportsView,
    ApplyCounselorView, CounselorMeView, ReapplyCounselorView,
    AvailabilityView, AvailabilityDeleteView,
    CounselorAppointmentsView, SetMeetingLinkView, CompleteAppointmentView,
    CounselorStudentView, SessionNotesView, CounselorNotesIndexView, SessionReportView,
    AdminApplicationsView, AdminApplicationActionView, AdminAppointmentsView,
    AdminAppointmentDetailView, AdminAssignLeadView, AdminCancelAppointmentView,
    AdminReassignAppointmentView, CounselorLeadsView,
    AppointmentReviewView, CounselorReviewsView, RescheduleAppointmentView,
    CounselorRequestActionView,
    StudentJoinRoomView, CounselorJoinRoomView,
    StudentMessagesView, CounselorMessagesView,
    CounselorRescheduleView, CounselorOwnSlotsView, TimeOffView, TimeOffDeleteView,
)

urlpatterns = [
    # Public directory
    path("specializations/", ListSpecializationsView.as_view()),
    path("counselors/", CounselorDirectoryView.as_view()),
    path("counselors/<int:counselor_id>/", CounselorDetailView.as_view()),
    path("counselors/<int:counselor_id>/slots/", CounselorSlotsView.as_view()),
    path("counselors/<int:counselor_id>/reviews/", CounselorReviewsView.as_view()),
    path("stats/", PublicStatsView.as_view()),

    # Student
    path("intake/", IntakeView.as_view()),
    path("match/", MatchView.as_view()),
    path("appointments/create/", CreateAppointmentView.as_view()),
    path("appointments/", MyAppointmentsView.as_view()),
    path("appointments/<int:appointment_id>/cancel/", CancelAppointmentView.as_view()),
    path("appointments/<int:appointment_id>/assessment/", AssessmentView.as_view()),
    path("appointments/<int:appointment_id>/assessment/submit/", SubmitAssessmentView.as_view()),
    path("reports/", MyReportsView.as_view()),
    path("appointments/<int:appointment_id>/reschedule/", RescheduleAppointmentView.as_view()),
    path("appointments/<int:appointment_id>/join/", StudentJoinRoomView.as_view()),
    path("appointments/<int:appointment_id>/messages/", StudentMessagesView.as_view()),
    path("appointments/<int:appointment_id>/review/", AppointmentReviewView.as_view()),

    # Counselor
    path("counselor/apply/", ApplyCounselorView.as_view()),
    # rejected → pending. The only self-service status change there is.
    path("counselor/reapply/", ReapplyCounselorView.as_view()),
    path("counselor/me/", CounselorMeView.as_view()),
    path("counselor/availability/", AvailabilityView.as_view()),
    path("counselor/availability/<int:slot_id>/", AvailabilityDeleteView.as_view()),
    path("counselor/appointments/", CounselorAppointmentsView.as_view()),
    path("counselor/slots/", CounselorOwnSlotsView.as_view()),
    path("counselor/time-off/", TimeOffView.as_view()),
    path("counselor/time-off/<int:time_off_id>/", TimeOffDeleteView.as_view()),
    path("counselor/appointments/<int:appointment_id>/reschedule/",
         CounselorRescheduleView.as_view()),
    path("counselor/notes/", CounselorNotesIndexView.as_view()),
    path("counselor/appointments/<int:appointment_id>/<str:action>/request/",
         CounselorRequestActionView.as_view()),
    path("counselor/appointments/<int:appointment_id>/meeting-link/", SetMeetingLinkView.as_view()),
    path("counselor/appointments/<int:appointment_id>/complete/", CompleteAppointmentView.as_view()),
    path("counselor/appointments/<int:appointment_id>/join/", CounselorJoinRoomView.as_view()),
    path("counselor/appointments/<int:appointment_id>/messages/", CounselorMessagesView.as_view()),
    path("counselor/appointments/<int:appointment_id>/student/", CounselorStudentView.as_view()),
    path("counselor/appointments/<int:appointment_id>/notes/", SessionNotesView.as_view()),
    path("counselor/appointments/<int:appointment_id>/report/", SessionReportView.as_view()),

    # Admin
    path("admin/applications/", AdminApplicationsView.as_view()),
    path("admin/applications/<int:profile_id>/action/", AdminApplicationActionView.as_view()),
    path("admin/appointments/", AdminAppointmentsView.as_view()),
    path("admin/appointments/<int:appointment_id>/", AdminAppointmentDetailView.as_view()),
    path("admin/appointments/<int:appointment_id>/cancel/", AdminCancelAppointmentView.as_view()),
    path("admin/appointments/<int:appointment_id>/reassign/", AdminReassignAppointmentView.as_view()),
    path("admin/leads/<int:contact_id>/assign/", AdminAssignLeadView.as_view()),
    path("counselor/leads/", CounselorLeadsView.as_view()),

    # Career guide library — public
    path("guides/", GuideListView.as_view()),
    path("guide-progress/", GuideProgressListView.as_view()),
    path("guide-progress/<slug:slug>/", GuideProgressDetailView.as_view()),
    path("guides/<slug:slug>/", GuideDetailView.as_view()),
    path("guides/<slug:slug>/chapters/<slug:chapter_slug>/", GuideChapterDetailView.as_view()),
    path("guides/<slug:slug>/view/", GuideViewCountView.as_view()),

    # Career guide library — staff CRUD
    path("admin/guides/", AdminGuideListView.as_view()),
    path("admin/guides/<int:pk>/", AdminGuideDetailView.as_view()),
    path("admin/guides/<int:pk>/sections/", AdminGuideSectionListView.as_view()),
    path("admin/guides/<int:pk>/reorder/", AdminGuideReorderView.as_view()),
    path("admin/guides/<int:pk>/publish/", AdminGuidePublishView.as_view()),
    path("admin/sections/<int:pk>/", AdminSectionDetailView.as_view()),
]
