"""Migration 0063 (#261): non-Latin authors move from "#" to their own letters."""

from __future__ import annotations

import pytest

from ebook_server.core.author_sort import author_sort_name

BEFORE = [("core", "0062_author_sort_name")]
AFTER = [("core", "0063_author_script_letters")]

LETTERS = {
    "Фёдор Достоевский": "Д",
    "Νίκος Καζαντζάκης": "Κ",
    "שמואל יוסף עגנון": "ע",
    "نجيب محفوظ": "م",
    "村上春樹": "#",
    "[Anonymus 1]": "#",
    "Ada Lovelace": "L",
}


@pytest.mark.django_db(transaction=True)
def test_backfill_files_non_latin_authors_under_their_own_letters() -> None:
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor

    executor = MigrationExecutor(connection)
    executor.migrate(BEFORE)
    authors = executor.loader.project_state(BEFORE).apps.get_model("core", "Author").objects
    # The historical model has no custom save(): store what 0062 derived, which filed
    # every name outside A-Z under "#".
    ids = {
        name: authors.create(
            full_name=name,
            sort_name=author_sort_name(name),
            sort_letter="L" if name == "Ada Lovelace" else "#",
        ).pk
        for name in LETTERS
    }

    executor = MigrationExecutor(connection)
    executor.migrate(AFTER)
    migrated = executor.loader.project_state(AFTER).apps.get_model("core", "Author").objects
    letters = {
        name: migrated.values_list("sort_letter", flat=True).get(pk=pk) for name, pk in ids.items()
    }
    assert letters == LETTERS

    # Reversible: non-Latin letters go back under "#".
    executor = MigrationExecutor(connection)
    executor.migrate(BEFORE)
    reverted = executor.loader.project_state(BEFORE).apps.get_model("core", "Author").objects
    assert dict(reverted.values_list("full_name", "sort_letter")) == {
        name: "L" if name == "Ada Lovelace" else "#" for name in LETTERS
    }
    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())
