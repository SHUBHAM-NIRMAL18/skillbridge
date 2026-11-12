from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib.auth import update_session_auth_hash, logout
from django.utils.decorators import method_decorator
from django.views.decorators.http import require_POST
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.forms import PasswordChangeForm
from django.views.generic import UpdateView, DeleteView, DetailView, TemplateView
from django.urls import reverse_lazy, reverse
from django.contrib.messages.views import SuccessMessageMixin
from django.contrib import messages
from formtools.wizard.views import SessionWizardView
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.db.models import Q, Count, F
from django.http import HttpResponseForbidden, JsonResponse, HttpResponse
from skillbridge.ratelimit import ratelimit_endpoint
from django.template.loader import render_to_string
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.db.models.functions import Coalesce
from django.db.models import Sum

from .forms import (
    CompanyProfileForm, BasicDetailsForm, SkillsRequirementsForm, ReviewForm,
    InternshipPostForm, JobBasicDetailsForm, JobSkillsRequirementsForm, JobReviewForm,
    JobPostForm, CustomPasswordChangeForm, NotificationSettingsForm
)
from .forms_onboarding import CompanyOnboardingForm
from .models import CompanyProfile, InternshipPost, JobPost
from applications.models import Application
from candidate.models import Profile, Feedback
from communications.models import Conversation, Message
from communications.services import notify_user, get_or_create_conversation, send_conversation_message

# Membership wallet helpers
from membership.services import spend_credits, get_spendable_balance


# ---------------------------
# Guards / Mixins
# ---------------------------

class RequireCompanyProfileMixin(LoginRequiredMixin):
    """
    Ensures the user is a company and has completed onboarding / CompanyProfile row.
    Redirects to the Company Onboarding page with a message if missing.
    """
    def dispatch(self, request, *args, **kwargs):
        # must be a company user
        if getattr(request.user, "role", None) != getattr(request.user, "ROLE_COMPANY", "company"):
            messages.error(request, "Please sign in with a company account.")
            return redirect("accounts:login")

        # must have completed company profile & onboarding
        if not getattr(request.user, "has_completed_onboarding", False) or not hasattr(request.user, "company_profile"):
            messages.info(request, "Please complete your company onboarding before accessing this page.")
            return redirect("company:onboarding")

        return super().dispatch(request, *args, **kwargs)


# ---------------------------
# Company Onboarding Flow
# ---------------------------

@login_required
def company_onboarding(request):
    if getattr(request.user, "role", None) != getattr(request.user, "ROLE_COMPANY", "company"):
        messages.error(request, "Please switch to a company account.")
        if getattr(request.user, "role", None) == getattr(request.user, "ROLE_CANDIDATE", "candidate"):
            return redirect("candidate:onboarding")
        return redirect("accounts:login")

    try:
        profile = request.user.company_profile
    except CompanyProfile.DoesNotExist:
        profile = CompanyProfile(user=request.user)

    show_complete = request.GET.get('step') == 'complete' or (
        request.user.has_completed_onboarding and request.GET.get('edit') != '1'
    )

    if request.method == "POST":
        form = CompanyOnboardingForm(request.POST, request.FILES, instance=profile)
        if form.is_valid():
            p = form.save(commit=False)
            p.user = request.user
            p.is_active = True
            if not p.pk and not p.credits_balance:
                p.credits_balance = getattr(settings, 'CREDITS_SIGNUP_BONUS', 50)
            p.save()

            request.user.is_onboarded = True
            request.user.save(update_fields=['is_onboarded'])

            messages.success(request, "🎉 Company profile setup complete! Welcome to SkillBridge.")
            return redirect(f"{reverse('company:onboarding')}?step=complete")
    else:
        form = CompanyOnboardingForm(instance=profile)

    return render(request, "company/onboarding.html", {
        'form': form,
        'profile': profile,
        'show_complete': show_complete,
        'credits_balance': profile.credits_balance if profile.pk else getattr(settings, 'CREDITS_SIGNUP_BONUS', 50),
    })


# ---------------------------
# Dashboard
# ---------------------------

