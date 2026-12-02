"""Text folding shared by the search index and the author sort key (#28, #257).

A leaf module without Django imports, so models, migrations and the search module can
all use it without import cycles.
"""

from __future__ import annotations

import unicodedata


def fold(text: str | None) -> str:
    """Accent-, case- and whitespace-fold text the same way for documents and queries.

    Folding happens in Python, not with the `unaccent` extension, so the stored
    columns, the query text and any future external engine see exactly the same
    normalisation ("Straße" and "Strasse", "Émile" and "emile" are equal).
    """
    if not text:
        return ""
    if text.isascii():  # the common case, and much faster
        return " ".join(text.lower().split())
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(char for char in decomposed if not unicodedata.combining(char))
    return " ".join(stripped.casefold().split())
