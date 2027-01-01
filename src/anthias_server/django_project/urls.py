"""anthias_server.django_project URL Configuration

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

from typing import Any

from django.contrib import admin
from django.http import HttpRequest, HttpResponse
from django.urls import include, path, re_path
from django.views.i18n import JavaScriptCatalog
from drf_spectacular.views import SpectacularAPIView, SpectacularRedocView

from anthias_server.app import views_files
from anthias_server.lib.auth import authorized


class APIDocView(SpectacularRedocView):
    @authorized
    def get(
        self,
        request: HttpRequest,
        *args: Any,
        **kwargs: Any,
    ) -> HttpResponse:
        return super().get(request, *args, **kwargs)


urlpatterns = [
    path('admin', admin.site.urls),
    path('api/', include('anthias_server.api.urls')),
    path('api/schema/', SpectacularAPIView.as_view(), name='schema'),
    path('api/docs/', APIDocView.as_view(url_name='schema'), name='redoc'),
    re_path(
        r'^anthias_assets/(?P<filename>.+)$',
        views_files.anthias_assets,
        name='anthias_assets',
    ),
    re_path(
        r'^static_with_mime/(?P<filename>.+)$',
        views_files.static_with_mime,
        name='static_with_mime',
    ),
    path('screens/', include('anthias_server.controller.urls')),
    # `set_language` (POST /i18n/setlang/), which the Settings page's
    # language picker submits to, and the `djangojs` catalog the
    # TypeScript bundles read their strings from.
    path('i18n/', include('django.conf.urls.i18n')),
    path(
        'jsi18n/',
        JavaScriptCatalog.as_view(),
        name='javascript-catalog',
    ),
    path('', include('anthias_server.app.urls')),
]

# Django's stock 500 view reads 500.html off disk and only tolerates
# the template being absent, so a device that is out of file
# descriptors (or whose card has gone unreadable) raises a second,
# uncaught OSError while rendering the page for the first one and the
# operator gets no response at all. See lib/error_pages.
handler500 = 'anthias_server.lib.error_pages.server_error'

# @TODO: Write custom 403 and 404 pages.
