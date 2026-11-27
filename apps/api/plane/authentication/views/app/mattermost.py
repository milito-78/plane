# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from secrets import token_urlsafe
from urllib.parse import urlencode, urlsplit

from django.conf import settings
from django.db import transaction
from django.http import HttpRequest, HttpResponse, HttpResponseNotFound, HttpResponseRedirect
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views import View

from plane.authentication.adapter.error import AUTHENTICATION_ERROR_CODES
from plane.authentication.provider.oauth.mattermost import (
    MattermostAccountError,
    MattermostProviderError,
    MattermostSignupDisabledError,
    MattermostUnverifiedEmailError,
    authorization_url,
    get_identity,
    get_mattermost_config,
    https_origin,
    resolve_user,
)
from plane.authentication.utils.login import user_login
from plane.authentication.utils.redirection_path import get_redirection_path
from plane.db.models.session import Session, SessionStore
from plane.license.models import Instance
from plane.utils.path_validator import validate_next_path

SESSION_KEY = "mattermost_oauth"
STATE_TTL_SECONDS = 300


def _next_path(value: str) -> str:
    if (
        not value.startswith("/")
        or value.startswith("//")
        or len(value) > 500
        or "\\" in value
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        return ""
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc or validate_next_path(parsed.path) != parsed.path:
        return ""
    return value


def _redirect(url: str) -> HttpResponseRedirect:
    return HttpResponseRedirect(url, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def _error(code: str, next_path: str = "") -> HttpResponse:
    web_origin = https_origin(settings.WEB_URL)
    if not web_origin:
        return HttpResponseNotFound()
    params = {"error_code": AUTHENTICATION_ERROR_CODES[code]}
    if next_path:
        params["next_path"] = next_path
    return _redirect(f"{web_origin}/?{urlencode(params)}")


@transaction.atomic
def _consume_state(request: HttpRequest, state: str, origin: str) -> str | None:
    session_key = request.session.session_key
    if not session_key or not state:
        return None

    # Read the stored session under a row lock so a concurrent callback cannot reuse the state.
    row = Session.objects.select_for_update().filter(session_key=session_key, expire_date__gt=timezone.now()).first()
    if row is None:
        return None
    session = SessionStore(session_key)
    data = session.decode(row.session_data)
    pending = data.get(SESSION_KEY)
    if not pending or not constant_time_compare(pending["state"], state):
        return None

    del data[SESSION_KEY]
    row.session_data = session.encode(data)
    row.save(update_fields=["session_data"])
    request.session = session
    if pending["expires_at"] <= timezone.now().timestamp() or pending["origin"] != origin:
        return None
    return _next_path(pending["next_path"])


class MattermostInitiateEndpoint(View):
    def get(self, request: HttpRequest) -> HttpResponse:
        next_path = _next_path(request.GET.get("next_path", ""))
        config = get_mattermost_config()
        if config is None or not Instance.objects.filter(is_setup_done=True).exists():
            return _error("MATTERMOST_NOT_CONFIGURED", next_path)

        state = token_urlsafe(32)
        request.session[SESSION_KEY] = {
            "state": state,
            "expires_at": timezone.now().timestamp() + STATE_TTL_SECONDS,
            "origin": config.origin,
            "next_path": next_path,
        }
        return _redirect(authorization_url(config, state))


class MattermostCallbackEndpoint(View):
    def get(self, request: HttpRequest) -> HttpResponse:
        config = get_mattermost_config()
        if config is None or not Instance.objects.filter(is_setup_done=True).exists():
            return _error("MATTERMOST_NOT_CONFIGURED")

        next_path = _consume_state(request, request.GET.get("state", ""), config.origin)
        if next_path is None:
            return _error("MATTERMOST_OAUTH_ERROR")
        oauth_error = request.GET.get("error")
        if oauth_error == "access_denied":
            return _error("MATTERMOST_OAUTH_CANCELLED", next_path)
        code = request.GET.get("code")
        if oauth_error or not code:
            return _error("MATTERMOST_OAUTH_ERROR", next_path)

        try:
            user = resolve_user(config.origin, get_identity(config, code))
        except MattermostProviderError:
            return _error("MATTERMOST_OAUTH_ERROR", next_path)
        except MattermostAccountError:
            return _error("MATTERMOST_ACCOUNT_ERROR", next_path)
        except MattermostUnverifiedEmailError:
            return _error("MATTERMOST_EMAIL_UNVERIFIED", next_path)
        except MattermostSignupDisabledError:
            return _error("MATTERMOST_SIGNUP_DISABLED", next_path)

        user_login(request, user, is_app=True)
        path = next_path or f"/{get_redirection_path(user).lstrip('/')}"
        return _redirect(f"{config.web_origin}{path}")
