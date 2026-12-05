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

Index letters (#261): Latin names are filed under A-Z; Cyrillic, Greek, Hebrew and
Arabic names under the first letter of their own script (after folding, so Ё is filed
under Е); everything else, CJK included, under "#".

This is a heuristic for a sort key: names that are not people are occasionally
misjudged, and the displayed name is never changed.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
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

# Index letters: A-Z, the letters of the non-Latin scripts below (#261), and "#" for
# everything else (digits, punctuation, scripts without letters of their own, e.g. CJK).
OTHER_LETTER: Final = "#"
LATIN_LETTERS: Final = tuple("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
INDEX_LETTERS: Final = (*LATIN_LETTERS, OTHER_LETTER)  # always shown in the letter bar


@dataclass(frozen=True)
class Script:
    name: str  # Unicode character-name prefix, also the label of the letter-bar row
    rtl: bool = False


# Scripts whose letters get index letters of their own (#261), in letter-bar order.
# A letter belongs to a script when its Unicode name starts with the script's name
# ("CYRILLIC SMALL LETTER DE"), so the extended letters of each block count as well.
LETTER_SCRIPTS: Final = (
    Script("Cyrillic"),
    Script("Greek"),
    Script("Hebrew", rtl=True),
    Script("Arabic", rtl=True),
)

# Letter forms filed under another letter of their script. Folding has already
# removed accents (Ё -> Е, Ά -> Α, أ -> ا) and casefolded final sigma.
_INDEX_LETTER_FORMS: Final = str.maketrans(
    {
        # Hebrew final forms and Yiddish ligatures.
        "ך": "כ",
        "ם": "מ",
        "ן": "נ",
        "ף": "פ",
        "ץ": "צ",
        "װ": "ו",
        "ױ": "ו",
        "ײ": "י",
        # Arabic alef wasla, and the Persian forms of kaf and yeh.
        "ٱ": "ا",
        "ک": "ك",
        "ی": "ي",
    }
)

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


def letter_script(letter: str) -> Script | None:
    """The non-Latin script of a single letter, if it has index letters of its own."""
    if not letter.isalpha():
        return None
    name = unicodedata.name(letter, "")
    for script in LETTER_SCRIPTS:
        if name.startswith(f"{script.name.upper()} "):
            return script
    return None


def index_letter(sort_name: str) -> str:
    """The index letter of a sort key: "A"-"Z", a letter of a script in
    `LETTER_SCRIPTS` ("Д", "Σ", "א", "ب"), or "#" for anything else."""
    first = sort_name[:1]
    if "a" <= first <= "z":
        return first.upper()
    first = first.translate(_INDEX_LETTER_FORMS)
    if len(first) != 1 or letter_script(first) is None:
        return OTHER_LETTER
    upper = first.upper()
    return upper if len(upper) == 1 else first


def parse_letter(value: str) -> str:
    """The index letter a `?letter=` value asks for, or "" when it is not one.

    Case and accents do not matter ("m", "д", "ё" and "É" give "M", "Д", "Е", "E");
    only the first character counts, as before #261.
    """
    first = value.strip()[:1]
    if first == OTHER_LETTER:
        return OTHER_LETTER
    letter = index_letter(sort_fold(first))
    return "" if letter == OTHER_LETTER else letter


@dataclass(frozen=True)
class LetterRow:
    label: str
    letters: tuple[str, ...]
    rtl: bool = False


def letter_rows(present: Iterable[str]) -> list[LetterRow]:
    """The rows of the letter bar: A-Z and "#" always, then one row per script with
    the letters in `present` (the index letters that have authors), in code-point
    order, which is the alphabetical order of these scripts."""
    rows = [LetterRow("Latin", INDEX_LETTERS)]
    by_script: dict[str, list[str]] = {}
    for letter in present:
        if len(letter) == 1 and letter not in INDEX_LETTERS:
            script = letter_script(letter)
            if script is not None:
                by_script.setdefault(script.name, []).append(letter)
    for script in LETTER_SCRIPTS:
        if letters := by_script.get(script.name):
            rows.append(LetterRow(script.name, tuple(sorted(set(letters))), script.rtl))
    return rows


_NOT_A_WORD: Final = re.compile(r"[\W_]+")


def author_match_key(sort_name: str) -> str:
    """The key under which authors count as candidate duplicates (#263).

    The folded sort key without punctuation, with runs of initials joined, so
    "Tolkien, J. R. R.", "J.R.R. Tolkien" and "J. R. R. Tolkien" all give
    "tolkien jrr", and "Jean-Paul Sartre" and "Jean Paul Sartre" agree. A given
    name and its initial ("Ada" / "A.") stay apart: that takes a person's judgement.
    """
    key: list[str] = []
    initials = ""
    for word in _NOT_A_WORD.sub(" ", sort_name).split():
        if len(word) == 1:
            initials += word
            continue
        if initials:
            key.append(initials)
            initials = ""
        key.append(word)
    if initials:
        key.append(initials)
    return " ".join(key)[:SORT_NAME_MAX_LENGTH]


def search_tokens(query: str) -> list[str]:
    """Folded, whitespace-separated tokens of an author search ("lovelace ada")."""
    return sort_fold(query).split()
