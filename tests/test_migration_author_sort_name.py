"""Migration 0062 (#257): existing authors get their A-Z sort key."""

from __future__ import annotations

import pytest

BEFORE = [("core", "0061_contribution_verification")]
AFTER = [("core", "0062_author_sort_name")]


@pytest.mark.django_db(transaction=True)
def test_backfill_derives_sort_name_and_letter_of_existing_authors() -> None:
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor

    executor = MigrationExecutor(connection)
    executor.migrate(BEFORE)
    old_apps = executor.loader.project_state(BEFORE).apps
    authors = old_apps.get_model("core", "Author").objects
    ids = {
        name: authors.create(full_name=name).pk
        for name in ("Ada Lovelace", "Lovelace, Ada", "Åke Edwardson", "[Anonymus 1]")
    }

    executor = MigrationExecutor(connection)
    executor.migrate(AFTER)
    new_apps = executor.loader.project_state(AFTER).apps
    migrated = new_apps.get_model("core", "Author").objects
    keys = {
        name: migrated.values_list("sort_name", "sort_letter").get(pk=pk)
        for name, pk in ids.items()
    }
    assert keys == {
        "Ada Lovelace": ("lovelace ada", "L"),
        "Lovelace, Ada": ("lovelace ada", "L"),
        "Åke Edwardson": ("edwardson ake", "E"),
        "[Anonymus 1]": ("[anonymus 1]", "#"),
    }

    # Reversible: the columns go away again.
    executor = MigrationExecutor(connection)
    executor.migrate(BEFORE)
    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())
