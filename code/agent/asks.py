"""What deliverables a request asks for.

The worked sample answers include creative recommendations and a proposed test
only when the request asks for a test, follow-up or testable change; otherwise
both are empty. This detector matches 7/7 such sample requests and 0/30 others.
"""
import re

ASK_TEST = re.compile(
    r"\b(?:specify|propose|draft|sketch|design|recommend|plan|outline|write|suggest)\b[^.]{0,90}?"
    r"\b(?:test|tests|experiment|trial|comparison|follow-up|testable)\b|"
    r"price the (?:test|experiment|trial|\w+ (?:test|experiment|trial))|what (?:to|we should) test",
    re.I)
MULTI = re.compile(r"\b(?:two|three|several|multiple) (?:follow-up |separate )?(?:tests|experiments)\b", re.I)


def asks_test(question: str) -> bool:
    return bool(ASK_TEST.search(question))


def max_tests(question: str) -> int:
    return 2 if MULTI.search(question) else 1
