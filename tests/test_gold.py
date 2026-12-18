"""Regression guard on the dev set. This set was used while writing the parser, so it is not a
generalization measure; eval/heldout is."""

from conftest import ROOT

from eval.score import run


def test_dev_set_matches_gold(inventory):
    s, _ = run(ROOT / "eval/gold.json", ROOT / "data/invoices", "off", inventory)
    assert s["misses"] == []
