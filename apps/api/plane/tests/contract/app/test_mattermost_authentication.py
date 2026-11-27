# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import logging
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from django.conf import settings as django_settings
from django.core.cache import cache
from django.db import close_old_connections
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time

from plane.authentication import MATTERMOST_CALLBACK_PATH
from plane.authentication.provider.oauth.mattermost import MattermostUnverifiedEmailError, resolve_user
from plane.db.models import MattermostConnection, User, Workspace, WorkspaceMember, WorkspaceMemberInvite
from plane.license.models import Instance, InstanceAdmin, InstanceConfiguration

pytestmark = [pytest.mark.contract, pytest.mark.django_db]

WEB_ORIGIN = "https://plane.example.com"
ORIGIN = "https://chat.example.com"
CLIENT_ID = "plane-client-id"
CLIENT_SECRET = "private-client-secret"
ACCESS_TOKEN = "private-access-token"
CODE = "private-authorization-code"
IDENTITY_ID = "mattermostuserid0000000001"


@pytest.fixture
def mattermost(settings):
    settings.WEB_URL = f"{WEB_ORIGIN}/"
    settings.IS_MATTERMOST_ENABLED = True
    settings.MATTERMOST_ORIGIN = "https://CHAT.example.com:443/"
    settings.MATTERMOST_CLIENT_ID = CLIENT_ID
    settings.MATTERMOST_CLIENT_SECRET = CLIENT_SECRET
    settings.MATTERMOST_TRUST_MANAGED_EMAIL = False
    settings.MATTERMOST_ALLOW_LOCAL_TEST_ACCOUNTS = False
    settings.SKIP_ENV_VAR = True
    InstanceConfiguration.objects.create(key="ENABLE_SIGNUP", value="1", category="AUTHENTICATION")
    return Instance.objects.create(
        instance_name="Plane",
        instance_id="mattermost-test",
        current_version="1.3.1",
        is_setup_done=True,
        last_checked_at=timezone.now(),
    )


@pytest.fixture
def identity(create_user):
    return {"id": IDENTITY_ID, "email": create_user.email, "email_verified": True, "delete_at": 0}


@pytest.fixture
def provider(mocker, identity):
    def request(method, url, **kwargs):
        response = requests.Response()
        response.status_code = 200
        response.json = lambda: {"access_token": ACCESS_TOKEN} if method == "POST" else identity
        return response

    return mocker.patch("plane.authentication.provider.oauth.mattermost.requests.request", side_effect=request)


def params(response):
    return parse_qs(urlsplit(response["Location"]).query)


def initiate(client, next_path=None):
    response = client.get(reverse("mattermost-initiate"), {"next_path": next_path} if next_path else {})
    return params(response)["state"][0]


def finish(client, state, code=CODE):
    return client.get(MATTERMOST_CALLBACK_PATH, {"state": state, "code": code})


def assert_rejected(client, response, code):
    assert params(response)["error_code"] == [code]
    assert "_auth_user_id" not in client.session


