from django.urls import path
from . import views
from .views import InternshipWizard, JobWizard
from django.views.generic import TemplateView 
from .views import (
    CompanyPostListView,
    InternshipPostUpdateView,
    InternshipPostDeleteView,
    JobPostUpdateView,
    JobPostDeleteView,
    InternshipPostDetailView,
    JobPostDetailView,
    company_settings,
    deactivate_account,
)
from applications.views import company_interviews

app_name = 'company'

urlpatterns = [
    # -------------------------------------------------------------------------
    # 1. Company Core Portal & Profile Management
    # -------------------------------------------------------------------------
    path('onboarding/', views.company_onboarding, name='onboarding'),
    path('dashboard/',  views.company_dashboard,  name='dashboard'),
    path('inbox/',      views.company_inbox,      name='inbox'),
    path('profile/',    views.company_profile,    name='profile'),
    path('settings/',   company_settings,         name='company_settings'),
    path('settings/deactivate/', deactivate_account, name='company_deactivate'),

    # -------------------------------------------------------------------------
    # 2. Opportunity Management (Jobs & Internships)
    # -------------------------------------------------------------------------
    path('alljobs/',    CompanyPostListView.as_view(), name='company_all_jobs'),
    path('postchoice/', views.post_choice_view,        name='company_post_choice'),

    # Internship CRUD & Posting Wizard
    path('internships/<int:pk>/',        InternshipPostDetailView.as_view(), name='internship_detail'),
    path('internship/<int:pk>/edit/',    InternshipPostUpdateView.as_view(), name='internship_edit'),
    path('internship/<int:pk>/delete/',  InternshipPostDeleteView.as_view(), name='internship_delete'),
    path('internship/create/',           InternshipWizard.as_view(url_name='company:internship_step', done_step_name='review'), name='internship_create'),
    path('internship/create/<str:step>/', InternshipWizard.as_view(),        name='internship_step'),
    path('internship/success/',          TemplateView.as_view(template_name='company/internship_success.html'), name='internship_success'),

    # Job CRUD & Posting Wizard
    path('jobs/<int:pk>/',          JobPostDetailView.as_view(),   name='job_detail'),
    path('jobs/<int:pk>/edit/',     JobPostUpdateView.as_view(),   name='job_edit'),
    path('jobs/<int:pk>/delete/',   JobPostDeleteView.as_view(),   name='job_delete'),
    path('jobs/post/',              JobWizard.as_view(url_name='company:job_step', done_step_name='review'), name='job_step'),
    path('jobs/post/<step>/',       JobWizard.as_view(url_name='company:job_step', done_step_name='review'), name='job_step'),

    # -------------------------------------------------------------------------
    # 3. Applicant Management & Candidate Pipeline
    # -------------------------------------------------------------------------
    path("applicants/",                      views.applicants_list, name="applicants_all"),
    path("applicants/new/",                  views.applicants_list, {"status": "applied"},     name="applicants_new"),
    path("applicants/shortlisted/",          views.applicants_list, {"status": "shortlisted"}, name="applicants_shortlisted"),
    path("jobs/<int:pk>/applicants/",        views.applicants_list, name="job_applicants"),
    path("internships/<int:pk>/applicants/", views.applicants_list, name="intern_applicants"),

    # Application Actions, Status Update & CSV Export
    path("applicants/<int:pk>/status/",      views.applicant_update_status, name="applicant_update_status"),
    path("applicants/export/csv/",           views.export_applicants_csv,   name="export_applicants_csv"),
    path("applicants/<int:pk>/detail/",      views.applicant_detail_partial, name="applicant_detail"),

    # -------------------------------------------------------------------------
    # 4. Interview Evaluation & Scheduling
    # -------------------------------------------------------------------------
    path("interviews/",                      company_interviews, name="interviews"),

    # -------------------------------------------------------------------------
    # 5. AI Candidate Sourcing & Proactive Invitations
    # -------------------------------------------------------------------------
    path("candidates/<int:pk>/quickview/",   views.candidate_quickview, name="candidate_quickview"),
    path("candidates/invite/",               views.candidate_invite,    name="candidate_invite"),

    # -------------------------------------------------------------------------
    # 6. Hosted Company Events
    # -------------------------------------------------------------------------
    path("events/",             views.company_events_list,   name="events_list"),
    path("events/create/",      views.company_event_create,  name="event_create"),
    path("events/<int:pk>/edit/",   views.company_event_edit,    name="event_edit"),
    path("events/<int:pk>/delete/", views.company_event_delete,  name="event_delete"),

    # -------------------------------------------------------------------------
    # 7. Support & Feedback
    # -------------------------------------------------------------------------
    path('support/',  views.company_support,  name='support'),
    path('feedback/', views.company_feedback, name='feedback'),
]
