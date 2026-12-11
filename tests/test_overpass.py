"""Leading [out:...] setting, matching the interpreter's header scan."""

from osmfeatures._overpass import leading_out_format, require_json_output

import pytest


def test_leading_out_format_reads_header_settings_only():
    assert leading_out_format("[out:json][timeout:25];node(1);out;") == "json"
    assert leading_out_format("[timeout:25][out:json];out;") == "json"
    assert leading_out_format("/* note */\n// c\n[out:json];out;") == "json"
    assert leading_out_format("[out:json][out:xml];out;") == "xml"
    assert leading_out_format('[out:csv(::id,"a]b")];out;') == "csv"
    assert leading_out_format('[out:xml];node["note"="[out:json]"];out;') == "xml"
    assert leading_out_format("/* [out:json] */\n[out:xml];out;") == "xml"
    assert leading_out_format("node(1);out;") is None


def test_require_json_output_rejects_anything_but_json():
    require_json_output("[ out : json ];out;")
    require_json_output("[out:geojson];out;")
    with pytest.raises(ValueError, match="out:json"):
        require_json_output("[out:xml];out;")
