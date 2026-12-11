"""Fast smoke tests run by CI on every pull request."""
from pathlib import Path

import pytest

import hplc_engine
from hplc_engine import (
    add_peak_markers,
    decode_text,
    generate_plot,
    parse_csv_signals,
)

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = sorted((ROOT / "examples").glob("*.csv"))


def test_examples_exist():
    assert EXAMPLES, "examples/*.csv is missing"


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
def test_example_parses(path):
    signals = parse_csv_signals(path)
    assert signals
    df = signals[0]["data"]
    assert list(df.columns) == ["min", "Intensity"]
    assert len(df) > 10


def test_examples_plot_with_peak_markers():
    data = {p.stem: parse_csv_signals(p)[0]["data"] for p in EXAMPLES}
    fig = generate_plot(data, y_offset=1000.0, sample_label_position="right")
    assert len(fig.data) == len(EXAMPLES)
    add_peak_markers(fig, [1.0, 2.5], x_range=(0, 10), plot_px_width=800)
    assert fig.layout.annotations


@pytest.mark.parametrize(
    "text, encoding",
    [
        ("min,Intensity\n0.1,2\n", "utf-8"),
        ("时间,△样品\n0.1,2\n", "utf-8-sig"),
        ("时间,△样品\n0.1,2\n", "gb18030"),
        ("時間,サンプル▲\n0.1,2\n", "cp932"),
        ("时间,△样品\n0.1,2\n", "utf-16"),
    ],
)
def test_decode_text_round_trip(text, encoding):
    decoded, _ = decode_text(text.encode(encoding))
    assert decoded.lstrip("﻿") == text


def test_parse_gbk_headers():
    raw = "保留时间,△样品\n0.1,2\n0.2,3\n".encode("gb18030")
    signal = parse_csv_signals(raw)[0]
    assert signal["y_header"] == "△样品"
    assert len(signal["data"]) == 2


def test_web_app_loads_with_example_data():
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_file(str(ROOT / "web_app.py"), default_timeout=60)
    at.run()
    assert not at.exception, at.exception
    at.session_state["use_example_data"] = True
    at.run()
    assert not at.exception, at.exception
    assert at.get("plotly_chart"), "example data did not render a chart"