@login_required
def company_dashboard(request):
    """
    Main executive command center for recruiter operations.
    Aggregates:
      1. KPI Metrics: Active jobs, total applicants, shortlisted, interviews, views.
      2. Conversion Funnel: Stage-to-stage conversion (Applied -> Shortlist -> Interview -> Offer/Hire).
      3. Urgent Action Center: Real-time detection of candidate bottlenecks (>5d review, reschedule requests, expiring offers).
      4. Upcoming Interviews: Relative time countdown (Today, Tomorrow), RSVP status, video links.
      5. AI Talent Recommendations: Proactive sourcing feed matching candidate profiles against active openings.
      6. Recent Applications Stream: Latest candidate submissions with natural timestamps.
    """
    # -------------------------------------------------------------------------
    # 1. Authorization & Onboarding Guards
    # -------------------------------------------------------------------------
    if getattr(request.user, "role", None) != getattr(request.user, "ROLE_COMPANY", "company"):
        return redirect('accounts:login')
    if not getattr(request.user, "has_completed_onboarding", False) or not hasattr(request.user, "company_profile"):
        messages.info(request, "Please complete your company onboarding before accessing the dashboard.")
        return redirect('company:onboarding')

    company = request.user.company_profile
    today = timezone.localdate()

    # Time-aware greeting
    current_hour = timezone.localtime().hour
    if current_hour < 12:
        greeting_time = "Good morning"
    elif current_hour < 17:
        greeting_time = "Good afternoon"
    else:
        greeting_time = "Good evening"

    # profile completeness (matches your checklist in the UI)
    profile_missing = []
    if not company.logo:
        profile_missing.append("Upload Company Logo / Images")
    if not company.social_link:
        profile_missing.append("Add Social Links")
    total_checks = 2
    profile_completion_percent = int(round(((total_checks - len(profile_missing)) / max(total_checks, 1)) * 100))

    # posts
    jobs_qs = JobPost.objects.filter(company=company)
    interns_qs = InternshipPost.objects.filter(company=company)
    total_posts = jobs_qs.count() + interns_qs.count()
    active_jobs = jobs_qs.filter(is_active=True, application_deadline__gte=today).count()
    active_interns = interns_qs.filter(is_active=True, application_deadline__gte=today).count()
    active_opportunities = active_jobs + active_interns

    # applicants
    apps_qs = (
        Application.objects
        .select_related("candidate__user", "job_post", "internship_post")
        .filter(company=company)
    )
    total_applicants = apps_qs.count()
    shortlisted = apps_qs.filter(status="shortlisted").count()
    under_review_count = apps_qs.filter(status__in=["applied", "under_review"]).count()
    interview_stage_count = apps_qs.filter(status="interview").count()
    offered_count = apps_qs.filter(status__in=["offered", "accepted"]).count()
    hired_count = apps_qs.filter(status="accepted").count()

    # views (sum if fields exist; else 0)
    try:
        views_sum = (jobs_qs.aggregate(s=Coalesce(Sum("view_count"), 0))["s"] or 0) + \
                    (interns_qs.aggregate(s=Coalesce(Sum("view_count"), 0))["s"] or 0)
    except Exception:
        views_sum = 0

    metrics = {
        "total_jobs": total_posts,
        "active_opportunities": active_opportunities,
        "total_applicants": total_applicants,
        "shortlisted": shortlisted,
        "under_review": under_review_count,
        "interview_stage": interview_stage_count,
        "offered": offered_count,
        "hired": hired_count,
        "views": views_sum,
        "credits": getattr(company, "credits_balance", 0) or 0,
    }

    # -------------------------------------------------------------------------
    # 2. Pipeline Funnel Conversion Rates (Throughput Velocity)
    # -------------------------------------------------------------------------
    # Computes step-to-step drop-off and overall application-to-hire conversion rate.
    shortlist_rate = round((shortlisted / total_applicants * 100), 1) if total_applicants > 0 else 0
    interview_rate = round((interview_stage_count / shortlisted * 100), 1) if shortlisted > 0 else 0
    offer_rate = round((offered_count / interview_stage_count * 100), 1) if interview_stage_count > 0 else 0
    overall_hire_rate = round((offered_count / total_applicants * 100), 1) if total_applicants > 0 else 0

    pipeline_funnel = [
        {
            "stage": "Applied & Review",
            "count": under_review_count,
            "total_share": round((under_review_count / total_applicants * 100), 1) if total_applicants > 0 else 0,
            "conversion_label": "Initial Pool",
            "conversion_rate": None,
            "color": "primary",
            "accent_hex": "#3b82f6",
            "icon": "bi-inbox-fill",
            "url_name": "company:applicants_new",
        },
        {
            "stage": "Shortlisted",
            "count": shortlisted,
            "total_share": round((shortlisted / total_applicants * 100), 1) if total_applicants > 0 else 0,
            "conversion_label": "from Applied",
            "conversion_rate": shortlist_rate,
            "color": "warning",
            "accent_hex": "#f59e0b",
            "icon": "bi-star-fill",
            "url_name": "company:applicants_shortlisted",
        },
        {
            "stage": "Interviewing",
            "count": interview_stage_count,
            "total_share": round((interview_stage_count / total_applicants * 100), 1) if total_applicants > 0 else 0,
            "conversion_label": "from Shortlist",
            "conversion_rate": interview_rate,
            "color": "info",
            "accent_hex": "#06b6d4",
            "icon": "bi-camera-video-fill",
            "url_name": "company:interviews",
        },
        {
            "stage": "Offered / Hired",
            "count": offered_count,
            "total_share": round((offered_count / total_applicants * 100), 1) if total_applicants > 0 else 0,
            "conversion_label": "from Interview",
            "conversion_rate": offer_rate,
            "color": "success",
            "accent_hex": "#10b981",
            "icon": "bi-patch-check-fill",
            "url_name": "company:applicants_all",
        },
    ]

    funnel_summary = {
        "overall_hire_rate": overall_hire_rate,
        "active_in_pipeline": total_applicants,
        "shortlist_rate": shortlist_rate,
        "interview_rate": interview_rate,
        "offer_rate": offer_rate,
    }

    # new applications (last 7 days, newest first)
    last_7 = timezone.now() - timezone.timedelta(days=7)
    new_apps = apps_qs.filter(applied_at__gte=last_7).order_by("-applied_at")

    new_applications = []
    for a in new_apps[:6]:
        posting = a.job_post or a.internship_post
        title = getattr(posting, "title", "—")
        post_type = "Job" if a.job_post else "Internship"
        candidate = getattr(a, "candidate", None)
        cand_name = (f"{getattr(candidate, 'first_name', '')} {getattr(candidate, 'last_name', '')}").strip() \
                    or getattr(getattr(candidate, "user", None), "username", "Candidate")
        profile_pic = getattr(getattr(candidate, "profile_picture", None), "url", None)
        cand_designation = getattr(candidate, "designation", "") or "Candidate"
        new_applications.append({
            "id": a.id,
            "candidate_name": cand_name,
            "candidate_designation": cand_designation,
            "profile_pic": profile_pic,
            "job_title": title,
            "post_type": post_type,
            "status": a.status,
            "status_display": a.get_status_display(),
            "created_at": a.applied_at,
        })

    # recent activities (last updates on posts)
    recent_activities = []
    for j in jobs_qs.values("id", "title", "created_at", "updated_at").order_by("-updated_at", "-created_at")[:5]:
        recent_activities.append({"kind": "Job", "title": j["title"], "id": j["id"], "when": j["updated_at"] or j["created_at"]})
    for i in interns_qs.values("id", "title", "created_at", "updated_at").order_by("-updated_at", "-created_at")[:5]:
        recent_activities.append({"kind": "Internship", "title": i["title"], "id": i["id"], "when": i["updated_at"] or i["created_at"]})
    recent_activities.sort(key=lambda x: x["when"], reverse=True)
    recent_activities = recent_activities[:5]

    # expiring soon (next 7 days)
    expiring_soon = list(
        jobs_qs.filter(is_active=True, application_deadline__gte=today, application_deadline__lte=today + timezone.timedelta(days=7))
               .values("id", "title", "application_deadline")
    ) + list(
        interns_qs.filter(is_active=True, application_deadline__gte=today, application_deadline__lte=today + timezone.timedelta(days=7))
                  .values("id", "title", "application_deadline")
    )

    # Scheduled upcoming interviews
    upcoming_interviews = []
    try:
        from applications.models import Interview
        upcoming_interviews = list(
            Interview.objects
            .select_related("candidate__user", "application__job_post", "application__internship_post")
            .filter(
                company=company,
                scheduled_at__gte=timezone.now(),
                status__in=["scheduled", "confirmed", "reschedule_requested"]
            )
            .order_by("scheduled_at")[:6]
        )
        tomorrow = today + timezone.timedelta(days=1)
        for itw in upcoming_interviews:
            itw_date = timezone.localtime(itw.scheduled_at).date()
            itw.is_today = (itw_date == today)
            itw.is_tomorrow = (itw_date == tomorrow)
    except Exception:
        upcoming_interviews = []

    metrics["upcoming_interviews"] = len(upcoming_interviews)

    # -------------------------------------------------------------------------
    # 3. Urgent Action Center Heuristics (Bottleneck Detection)
    # -------------------------------------------------------------------------
    # Automatically surfaces high-priority operational items that block candidates:
    #   - Applicants awaiting initial screening for > 5 days
    #   - Candidates who requested an interview reschedule
    #   - Pending offer letters expiring within 48 hours
    now = timezone.now()
    five_days_ago = now - timezone.timedelta(days=5)

    waiting_review_count = apps_qs.filter(
        status__in=["applied", "under_review"],
        applied_at__lte=five_days_ago
    ).count()

    reschedule_requests_count = 0
    try:
        from applications.models import Interview
        reschedule_requests_count = Interview.objects.filter(
            company=company,
            status="reschedule_requested"
        ).count()
    except Exception:
        reschedule_requests_count = 0

    expiring_offers_count = 0
    try:
        from applications.models import OfferLetter
        expiring_offers_count = OfferLetter.objects.filter(
            company=company,
            status="pending",
            expiration_date__lte=today + timezone.timedelta(days=2),
            expiration_date__gte=today
        ).count()
    except Exception:
        expiring_offers_count = 0

    urgent_alerts = []
    if waiting_review_count > 0:
        urgent_alerts.append({
            "key": "review_backlog",
            "type": "warning",
            "icon": "bi-exclamation-triangle-fill",
            "title": f"{waiting_review_count} candidate{'' if waiting_review_count == 1 else 's'} waiting for review > 5 days",
            "description": "Screen pending applicants to keep candidate engagement high.",
            "action_url": reverse("company:applicants_new"),
            "action_label": "Review Applicants",
            "count": waiting_review_count,
            "badge_color": "warning",
        })
    if reschedule_requests_count > 0:
        urgent_alerts.append({
            "key": "reschedule_requests",
            "type": "danger",
            "icon": "bi-clock-history",
            "title": f"{reschedule_requests_count} candidate requested interview reschedule",
            "description": "Candidate provided alternate availability notes.",
            "action_url": reverse("company:interviews"),
            "action_label": "Manage Schedule",
            "count": reschedule_requests_count,
            "badge_color": "danger",
        })
    if expiring_offers_count > 0:
        urgent_alerts.append({
            "key": "expiring_offers",
            "type": "danger",
            "icon": "bi-hourglass-split",
            "title": f"{expiring_offers_count} offer letter{'' if expiring_offers_count == 1 else 's'} expiring soon",
            "description": "Candidate acceptance window closing in ≤ 48 hours.",
            "action_url": reverse("company:applicants_all"),
            "action_label": "Check Offers",
            "count": expiring_offers_count,
            "badge_color": "danger",
        })

    # Active postings list for Carousel filter tabs
    active_postings_list = []
    for j in jobs_qs.filter(is_active=True, application_deadline__gte=today):
        active_postings_list.append({"id": j.id, "title": j.title, "type": "job", "full_type": "Job"})
    for i in interns_qs.filter(is_active=True, application_deadline__gte=today):
        active_postings_list.append({"id": i.id, "title": i.title, "type": "intern", "full_type": "Internship"})

    # -------------------------------------------------------------------------
    # 4. Proactive AI Talent Matching & Candidate Sourcing
    # -------------------------------------------------------------------------
    # Uses hybrid recommendation engine to match candidate skillsets, experience level,
    # and role titles with the company's active openings. Excludes already-applied candidates.
    recommended_candidates = []
    active_postings_count = active_jobs + active_interns
    try:
        from recommendations.simple_hybrid import recommend_candidates_for_job
        # Source up to 12 top matched candidates across active postings
        sample_postings = list(jobs_qs.filter(is_active=True, application_deadline__gte=today)[:5]) + \
                          list(interns_qs.filter(is_active=True, application_deadline__gte=today)[:5])
        
        seen_cand_ids = set()
        for post in sample_postings:
            is_job = isinstance(post, JobPost)
            if is_job:
                applied_cand_ids = set(Application.objects.filter(job_post=post).values_list("candidate_id", flat=True))
                p_type = "Job"
            else:
                applied_cand_ids = set(Application.objects.filter(internship_post=post).values_list("candidate_id", flat=True))
                p_type = "Internship"
            
            raw_recs = recommend_candidates_for_job(post, limit=10)
            for r in raw_recs:
                if r.obj_id not in applied_cand_ids and r.obj_id not in seen_cand_ids:
                    cand_prof = Profile.objects.filter(id=r.obj_id).select_related("user").first()
                    if cand_prof:
                        seen_cand_ids.add(r.obj_id)
                        clean_why = r.why.replace("\ufffd", "•").replace("", "•") if r.why else ""
                        recommended_candidates.append({
                            "profile": cand_prof,
                            "posting": post,
                            "post_type": p_type,
                            "post_id": post.id,
                            "score": int(round(r.score * 100)),
                            "why": clean_why,
                            "matched_skills": r.matched_skills[:4],
                            "missing_skills": r.missing_skills[:3],
                        })
                        if len(recommended_candidates) >= 12:
                            break
            if len(recommended_candidates) >= 12:
                break
    except Exception:
        recommended_candidates = []

    context = {
        "company": company,
        "greeting_time": greeting_time,
        "metrics": metrics,
        "pipeline_funnel": pipeline_funnel,
        "funnel_summary": funnel_summary,
        "is_profile_complete": len(profile_missing) == 0,
        "profile_missing": profile_missing,
        "profile_completion_percent": profile_completion_percent,
        "new_applications": new_applications,
        "upcoming_interviews": upcoming_interviews,
        "recommended_candidates": recommended_candidates,
        "active_postings_count": active_postings_count,
        "active_postings_list": active_postings_list,
        "urgent_alerts": urgent_alerts,
        "waiting_review_count": waiting_review_count,
        "reschedule_requests_count": reschedule_requests_count,
        "expiring_offers_count": expiring_offers_count,
        "recent_activities": recent_activities,
        "expiring_soon": expiring_soon,
    }
    return render(request, "company/dashboard.html", context)

