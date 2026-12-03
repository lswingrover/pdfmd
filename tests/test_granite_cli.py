"""Tests for pdfmd-granite's model-free parts (no MLX or weights needed)."""
import pytest

from pdfmd.granite import MODELS, build_parser, parse_pages


def test_parse_pages_all_by_default():
    assert parse_pages(None, 3) == [0, 1, 2]


def test_parse_pages_ranges_dedup_and_clip():
    assert parse_pages("3-5,1,1", 4) == [0, 2, 3]
    assert parse_pages("2-", 4) == [1, 2, 3]


@pytest.mark.parametrize("bad", ["0", "3-2", "x"])
def test_parse_pages_rejects_bad(bad):
    with pytest.raises(ValueError):
        parse_pages(bad, 5)


def test_parser_defaults_to_500m_offline_models():
    args = build_parser().parse_args(["a.pdf"])
    assert args.model == "500m" and not args.download
    assert all(m.startswith("ibm-granite/") and m.endswith("-mlx") for m in MODELS.values())