def test_first_login_preserves_user_workspace_and_link(client, mattermost, create_user, identity, provider):
    workspace = Workspace.objects.create(name="Engineering", slug="engineering", owner=create_user)
    membership = WorkspaceMember.objects.create(workspace=workspace, member=create_user, role=15)
    initial_users = User.objects.count()
    identity["email"] = f"  {create_user.email.upper()}  "
    next_path = "/engineering/projects/123/issues/456/?tab=activity&note=%2B#comment"

    response = client.get(reverse("mattermost-initiate"), {"next_path": next_path})
    assert response["Cache-Control"] == "no-store"
    assert response["Location"].startswith(f"{ORIGIN}/oauth/authorize?")
    assert params(response) == {
        "response_type": ["code"],
        "client_id": [CLIENT_ID],
        "redirect_uri": [f"{WEB_ORIGIN}{MATTERMOST_CALLBACK_PATH}"],
        "state": [params(response)["state"][0]],
    }
    response = finish(client, params(response)["state"][0])

    assert response["Location"] == f"{WEB_ORIGIN}{next_path}"
    assert response["Referrer-Policy"] == "no-referrer"
    assert client.session["_auth_user_id"] == str(create_user.pk)
    assert django_settings.ADMIN_SESSION_COOKIE_NAME not in client.cookies
    assert User.objects.count() == initial_users
    connection = MattermostConnection.objects.get()
    assert connection.origin == ORIGIN
    assert connection.mattermost_user_id == IDENTITY_ID
    assert connection.user_id == create_user.pk
    membership.refresh_from_db()
    assert membership.member_id == create_user.pk
    assert membership.role == 15

    token_call, identity_call = provider.call_args_list
    assert token_call.args == ("POST", f"{ORIGIN}/oauth/access_token")
    assert token_call.kwargs["data"] == {
        "grant_type": "authorization_code",
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "redirect_uri": f"{WEB_ORIGIN}{MATTERMOST_CALLBACK_PATH}",
        "code": CODE,
    }
    assert identity_call.args == ("GET", f"{ORIGIN}/api/v4/users/me")
    assert identity_call.kwargs["headers"] == {"Authorization": f"Bearer {ACCESS_TOKEN}"}
    for call in provider.call_args_list:
        assert call.kwargs["allow_redirects"] is False
        assert call.kwargs["timeout"] == (3, 5)


def test_linked_login_uses_id_after_an_email_change(client, mattermost, create_user, identity, provider):
    MattermostConnection.objects.create(origin=ORIGIN, mattermost_user_id=IDENTITY_ID, user=create_user)
    other = User.objects.create(email="other@plane.so", username="other")
    identity.update(email=other.email, email_verified=False)

    response = finish(client, initiate(client))

    assert response["Location"] == f"{WEB_ORIGIN}/onboarding"
    assert client.session["_auth_user_id"] == str(create_user.pk)
    assert MattermostConnection.objects.get().user_id == create_user.pk


@pytest.mark.parametrize(
    ("profile_changes", "error_code"),
    [
        ({"email_verified": False}, "5204"),
        ({"email_verified": "true"}, "5204"),
        ({"email_verified": None}, "5204"),
        ({"email": None}, "5204"),
        ({"email": "invalid email"}, "5203"),
        ({"id": ""}, "5203"),
        ({"delete_at": 1234}, "5203"),
    ],
)
def test_first_login_rejects_invalid_identity(client, mattermost, identity, provider, profile_changes, error_code):
    identity.update(profile_changes)
    assert_rejected(client, finish(client, initiate(client)), error_code)
    assert User.objects.count() == 1
    assert not MattermostConnection.objects.exists()


def test_mattermost_signup_creates_an_account_and_signs_it_in(client, mattermost, identity, provider):
    identity.update(
        email=" NewUser@plane.so ",
        first_name=" Mina ",
        last_name=" Ahmadi ",
        roles="system_admin",
    )
    response = finish(client, initiate(client))

    user = User.objects.get(email="newuser@plane.so")
    assert response["Location"] == f"{WEB_ORIGIN}/onboarding"
    assert client.session["_auth_user_id"] == str(user.pk)
    assert (user.first_name, user.last_name) == ("Mina", "Ahmadi")
    assert user.is_email_verified
    assert not user.has_usable_password()
    assert not user.is_superuser and not user.is_staff
    assert user.last_login_medium == "mattermost"
    assert user.profile is not None
    assert MattermostConnection.objects.get().user_id == user.pk


def test_managed_mattermost_email_links_existing_account(client, mattermost, identity, provider, create_user, settings):
    settings.MATTERMOST_TRUST_MANAGED_EMAIL = True
    identity.pop("email_verified")

    response = finish(client, initiate(client))

    assert response["Location"] == f"{WEB_ORIGIN}/onboarding"
    assert client.session["_auth_user_id"] == str(create_user.pk)
    assert User.objects.count() == 1
    create_user.refresh_from_db()
    assert create_user.is_email_verified
    assert MattermostConnection.objects.get().user_id == create_user.pk


