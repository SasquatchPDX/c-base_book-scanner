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
        ("Фёдор Достоевский", "достоевскии федор", "Д"),
        ("Ёлкин", "елкин", "Е"),
        ("Νίκος Καζαντζάκης", "καζαντζακησ νικοσ", "Κ"),
        ("Οδυσσέας Ελύτης", "ελυτησ οδυσσεασ", "Ε"),
        ("Ελυτης", "ελυτησ", "Ε"),
        ("שמואל יוסף עגנון", "עגנון שמואל יוסף", "ע"),
        ("نجيب محفوظ", "محفوظ نجيب", "م"),
        ("أحمد", "احمد", "ا"),
        ("村上春樹", "村上春樹", "#"),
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


@pytest.mark.parametrize(
    ("sort_name", "letter"),
    [
        ("ךלב", "כ"),  # Hebrew final forms file under their base letter
        ("ײַ", "י"),
        ("ٱبن", "ا"),  # alef wasla
        ("کریمی", "ك"),  # Persian kaf
        ("ⲁⲃ", "#"),  # Coptic has no letters of its own
        ("ж", "Ж"),
        ("ґ", "Ґ"),
    ],
)
def test_index_letter_forms(sort_name: str, letter: str) -> None:
    assert author_sort.index_letter(sort_name) == letter


@pytest.mark.parametrize(
    ("value", "letter"),
    [
        ("m", "M"),
        ("MX", "M"),
        (" É ", "E"),
        ("д", "Д"),
        ("ё", "Е"),
        ("σ", "Σ"),
        ("ά", "Α"),
        ("#", "#"),
        ("%23", ""),
        ("1", ""),
        ("漢", ""),
        ("", ""),
    ],
)
def test_parse_letter(value: str, letter: str) -> None:
    assert author_sort.parse_letter(value) == letter


def test_letter_rows_add_one_row_per_present_script_in_alphabetical_order() -> None:
    rows = author_sort.letter_rows(["Д", "A", "Σ", "Б", "#", "Б", "ب", "ا", "漢"])

    assert [(row.label, row.rtl) for row in rows] == [
        ("Latin", False),
        ("Cyrillic", False),
        ("Greek", False),
        ("Arabic", True),
    ]
    assert rows[0].letters == author_sort.INDEX_LETTERS
    assert rows[1].letters == ("Б", "Д")
    assert rows[2].letters == ("Σ",)
    assert rows[3].letters == ("ا", "ب")


def test_letter_rows_without_other_scripts_is_the_latin_row() -> None:
    assert [row.label for row in author_sort.letter_rows(["A", "#"])] == ["Latin"]


@pytest.mark.django_db
def test_author_save_files_non_latin_names_under_their_letter() -> None:
    author = Author.objects.create(full_name="Фёдор Достоевский")
    assert author.sort_letter == "Д"
