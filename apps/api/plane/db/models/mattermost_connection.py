# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from django.conf import settings
from django.db import models


class MattermostConnection(models.Model):
    origin = models.CharField(max_length=255)
    mattermost_user_id = models.CharField(max_length=255)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="mattermost_connections")

    class Meta:
        db_table = "mattermost_connections"
        constraints = [
            models.UniqueConstraint(fields=["origin", "mattermost_user_id"], name="mattermost_origin_identity_uniq"),
            models.UniqueConstraint(fields=["origin", "user"], name="mattermost_origin_user_uniq"),
        ]
