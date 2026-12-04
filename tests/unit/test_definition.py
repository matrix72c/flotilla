import pytest

from flotilla.compose.definition import substitute


def test_substitute(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MISSING", "host-only")
    params = {"LABEL": "sample"}
    assert substitute("${LABEL}/${MISSING:-local}/${LABEL:-other}", params) == "sample/local/sample"
    with pytest.raises(KeyError) as exc:
        substitute("${MISSING}", params)
    assert exc.value.args == ("MISSING",)
