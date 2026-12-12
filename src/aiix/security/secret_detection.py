"""Shared screening for credential-shaped text."""

import re

# Shapes that are almost certainly credentials. The worker prompt also refuses
# secrets; this check holds even when a model does not.
_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:ghp|gho|ghs|github_pat)_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[abpr]-[A-Za-z0-9-]{10,}"),
    re.compile(
        r"(?i)\b(?:password|passwd|secret|token|api[_ -]?key)\b\s*[:=]\s*\S{6,}"
    ),
)


def looks_like_secret(text: str) -> bool:
    """Return whether `text` contains something shaped like a credential."""

    return any(pattern.search(text) for pattern in _SECRET_PATTERNS)
