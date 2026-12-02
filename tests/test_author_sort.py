"""Surname-first sort keys of the author A-Z index (#257)."""

from __future__ import annotations

import pytest

from ebook_server.core import author_sort
from ebook_server.core.models import Author


@pytest.mark.parametrize(
    ("full_name", "surname", "given"),
    [
        ("Ada Lovelace", "Lovelace", "Ada"),
        ("Lovelace, Ada", "Lovelace", "Ada"),
        ("Zelazny, Roger", "Zelazny", "Roger"),
        ("Plato", "Plato", ""),
        ("c.s. forester", "forester", "c.s."),
        ("Ludwig van Beethoven", "van Beethoven", "Ludwig"),
        ("Johannes van der Waals", "van der Waals", "Johannes"),
        ("Gabriel de la Cruz", "de la Cruz", "Gabriel"),
        ("von Kieseritzky", "von Kieseritzky", ""),
        ("Insel der Freibeuter", "Freibeuter", "Insel der"),  # "der" without von/van/de
        ("José Ortega y Gasset", "Ortega y Gasset", "José"),
        ("Martin Luther King Jr.", "King", "Martin Luther Jr."),
        ("Martin Luther King, Jr.", "King", "Martin Luther Jr."),
        ("Henry Ford III", "Ford", "Henry III"),
        ("Zed 1", "Zed", "1"),
        ("metropolitan Fachredaktion", "Fachredaktion", "metropolitan"),
        ("[Anonymus AC03112479]", "[Anonymus AC03112479]", ""),
        ("  Ada   Lovelace ", "Lovelace", "Ada"),
    ],
)
def test_split_name(full_name: str, surname: str, given: str) -> None:
    split = author_sort.split_name(full_name)
    assert (split.surname, split.given) == (surname, given)


@pytest.mark.parametrize(
    ("full_name", "sort_name", "letter"),
    [
        ("Ada Lovelace", "lovelace ada", "L"),
        ("Lovelace, Ada", "lovelace ada", "L"),
        ("Åke Edwardson", "edwardson ake", "E"),
        ("Émile Zola", "zola emile", "Z"),
        ("Örjan Persson", "persson orjan", "P"),
        ("Øystein Ørsted", "orsted oystein", "O"),
        ("Ḥāmid ʿAbd-aṣ-Ṣamad", "abd-as-samad hamid", "A"),
        ("Ludwig van Beethoven", "van beethoven ludwig", "V"),
        ("[Anonymus AC03112479]", "[anonymus ac03112479]", "#"),
        ("1001 Nights", "1001 nights", "#"),
        ("Фёдор Достоевский", "достоевскии федор", "#"),
        ("", "", "#"),
    ],
)
def test_sort_name_and_letter(full_name: str, sort_name: str, letter: str) -> None:
    key = author_sort.author_sort_name(full_name)
    assert key == sort_name
    assert author_sort.index_letter(key) == letter


def test_display_name_is_surname_first() -> None:
    assert author_sort.split_name("Ada Lovelace").display == "Lovelace, Ada"
    assert author_sort.split_name("Lovelace, Ada").display == "Lovelace, Ada"
    assert author_sort.split_name("Plato").display == "Plato"


def test_search_tokens_fold_like_the_sort_key() -> None:
    assert author_sort.search_tokens("  ÉMILE  Ørsted ") == ["emile", "orsted"]


@pytest.mark.django_db
def test_author_save_keeps_the_sort_key_in_step() -> None:
    author = Author.objects.create(full_name="Ada Lovelace")
    assert (author.sort_name, author.sort_letter) == ("lovelace ada", "L")

    author.full_name = "Émile Zola"
    author.save(update_fields=["full_name"])
    author.refresh_from_db()
    assert (author.sort_name, author.sort_letter) == ("zola emile", "Z")