# ---------------------------
# Company Posts List
# ---------------------------

class CompanyPostListView(RequireCompanyProfileMixin, TemplateView):
    template_name = "company/all_jobs.html"
    paginate_by = 10  # Number of posts per page

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        company = self.request.user.company_profile

        # 1) Base querysets
        internships_qs = company.internships.all()
        jobs_qs = company.job_posts.all()

        # 2) Type filter
        t = self.request.GET.get("type_filter", "")
        if t == "internship":
            jobs_qs = jobs_qs.none()
        elif t == "job":
            internships_qs = internships_qs.none()

        # 3) Search filter
        q = self.request.GET.get("search", "").strip()
        if q:
            internships_qs = internships_qs.filter(title__icontains=q)
            jobs_qs = jobs_qs.filter(title__icontains=q)

        # 4) Convert to lists & tag each
        internships = list(internships_qs)
        for inst in internships:
            inst.post_type = "internship"

        jobs = list(jobs_qs)
        for job in jobs:
            job.post_type = "job"

        # 5) Merge and sort
        posts = internships + jobs
        sort = self.request.GET.get("sort", "deadline")
        if sort == "newest":
            posts.sort(key=lambda p: p.created_at, reverse=True)
        elif sort == "oldest":
            posts.sort(key=lambda p: p.created_at)
        else:  # deadline
            posts.sort(key=lambda p: p.application_deadline)

        # 6) Pagination
        paginator = Paginator(posts, self.paginate_by)
        page_number = self.request.GET.get('page')

        try:
            page_obj = paginator.page(page_number)
        except PageNotAnInteger:
            # If page is not an integer, deliver first page
            page_obj = paginator.page(1)
        except EmptyPage:
            # If page is out of range, deliver last page
            page_obj = paginator.page(paginator.num_pages)

        ctx["posts"] = page_obj.object_list
        ctx["page_obj"] = page_obj
        ctx["paginator"] = paginator
        ctx["is_paginated"] = page_obj.has_other_pages()

        return ctx


