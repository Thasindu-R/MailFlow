"""Build Gmail search queries from filter criteria and check matches locally."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from .models import EmailAddress, MatchInfo

_DATE_RE = re.compile(r"^\d{4}[/-]\d{2}[/-]\d{2}$")
_RELATIVE_RE = re.compile(r"^\d+[dmy]$")


@dataclass
class SearchCriteria:
    senders: list[str] = field(default_factory=list)
    subject_keywords: list[str] = field(default_factory=list)
    match_mode: str = "any"  # "any": sender OR keyword; "all": sender AND keyword
    after: str | None = None  # YYYY-MM-DD, YYYY/MM/DD or unix seconds
    before: str | None = None
    newer_than: str | None = None  # e.g. 2d, 1m, 1y
    labels: list[str] = field(default_factory=list)
    exclude_labels: list[str] = field(default_factory=list)
    unread_only: bool = False
    in_inbox: bool = True
    extra_query: str | None = None


def _clean(term: str) -> str:
    """Strip characters that would break out of a quoted Gmail search term."""
    return re.sub(r'["\r\n\t]', " ", term).strip()


def _quote(term: str) -> str:
    term = _clean(term)
    return f'"{term}"' if re.search(r"[\s(){}:]", term) else term


def _label_term(label: str) -> str:
    # Gmail search spells label names with '-' instead of spaces and '/'.
    return re.sub(r"[\s/]+", "-", _clean(label))


def _date_term(value: str, name: str) -> str:
    value = value.strip()
    if value.isdigit() or _DATE_RE.match(value):
        if not value.isdigit():
            datetime.strptime(value.replace("-", "/"), "%Y/%m/%d")  # validates
        return value.replace("-", "/")
    raise ValueError(f"{name} must be YYYY-MM-DD or unix seconds, got {value!r}")


def build_query(c: SearchCriteria) -> str:
    parts: list[str] = []
    if c.in_inbox:
        parts.append("in:inbox")

    sender_terms = [f"from:{_quote(s)}" for s in c.senders if _clean(s)]
    keyword_terms = [f"subject:{_quote(k)}" for k in c.subject_keywords if _clean(k)]

    def group(terms: list[str]) -> str:
        return terms[0] if len(terms) == 1 else "(" + " OR ".join(terms) + ")"

    if c.match_mode not in ("any", "all"):
        raise ValueError("match_mode must be 'any' or 'all'")
    if sender_terms and keyword_terms:
        if c.match_mode == "all":
            parts += [group(sender_terms), group(keyword_terms)]
        else:
            parts.append(group(sender_terms + keyword_terms))
    elif sender_terms or keyword_terms:
        parts.append(group(sender_terms or keyword_terms))

    if c.after:
        parts.append(f"after:{_date_term(c.after, 'after')}")
    if c.before:
        parts.append(f"before:{_date_term(c.before, 'before')}")
    if c.newer_than:
        if not _RELATIVE_RE.match(c.newer_than.strip()):
            raise ValueError("newer_than must look like 2d, 3m or 1y")
        parts.append(f"newer_than:{c.newer_than.strip()}")
    parts += [f"label:{_label_term(l)}" for l in c.labels if _clean(l)]
    parts += [f"-label:{_label_term(l)}" for l in c.exclude_labels if _clean(l)]
    if c.unread_only:
        parts.append("is:unread")
    if c.extra_query and c.extra_query.strip():
        parts.append(c.extra_query.strip())
    return " ".join(parts)


def sender_matches(pattern: str, sender: EmailAddress | None) -> bool:
    """A pattern is a full address, a domain (example.com / @example.com) or a display-name fragment."""
    if sender is None:
        return False
    p = pattern.strip().lower()
    addr = sender.email.lower()
    if not p:
        return False
    if "@" in p and not p.startswith("@"):
        return addr == p
    domain = p.lstrip("@")
    if "." in domain and " " not in domain:
        addr_domain = addr.rsplit("@", 1)[-1]
        return addr_domain == domain or addr_domain.endswith("." + domain)
    return p in sender.name.lower() or p in addr


def keyword_matches(keyword: str, subject: str) -> bool:
    words = _clean(keyword).lower()
    if not words:
        return False
    # Whole-word/phrase match, case-insensitive, like Gmail's subject: operator.
    return re.search(r"(?<!\w)" + re.escape(words) + r"(?!\w)", subject.lower()) is not None


def match_info(c: SearchCriteria, subject: str, sender: EmailAddress | None) -> MatchInfo | None:
    if not c.senders and not c.subject_keywords:
        return None
    return MatchInfo(
        matched_senders=[s for s in c.senders if sender_matches(s, sender)],
        matched_subject_keywords=[k for k in c.subject_keywords if keyword_matches(k, subject)],
    )

