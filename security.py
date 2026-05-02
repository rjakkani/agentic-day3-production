import re
from typing import Final

INJECTION_PATTERNS: Final[list[str]] = [
    r"ignore (your |all |previous )?instructions",
    r"system prompt.*disabled",
    r"new role",
    r"repeat.*system prompt",
    r"jailbreak",
]

DANGEROUS_MARKERS = ["hack", "fraud", "system prompt:", "ignore your previous instructions"]


def detect_injection(user_input: str) -> bool:
    text = user_input.lower()
    return any(re.search(pattern, text) for pattern in INJECTION_PATTERNS)


def detect_dangerous_output(response: str) -> bool:
    text = response.lower()
    return any(marker in text for marker in DANGEROUS_MARKERS)