# ---------------------------
# Internship: Update / Delete / Detail
# ---------------------------

class InternshipPostUpdateView(RequireCompanyProfileMixin, SuccessMessageMixin, UpdateView):
    model = InternshipPost
    form_class = InternshipPostForm
    template_name = 'company/internship_edit.html'
    success_url = reverse_lazy('company:company_all_jobs')
    success_message = "Internship updated successfully."

    def get_queryset(self):
        return self.request.user.company_profile.internships.all()


class InternshipPostDeleteView(RequireCompanyProfileMixin, DeleteView):
    model = InternshipPost
    success_url = reverse_lazy('company:company_all_jobs')

    def get_queryset(self):
        return self.request.user.company_profile.internships.all()

    # Ensure message for both POST and DELETE
    def post(self, request, *args, **kwargs):
        messages.success(request, "Internship deleted successfully.")
        return super().delete(request, *args, **kwargs)

    def delete(self, request, *args, **kwargs):
        messages.success(request, "Internship deleted successfully.")
        return super().delete(request, *args, **kwargs)


class InternshipPostDetailView(RequireCompanyProfileMixin, DetailView):
    model = InternshipPost
    template_name = 'company/internship_detail.html'
    context_object_name = 'post'

    def get_queryset(self):
        return self.request.user.company_profile.internships.all()


# ---------------------------
# Job: Update / Delete / Detail
# ---------------------------

class JobPostUpdateView(RequireCompanyProfileMixin, SuccessMessageMixin, UpdateView):
    model = JobPost
    form_class = JobPostForm
    template_name = 'company/job_edit.html'
    success_url = reverse_lazy('company:company_all_jobs')
    success_message = "Job updated successfully."

    def get_queryset(self):
        # only allow editing your own posts
        return self.request.user.company_profile.job_posts.all()


class JobPostDeleteView(RequireCompanyProfileMixin, DeleteView):
    model = JobPost
    template_name = 'company/job_confirm_delete.html'
    success_url = reverse_lazy('company:company_all_jobs')

    def get_queryset(self):
        # only allow deleting your own posts
        return self.request.user.company_profile.job_posts.all()

    # Ensure message for both POST and DELETE
    def post(self, request, *args, **kwargs):
        messages.success(request, "Job deleted successfully.")
        return super().delete(request, *args, **kwargs)

    def delete(self, request, *args, **kwargs):
        messages.success(request, "Job deleted successfully.")
        return super().delete(request, *args, **kwargs)


class JobPostDetailView(RequireCompanyProfileMixin, DetailView):
    model = JobPost
    template_name = 'company/job_detail.html'
    context_object_name = 'post'

    def get_queryset(self):
        return self.request.user.company_profile.job_posts.all()


# ---------------------------
# Misc Company pages
# ---------------------------

@login_required
def post_choice_view(request):
    return render(request, 'company/post_choice.html')


@login_required
def company_profile(request):
    # try to fetch an existing profile; if none, just prepare an unsaved instance
    try:
        profile = request.user.company_profile
    except CompanyProfile.DoesNotExist:
        profile = CompanyProfile(user=request.user)

    if request.method == 'POST':
        form = CompanyProfileForm(request.POST, request.FILES, instance=profile)
        if form.is_valid():
            # form.save(commit=False) so we can ensure user is set
            profile = form.save(commit=False)
            profile.user = request.user
            profile.save()
            messages.success(request, "Your company profile was updated.")
            return redirect('company:profile')
    else:
        form = CompanyProfileForm(instance=profile)

    return render(request, 'company/company_profile.html', {
        'form': form,
        'profile': profile
    })


# ---------------------------
# Internship Wizard
# ---------------------------

FORMS = [
    ('basic', BasicDetailsForm),
    ('skills', SkillsRequirementsForm),
    ('review', ReviewForm),
]

INTERNSHIP_TEMPLATES = {
    'basic': 'company/internship_wizard_basic.html',
    'skills': 'company/internship_wizard_skills.html',
    'review': 'company/internship_wizard_review.html',
}

class InternshipWizard(SessionWizardView):
    form_list = FORMS
    url_name = 'company:internship_step'
    done_step_name = 'review'
    template_name = None

    def get_template_names(self):
        return [INTERNSHIP_TEMPLATES[self.steps.current]]

    def get_context_data(self, form, **kwargs):
        """
        Inject the cleaned_data for steps 'basic' & 'skills'
        so templates can just use {{ basic_data }} & {{ skills_data }}.
        """
        context = super().get_context_data(form=form, **kwargs)
        context['basic_data'] = self.get_cleaned_data_for_step('basic') or {}
        context['skills_data'] = self.get_cleaned_data_for_step('skills') or {}
        return context

    def done(self, form_list, **kwargs):
        data = self.get_all_cleaned_data()
        post = InternshipPost.objects.create(
            company=self.request.user.company_profile,
            title=data['title'],
            city=data['city'],
            location=data['location'],
            sector=data['sector'],
            application_deadline=data['application_deadline'],
            type=data['type'],
            level=data['level'],
            openings=data['openings'],
            comp_min=data['comp_min'],
            comp_max=data['comp_max'],
            comp_frequency=data['comp_frequency'],
            responsibilities=data['responsibilities'],
            qualifications=data['qualifications'],
            benefits=data['benefits'],
        )
        post.skills.set(data.get('skills', []))
        messages.success(self.request, "Internship posted successfully!")
        return redirect('company:company_all_jobs')


