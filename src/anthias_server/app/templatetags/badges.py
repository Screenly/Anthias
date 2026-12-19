"""Template helpers for the design-system badge (/_design/#status).

Ships in the image and is used by production templates; only the demo
page itself (app/design_system.py, design_system.html) is dev-only.

``badge_tone`` maps a state value to the ``.app-badge`` tone modifier,
so templates name the state and the design system picks the colour:

    {% load badges %}
    <span class="app-badge {{ node.status|badge_tone:'screen' }}">
"""

from django import template

register = template.Library()

_SUCCESS = 'app-badge--success'
_WARNING = 'app-badge--warning'
_DANGER = 'app-badge--danger'

#: State → tone, per kind of state. Anything unlisted is neutral.
BADGE_TONES: dict[str, dict[str, str]] = {
    'health': {'ok': _SUCCESS, 'warn': _WARNING, 'fail': _DANGER},
    'screen': {
        'online': _SUCCESS,
        'offline': _DANGER,
        'wrong_cert': _DANGER,
        'unauthorized': _WARNING,
        'unreachable': _WARNING,
    },
    'publish': {
        'ok': _SUCCESS,
        'failed': _DANGER,
        'queued': _WARNING,
        'running': _WARNING,
    },
    'outcome': {'ok': _SUCCESS, 'failed': _DANGER, 'partial': _WARNING},
}


@register.filter
def badge_tone(value: object, kind: str) -> str:
    """The ``.app-badge`` tone class for ``value``, or '' for neutral."""
    return BADGE_TONES.get(kind, {}).get(str(value), '')
