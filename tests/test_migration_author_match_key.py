"""Migration 0064 (#263): existing authors get their candidate-duplicate key."""

from __future__ import annotations

import pytest

from ebook_server.core.author_sort import author_sort_name

BEFORE = [("core", "0063_author_script_letters")]
AFTER = [("core", "0064_author_merge")]

KEYS = {
    "J.R.R. Tolkien": "tolkien jrr",
    "Tolkien, J. R. R.": "tolkien jrr",
    "Ada Lovelace": "lovelace ada",
    "[...]": "",
}


@pytest.mark.django_db(transaction=True)
def test_backfill_derives_match_keys_and_adds_merge_columns() -> None:
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor

    executor = MigrationExecutor(connection)
    executor.migrate(BEFORE)
    authors = executor.loader.project_state(BEFORE).apps.get_model("core", "Author").objects
    # The historical model has no custom save(): store the sort key 0062 derived.
    ids = {
        name: authors.create(full_name=name, sort_name=author_sort_name(name)).pk for name in KEYS
    }

    executor = MigrationExecutor(connection)
    executor.migrate(AFTER)
    migrated = executor.loader.project_state(AFTER).apps.get_model("core", "Author").objects
    assert {
        name: migrated.values_list("match_key", flat=True).get(pk=pk) for name, pk in ids.items()
    } == KEYS
    assert not migrated.filter(merged_into__isnull=False).exists()

    # Reversible: the columns and the merge log go away again.
    executor = MigrationExecutor(connection)
    executor.migrate(BEFORE)
    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())
