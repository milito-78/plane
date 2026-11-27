# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import logging
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

import requests
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator, validate_email
from django.db import IntegrityError, transaction
from django.db.models.functions import Lower, Trim

from plane.authentication import MATTERMOST_CALLBACK_PATH
from plane.authentication.utils.user_auth_workflow import is_signup_allowed
from plane.authentication.utils.workspace_project_join import process_workspace_project_invitations
from plane.db.models import MattermostConnection, Profile, User

REQUEST_TIMEOUT = (3, 5)
logger = logging.getLogger("plane.authentication")


class MattermostProviderError(Exception):
    pass


class MattermostAccountError(Exception):
    pass


class MattermostUnverifiedEmailError(Exception):
    pass


class MattermostSignupDisabledError(Exception):
    pass


@dataclass(frozen=True)
class MattermostConfig:
    origin: str
    web_origin: str
    client_id: str
    client_secret: str

    @property
    def callback_url(self) -> str:
        return f"{self.web_origin}{MATTERMOST_CALLBACK_PATH}"


def https_origin(value: str | None, *, canonical: bool = False) -> str | None:
    if not value:
        return None
    try:
        URLValidator(schemes=["https"])(value)
        parsed = urlsplit(value)
        port = parsed.port
    except (ValidationError, ValueError):
        return None
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.path not in ("", "/")
        or "?" in value
        or "#" in value
    ):
        return None
    if not canonical:
        return value.rstrip("/")
    hostname = parsed.hostname.lower()
    if ":" in hostname:
        hostname = f"[{hostname}]"
    if port is not None and port != 443:
        hostname = f"{hostname}:{port}"
    return f"https://{hostname}" if len(hostname) + len("https://") <= 255 else None


def get_mattermost_config() -> MattermostConfig | None:
    if not settings.IS_MATTERMOST_ENABLED:
        return None
    origin = https_origin(settings.MATTERMOST_ORIGIN, canonical=True)
    web_origin = https_origin(settings.WEB_URL)
    client_id = settings.MATTERMOST_CLIENT_ID.strip()
    client_secret = settings.MATTERMOST_CLIENT_SECRET.strip()
    if not origin or not web_origin or not client_id or not client_secret:
        return None
    return MattermostConfig(origin=origin, web_origin=web_origin, client_id=client_id, client_secret=client_secret)


def authorization_url(config: MattermostConfig, state: str) -> str:
    params = urlencode(
        {
            "response_type": "code",
            "client_id": config.client_id,
            "redirect_uri": config.callback_url,
            "state": state,
        }
    )
    return f"{config.origin}/oauth/authorize?{params}"


def _get_json(stage: str, method: str, url: str, **kwargs) -> dict:
    try:
        response = requests.request(method, url, timeout=REQUEST_TIMEOUT, allow_redirects=False, **kwargs)
        if response.status_code != 200:
            raise MattermostProviderError
        payload = response.json()
        if not isinstance(payload, dict):
            raise MattermostProviderError
    except (requests.RequestException, ValueError, MattermostProviderError):
        logger.warning("Mattermost OAuth failed during %s", stage)
        raise MattermostProviderError from None
    return payload


def get_identity(config: MattermostConfig, code: str) -> dict:
    token = _get_json(
        "token exchange",
        "POST",
        f"{config.origin}/oauth/access_token",
        data={
            "grant_type": "authorization_code",
            "client_id": config.client_id,
            "client_secret": config.client_secret,
            "redirect_uri": config.callback_url,
            "code": code,
        },
    ).get("access_token")
    if not isinstance(token, str) or not token or any(character.isspace() for character in token):
        raise MattermostProviderError
    return _get_json(
        "identity lookup",
        "GET",
        f"{config.origin}/api/v4/users/me",
        headers={"Authorization": f"Bearer {token}"},
    )


def _profile_name(value: object) -> str:
    return value.replace("\x00", "").strip()[:255] if isinstance(value, str) else ""


def _allow_local_test_account() -> bool:
    if not settings.MATTERMOST_ALLOW_LOCAL_TEST_ACCOUNTS:
        return False
    web_origin = https_origin(settings.WEB_URL)
    return bool(web_origin and urlsplit(web_origin).hostname in {"localhost", "127.0.0.1", "::1"})


def _signup_fields(identity: dict, *, email_verified: bool) -> dict:
    return {
        "username": uuid4().hex,
        "first_name": _profile_name(identity.get("first_name")),
        "last_name": _profile_name(identity.get("last_name")),
        "password": make_password(None),
        "is_password_autoset": True,
        "is_email_verified": email_verified,
        "last_login_medium": "mattermost",
    }


@transaction.atomic
def resolve_user(origin: str, identity: dict) -> User:
    mattermost_user_id = identity.get("id")
    if (
        not isinstance(mattermost_user_id, str)
        or not mattermost_user_id.isascii()
        or not mattermost_user_id.isalnum()
        or len(mattermost_user_id) > 255
        or identity.get("delete_at") != 0
        or identity.get("is_bot") is True
    ):
        raise MattermostAccountError

    linked_user_id = (
        MattermostConnection.objects.filter(origin=origin, mattermost_user_id=mattermost_user_id)
        .values_list("user_id", flat=True)
        .first()
    )
    users = User.objects.select_for_update()
    try:
        if linked_user_id is not None:
            return users.get(pk=linked_user_id, is_active=True, is_bot=False)

        provider_email = identity.get("email")
        email = provider_email.lower().strip() if isinstance(provider_email, str) else ""
        managed_email = settings.MATTERMOST_TRUST_MANAGED_EMAIL and origin == https_origin(
            settings.MATTERMOST_ORIGIN, canonical=True
        )
        email_verified = bool(email) and (identity.get("email_verified") is True or managed_email)
        if email_verified:
            if len(email) > 255:
                raise MattermostAccountError
            validate_email(email)
            created = False
            try:
                user = users.alias(normalized_email=Lower(Trim("email"))).get(normalized_email=email)
            except User.DoesNotExist:
                if not is_signup_allowed(email):
                    raise MattermostSignupDisabledError from None
                user, created = users.get_or_create(email=email, defaults=_signup_fields(identity, email_verified=True))
        else:
            if not _allow_local_test_account():
                raise MattermostUnverifiedEmailError
            if not is_signup_allowed():
                raise MattermostSignupDisabledError
            # Give local test accounts a non-deliverable address reserved for this record.
            user = users.create(
                email=f"mattermost-{uuid4().hex}@accounts.invalid",
                **_signup_fields(identity, email_verified=False),
            )
            created = True

        if not user.is_active or user.is_bot:
            raise MattermostAccountError

        connection, _ = MattermostConnection.objects.get_or_create(
            origin=origin, mattermost_user_id=mattermost_user_id, defaults={"user": user}
        )
        if connection.user_id != user.pk:
            raise MattermostAccountError
        if email_verified and not user.is_email_verified:
            user.is_email_verified = True
            user.save(update_fields=["is_email_verified"])
        if created:
            Profile.objects.create(user=user)
            if email_verified:
                process_workspace_project_invitations(user=user)
        return user
    except (User.DoesNotExist, User.MultipleObjectsReturned, ValidationError, IntegrityError):
        raise MattermostAccountError from None
