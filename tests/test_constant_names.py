"""Upper-case constant names are code, not credentials.

A page's discount threshold constant (`SAVE10_THRESHOLD_CENTS`) was reported as a credential in clear text.
"""

from agent8088.secret_scan import OPAQUE_KIND, find_secrets


def _opaque(text):
    return [f for f in find_secrets(text) if f.kind == OPAQUE_KIND]


def test_upper_case_constant_names_with_numbers_are_code_not_credentials():
    for line in ("const SAVE10_THRESHOLD_CENTS = 5000;", "if (subtotal >= SAVE10_THRESHOLD_CENTS) {",
                 "MAX_RETRIES_3_PER_MINUTE = 3", "HTTP_404_NOT_FOUND_MESSAGE = 'x'"):
        assert not _opaque(line), line


def test_lower_case_names_with_a_short_number_on_a_word_are_code_too():
    assert not _opaque("let save10_threshold_cents = 5000;")


def test_upper_case_runs_that_are_not_words_are_still_reported():
    # Pieces that mix letters and digits are not words, so the constant rule does not excuse them.
    assert find_secrets("token = 'AB12CD34EF_GH56IJ78KL_MN90OP12QR'")


def test_mixed_case_tokens_with_underscores_are_not_excused_by_the_constant_rule():
    assert _opaque("Zq7Wx3Lp9Rt2_Kd8Vn4Mb6Hs1Jf5")