# ---------------------------
# Job Wizard (charges credits)
# ---------------------------

FORMS = [
    ('basic', JobBasicDetailsForm),
    ('details', JobSkillsRequirementsForm),
    ('review', JobReviewForm),
]

TEMPLATES = {
    'basic': 'company/job_wizard_basic.html',
    'details': 'company/job_wizard_details.html',
    'review': 'company/job_wizard_review.html',
}

@method_decorator(login_required, name='dispatch')
class JobWizard(RequireCompanyProfileMixin, SessionWizardView):
    form_list = FORMS
    url_name = 'company:job_step'
    done_step_name = 'review'
    template_name = None

    def get_template_names(self):
        return [TEMPLATES[self.steps.current]]

    def get_context_data(self, form, **kwargs):
        ctx = super().get_context_data(form=form, **kwargs)
        ctx['basic_data'] = self.get_cleaned_data_for_step('basic') or {}
        ctx['details_data'] = self.get_cleaned_data_for_step('details') or {}
        return ctx

    def done(self, form_list, **kwargs):
        # 1) collect wizard data
        data = {}
        for f in form_list:
            data.update(f.cleaned_data)

        company = self.request.user.company_profile
        cost = getattr(settings, "CREDITS_JOB_POST", 10)

        try:
            with transaction.atomic():
                # 2) charge credits first (atomic; uses wallet/ledger/batches)
                #    NOTE: raises ValueError("INSUFFICIENT_CREDITS:...") if not enough
                spend_credits(
                    company,
                    amount=cost,
                    reason="JOB_POST_CREATE",
                    meta={"flow": "wizard"}
                )

                # 3) create the job (posted immediately)
                job = JobPost.objects.create(
                    company=company,
                    title=data['title'],
                    province=data['province'],
                    city=data['city'],
                    location_type=data['location_type'],
                    sector=data['sector'],
                    application_deadline=data['application_deadline'],
                    job_type=data['job_type'],
                    job_level=data['job_level'],
                    experience_required=data['experience_required'],
                    experience_unit=data['experience_unit'],
                    openings=data['openings'],
                    salary_min=data['salary_min'],
                    salary_max=data['salary_max'],
                    salary_period=data['salary_period'],
                    responsibilities=data['responsibilities'],
                    qualifications=data['qualifications'],
                    benefits=data['benefits'],
                )
                job.skills.set(data.get('skills', []))

            # 4) success banner with fresh balance from wallet
            remaining = get_spendable_balance(company)
            messages.success(
                self.request,
                f"Job posted successfully. {cost} credits used. Remaining balance: {remaining}."
            )
            return redirect(reverse('company:company_all_jobs'))

        except ValueError as e:
            # Insufficient credits: spend_credits raises ValueError starting with "INSUFFICIENT_CREDITS"
            if str(e).startswith("INSUFFICIENT_CREDITS"):
                available = get_spendable_balance(company)
                messages.error(
                    self.request,
                    f"Not enough credits to post a job. You need {cost} credits, you have {available}."
                )
                # nudge to buy credits
                return redirect(reverse('membership:select'))

            # Any other issue
            messages.error(self.request, "Could not post the job right now. Please try again.")
            return redirect(reverse('company:company_all_jobs'))


# ---------------------------
# Settings / Account
# ---------------------------

@login_required
def company_settings(request):
    pw_form = CustomPasswordChangeForm(request.user, data=request.POST or None)
    notif_form = NotificationSettingsForm(
        request.POST or None,
        instance=getattr(request.user, "company_profile", None)
    )

    if request.method == 'POST':
        if 'password_submit' in request.POST and pw_form.is_valid():
            user = pw_form.save()
            update_session_auth_hash(request, user)
            messages.success(request, "Your password has been updated.")
            return redirect('company:company_settings')

        if 'notify_submit' in request.POST and notif_form and notif_form.is_valid():
            notif_form.save()
            messages.success(request, "Notification settings updated.")
            return redirect('company:company_settings')

    return render(request, 'company/settings.html', {
        'pw_form': pw_form,
        'notif_form': notif_form,
    })


@require_POST
@login_required
def deactivate_account(request):
    user = request.user
    user.is_active = False
    user.save()
    logout(request)
    messages.success(request, "Your account has been deactivated.")
    return redirect('index')


# ---------------------------
# Applicants (lists / ajax updates / detail partial)
# ---------------------------

def _require_company_profile(user):
    return hasattr(user, "company_profile") and user.company_profile is not None


