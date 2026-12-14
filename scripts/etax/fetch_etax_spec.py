#!/usr/bin/env python3
"""Download, checksum-verify and extract the official e-Tax 所得税関係 spec packages.

Fetch the consolidated CAB from https://www.e-tax.nta.go.jp/shiyo/ksk2/ksk2_shiyo3.htm.
Verify selected members against docs/etax/manifest.json before publishing the validation tree.
Do not redistribute the official files.

Implemented with the standard library only (no ``cabextract`` / ``7z`` needed): the CAB reader
handles RESERVE-present headers and both ``NONE`` and ``MSZIP`` folder compression.

Usage::

    python scripts/etax/fetch_etax_spec.py --out .cache/etax        # download + verify + extract
    python scripts/etax/fetch_etax_spec.py --out .cache/etax --no-verify
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import struct
import urllib.request
import zlib
from pathlib import Path

MANIFEST = Path(__file__).resolve().parents[2] / "docs" / "etax" / "manifest.json"
USER_AGENT = "ai-books-etax-spike/76 (+https://github.com/knishioka/ai-books)"

#: Sub-path of ``--out`` that holds the validation-ready .xsd tree (shotoku/ + general/ + wrappers).
SCHEMA_DIRNAME = "schema"

#: Per-form validation-harness inputs: form_id → (schema file under ``shotoku/``, 様式 envelope group).
#: Each KOA2x0 is a *local* element inside its ``KOA2x0-<v>group`` (the real 手続 envelope references
#: that group), so it is not directly validatable as a document root. The wrapper includes the official
#: schema and exposes the group as a global ``KOA2x0SET`` element; the validator wraps a generated
#: ``<KOA2x0>`` in ``<KOA2x0SET>`` before validating. (Harness only — not an e-Tax artifact.)
SCHEMA_FORMS = {
    "KOA210": ("shotoku/KOA210-011.xsd", "KOA210-11-0group"),
    "KOA220": ("shotoku/KOA220-008.xsd", "KOA220-8-0group"),
    "KOA240": ("shotoku/KOA240-008.xsd", "KOA240-8-0group"),
}


def _wrapper_schema(form_id: str, schema_file: str, group: str) -> str:
    """The validation-harness wrapper for one 様式 — exposes its envelope group as ``<form>SET``."""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<xsd:schema xmlns:xsd="http://www.w3.org/2001/XMLSchema"
  targetNamespace="http://xml.e-tax.nta.go.jp/XSD/shotoku"
  xmlns="http://xml.e-tax.nta.go.jp/XSD/shotoku"
  elementFormDefault="qualified">
  <xsd:include schemaLocation="{schema_file}"/>
  <xsd:element name="{form_id}SET">
    <xsd:complexType>
      <xsd:group ref="{group}"/>
    </xsd:complexType>
  </xsd:element>
</xsd:schema>
"""


class CabError(RuntimeError):
    """Raised when a CAB archive cannot be parsed."""


def _decode_folder(
    data: bytes, start: int, blocks: int, data_reserve: int, compress: int
) -> bytearray:
    """Decode one CFFOLDER's data blocks (``compress`` 0=NONE, 1=MSZIP) into raw bytes."""
    pos = start
    out = bytearray()
    for _ in range(blocks):
        _checksum, comp_len, _uncomp_len = struct.unpack("<IHH", data[pos : pos + 8])
        pos += 8 + data_reserve
        block = data[pos : pos + comp_len]
        pos += comp_len
        if compress == 0:
            out += block
        elif compress == 1:
            if block[:2] != b"CK":
                raise CabError("bad MSZIP block header")
            history = bytes(out[-32768:])
            inflate = zlib.decompressobj(-15, zdict=history) if out else zlib.decompressobj(-15)
            out += inflate.decompress(block[2:]) + inflate.flush()
        else:
            raise CabError(f"unsupported CAB compression {compress}")
    return out


