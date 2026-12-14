"""Offline tests for the consolidated e-Tax CAB and revision watcher."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import struct
import zlib
from pathlib import Path
from typing import Any

import pytest

_SPEC_PATH = Path(__file__).resolve().parents[1] / "scripts" / "etax" / "fetch_etax_spec.py"
_spec = importlib.util.spec_from_file_location("fetch_etax_spec", _SPEC_PATH)
assert _spec is not None
assert _spec.loader is not None
fetch_etax_spec = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fetch_etax_spec)

plan_issues = fetch_etax_spec.plan_issues

_PINNED = "806d4a5e3ee8e33ef82ec5904e12088e6c1f9e37ac0eedeb549facecadf60313"
_FETCHED = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"


def _mismatch_form() -> dict[str, str]:
    return {
        "form_id": "KOA210",
        "xsd": "KOA210-011.xsd",
        "status": "mismatch",
        "expected_sha256": _PINNED,
        "actual_sha256": _FETCHED,
        "source_url": "https://www.e-tax.nta.go.jp/shiyo/ksk2/download/e-taxall.CAB",
    }


def test_clean_report_opens_no_issue() -> None:
    report = {
        "forms": [
            {"form_id": "KOA210", "xsd": "KOA210-011.xsd", "status": "match"},
            {"form_id": "KOA220", "xsd": "KOA220-008.xsd", "status": "match"},
        ],
        "fetch_errors": [],
    }
    assert plan_issues(report) == []


def test_skipped_form_opens_no_issue() -> None:
    # A form whose package failed to fetch is "skipped" — its signal is the fetch_error, not a drift.
    report = {"forms": [{"form_id": "KOA240", "xsd": "KOA240-008.xsd", "status": "skipped"}]}
    assert plan_issues(report) == []


def test_mismatch_issue_has_form_id_and_both_shas() -> None:
    issues = plan_issues({"forms": [_mismatch_form()], "fetch_errors": []})
    assert len(issues) == 1
    issue = issues[0]
    assert issue["kind"] == "drift"
    # Title is stable/ASCII so the workflow's exact-title dedupe is robust.
    assert issue["title"] == "[etax-watch] e-Tax XSD revision detected: KOA210"
    # AC: 起票メッセージに form ID / 旧新 SHA を含む.
    assert "KOA210" in issue["body"]
    assert _PINNED in issue["body"]  # 旧 (pinned)
    assert _FETCHED in issue["body"]  # 新 (fetched)


def test_fetch_error_issue_is_distinct_from_drift() -> None:
    report = {
        "forms": [],
        "fetch_errors": [
            {
                "package": "e-taxall.CAB",
                "url": "https://www.e-tax.nta.go.jp/shiyo/ksk2/download/e-taxall.CAB",
                "error": "URLError: <urlopen error [Errno -2] Name or service not known>",
            }
        ],
    }
    issues = plan_issues(report)
    assert len(issues) == 1
    issue = issues[0]
    assert issue["kind"] == "fetch_error"
    assert issue["title"] == "[etax-watch] e-Tax XSD fetch failed: e-taxall.CAB"
    assert "e-taxall.CAB" in issue["body"]
    # The fetch-failure wording must not masquerade as a confirmed revision.
    assert "revision detected" not in issue["title"]


def test_distinct_titles_per_form_allow_independent_dedupe() -> None:
    forms = [
        _mismatch_form(),
        {**_mismatch_form(), "form_id": "KOA220", "xsd": "KOA220-008.xsd"},
    ]
    titles = {i["title"] for i in plan_issues({"forms": forms, "fetch_errors": []})}
    assert titles == {
        "[etax-watch] e-Tax XSD revision detected: KOA210",
        "[etax-watch] e-Tax XSD revision detected: KOA220",
    }


def _manifest() -> dict[str, Any]:
    path = Path(__file__).resolve().parents[1] / "docs" / "etax" / "manifest.json"
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def _cab(files: dict[str, bytes]) -> bytes:
    """Small single-folder MSZIP CAB with CP932 member names."""
    entries = bytearray()
    payload = bytearray()
    for name, content in files.items():
        entries += struct.pack("<IIHHHH", len(content), len(payload), 0, 0, 0, 0)
        entries += name.replace("/", "\\").encode("cp932") + b"\0"
        payload += content
    compressed = b"CK" + zlib.compress(payload, wbits=-15)
    block = struct.pack("<IHH", 0, len(compressed), len(payload)) + compressed
    start = 44 + len(entries)
    header = struct.pack(
        "<4sIIIII BBHHHHH", b"MSCF", 0, start + len(block), 0, 44, 0, 3, 1, 1, len(files), 0, 0, 0
    )
    return header + struct.pack("<IHH", start, 1, 1) + entries + block


def _stub_fetch_matching_pins(
    monkeypatch: pytest.MonkeyPatch, manifest: dict[str, Any]
) -> dict[str, bytes]:
    files = {}
    for form in manifest["青色申告決算書_forms"]:
        name = form["xsd"]
        files[name] = name.encode()
        form["xsd_sha256"] = hashlib.sha256(files[name]).hexdigest()
    for group in ("general_sha256", "workbook_sha256"):
        for name in manifest[group]:
            path = name if group == "general_sha256" else "09所得税/" + name
            files[path] = name.encode()
            manifest[group][name] = hashlib.sha256(files[path]).hexdigest()
    monkeypatch.setattr(
        fetch_etax_spec, "download", lambda url, dest: dest.write_bytes(_cab(files))
    )
    return files


def test_check_sha_clean_is_green(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = _manifest()
    _stub_fetch_matching_pins(monkeypatch, manifest)
    report = fetch_etax_spec.check_sha(tmp_path / "c", manifest, simulate_drift=False)
    assert report["ok"] is True
    assert report["issues"] == []
    assert {f["status"] for f in report["forms"]} == {"match"}


def test_check_sha_simulate_drift_flags_every_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _manifest()
    _stub_fetch_matching_pins(monkeypatch, manifest)
    report = fetch_etax_spec.check_sha(tmp_path / "s", manifest, simulate_drift=True)
    assert report["ok"] is False
    assert {f["status"] for f in report["forms"]} == {"mismatch"}
    assert len(report["issues"]) == len(manifest["青色申告決算書_forms"])
    assert all(i["kind"] == "drift" for i in report["issues"])


def test_check_sha_captures_fetch_failure_without_raising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _manifest()

    def boom(url: str, dest: Path) -> None:
        raise OSError("dns failure")

    monkeypatch.setattr(fetch_etax_spec, "download", boom)
    report = fetch_etax_spec.check_sha(tmp_path / "f", manifest, simulate_drift=False)
    assert report["ok"] is False
    assert [e["package"] for e in report["fetch_errors"]] == ["e-taxall.CAB"]
    assert [i["kind"] for i in report["issues"]] == ["fetch_error"]
    # Forms whose package went dark are 'skipped', not falsely reported as a confirmed drift.
    assert {f["status"] for f in report["forms"]} == {"skipped"}


def test_check_sha_flags_missing_xsd_after_successful_extract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 上流が .xsd をリネーム/削除した場合: CAB の取得・解凍は成功するが期待ファイルが無い。
    # サイレントに skip せず fetch_error として 1 件起票する (gemini-code-assist #169 指摘)。
    manifest = _manifest()

    _stub_fetch_matching_pins(monkeypatch, manifest).clear()
    report = fetch_etax_spec.check_sha(tmp_path / "m", manifest, simulate_drift=False)
    assert report["ok"] is False
    # One aggregated fetch_error for the package, naming every missing .xsd (no duplicate titles).
    assert [e["package"] for e in report["fetch_errors"]] == ["e-taxall.CAB"]
    error = report["fetch_errors"][0]["error"]
    assert "not found" in error
    for form in manifest["青色申告決算書_forms"]:
        assert Path(form["xsd"]).name in error
    assert [i["kind"] for i in report["issues"]] == ["fetch_error"]
    assert {f["status"] for f in report["forms"]} == {"skipped"}


def test_newer_versions_reported_separately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _manifest()
    files = _stub_fetch_matching_pins(monkeypatch, manifest)
    for version in ("210-012", "220-009", "240-009", "220-007", "210-010", "230-020"):
        files[f"19XMLスキーマ/shotoku/KOA{version}.xsd"] = b"other"
    files["19XMLスキーマ/other/KOA210-123.xsd"] = b"other"
    files["19XMLスキーマ/shotoku/KOA220-100.xsd.bak"] = b"other"
    report = fetch_etax_spec.check_sha(tmp_path, manifest)
    assert report["ok"] is True
    assert report["fetch_errors"] == []
    assert {i["kind"] for i in report["issues"]} == {"revision"}
    assert {i["title"] for i in report["issues"]} == {
        f"[etax-watch] e-Tax XSD newer version: KOA{version}.xsd"
        for version in ("210-012", "220-009", "240-009")
    }
    files["19XMLスキーマ/shotoku/KOA210-1000.xsd"] = b"newest"
    del files["19XMLスキーマ/shotoku/KOA210-011.xsd"]
    report = fetch_etax_spec.check_sha(tmp_path, manifest)
    assert report["ok"] is False
    assert report["revisions"][0]["latest"] == "KOA210-1000.xsd"
    assert {i["kind"] for i in report["issues"]} == {"revision", "fetch_error"}


def test_prepare_one_decode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = _manifest()
    files = _stub_fetch_matching_pins(monkeypatch, manifest)
    files["19XMLスキーマ/shotoku/KOA210-012.xsd"] = b"new"
    files["unrelated.txt"] = b"unrelated"
    decode = fetch_etax_spec._decode_folder
    calls = 0

    def counted(*args: Any) -> bytearray:
        nonlocal calls
        calls += 1
        return bytearray(decode(*args))

    monkeypatch.setattr(fetch_etax_spec, "_decode_folder", counted)
    fetch_etax_spec.prepare(tmp_path, manifest)
    assert calls == 1
    for form in manifest["青色申告決算書_forms"]:
        name = Path(form["xsd"]).name
        assert (tmp_path / "extracted" / name).read_bytes() == files[form["xsd"]]
        assert (tmp_path / "schema/shotoku" / name).read_bytes() == files[form["xsd"]]
        assert name in (tmp_path / "schema" / (form["form_id"].lower() + "_doc.xsd")).read_text()
        assert (tmp_path / "extracted" / form["field_spec_workbook"]).is_file()
    for path in manifest["general_sha256"]:
        assert (tmp_path / "schema/general" / Path(path).name).read_bytes() == files[path]
    assert len(list((tmp_path / "extracted").iterdir())) == 5
    assert len(list((tmp_path / "schema").rglob("*.xsd"))) == 10


@pytest.mark.parametrize(
    "filename",
    [
        "General.xsd",
        "zeimoku.xsd",
        "ITreference.xsd",
        "zeimusho.xsd",
        "KOA210-011.xsd",
        "帳票フィールド仕様書(所得-申告)Ver11x.xlsx",
        "帳票フィールド仕様書(所得-申告)Ver8x.xlsx",
    ],
)
def test_reject_changed_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str
) -> None:
    manifest = _manifest()
    files = _stub_fetch_matching_pins(monkeypatch, manifest)
    files[next(key for key in files if Path(key).name == filename)] = b"changed"
    with pytest.raises(SystemExit, match="SHA256 mismatch"):
        fetch_etax_spec.prepare(tmp_path, manifest)
    assert not (tmp_path / "schema").exists()
    report = fetch_etax_spec.check_sha(tmp_path, manifest)
    assert not report["ok"]
    assert report["fetch_errors"] == []
    assert [i["kind"] for i in report["issues"]] == ["drift"]


def test_missing_pin_blocks_publication(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = _manifest()
    _stub_fetch_matching_pins(monkeypatch, manifest)
    manifest["general_sha256"]["19XMLスキーマ/general/General.xsd"] = None
    with pytest.raises(SystemExit, match="missing pin"):
        fetch_etax_spec.prepare(tmp_path, manifest)
    assert not (tmp_path / "extracted").exists()
    report = fetch_etax_spec.check_sha(tmp_path, manifest)
    assert not report["ok"]
    assert report["fetch_errors"] == []
    assert [i["kind"] for i in report["issues"]] == ["missing_pin"]
