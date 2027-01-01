"""Per-request interface language, with the REST API kept in English.

Django's stock :class:`~django.middleware.locale.LocaleMiddleware`
picks the language from the ``django_language`` cookie (written by
``django.views.i18n.set_language``, which the Settings page's language
picker posts to), then the browser's ``Accept-Language`` header, then
``settings.LANGUAGE_CODE``. That is what the web interface wants.

The REST API is a different contract. Its consumers are scripts,
integrations and other Anthias screens, and v1 through v2 promise a
stable wire shape, error text included. Left to the stock middleware,
a browser holding an Esperanto cookie (or an ``Accept-Language: eo``
client) would get Django and DRF validation messages back in
Esperanto. So requests under ``/api/`` always run in
``LANGUAGE_CODE``, whatever the client asks for.
"""

from typing import Any

from django.conf import settings
from django.http import HttpRequest
from django.middleware.locale import LocaleMiddleware
from django.utils import translation

API_PREFIX = '/api/'


class AnthiasLocaleMiddleware(LocaleMiddleware):
    def process_request(self, request: HttpRequest) -> None:
        if request.path.startswith(API_PREFIX):
            translation.activate(settings.LANGUAGE_CODE)
            request.LANGUAGE_CODE = settings.LANGUAGE_CODE
            return
        super().process_request(request)

    def process_response(self, request: HttpRequest, response: Any) -> Any:
        if request.path.startswith(API_PREFIX):
            return response
        return super().process_response(request, response)