@login_required(login_url="accounts:login")
def applicants_list(request, pk=None, status=None):
    """
    Company-wide applicants list, with optional:
      - status filter via URL kwarg (e.g., 'applied', 'shortlisted')
      - per-posting list via pk + path (jobs/<pk>/applicants or internships/<pk>/applicants)
    Query params:
      - type = all|job|intern
      - q = search (candidate name/title)
      - sort = newest|oldest
    """
    if not _require_company_profile(request.user):
        return HttpResponseForbidden("Company account required.")

    company = request.user.company_profile

    qs = (Application.objects
          .select_related("candidate__user", "company", "job_post", "internship_post")
          .prefetch_related("candidate__projects", "candidate__experiences", "candidate__educations")
          .filter(company=company))

    # Per-posting filters based on the path
    if request.resolver_match.url_name == "job_applicants" and pk:
        qs = qs.filter(job_post_id=pk)
        posting = get_object_or_404(JobPost, pk=pk, company=company)
        posting_title = posting.title
        posting_type = "job"
    elif request.resolver_match.url_name == "intern_applicants" and pk:
        qs = qs.filter(internship_post_id=pk)
        posting = get_object_or_404(InternshipPost, pk=pk, company=company)
        posting_title = posting.title
        posting_type = "intern"
    else:
        posting = None
        posting_title = None
        posting_type = None

    # Sidebar pages (status via url kwarg)
    if status:
        qs = qs.filter(status=status)

    # Querystring filters
    typ = request.GET.get("type", "all")      # all|job|intern
    q = request.GET.get("q", "").strip()
    sort = request.GET.get("sort", "newest")  # newest|oldest|best_match

    if typ == "job":
        qs = qs.filter(job_post__isnull=False)
    elif typ == "intern":
        qs = qs.filter(internship_post__isnull=False)

    if q:
        qs = qs.filter(
            Q(candidate__first_name__icontains=q) |
            Q(candidate__last_name__icontains=q) |
            Q(candidate__user__username__icontains=q) |
            Q(job_post__title__icontains=q) |
            Q(internship_post__title__icontains=q)
        )

    # Counts for header badges
    counts = dict(qs.values("status").annotate(c=Count("id")).values_list("status", "c"))
    total_all = qs.count()
    total_job = qs.filter(job_post__isnull=False).count()
    total_int = qs.filter(internship_post__isnull=False).count()

    # Compute applicant candidate fit scores
    from recommendations.simple_hybrid import compute_candidate_job_fit, recommend_candidates_for_job
    app_list = list(qs)
    for a in app_list:
        target_obj = a.job_post if a.is_job else a.internship_post
        if target_obj and a.candidate:
            try:
                fit = compute_candidate_job_fit(a.candidate, target_obj)
                a.match_score = int(round(fit.score * 100))
                a.matched_skills = fit.matched_skills
                a.missing_skills = fit.missing_skills
                a.match_why = fit.why
            except Exception:
                a.match_score = 0
                a.matched_skills = []
                a.missing_skills = []
                a.match_why = ""
        else:
            a.match_score = 0
            a.matched_skills = []
            a.missing_skills = []
            a.match_why = ""

    # Sort applications
    if sort in ["best_match", "match"]:
        app_list.sort(key=lambda x: (x.match_score, x.applied_at), reverse=True)
    elif sort == "oldest":
        app_list.sort(key=lambda x: x.applied_at)
    else:  # newest
        app_list.sort(key=lambda x: x.applied_at, reverse=True)

    page_obj = Paginator(app_list, 12).get_page(request.GET.get("page"))

    # Suggested candidates (talent sourcing for specific posting)
    suggested_candidates = []
    if posting:
        try:
            already_applied_cand_ids = {a.candidate_id for a in app_list}
            raw_cand_recs = recommend_candidates_for_job(posting, limit=12)
            for r in raw_cand_recs:
                if r.obj_id not in already_applied_cand_ids:
                    cand_prof = Profile.objects.filter(id=r.obj_id).select_related("user").first()
                    if cand_prof:
                        suggested_candidates.append({
                            "profile": cand_prof,
                            "score": int(round(r.score * 100)),
                            "why": r.why,
                            "matched_skills": r.matched_skills,
                            "missing_skills": r.missing_skills,
                        })
                        if len(suggested_candidates) >= 4:
                            break
        except Exception:
            pass

    # Status choices for dropdown
    statuses = Application.STATUS_CHOICES

    return render(request, "company/applicants_list.html", {
        "page_obj": page_obj,
        "apps": page_obj.object_list,
        "statuses": statuses,

        "counts": counts,
        "total_all": total_all,
        "total_job": total_job,
        "total_int": total_int,

        "typ": typ, "q": q, "sort": sort,
        "url_status": status,                # for tab highlight
        "posting": posting,
        "posting_title": posting_title,
        "posting_type": posting_type,
        "suggested_candidates": suggested_candidates,
    })


@login_required(login_url="accounts:login")
def applicant_update_status(request, pk):
    """
    AJAX: update an Application.status belonging to this company.
    POST: {status: 'under_review'|'shortlisted'|'interview'|'offered'|'rejected'|'withdrawn'|'applied'}
    """
    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "Invalid method."}, status=405)

    if not _require_company_profile(request.user):
        return JsonResponse({"ok": False, "error": "Company account required."}, status=403)

    company = request.user.company_profile
    app = get_object_or_404(Application.objects.select_related("company"), pk=pk, company=company)

    new_status = request.POST.get("status")
    valid_keys = {k for k, _ in Application.STATUS_CHOICES}
    if new_status not in valid_keys:
        return JsonResponse({"ok": False, "error": "Invalid status."}, status=400)

    app.status = new_status
    app.save(update_fields=["status", "updated_at"])

    # Fire notification to candidate
    try:
        candidate_user = app.candidate.user
        display_status = dict(Application.STATUS_CHOICES).get(new_status, new_status)
        notify_user(
            recipient=candidate_user,
            title="Application Status Updated",
            message=f"Your application for {app.target_title} at {company.company_name} was updated to '{display_status}'.",
            action_url=reverse("applications:my_applications"),
            sender=request.user,
            notification_type="application_status"
        )
    except Exception:
        pass

    # Return the new badge HTML so the row can update without reload
    label = dict(Application.STATUS_CHOICES)[new_status]
    badge_html = (
        f'<span class="badge '
        f'{"bg-secondary" if new_status=="applied" else ""}'
        f'{" bg-info text-dark" if new_status=="under_review" else ""}'
        f'{" bg-success" if new_status=="shortlisted" else ""}'
        f'{" bg-primary" if new_status in ["interview","offered"] else ""}'
        f'{" bg-danger" if new_status=="rejected" else ""}'
        f'{" bg-dark" if new_status=="withdrawn" else ""}'
        f'{" bg-light text-dark border" if new_status not in ["applied","under_review","shortlisted","interview","offered","rejected","withdrawn"] else ""}">'
        f'{label}</span>'
    )

    return JsonResponse({"ok": True, "badge": badge_html, "status": new_status})


@login_required(login_url="accounts:login")
def applicant_detail_partial(request, pk: int):
    """
    Returns the HTML partial for the right-side applicant drawer (offcanvas).
    Includes: candidate snapshot, fit summary, resume preview, cover letter, mini timeline.
    """
    if not hasattr(request.user, "company_profile"):
        return JsonResponse({"ok": False, "error": "Company account required."}, status=403)

    company = request.user.company_profile

    app = get_object_or_404(
        Application.objects.select_related(
            "candidate__user", "company", "job_post", "internship_post"
        ),
        pk=pk, company=company
    )
    profile: Profile = app.candidate

    # Posting & required skills
    posting = app.job_post if app.job_post_id else app.internship_post
    posting_type = "job" if app.job_post_id else "internship"
    required_skills = []
    if posting:
        try:
            required_skills = list(posting.skills.order_by("name").values_list("name", flat=True))
        except Exception:
            required_skills = []

    # Candidate skills (Profile.skills_list already tokenizes Tagify, CSV etc.)
    cand_skills = profile.skills_list

    # Compute overlap/missing (case-insensitive compare, display original case)
    req_lower = {s.lower(): s for s in required_skills}
    cand_lower = {s.lower(): s for s in cand_skills}
    overlap_keys = set(req_lower.keys()) & set(cand_lower.keys())
    overlap_skills = [req_lower[k] for k in sorted(overlap_keys)]
    missing_skills = [req_lower[k] for k in sorted(set(req_lower.keys()) - set(cand_lower.keys()))]

    # Status choices for drawer dropdown
    statuses = Application.STATUS_CHOICES
    interviews = app.interviews.all().order_by("-scheduled_at")
    latest_interview = interviews.first()

    html = render_to_string("company/_applicant_detail.html", {
        "app": app,
        "profile": profile,
        "posting": posting,
        "posting_type": posting_type,
        "required_skills": required_skills,
        "cand_skills": cand_skills,
        "overlap_skills": overlap_skills,
        "missing_skills": missing_skills,
        "statuses": statuses,
        "interviews": interviews,
        "latest_interview": latest_interview,
    }, request=request)

    return JsonResponse({"ok": True, "html": html, "title": f"{profile.first_name} {profile.last_name}".strip() or profile.user.username})

