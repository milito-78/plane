# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import logging

import pytest

from plane.authentication import MATTERMOST_CALLBACK_PATH
from plane.authentication.provider.oauth.mattermost import https_origin
from plane.utils.logging import CallbackAccessLogFilter

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "url",
    [
        "http://chat.example.com",
        "https://chat.example.com:invalid",
        "https://user:password@chat.example.com",
        "https://chat.example.com/mattermost",
        "https://chat.example.com/?foo=bar",
        "https://chat.example.com/#fragment",
    ],
)
def test_mattermost_origin_requires_https_without_credentials_or_path(url):
    assert https_origin(url) is None


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        (f"{MATTERMOST_CALLBACK_PATH}?code=authorization-code&state=state", MATTERMOST_CALLBACK_PATH),
        ("/api/workspaces/?page=2", "/api/workspaces/?page=2"),
    ],
)
def test_api_access_log_only_removes_query_from_mattermost_callback(target, expected):
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', ("client", "GET", target, "1.1", 302), None
    )
    assert CallbackAccessLogFilter().filter(record)
    assert record.getMessage() == f'client - "GET {expected} HTTP/1.1" 302'