def extract_cab(cab_path: Path, wanted: set[str]) -> tuple[dict[str, bytes], set[str]]:
    """Decode once. Retain selected members and the schema index for revision detection."""
    data = cab_path.read_bytes()
    if data[:4] != b"MSCF":
        raise CabError(f"{cab_path.name}: not a CAB (missing MSCF signature)")
    coff_files = struct.unpack("<I", data[16:20])[0]
    folder_count, file_count, flags = struct.unpack("<HHH", data[26:32])
    off = 36
    folder_reserve = data_reserve = 0
    if flags & 0x4:
        cab_reserve, folder_reserve, data_reserve = struct.unpack("<HBB", data[off : off + 4])
        off += 4 + cab_reserve
    folders = []
    for _ in range(folder_count):
        coff_start, blocks, compress = struct.unpack("<IHH", data[off : off + 8])
        off += 8 + folder_reserve
        folders.append((coff_start, blocks, compress & 0x0F))
    decoded = [_decode_folder(data, c, b, data_reserve, t) for (c, b, t) in folders]

    members: dict[str, bytes] = {}
    schemas: set[str] = set()
    pos = coff_files
    for _ in range(file_count):
        size, uoff, ifolder = struct.unpack("<IIH", data[pos : pos + 10])
        pos += 16  # CFFILE fixed part (date/time/attribs follow the 10 parsed bytes)
        end = data.index(b"\x00", pos)
        encoding = "utf-8" if data[pos - 2] & 0x80 else "cp932"
        name = data[pos:end].decode(encoding, "replace")
        pos = end + 1
        normalized = name.replace("\\", "/")
        # Strip any outer distribution directory. Never use CAB paths as output paths.
        if "19XMLスキーマ/" in normalized:
            key = "19XMLスキーマ/" + normalized.split("19XMLスキーマ/", 1)[1]
            if key.endswith(".xsd"):
                schemas.add(key)
        else:
            key = Path(normalized).name
        if key in wanted:
            if key in members or uoff + size > len(decoded[ifolder]):
                raise CabError(f"duplicate or truncated member: {key}")
            members[key] = bytes(decoded[ifolder][uoff : uoff + size])
    return members, schemas


def download(url: str, dest: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=180) as response:
        partial = dest.with_suffix(".part")
        with partial.open("wb") as stream:
            shutil.copyfileobj(response, stream)
        partial.replace(dest)


# --- Scheduled XSD-revision watcher (#161) -------------------------------------------------------
# The 様式 .xsd is the precise revision signal: spec.py is version-managed so swapping a layout is
# easy, but *detecting* an upstream revision is otherwise manual. ``--check-sha`` fetches the
# official .xsd, compares each 様式 against its pinned SHA256 in manifest.json (the single source
# also asserted by the CI ``etax-xsd`` job — no second copy of the pins), and emits a machine-
# readable report whose ``issues`` list the watcher workflow turns into GitHub issues. The pins live
# only in ``docs/etax/manifest.json``; this code reads them, it never re-records them.


def _drift_issue(form_id: str, xsd_name: str, pinned: str, fetched: str, source_url: str) -> dict:
    """Issue spec for a 様式 whose upstream .xsd no longer matches the pinned SHA256 (a revision)."""
    title = f"[etax-watch] e-Tax XSD revision detected: {form_id}"
    body = (
        f"国税庁の公式 `.xsd` が **{form_id}** ({xsd_name}) でリポジトリの pin と不一致です。"
        "様式改訂の可能性が高いため、レイアウト再生成と pin 更新を確認してください。\n\n"
        "| 項目 | 値 |\n"
        "| --- | --- |\n"
        f"| 様式 (form ID) | `{form_id}` |\n"
        f"| .xsd | `{xsd_name}` |\n"
        f"| pin 済み SHA256 (旧) | `{pinned}` |\n"
        f"| 取得した SHA256 (新) | `{fetched}` |\n"
        f"| 取得元 | {source_url} |\n\n"
        "### 対応\n"
        "1. 適用年分を確認し、必要に応じて `docs/etax/manifest.json` の対象ファイルの SHA256 を更新\n"
        "2. `scripts/etax/build_etax_layout.py` で `src/ai_books/etax/*_layout.json` を再生成し "
        "`sync_web_layouts.py` で web 側へ同期\n"
        "3. `./scripts/test.sh -k etax` (CI `etax-xsd`) で .xtx XSD 検証を pass させる\n\n"
        "_この issue は `.github/workflows/etax-spec-watch.yml` が自動起票しました。_"
    )
    return {"kind": "drift", "key": form_id, "title": title, "body": body}


def _fetch_error_issue(package: str, url: str, error: str) -> dict:
    """Issue spec for a fetch/extract failure — distinct from a SHA mismatch (URL 切れも改訂シグナル)."""
    title = f"[etax-watch] e-Tax XSD fetch failed: {package}"
    body = (
        f"国税庁の公式仕様パッケージ `{package}` の取得/解凍に失敗しました。ネットワーク障害の一過性も"
        "あり得ますが、**URL 変更も改訂シグナル**のため起票します (SHA 不一致とは区別)。\n\n"
        "| 項目 | 値 |\n"
        "| --- | --- |\n"
        f"| パッケージ | `{package}` |\n"
        f"| URL | {url} |\n"
        f"| エラー | `{error}` |\n\n"
        "### 対応\n"
        "1. 取得元 <https://www.e-tax.nta.go.jp/shiyo/ksk2/ksk2_shiyo3.htm> を確認 (URL/版の変更有無)\n"
        "2. URL が変わっていれば `docs/etax/manifest.json` の `packages[].url` を更新\n"
        "3. 一過性であれば `workflow_dispatch` で再実行し green を確認のうえクローズ\n\n"
        "_この issue は `.github/workflows/etax-spec-watch.yml` が自動起票しました。_"
    )
    return {"kind": "fetch_error", "key": package, "title": title, "body": body}