def test_managed_mattermost_email_creates_a_separate_account(
    client, mattermost, identity, provider, create_user, settings
):
    settings.MATTERMOST_TRUST_MANAGED_EMAIL = True
    client.force_login(create_user)
    identity.update(email="other@plane.so", email_verified=False)

    response = finish(client, initiate(client))

    user = User.objects.get(email="other@plane.so")
    assert response["Location"] == f"{WEB_ORIGIN}/onboarding"
    assert client.session["_auth_user_id"] == str(user.pk)
    assert user.is_email_verified
    assert User.objects.filter(pk=create_user.pk, email=create_user.email).exists()
    assert MattermostConnection.objects.get().user_id == user.pk


def test_managed_email_trust_applies_only_to_the_configured_origin(mattermost, identity, settings):
    settings.MATTERMOST_TRUST_MANAGED_EMAIL = True
    identity["email_verified"] = False
    with pytest.raises(MattermostUnverifiedEmailError):
        resolve_user("https://other.example.com", identity)
    assert not MattermostConnection.objects.exists()


def test_local_test_account_uses_only_the_mattermost_id(client, mattermost, identity, provider, create_user, settings):
    settings.WEB_URL = "https://localhost:18443"
    settings.MATTERMOST_ALLOW_LOCAL_TEST_ACCOUNTS = True
    identity.update(email_verified=False, first_name="Mina")
    workspace = Workspace.objects.create(name="Engineering", slug="engineering", owner=create_user)
    invitation = WorkspaceMemberInvite.objects.create(
        email=create_user.email, workspace=workspace, role=15, accepted=True
    )

    assert finish(client, initiate(client))["Location"] == "https://localhost:18443/onboarding"
    user = MattermostConnection.objects.get().user
    assert user.pk != create_user.pk
    assert client.session["_auth_user_id"] == str(user.pk)
    assert user.first_name == "Mina"
    assert user.email.endswith("@accounts.invalid")
    assert not user.is_email_verified
    assert not WorkspaceMember.objects.filter(workspace=workspace, member=user).exists()
    assert WorkspaceMemberInvite.objects.filter(pk=invitation.pk).exists()

    other_session = Client()
    identity["email"] = "new-address@plane.so"
    assert finish(other_session, initiate(other_session))["Location"] == "https://localhost:18443/onboarding"
    assert other_session.session["_auth_user_id"] == str(user.pk)
    assert MattermostConnection.objects.count() == 1


def test_unverified_signup_remains_disabled_on_public_hosts(client, mattermost, identity, provider, settings):
    settings.MATTERMOST_ALLOW_LOCAL_TEST_ACCOUNTS = True
    identity["email_verified"] = False
    assert_rejected(client, finish(client, initiate(client)), "5204")
    assert not MattermostConnection.objects.exists()


def test_mattermost_signup_respects_disabled_registration(client, mattermost, identity, provider, create_user):
    InstanceConfiguration.objects.filter(key="ENABLE_SIGNUP").update(value="0")
    identity["email"] = "newuser@plane.so"
    assert_rejected(client, finish(client, initiate(client)), "5205")
    assert not User.objects.filter(email=identity["email"]).exists()
    assert not MattermostConnection.objects.exists()

    identity["email"] = create_user.email
    assert finish(client, initiate(client))["Location"] == f"{WEB_ORIGIN}/onboarding"
    assert client.session["_auth_user_id"] == str(create_user.pk)


