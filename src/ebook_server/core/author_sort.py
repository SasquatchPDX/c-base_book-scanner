"""Sort keys and display names for the author A-Z index (#257).

`Author.full_name` is stored as written ("Ada Lovelace", "Lovelace, Ada"). The index
files authors by surname, case- and accent-insensitively, so each Author also stores a
folded "surname given names" key (`Author.sort_name`) and the index letter it falls
under (`Author.sort_letter`). Both are derived here, from the name alone, by pure
functions: the model's `save()`, the backfill migration and the search box all use the
same rules.

Surname rules:

- "Last, First" is taken as written ("King, Jr." is not: a suffix is not a given name);
- otherwise the last word is the surname, together with the lowercase particles before
  it ("Ludwig van Beethoven" -> "van Beethoven"; "der"/"den" only after von/van/de);
  trailing suffixes ("Jr.", "III") and numbers/years are skipped;
- a single word, or a name that does not start with a letter ("[Anonymus 1234]"), is
  taken whole.

This is a heuristic for a sort key: names that are not people are occasionally
misjudged, and the displayed name is never changed.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Final

from .text_fold import fold

# Lowercase particles inside a name: "Ludwig van Beethoven", "Gabriel de la Cruz".
# Shared with the person-name heuristics in `identification`.
NAME_PARTICLES: Final = frozenset(
    {"von", "van", "de", "da", "di", "du", "la", "le", "del", "della", "zu", "y", "ter", "ten"},
)
# "der"/"den" count as particles only straight after von/van/de ("Johannes van der Waals");
# anywhere else they are far more likely German title words ("Insel der Freibeuter").
COMPOUND_PARTICLES: Final = frozenset({"der", "den"})
COMPOUND_PARTICLE_LEADS: Final = frozenset({"von", "van", "de"})

NAME_SUFFIXES: Final = frozenset({"jr", "sr", "jun", "sen", "ii", "iii", "iv"})

# Index letters: A-Z, and "#" for everything else (digits, punctuation, non-Latin scripts).
OTHER_LETTER: Final = "#"
INDEX_LETTERS: Final = (*"ABCDEFGHIJKLMNOPQRSTUVWXYZ", OTHER_LETTER)

SORT_NAME_MAX_LENGTH: Final = 320

# Latin letters that do not decompose into a base letter plus accents under NFKD.
_LATIN_LETTERS: Final = str.maketrans(
    {
        "ø": "o",
        "Ø": "o",
        "æ": "ae",
        "Æ": "ae",
        "œ": "oe",
        "Œ": "oe",
        "ł": "l",
        "Ł": "l",
        "đ": "d",
        "Đ": "d",
        "ð": "d",
        "Ð": "d",
        "þ": "th",
        "Þ": "th",
        "ı": "i",
    }
)


def sort_fold(text: str) -> str:
    """`fold`, plus Latin letters that NFKD keeps (ø, æ, ł) and no transliteration marks.

    Modifier letters such as the ʿayn in "ʿAbd-aṣ-Ṣamad" are dropped, so such a name is
    filed under its first real letter.
    """
    text = text.translate(_LATIN_LETTERS)
    if not text.isascii():
        text = "".join(char for char in text if unicodedata.category(char) not in ("Lm", "Sk"))
    return fold(text)


@dataclass(frozen=True)
class SplitName:
    surname: str
    given: str
    inverted: bool  # the name was stored as "Last, First"

    @property
    def display(self) -> str:
        """ "Surname, Given" for the index; the surname alone when there is no given name."""
        return f"{self.surname}, {self.given}" if self.surname and self.given else self.surname


def _bare(token: str) -> str:
    return token.lower().strip(".,")


def _is_suffix(token: str) -> bool:
    return _bare(token) in NAME_SUFFIXES or any(char.isdigit() for char in token)


def split_name(full_name: str) -> SplitName:
    """Split a stored author name into surname and given names (see module docstring)."""
    name = " ".join(full_name.split())
    if not name or not name[0].isalpha():
        return SplitName(surname=name, given="", inverted=False)
    if "," in name:
        last, rest = (part.strip() for part in name.split(",", 1))
        if rest and all(_is_suffix(token) for token in rest.split()):
            name = f"{last} {rest}"  # "King, Jr.": a suffix, not "Last, First"
        elif last and rest:
            return SplitName(surname=last, given=rest, inverted=True)
        else:
            name = last or rest
    tokens = name.split()
    suffixes: list[str] = []
    while len(tokens) > 1 and _is_suffix(tokens[-1]):
        suffixes.insert(0, tokens.pop())
    start = len(tokens) - 1
    while start > 0:
        previous = tokens[start - 1]
        if not previous.islower():
            break
        bare = _bare(previous)
        if bare == "y":
            # Spanish double surnames: "José Ortega y Gasset" -> "Ortega y Gasset".
            if start >= 3:
                start -= 2
                continue
            break
        if bare in NAME_PARTICLES or (
            bare in COMPOUND_PARTICLES
            and start >= 2
            and _bare(tokens[start - 2]) in COMPOUND_PARTICLE_LEADS
        ):
            start -= 1
            continue
        break
    return SplitName(
        surname=" ".join(tokens[start:]),
        given=" ".join([*tokens[:start], *suffixes]),
        inverted=False,
    )


def author_sort_name(full_name: str) -> str:
    """The folded "surname given names" key the author index sorts on."""
    split = split_name(full_name)
    return sort_fold(f"{split.surname} {split.given}")[:SORT_NAME_MAX_LENGTH]


def index_letter(sort_name: str) -> str:
    """The A-Z index letter of a sort key, or "#" when it does not start with a-z."""
    first = sort_name[:1]
    return first.upper() if "a" <= first <= "z" else OTHER_LETTER


def search_tokens(query: str) -> list[str]:
    """Folded, whitespace-separated tokens of an author search ("lovelace ada")."""
    return sort_fold(query).split()