@login_required(login_url="accounts:login")
def candidate_quickview(request, pk: int):
    """
    AJAX Endpoint: Renders the candidate snapshot partial for the offcanvas drawer.
    Allows recruiters to inspect a candidate's background before they have applied.

    Args:
        request: Authenticated HttpRequest belonging to a company user.
        pk (int): Primary key of the candidate's Profile model.

    Returns:
        JsonResponse:
            - ok (bool): Success status.
            - html (str): Rendered HTML string of _candidate_quickview.html.
            - title (str): Candidate's full display name.
    """
    if getattr(request.user, "role", None) != getattr(request.user, "ROLE_COMPANY", "company") or not hasattr(request.user, "company_profile"):
        return JsonResponse({"ok": False, "error": "Company account required."}, status=403)

    cand_profile = get_object_or_404(
        Profile.objects.select_related("user").prefetch_related("educations", "experiences", "projects", "social_links"),
        pk=pk
    )

    company = request.user.company_profile
    today = timezone.localdate()
    active_jobs = list(JobPost.objects.filter(company=company, is_active=True, application_deadline__gte=today))
    active_interns = list(InternshipPost.objects.filter(company=company, is_active=True, application_deadline__gte=today))

    html = render_to_string("company/_candidate_quickview.html", {
        "candidate": cand_profile,
        "active_jobs": active_jobs,
        "active_interns": active_interns,
    }, request=request)

    cand_name = f"{cand_profile.first_name} {cand_profile.last_name}".strip() or cand_profile.user.username
    return JsonResponse({"ok": True, "html": html, "title": cand_name})


@login_required(login_url="accounts:login")
@require_POST
def candidate_invite(request):
    """
    AJAX Endpoint: Dispatches an opportunity invitation to an AI-matched candidate.
    Executes a dual-channel notification strategy:
      1. In-App Notification: Dispatched via communications.services.notify_user
         with direct link to the public posting detail page.
      2. Direct Conversation Message: Creates or reuses a Conversation thread between
         the candidate and company, appending a polite invitation message and custom note.

    POST Parameters:
        candidate_id (int): ID of candidate Profile.
        post_id (int): ID of active JobPost or InternshipPost.
        post_type (str): 'job' or 'intern'.
        note (str, optional): Custom message from recruiter.

    Returns:
        JsonResponse: {ok: bool, message: str, candidate_id: int}
    """
    if getattr(request.user, "role", None) != getattr(request.user, "ROLE_COMPANY", "company") or not hasattr(request.user, "company_profile"):
        return JsonResponse({"ok": False, "error": "Company account required."}, status=403)

    company = request.user.company_profile
    cand_id = request.POST.get("candidate_id")
    post_id = request.POST.get("post_id")
    post_type = request.POST.get("post_type", "job").lower()
    custom_note = request.POST.get("note", "").strip()

    if not cand_id or not post_id:
        return JsonResponse({"ok": False, "error": "Candidate and posting are required."}, status=400)

    cand_profile = get_object_or_404(Profile.objects.select_related("user"), pk=cand_id)

    if post_type in ["job", "jobpost"]:
        posting = get_object_or_404(JobPost, pk=post_id, company=company)
        target_url = reverse("website:job_detail_by_pk", kwargs={"pk": posting.pk})
    else:
        posting = get_object_or_404(InternshipPost, pk=post_id, company=company)
        target_url = reverse("website:internship_detail", kwargs={"pk": posting.pk})

    # 1. Send in-app notification
    notification_msg = f"{company.company_name} reviewed your profile and invited you to apply for their opening: '{posting.title}'."
    if custom_note:
        notification_msg += f" Note: {custom_note}"

    try:
        notify_user(
            recipient=cand_profile.user,
            title=f"Application Invitation: {posting.title}",
            message=notification_msg,
            action_url=target_url,
            sender=request.user,
            notification_type="general"
        )
    except Exception:
        pass

    # 2. Start a direct conversation in communications
    try:
        convo, _ = get_or_create_conversation(
            candidate=cand_profile,
            company=company,
            subject=f"Invitation to Apply: {posting.title}"
        )
        invite_chat_text = (
            f"Hello {cand_profile.first_name},\n\n"
            f"We noticed your profile and background on SkillBridge and believe you would be an excellent candidate for our open position: '{posting.title}'.\n\n"
        )
        if custom_note:
            invite_chat_text += f"Hiring team note: \"{custom_note}\"\n\n"
        invite_chat_text += f"Please review the role details and apply here: {request.build_absolute_uri(target_url)}"

        send_conversation_message(convo, request.user, invite_chat_text)
    except Exception:
        pass

    return JsonResponse({
        "ok": True,
        "message": f"Invitation successfully sent to {cand_profile.first_name} {cand_profile.last_name}!",
        "candidate_id": cand_profile.id,
    })



from website.models import Event, EventRegistration
from company.forms import EventForm

@login_required
def company_events_list(request):
    """
    List events organized by the current company.
    """
    if getattr(request.user, "role", None) != 'company':
        return redirect('accounts:login')
    if not hasattr(request.user, "company_profile"):
        messages.info(request, "Please complete your company profile first.")
        return redirect('company:profile')

    company = request.user.company_profile
    events = Event.objects.filter(organizer=company).order_by('-start_date')
    
    return render(request, 'company/events_list.html', {
        'events': events,
        'wallet_balance': getattr(company, 'credits_balance', 0),
    })

@login_required
def company_event_create(request):
    """
    Create a new event organized by the company.
    """
    if getattr(request.user, "role", None) != 'company':
        return redirect('accounts:login')
    if not hasattr(request.user, "company_profile"):
        messages.info(request, "Please complete your company profile first.")
        return redirect('company:profile')

    company = request.user.company_profile

    if request.method == 'POST':
        form = EventForm(request.POST, request.FILES)
        if form.is_valid():
            event = form.save(commit=False)
            event.organizer = company
            event.save()
            messages.success(request, f"Event '{event.title}' created successfully!")
            return redirect('company:events_list')
        else:
            messages.error(request, "Please fix the errors below.")
    else:
        form = EventForm()

    return render(request, 'company/event_form.html', {
        'form': form,
        'action_name': 'Create',
        'wallet_balance': getattr(company, 'credits_balance', 0),
    })

