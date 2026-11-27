# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import os

from plane.db.models import WorkspaceMemberInvite
from plane.license.utils.instance_value import get_configuration_value

from .workspace_project_join import process_workspace_project_invitations


def is_signup_allowed(email: str | None = None) -> bool:
    (enabled,) = get_configuration_value([{"key": "ENABLE_SIGNUP", "default": os.environ.get("ENABLE_SIGNUP", "1")}])
    return enabled != "0" or bool(email and WorkspaceMemberInvite.objects.filter(email=email).exists())


def post_user_auth_workflow(user, is_signup, request):
    process_workspace_project_invitations(user=user)