def test_mattermost_signup_processes_workspace_invitation(client, mattermost, identity, provider, create_user, mocker):
    InstanceConfiguration.objects.filter(key="ENABLE_SIGNUP").update(value="0")
    workspace = Workspace.objects.create(name="Engineering", slug="engineering", owner=create_user)
    identity["email"] = "invited@plane.so"
    invitation = WorkspaceMemberInvite.objects.create(
        email=identity["email"], workspace=workspace, role=15, accepted=True
    )
    mocker.patch("plane.authentication.utils.workspace_project_join.track_event.delay")

    assert finish(client, initiate(client))["Location"] == f"{WEB_ORIGIN}/onboarding"
    user = User.objects.get(email=identity["email"])
    assert WorkspaceMember.objects.get(workspace=workspace, member=user).role == 15
    assert not WorkspaceMemberInvite.objects.filter(pk=invitation.pk).exists()


@pytest.mark.parametrize("linked", [False, True])
def test_login_rejects_inactive_plane_user(client, mattermost, create_user, provider, linked):
    if linked:
        MattermostConnection.objects.create(origin=ORIGIN, mattermost_user_id=IDENTITY_ID, user=create_user)
    User.objects.filter(pk=create_user.pk).update(is_active=False)
    assert_rejected(client, finish(client, initiate(client)), "5203")
    assert MattermostConnection.objects.count() == int(linked)


def test_login_rejects_another_identity_for_same_user(client, mattermost, create_user, provider):
    existing = MattermostConnection.objects.create(
        origin=ORIGIN, mattermost_user_id="anotheridentity", user=create_user
    )
    assert_rejected(client, finish(client, initiate(client)), "5203")
    assert MattermostConnection.objects.get() == existing


def test_login_rejects_ambiguous_legacy_email(client, mattermost, create_user, provider):
    other = User.objects.create(email="other@plane.so", username="other")
    User.objects.filter(pk=other.pk).update(email=create_user.email.upper())
    assert_rejected(client, finish(client, initiate(client)), "5203")
    assert not MattermostConnection.objects.exists()


@pytest.mark.parametrize(
    "next_path", ["https://external.example/test", "//external.example/test", "/\\external.example"]
)
def test_login_discards_external_next_path(client, mattermost, provider, next_path):
    response = finish(client, initiate(client, next_path))
    assert response["Location"] == f"{WEB_ORIGIN}/onboarding"


def test_wrong_state_does_not_consume_valid_state(client, mattermost, provider):
    state = initiate(client)
    assert_rejected(client, finish(client, "wrong-state"), "5201")
    provider.assert_not_called()
    assert finish(client, state)["Location"] == f"{WEB_ORIGIN}/onboarding"
    assert provider.call_count == 2
    assert params(finish(client, state))["error_code"] == ["5201"]
    assert provider.call_count == 2


def test_expired_state_does_not_exchange_code(client, mattermost, provider):
    with freeze_time("2026-11-27T10:00:00Z") as clock:
        state = initiate(client)
        clock.move_to("2026-11-27T10:05:00Z")
        assert_rejected(client, finish(client, state), "5201")
    assert "mattermost_oauth" not in client.session
    provider.assert_not_called()


def test_denied_consent_consumes_state_and_preserves_destination(client, mattermost, provider):
    next_path = "/engineering/issue/?tab=activity&focus=123"
    state = initiate(client, next_path)
    response = client.get(MATTERMOST_CALLBACK_PATH, {"state": state, "error": "access_denied"})
    assert_rejected(client, response, "5202")
    assert params(response)["next_path"] == [next_path]
    assert_rejected(client, finish(client, state), "5201")
    provider.assert_not_called()


def test_provider_network_error_does_not_log_oauth_values(client, mattermost, provider, caplog):
    state = initiate(client)
    provider.side_effect = requests.Timeout(f"{CODE} {CLIENT_SECRET} {ACCESS_TOKEN}")
    with caplog.at_level(logging.INFO):
        response = client.get(MATTERMOST_CALLBACK_PATH, {"state": state, "code": CODE}, HTTP_X_API_KEY="not-a-token")
    assert_rejected(client, response, "5201")
    assert "Mattermost OAuth failed during token exchange" in caplog.text
    assert MATTERMOST_CALLBACK_PATH in caplog.text
    for value in (CODE, CLIENT_SECRET, ACCESS_TOKEN, state):
        assert value not in caplog.text


