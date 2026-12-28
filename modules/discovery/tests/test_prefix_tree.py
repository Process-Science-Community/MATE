"""The prefix tree is cut to its most frequent part before a browser draws it."""

from __future__ import annotations

from modules.discovery.serializers import most_frequent_prefixes, serialize_prefix_tree

CASES = [["a", "b", "c"]] * 3 + [["a", "x", "y"]] * 2 + [["r", "s", "t"]]


def test_a_cut_tree_keeps_the_frequent_prefixes_and_stays_connected():
    tree = serialize_prefix_tree(CASES)
    for limit in range(1, len(tree["nodes"]) + 1):
        cut = most_frequent_prefixes(tree, limit)
        ids = {n["id"] for n in cut["nodes"]}
        assert len(ids) == limit
        assert cut["total"] == len(tree["nodes"])
        assert all(n["parent"] is None or n["parent"] in ids for n in cut["nodes"])
    assert [n["label"] for n in most_frequent_prefixes(tree, 4)["nodes"]] == [None, "a", "b", "c"]


def test_a_tree_within_the_limit_is_unchanged():
    tree = serialize_prefix_tree(CASES)
    assert most_frequent_prefixes(tree, 400)["nodes"] == tree["nodes"]
