"""Canonical encodings used for exchange identities and comparison signatures."""

import hashlib
import json
import re
import unicodedata
from datetime import date, datetime
from functools import lru_cache


def canonical(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def checksum(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def key(kind, *parts):
    return kind + "_" + checksum([kind, *parts])


def members(values):
    return key("mf1", "source-record-set-1", canonical(sorted(set(values))))


@lru_cache(maxsize=16384)
def normalise(text):
    if not text:
        return None
    clean = text.translate(str.maketrans("", "", "'`´‘’")).upper()
    clean = "".join(c for c in unicodedata.normalize("NFKD", clean) if not unicodedata.combining(c))
    return re.sub("[^A-Z0-9]+", " ", clean.replace("&", " AND ")).strip() or None


POSTCODE = re.compile(r"(?:GIR0AA|[A-PR-UWYZ][0-9][0-9A-HJKPSTUW]?[0-9][ABD-HJLNP-UW-Z]{2}|[A-PR-UWYZ][A-HK-Y][0-9][0-9ABEHMNPRVWXY]?[0-9][ABD-HJLNP-UW-Z]{2})")


def postcode(value):
    compact = "".join((value or "").upper().split())
    return compact if POSTCODE.fullmatch(compact) else None


def has_role(value, role):
    """ODS exports a pipe-delimited set of native roles, not substrings."""
    return role.upper() in {token.strip().upper() for token in (value or "").split("|")}


# Persist the shared predicate in the staging database so standalone dbt clients
# use the same rule as publisher selection, detail and verification.
SITE_IN_SCOPE_SQL = """not (product in ('ods/ets','ods/ephpsite') and
    list_contains(list_transform(string_split(coalesce(roles,''),'|'), lambda token: upper(trim(token))), 'RO31'))"""


# Companies House directory products list, Annex 2 of the registrar's fees determination.
COMPANY_PREFIXES = frozenset("AC CE CS ES FC GE GN GS IC IP LP NA NC NF NI NL NO NP NR NV NZ OC R0 RC RS SA SC SE SF SG SI SL SO SP SR SZ ZC".split())


def identifier(system, value):
    if value is None:
        return None
    clean = value.strip().upper()
    if system == "uk_companies_house":
        if re.fullmatch("[0-9]{1,8}", clean) and int(clean):
            return clean.zfill(8)
        return clean if clean[:2] in COMPANY_PREFIXES and re.fullmatch("[0-9]{6}", clean[2:]) and int(clean[2:]) else None
    return clean or None


def calendar(value):
    if not value:
        return None
    value = value.strip()
    try:
        return date.fromisoformat(value)
    except ValueError:
        pass
    if re.match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ]", value):
        try:
            return datetime.fromisoformat(value).date()
        except ValueError:
            return None
    for fmt in ("%d/%m/%Y", "%d/%m/%Y %H:%M", "%d/%m/%Y %H:%M:%S", "%d-%b-%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None