def test_provider_redirect_is_rejected_without_following_it(client, mattermost, provider):
    provider.side_effect = None
    provider.return_value = requests.Response()
    provider.return_value.status_code = 302
    provider.return_value.headers["Location"] = "https://external.example"
    assert_rejected(client, finish(client, initiate(client)), "5201")
    provider.assert_called_once()


def test_instance_flag_is_current_and_credentials_stay_private(client, mattermost, settings):
    settings.DEBUG = False
    instance_url = reverse("instance")
    cache.delete(instance_url)
    try:
        assert client.get(instance_url).json()["config"]["is_mattermost_enabled"] is True
        assert cache.get(instance_url)
        settings.MATTERMOST_CLIENT_SECRET = ""
        response = client.get(instance_url)
        assert response.json()["config"]["is_mattermost_enabled"] is False
        for value in (CLIENT_ID, CLIENT_SECRET, ORIGIN):
            assert value.encode() not in response.content
        assert_rejected(client, client.get(reverse("mattermost-initiate")), "5200")
        settings.MATTERMOST_CLIENT_SECRET = CLIENT_SECRET
        settings.IS_MATTERMOST_ENABLED = False
        assert_rejected(client, finish(client, "unused"), "5200")
    finally:
        cache.delete(instance_url)


def test_oauth_uses_the_exact_https_callback_from_web_url(client, mattermost, settings):
    settings.WEB_URL = "https://plane.example.com:443/"
    response = client.get(reverse("mattermost-initiate"))
    assert params(response)["redirect_uri"] == [f"https://plane.example.com:443{MATTERMOST_CALLBACK_PATH}"]


def test_mattermost_keeps_password_and_admin_sign_in_available(mattermost, create_user, user_data, settings):
    settings.APP_BASE_URL = WEB_ORIGIN
    settings.ADMIN_BASE_URL = WEB_ORIGIN
    InstanceAdmin.objects.create(instance=mattermost, user=create_user)
    credentials = {"email": create_user.email, "password": user_data["password"]}

    web_client = Client(HTTP_USER_AGENT="Mattermost test browser")
    response = web_client.post(reverse("sign-in"), credentials)
    assert response.status_code == 302
    assert "error_code" not in params(response)
    assert web_client.session["_auth_user_id"] == str(create_user.pk)

    admin_client = Client(HTTP_USER_AGENT="Mattermost test browser")
    response = admin_client.post("/api/instances/admins/sign-in/", credentials)
    assert response.status_code == 302
    assert "error_code" not in params(response), response["Location"]
    assert django_settings.ADMIN_SESSION_COOKIE_NAME in admin_client.cookies
    assert admin_client.get(reverse("instance-admin-session")).json()["is_authenticated"] is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("shared_state", [False, True])
def test_concurrent_callbacks_create_one_user_and_connection(mattermost, identity, provider, shared_state):
    identity["email"] = "concurrent@plane.so"
    first_client = Client()
    second_client = Client()
    first_state = initiate(first_client)
    if shared_state:
        second_client.cookies.update(first_client.cookies)
        second_state = first_state
    else:
        second_state = initiate(second_client)
    start = Barrier(2, timeout=10)

    def callback(client, state):
        try:
            start.wait()
            return finish(client, state)["Location"]
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(callback, first_client, first_state)
        second = pool.submit(callback, second_client, second_state)
        destinations = [first.result(timeout=15), second.result(timeout=15)]

    assert MattermostConnection.objects.count() == 1
    assert User.objects.filter(email=identity["email"]).count() == 1
    assert destinations.count(f"{WEB_ORIGIN}/onboarding") == (1 if shared_state else 2)
    assert provider.call_count == (2 if shared_state else 4)