def plan_issues(report: dict) -> list[dict]:
    """Pure transform: a drift report → the GitHub issues that should be (de-duplicated then) opened.

    Kept side-effect free so the dedupe/create step in the workflow stays a thin gh wrapper and the
    title/body wording is unit-testable without any network or ``gh``.
    """
    issues: list[dict] = []
    for form in report.get("forms", []):
        if form.get("status") == "mismatch":
            issues.append(
                _drift_issue(
                    form["form_id"],
                    form["xsd"],
                    form["expected_sha256"],
                    form["actual_sha256"],
                    form.get("source_url", ""),
                )
            )
    for revision in report.get("revisions", []):
        form_id = revision["form_id"]
        issues.append(
            {
                "kind": "revision",
                "key": form_id,
                "title": f"[etax-watch] e-Tax XSD newer version: {revision['latest']}",
                "body": (
                    f"{form_id} の固定版 `{revision['pinned']}` より新しい `{revision['latest']}` が"
                    f"一括版に含まれます。適用年分を確認してください。\n\n{revision['source_url']}"
                ),
            }
        )
    unpinned = [item for item in report.get("dependencies", []) if item["status"] == "unpinned"]
    if unpinned:
        issues.append(
            {
                "kind": "missing_pin",
                "key": "manifest",
                "title": "[etax-watch] e-Tax spec missing SHA256 pins",
                "body": "一括版の実測値を確認してください。\n\n"
                + "\n".join(f"- {item['file']} `{item['actual_sha256']}`" for item in unpinned),
            }
        )
    for item in report.get("dependencies", []):
        if item["status"] == "mismatch":
            issues.append(
                {
                    "kind": "drift",
                    "key": item["file"],
                    "title": f"[etax-watch] e-Tax spec checksum changed: {item['file']}",
                    "body": f"{item['file']} の SHA256 を確認してください。\n旧 `{item['expected_sha256']}`\n新 `{item['actual_sha256']}`\n{item['source_url']}",
                }
            )
    for err in report.get("fetch_errors", []):
        issues.append(_fetch_error_issue(err["package"], err["url"], err["error"]))
    return issues


def _latest_schema(pinned: str, schemas: set[str]) -> str | None:
    prefix, version = pinned.rsplit("-", 1)
    pattern = re.compile(re.escape(prefix) + r"-([0-9]+)\.xsd")
    current = int(version.removesuffix(".xsd"))
    candidates = [(int(m[1]), path) for path in schemas if (m := pattern.fullmatch(path))]
    number, path = max(candidates, default=(current, pinned))
    return Path(path).name if number > current else None


def _inspect(
    out_dir: Path, manifest: dict, *, simulate_drift: bool = False, refresh: bool = False
) -> tuple[dict, dict[str, bytes]]:
    out_dir.mkdir(parents=True, exist_ok=True)
    (pkg,) = manifest["packages"]
    forms = manifest["青色申告決算書_forms"]
    dependencies = manifest["general_sha256"] | manifest["workbook_sha256"]
    wanted = set(dependencies) | {form["xsd"] for form in forms}
    report: dict = {"forms": [], "dependencies": [], "revisions": [], "fetch_errors": []}
    cab_path = out_dir / pkg["file"]
    try:
        if refresh or not cab_path.exists():
            download(pkg["url"], cab_path)
        members, schemas = extract_cab(cab_path, wanted)
    except Exception as exc:
        members, schemas = {}, set()
        error = f"{type(exc).__name__}: {exc}"
    else:
        missing = wanted - members.keys()
        error = "not found in package: " + ", ".join(sorted(missing)) if missing else ""
    if error:
        report["fetch_errors"].append({"package": pkg["file"], "url": pkg["url"], "error": error})

    def compare(path: str, pin: str | None) -> dict:
        if path not in members:
            return {"status": "skipped"}
        actual = hashlib.sha256(members[path]).hexdigest()
        status = "match" if actual == pin else "mismatch"
        return {
            "status": status if pin else "unpinned",
            "expected_sha256": pin,
            "actual_sha256": actual,
            "source_url": pkg["url"],
        }

    for form in forms:
        path = form["xsd"]
        item = {"form_id": form["form_id"], "xsd": Path(path).name}
        pin = "0" * 64 if simulate_drift else form["xsd_sha256"]
        report["forms"].append({**item, **compare(path, pin)})
        if latest := _latest_schema(path, schemas):
            report["revisions"].append(
                {
                    "form_id": form["form_id"],
                    "pinned": item["xsd"],
                    "latest": latest,
                    "source_url": pkg["url"],
                }
            )
    for path, pin in dependencies.items():
        report["dependencies"].append({"file": path, **compare(path, pin)})
    report["issues"] = plan_issues(report)
    # Newer versions do not invalidate the selected tax year's files.
    report["ok"] = not error and all(
        item["status"] == "match" for item in report["forms"] + report["dependencies"]
    )
    return report, members