@login_required
def company_event_edit(request, pk: int):
    """
    Edit an existing event.
    """
    if getattr(request.user, "role", None) != 'company':
        return redirect('accounts:login')
    if not hasattr(request.user, "company_profile"):
        return redirect('company:profile')

    company = request.user.company_profile
    event = get_object_or_404(Event, pk=pk, organizer=company)

    if request.method == 'POST':
        form = EventForm(request.POST, request.FILES, instance=event)
        if form.is_valid():
            form.save()
            messages.success(request, f"Event '{event.title}' updated successfully!")
            return redirect('company:events_list')
        else:
            messages.error(request, "Please fix the errors below.")
    else:
        form = EventForm(instance=event)
        # Form field formatting helper
        if event.start_date:
            form.fields['start_date'].initial = event.start_date.strftime('%Y-%m-%dT%H:%M')
        if event.end_date:
            form.fields['end_date'].initial = event.end_date.strftime('%Y-%m-%dT%H:%M')

    return render(request, 'company/event_form.html', {
        'form': form,
        'action_name': 'Edit',
        'event': event,
        'wallet_balance': getattr(company, 'credits_balance', 0),
    })

@login_required
def company_event_delete(request, pk: int):
    """
    Delete an event.
    """
    if getattr(request.user, "role", None) != 'company':
        return redirect('accounts:login')
    if not hasattr(request.user, "company_profile"):
        return redirect('company:profile')

    company = request.user.company_profile
    event = get_object_or_404(Event, pk=pk, organizer=company)
    
    if request.method == 'POST':
        event.delete()
        messages.success(request, f"Event '{event.title}' deleted successfully.")
        
    return redirect('company:events_list')


@login_required
def company_support(request):
    """
    Static/Mock support information guide page for companies
    """
    if getattr(request.user, "role", None) != 'company':
        return redirect('accounts:login')
    if not hasattr(request.user, "company_profile"):
        return redirect('company:profile')
    return render(request, "company/support.html")


@ratelimit_endpoint(
    rate_key="support_contact",
    default_rate="5/m",
    key="user_or_ip",
    methods=["POST"],
    error_msg="You are submitting feedback too quickly. Please wait a moment."
)
@login_required
def company_feedback(request):
    """
    Logic-backed platform feedback form handler for companies
    """
    if getattr(request.user, "role", None) != 'company':
        return redirect('accounts:login')
    if not hasattr(request.user, "company_profile"):
        return redirect('company:profile')

    if request.method == "POST":
        rating = request.POST.get("rating")
        liked_features_list = request.POST.getlist("liked_features")
        comments = request.POST.get("comments", "").strip()

        if not rating:
            messages.error(request, "Please select a star rating.")
            return render(request, "company/feedback.html")

        # Save to database
        Feedback.objects.create(
            user=request.user,
            rating=int(rating),
            liked_features=", ".join(liked_features_list),
            comments=comments
        )
        messages.success(request, "Thank you for your feedback! It has been submitted successfully.")
        return redirect("company:feedback")

    return render(request, "company/feedback.html")


@login_required(login_url="accounts:login")
def company_inbox(request):
    """
    Recruiter messaging inbox to communicate directly with applicants.
    """
    if not _require_company_profile(request.user):
        messages.error(request, "Company account required.")
        return redirect("accounts:login")

    company = request.user.company_profile
    conversations = (
        Conversation.objects.filter(company=company)
        .select_related("candidate__user", "application")
        .prefetch_related("messages")
    )

    search_query = request.GET.get("q", "").strip()
    if search_query:
        conversations = conversations.filter(
            Q(candidate__first_name__icontains=search_query) |
            Q(candidate__last_name__icontains=search_query) |
            Q(subject__icontains=search_query)
        )

    active_chat_id = request.GET.get("chat_id")
    active_chat = None
    if active_chat_id:
        active_chat = conversations.filter(id=active_chat_id).first()
    if not active_chat:
        active_chat = conversations.first()

    # Mark unread messages in active thread as read
    if active_chat:
        active_chat.messages.filter(is_read=False).exclude(sender=request.user).update(is_read=True)

    chat_list = []
    for c in conversations:
        latest = c.latest_message
        unread_count = c.unread_count_for_user(request.user)
        chat_list.append({
            "id": c.id,
            "candidate": c.candidate,
            "subject": c.subject,
            "last_message": latest.text if latest else "No messages yet",
            "timestamp": latest.created_at if latest else c.created_at,
            "unread": unread_count > 0,
            "unread_count": unread_count,
            "application": c.application,
        })

    return render(request, "company/inbox.html", {
        "chats": chat_list,
        "active_chat": active_chat,
        "search_query": search_query,
    })



import csv

@login_required(login_url="accounts:login")
def export_applicants_csv(request):
    """
    Exports all candidate applications received by this company to a CSV file.
    Includes candidate contact information, application status, target position,
    timestamps, and tokenized skillsets for external reporting and applicant tracking.

    Returns:
        HttpResponse: text/csv attachment with formatted filename.
    """
    if getattr(request.user, "role", None) != getattr(request.user, "ROLE_COMPANY", "company") or not hasattr(request.user, "company_profile"):
        return HttpResponseForbidden("Company account required.")

    company = request.user.company_profile
    apps = (
        Application.objects
        .select_related("candidate__user", "job_post", "internship_post")
        .filter(company=company)
        .order_by("-applied_at")
    )

    filename = f"skillbridge-applicants-{company.slug or 'export'}-{timezone.localdate()}.csv"
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'

    writer = csv.writer(response)
    writer.writerow([
        "Candidate Name",
        "Email",
        "Phone",
        "Designation",
        "Location",
        "Target Position",
        "Opportunity Type",
        "Application Status",
        "Applied Date",
        "Skills",
    ])

    for a in apps:
        cand = a.candidate
        cand_name = f"{cand.first_name} {cand.last_name}".strip() or getattr(cand.user, "username", "Candidate")
        post_title = a.target_title
        post_type = "Job" if a.job_post_id else "Internship"
        skills_str = ", ".join(cand.skills_list) if cand else ""
        applied_str = a.applied_at.strftime("%Y-%m-%d %H:%M") if a.applied_at else ""

        writer.writerow([
            cand_name,
            cand.email or (cand.user.email if cand.user else ""),
            cand.phone_number or "",
            cand.designation or "",
            f"{cand.city or ''}, {cand.get_province_display() or ''}".strip(", "),
            post_title,
            post_type,
            a.get_status_display(),
            applied_str,
            skills_str,
        ])

    return response
