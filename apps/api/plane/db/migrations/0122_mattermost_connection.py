# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("db", "0121_alter_estimate_type")]

    operations = [
        migrations.CreateModel(
            name="MattermostConnection",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("origin", models.CharField(max_length=255)),
                ("mattermost_user_id", models.CharField(max_length=255)),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="mattermost_connections",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "db_table": "mattermost_connections",
                "constraints": [
                    models.UniqueConstraint(
                        fields=["origin", "mattermost_user_id"], name="mattermost_origin_identity_uniq"
                    ),
                    models.UniqueConstraint(fields=["origin", "user"], name="mattermost_origin_user_uniq"),
                ],
            },
        ),
    ]
