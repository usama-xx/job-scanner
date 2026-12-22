"""Title matcher for the job scanner.

Matching rules:

- TITLE ONLY. Only the job title is ever matched. The company name is
  never consulted by the matcher, so an IT job at a hospital, a
  retailer, or a company with "HR"/"Sales" in its name is not vetoed
  by its employer.
- REJECTS are word-boundary matches on the normalized title. A rejected
  term/phrase matches only as whole words (``\\b...\\b``), so "store"
  does not fire inside "restore", "shop" does not fire inside
  "photoshop", and "hr" does not fire inside "through". A reject hit
  wins over a required phrase: "Call Center IT Support" and
  "IT Support (Call Center)" are rejected even though they also
  contain a required phrase. This single reject mechanism IS the
  call-centre exclusion — the old special-handling block in ``match()``
  (NON_IT_SIGNS vs IT_SIGNS) is deleted, not kept alongside it: it
  was a second, divergent copy of the same logic, and its IT-sign
  check was nearly vacuous (bare substring "it" matches "with",
  "site", "digital", ...), so it could not be trusted to rescue a
  title the reject list had caught.
- The rejected list must never contain a word that a required phrase
  needs: "operations" was removed because it made required phrase
  "it operations" unreachable, and "supervisor" was removed because
  it is a seniority word, not a non-IT sign — "IT Support Supervisor"
  is an IT job. Sector/industry words (medical, pharmacy, quality,
  mechanical, hvac, electrical, civil, architect, draftsman,
  quantity surveyor, hr, finance, accountant, data entry, content,
  social media, copywriter, seo, digital marketing, logistics,
  procurement, travel counselor, proposal, real estate, export,
  import, retail, store, shop, business analyst, product
  specialist, recruitment) were removed at integration for the same
  reason: with title-only matching + a mandatory IT required phrase
  they could only veto IT jobs in that industry. What remains is the
  call-centre / customer-service / sales-facing family — plus the
  targeted "audit support" reject: an
  audit-domain support engineer is not an IT job, and it still
  matches on the whole required phrase "support engineer".
  The bias is recall over precision — missing a good job is not fine.
- REQUIRED phrases match as word-boundary phrases of the normalized
  title (``_phrase_pattern`` — the same rule as rejects/optionals),
  NOT as substrings: "audit support" contains "it support" as a
  substring, but it is not an IT job, so a bare ``in`` check would
  false-positive on Audit/Credit/Benefit/Wait/Unit/Edit Support.
  The first matching phrase in profile
  order is recorded as ``job["matched_phrase"]``.
  "technical support" is a required phrase (JSON has no comments,
  so the rationale lives here): the bias is recall over precision —
  noise is fine, missing a good job is not — and titles like
  "Technical Support Specialist Level 1 – VMware by Broadcom" and
  "Technical Support Team Lead" match nothing when only "technical
  support engineer" is required. Bare "Technical Support" therefore
  MATCHES. Call-centre titles stay rejected by the word-boundary
  reject list ("Technical Support Agent", "Customer Service IT
  Support"). The phrase sits AFTER "technical support engineer" in
  profile order so existing matched-phrase behaviour for engineer
  titles is unchanged.
- SCORE rule: score = 10 for the required-phrase hit + 2 per matched
  optional PHRASE (whole phrase, matched on word boundaries — not
  tokens, so "active directory" counts once as one phrase). The old
  token-count score (``len(tokens & opt_tokens)``) is replaced by
  this rule. ``match()`` also records WHICH optional phrases hit as
  ``job["optional_hits"]`` (profile order) for the alert's skills
  line. No missing-skills list is ever built: with
  20 optional phrases a full missing list would be noise in every
  alert — hits only, optionally with a count.
- RECRUITER ADS (from real examples):
  the reject list also holds "talent pool", "future openings",
  "future opportunities" and "general application" — talent-pool /
  future-opening / general-application postings are not a specific
  vacancy, so they are rejected like the call-centre family. "on
  behalf of" was deliberately NOT added: the only live hit was
  "Director of the Department of Project Follow-Up on Behalf of
  Others", a genuine title, and the matcher has no conjunction logic
  to narrow the pattern (e.g. "on behalf of" + client/recruiter
  context), so a bare pattern would false-positive on genuine jobs.
- ``normalize()`` is for matching only. It works on a copy: the job
  dict keeps its raw title untouched. Parentheses are stripped as
  characters but their contents are KEPT in the normalized copy —
  deleting them (the old behaviour) hid reject signals such as
  "(Call Center)" and location info such as "(Alexandria)".
- Profiles load lazily from ``profiles.json`` at the package root
  (resolved relative to this file, never the cwd), with a clear
  ``RuntimeError`` if the file is missing or malformed.
"""

import json
import re
from pathlib import Path

_PROFILES_PATH = Path(__file__).resolve().parent.parent / "profiles.json"
_PROFILES_CACHE = None


