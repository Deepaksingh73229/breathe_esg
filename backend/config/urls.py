"""
Root URL configuration for Breathe ESG.

All API endpoints are versioned under /api/v1/ for future compatibility.
This follows REST API best practices and allows iterative evolution.
"""
from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static

urlpatterns = [
    # Django Admin - useful for quick inspection during development
    path("admin/", admin.site.urls),

    # API v1 routes - all business logic exposed here
    path("api/v1/", include([
        path("organizations/", include("apps.organizations.urls")),
        path("facilities/", include("apps.facilities.urls")),
        path("factors/", include("apps.factors.urls")),
        path("ingestion/", include("apps.ingestion.urls")),
        path("activities/", include("apps.activities.urls")),
        path("audit/", include("apps.audit.urls")),
        path("dashboard/", include("apps.dashboard.urls")),
    ])),
]

# Serve media files during development (raw uploads)
if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