def check_sha(out_dir: Path, manifest: dict, *, simulate_drift: bool = False) -> dict:
    """Always fetch a fresh index for the watcher, even on a reused output directory."""
    report, _ = _inspect(out_dir, manifest, simulate_drift=simulate_drift, refresh=True)
    return report


def prepare(out_dir: Path, manifest: dict, *, no_verify: bool = False) -> None:
    report, members = _inspect(out_dir, manifest)
    if report["fetch_errors"]:
        raise SystemExit(report["fetch_errors"][0]["error"])
    for item in report["forms"] + report["dependencies"]:
        name = item.get("xsd") or item["file"]
        print(f"{item['status']:>8}  {name}  sha256={item['actual_sha256']}")
    if not report["ok"]:
        if not no_verify:
            raise SystemExit("SHA256 mismatch or missing pin (see docs/etax/manifest.json)")
        print("WARNING: SHA256 verification disabled")

    extracted = out_dir / "extracted"
    extracted.mkdir(parents=True, exist_ok=True)
    schema_dir = out_dir / SCHEMA_DIRNAME
    for path, content in members.items():
        if path.endswith(".xsd"):
            dest = schema_dir / Path(path).parent.name / Path(path).name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
        if path in manifest["workbook_sha256"] or "/shotoku/" in path:
            (extracted / Path(path).name).write_bytes(content)
    for form_id, (schema_file, group) in SCHEMA_FORMS.items():
        wrapper = _wrapper_schema(form_id, schema_file, group)
        (schema_dir / f"{form_id.lower()}_doc.xsd").write_text(wrapper, encoding="utf-8")


def _run_check_sha(args: argparse.Namespace, manifest: dict) -> None:
    args.out.mkdir(parents=True, exist_ok=True)
    report = check_sha(args.out, manifest, simulate_drift=args.simulate_drift)
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report:
        args.report.write_text(payload + "\n", encoding="utf-8")
    for form in report["forms"]:
        print(f"{form['status']:>8}  {form['form_id']}  {form['xsd']}")
    for item in report["dependencies"]:
        if item["status"] != "match":
            print(f"{item['status']:>8}  {item['file']}  {item.get('actual_sha256', '')}")
    for revision in report["revisions"]:
        print(f"   newer  {revision['pinned']} -> {revision['latest']}")
    for err in report["fetch_errors"]:
        print(f"fetch-err  {err['package']}: {err['error']}")
    print(f"\n{len(report['issues'])} issue(s) to open; ok={report['ok']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path, help="cache/extract directory")
    parser.add_argument("--no-verify", action="store_true", help="skip SHA256 verification")
    parser.add_argument(
        "--check-sha",
        action="store_true",
        help="watcher (#161): diff each 様式 .xsd against its pinned SHA256; emit a drift report",
    )
    parser.add_argument(
        "--report", type=Path, help="with --check-sha: write the drift report JSON to this path"
    )
    parser.add_argument(
        "--simulate-drift",
        action="store_true",
        help="with --check-sha: force every 様式 to mismatch (dry-run the issue-creation path)",
    )
    args = parser.parse_args()

    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))

    if args.check_sha:
        _run_check_sha(args, manifest)
        return

    prepare(args.out, manifest, no_verify=args.no_verify)
    print(f"\ndone. spec workbooks/xsd under {args.out / 'extracted'}")
    print(f"      .xsd validation tree under {args.out / SCHEMA_DIRNAME} (#79)")
    print(
        "next: python scripts/etax/build_field_catalog.py "
        f"--spec-dir {args.out / 'extracted'} --out {args.out / 'field_catalog.json'}"
    )
    for form_id, xsd_name in (
        ("KOA210", "KOA210-011.xsd"),
        ("KOA220", "KOA220-008.xsd"),
        ("KOA240", "KOA240-008.xsd"),
    ):
        print(
            "      python scripts/etax/build_etax_layout.py "
            f"--xsd {args.out / 'extracted' / xsd_name} "
            f"--out src/ai_books/etax/{form_id.lower()}_layout.json"
        )


if __name__ == "__main__":
    main()