def _load_profiles():
    """Load profiles.json once, lazily; fail loudly and clearly."""
    global _PROFILES_CACHE
    if _PROFILES_CACHE is None:
        try:
            with open(_PROFILES_PATH, encoding="utf-8") as f:
                _PROFILES_CACHE = json.load(f)
        except FileNotFoundError as e:
            raise RuntimeError(
                f"profiles.json not found at {_PROFILES_PATH}; "
                "the matcher needs it next to the package root"
            ) from e
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise RuntimeError(
                f"profiles.json is malformed: {_PROFILES_PATH}: {e}"
            ) from e
    return _PROFILES_CACHE


def normalize(t):
    # None (e.g. a missing title/company) normalizes to "" — a job
    # with no title simply matches nothing instead of crashing the
    # matcher.
    if not t:
        return ""
    # Lowercase, drop punctuation, collapse whitespace. Parentheses are
    # replaced by spaces — their CONTENTS stay (see module docstring).
    t = t.lower()
    t = t.replace("(", " ").replace(")", " ")
    t = re.sub(r"[^a-z0-9 ]", " ", t)
    t = re.sub(r"\s+", " ", t)
    return t.strip()


def _phrase_pattern(phrase):
    """Word-boundary regex for one whole phrase (single word or many)."""
    return re.compile(r"\b" + re.escape(normalize(phrase)) + r"\b")


def find_optional_hits(text, phrases):
    """Optional phrases present in ``text``, in ``phrases`` order.

    Word-boundary, whole-phrase matching on the normalized text (the
    same rule as required/rejects), each phrase at most once. Used by
    ``match()`` for the title and by core/descriptions.py for a job
    description, so the title and description skills lines agree on
    what counts as a hit.
    """
    normalized = normalize(text or "")
    return [
        phrase
        for phrase in phrases
        if _phrase_pattern(phrase).search(normalized)
    ]


def canonical_text(job):
    # company may legitimately be None (Tanqeeb/Radarak confidential
    # postings, Wuzzuf confidential jobs): treat None as "" — a
    # TypeError here would silently drop the job every run.
    return normalize((job.get("title") or "") + " " + (job.get("company") or ""))


def canonical(job):
    # A key present with value None returns None from .get() — use
    # `or ""`: link=None used to raise
    # TypeError on the `in` check below. Unreachable from shipped
    # fetchers (all guarantee a non-empty string link), but the
    # contract should hold for the field like it does for title/company.
    url = job.get("link") or ""

    # WUZZUF
    if "wuzzuf.net/jobs/p/" in url:
        m = re.search(r"/p/([^-/]+)", url)
        if m:
            return "wuzzuf:" + m.group(1)

    # LINKEDIN
    if "linkedin.com/jobs/view" in url:
        m = re.search(r"jobs/view/(\d+)", url)
        if m:
            return "linkedin:" + m.group(1)

    return canonical_text(job)


def cross_key(job):
    """Normalized "title | company" key for cross-source dedup.

    Same job posted on LinkedIn and Wuzzuf shares this key even though
    its platform IDs differ; the dedup owner uses it to suppress the
    second notification. Title/company may be None (see
    canonical_text): None is treated as "".
    """
    return "{} | {}".format(
        normalize(job.get("title") or ""), normalize(job.get("company") or "")
    )


def keywords_from_profiles():
    """Sorted fetch keywords derived from profiles.json required phrases.

    Single source of truth for what to search: main.py will use this
    instead of maintaining a hand-written keyword list.
    """
    phrases = set()
    for profile in _load_profiles().values():
        phrases.update(profile["required"])
    return sorted(phrases)


def match(job):
    # No host gate on the link (integration, P0c): the old
    # eg.linkedin.com check is removed — the fetch already scopes to
    # Egypt via location=Egypt + geoId=106155005, and live evidence
    # shows real LinkedIn links are eg.linkedin.com AND
    # www.linkedin.com. A host check here is fragile and redundant.
    # Matching works on the normalized copy of the title only; the job
    # dict keeps its raw title (see module docstring).
    title = normalize(job.get("title", ""))

    for name, p in _load_profiles().items():
        # Single reject mechanism: word-boundary, title only. A hit
        # rejects the job even if a required phrase also matches.
        if any(_phrase_pattern(term).search(title) for term in p["rejected"]):
            continue

        matched_phrase = None
        for phrase in p["required"]:
            if _phrase_pattern(phrase).search(title):
                matched_phrase = phrase
                break

        if matched_phrase is None:
            continue

        optional_hits = find_optional_hits(title, p["optional"])

        job["profile"] = name
        job["matched_phrase"] = matched_phrase
        # Record WHICH optional phrases hit, in
        # profile order, so the alert can show "skills you have".
        # Score rule unchanged: 10 + 2 per matched optional phrase.
        job["optional_hits"] = optional_hits
        job["score"] = 10 + 2 * len(optional_hits)
        return True

    return False
