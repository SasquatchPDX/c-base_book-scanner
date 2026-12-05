from django.db import migrations

from ebook_server.core.author_sort import OTHER_LETTER, index_letter

BATCH = 2000


def file_non_latin_authors(apps, schema_editor):
    """#261: authors filed under "#" get their Cyrillic, Greek, Hebrew or Arabic letter.

    Only "#" authors can change: A-Z letters and `sort_name` follow the same rules as
    before.
    """
    Author = apps.get_model("core", "Author")
    batch = []
    others = Author.objects.filter(sort_letter=OTHER_LETTER).only("pk", "sort_name")
    for author in others.order_by("pk").iterator(BATCH):
        letter = index_letter(author.sort_name)
        if letter != OTHER_LETTER:
            author.sort_letter = letter
            batch.append(author)
        if len(batch) >= BATCH:
            Author.objects.bulk_update(batch, ["sort_letter"])
            batch = []
    if batch:
        Author.objects.bulk_update(batch, ["sort_letter"])


def file_non_latin_authors_under_other(apps, schema_editor):
    """Reverse: everything that is not A-Z goes back under "#", as before #261."""
    Author = apps.get_model("core", "Author")
    latin = list("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    Author.objects.exclude(sort_letter__in=[*latin, OTHER_LETTER]).update(
        sort_letter=OTHER_LETTER
    )


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0062_author_sort_name"),
    ]

    operations = [
        migrations.RunPython(file_non_latin_authors, file_non_latin_authors_under_other),
    ]
