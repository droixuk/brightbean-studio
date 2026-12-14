import pytest

from apps.reputation.matching import MAX_QUERY_LENGTH, matched_terms, search_queries


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Acme is really good", ["acme"]),
        ("I bought mine from ACME.", ["acme"]),
        ("Acme's returns are fine", ["acme"]),
        ("see https://www.acme.example/p/1", ["acme", "acme.example"]),
        ("ordered on shop.example yesterday", ["shop.example"]),
        ("acmeology is not a word", []),
        ("ask u/acme_dave about it", []),
        ("nothing here", []),
        ("", []),
    ],
)
def test_matched_terms(text, expected):
    assert matched_terms(text, ["acme"], ["acme.example", "shop.example"]) == expected


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("bought at acme.co yesterday", True),
        ("see https://shop.acme.co/p/1.", True),
        ("the official site is acme.com", False),
        ("try notacme.co instead", False),
        ("acme.co.uk is their UK shop", False),
    ],
)
def test_a_domain_does_not_match_a_longer_one(text, found):
    assert bool(matched_terms(text, [], ["acme.co"])) is found


def test_a_keyword_of_several_words_matches_as_a_phrase():
    assert matched_terms("the Acme Store shipped fast", ["acme store"], []) == ["acme store"]
    assert matched_terms("the Acme online store", ["acme store"], []) == []


def test_search_queries_quote_and_join_the_terms():
    assert search_queries(["acme", "acme.example"]) == ['"acme" OR "acme.example"']
    assert search_queries([]) == []
    assert search_queries(['ac"me']) == ['"acme"']


def test_search_queries_split_to_fit_reddits_limit():
    terms = [f"brand-number-{n:02d}-with-a-long-name" for n in range(30)]
    queries = search_queries(terms)
    assert len(queries) > 1
    assert all(len(query) <= MAX_QUERY_LENGTH for query in queries)
    assert sum(query.count('"') // 2 for query in queries) == len(terms)
