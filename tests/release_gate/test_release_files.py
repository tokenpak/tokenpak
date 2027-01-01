# SPDX-License-Identifier: Apache-2.0
"""The last check of the wheel and the source archive stops each kind of file and text
that must not be published, says only where it is, and stops when it cannot check.
"""

import io
import json
import shutil
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from scripts.release_gate import check_release_files as check
from scripts.release_gate import check_release_leaks as leaks
from scripts.release_gate import public_safety_scan as safety

INFO = "tokenpak-1.0.0.dist-info"
SOURCE = "tokenpak-1.0.0"
MARKER = "leaked-marker"
PERSON = "jane.roe"
# Addresses that may be in the files: of the project, for an example, of a Git remote.
ALLOWED = [f"{name}@{place}" for name, place in (("hello", "tokenpak.ai"), ("you", "example.com"))]
ALLOWED += ["git" + "@github.com:tokenpak/tokenpak.git"]
# Stands in for gitleaks: it writes a finding for each file with the marker.
STAND_IN = """
import json, os, pathlib, sys
assert "PRIVATE_TERMS" not in os.environ
value = lambda name: sys.argv[sys.argv.index(name) + 1]
assert "detect" in sys.argv and "--redact" in sys.argv and pathlib.Path(value("--config")).is_file()
found = [
    {"File": str(path), "RuleID": "marker", "StartLine": number}
    for path in pathlib.Path(value("--source")).iterdir()
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
    if "leaked-marker" in line
]
pathlib.Path(value("--report-path")).write_text(json.dumps(found), encoding="utf-8")
"""


def _wheel(files: dict) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for name, content in files.items():
            if content is None:
                link = zipfile.ZipInfo(name)
                link.external_attr = 0o120777 << 16
                archive.writestr(link, "target")
            else:
                archive.writestr(name, content)
    return data.getvalue()


def _source(files: dict, mode: int = 0o644) -> bytes:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        for name, content in files.items():
            item = tarfile.TarInfo(name)
            item.mode = mode
            if name.endswith("/"):
                item.type = tarfile.DIRTYPE
                archive.addfile(item)
            elif content is None:
                item.type, item.linkname = tarfile.SYMTYPE, "target"
                archive.addfile(item)
            else:
                item.size = len(content)
                archive.addfile(item, io.BytesIO(content))
    return data.getvalue()


def _dist(folder: Path, wheel: dict | None = None, source: dict | None = None) -> Path:
    dist = folder / "dist"
    dist.mkdir()
    package = {"tokenpak/__init__.py": b"VERSION = 1\n"}
    wheel = {**package, f"{INFO}/METADATA": b"Name: tokenpak\n", **(wheel or {})}
    source = {
        f"{SOURCE}/": b"",
        **{f"{SOURCE}/{name}": content for name, content in package.items()},
        f"{SOURCE}/README.md": " or ".join(ALLOWED).encode(),
        f"{SOURCE}/tokenpak.egg-info/PKG-INFO": ALLOWED[-1].encode(),
        **(source or {}),
    }
    (dist / "tokenpak-1.0.0-py3-none-any.whl").write_bytes(_wheel(wheel))
    (dist / "tokenpak-1.0.0.tar.gz").write_bytes(_source(source))
    return dist


def _run(folder: Path, dist: Path, program: str = STAND_IN) -> int:
    (folder / "stand_in.py").write_text(program, encoding="utf-8")
    return check.main([str(dist)], program=(sys.executable, str(folder / "stand_in.py")))


def test_expected_files_pass(tmp_path, capsys) -> None:
    assert _run(tmp_path, _dist(tmp_path)) == 0
    assert "no finding" in capsys.readouterr().out


@pytest.mark.parametrize("archive", ["wheel", "source"])
@pytest.mark.parametrize(
    ("name", "content", "kind"),
    [
        ("tokenpak/_internal/plan.md", b"x\n", "refused file name"),
        ("tokenpak/.codex/config.toml", b"x\n", "refused file name"),
        ("tokenpak/credentials.json", b"{}\n", "refused file name"),
        ("tokenpak/.credentials.json", b"{}\n", "refused file name"),
        ("tokenpak/Auth.json", b"{}\n", "refused file name"),
        ("tokenpak/data/oauth_creds.json", b"{}\n", "refused file name"),
        ("tokenpak/.env", b"x\n", "refused file name"),
        ("tokenpak/.env.local", b"x\n", "refused file name"),
        ("tokenpak/id_ed25519", b"x\n", "refused file name"),
        ("tokenpak/tls.pem", b"x\n", "refused file name"),
        ("tokenpak/monitor.db", b"x\n", "refused file name"),
        ("tokenpak/monitor.db-wal", b"x\n", "refused file name"),
        ("tokenpak/monitor.db.corrupt-1", b"x\n", "refused file name"),
        ("tokenpak/session.jsonl", b"{}\n", "refused file name"),
        ("tokenpak/proxy.log", b"x\n", "refused file name"),
        ("tokenpak/cli.py.bak", b"x\n", "refused file name"),
        ("tokenpak/more.zip", b"x\n", "refused file name"),
        ("notes/plan.md", b"x\n", "unexpected place"),
        ("tokenpak/../plan.md", b"x\n", "unexpected place"),
        ("tokenpak/data.txt", "caf\u00e9".encode("latin-1"), "not readable as text"),
        ("tokenpak/data.txt", b"x" * 5000 + b"\xff\n", "not readable as text"),
        ("tokenpak/data.txt", b"text\0text\n", "not readable as text"),
        ("tokenpak/link.py", None, "link or device"),
        ("tokenpak/__INIT__.py", b"x\n", "second file with this name"),
        (
            "tokenpak/team.md",
            f"a\nask {PERSON}@mail.corp-one.com now\n".encode(),
            "team.md:2: e-mail",
        ),
        ("tokenpak/team.md", f"{PERSON}@corp-one.co.uk\n".encode(), "team.md:1: e-mail"),
        ("tokenpak/team.py", f'BY = "{PERSON}@corp-one.pt"\n'.encode(), "team.py:1: e-mail"),
        ("tokenpak/key.py", b"a\nb\nleaked-marker\n", "key.py:3: key: marker"),
    ],
)
def test_each_finding_stops_the_release(tmp_path, capsys, archive, name, content, kind) -> None:
    place = name if archive == "wheel" else f"{SOURCE}/{name}"
    assert _run(tmp_path, _dist(tmp_path, **{archive: {place: content}})) == 1
    output = capsys.readouterr().out
    assert kind in output and "::error::" in output
    for text in ("corp-one", MARKER):
        assert text not in output


@pytest.mark.parametrize("name", ["leak.txt", "../leak.txt", f"{SOURCE}/leak.txt", "/leak.txt"])
def test_a_file_beside_the_package_stops_the_release(tmp_path, capsys, name) -> None:
    assert _run(tmp_path, _dist(tmp_path, source={name: b"x\n"})) == 1
    assert "unexpected place" in capsys.readouterr().out


def test_an_empty_folder_with_a_refused_name_stops_the_release(tmp_path) -> None:
    dist = _dist(tmp_path, source={f"{SOURCE}/tokenpak/_internal/": b""})
    assert _run(tmp_path, dist) == 1


def test_a_key_is_found_in_the_data_folder_of_the_wheel(tmp_path, capsys) -> None:
    files = {f"{INFO}/{name}": MARKER.encode() for name in ("METADATA", "RECORD")}
    assert _run(tmp_path, _dist(tmp_path, wheel=files)) == 1
    output = capsys.readouterr().out
    assert "METADATA:1: key" in output and "RECORD:1: key" in output


def test_a_name_cannot_write_a_command_for_the_workflow(tmp_path, capsys) -> None:
    dist = _dist(tmp_path, source={f"{SOURCE}/a\n::set-output name=x::y": b"x\n"})
    assert _run(tmp_path, dist) == 1
    assert "\n::set-output" not in capsys.readouterr().out


def test_a_private_term_in_a_file_name_is_hidden(tmp_path, monkeypatch, capsys) -> None:
    # The name of the rule comes from .gitleaks.toml, which a change can edit.
    monkeypatch.setenv("PRIVATE_TERMS", "host: zorbnode\nhost: marker\n")
    files = {"tokenpak/_internal/zorbnode.md": b"x\n", "tokenpak/zorbnode.py": MARKER.encode()}
    assert _run(tmp_path, _dist(tmp_path, wheel=files)) == 1
    output = capsys.readouterr().out
    assert "tokenpak/_internal/********.md: refused file name" in output
    assert "tokenpak/********.py:1: key: ******" in output
    assert "zorbnode" not in output


def test_a_wrong_private_list_stops_the_release(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("PRIVATE_TERMS", "zorbnode\n")
    assert _run(tmp_path, _dist(tmp_path)) == 2
    output = capsys.readouterr().out
    assert "The release files were not checked." in output and "zorbnode" not in output


def _no_wheel(dist: Path) -> None:
    next(dist.glob("*.whl")).unlink()


def _no_source(dist: Path) -> None:
    next(dist.glob("*.tar.gz")).unlink()


def _two_wheels(dist: Path) -> None:
    shutil.copy(next(dist.glob("*.whl")), dist / "tokenpak-2.0.0-py3-none-any.whl")


def _hidden_file(dist: Path) -> None:
    (dist / ".notes").write_text("x")


def _damaged_wheel(dist: Path) -> None:
    next(dist.glob("*.whl")).write_bytes(b"no archive")


def _short_source(dist: Path) -> None:
    path = next(dist.glob("*.tar.gz"))
    path.write_bytes(path.read_bytes()[:60])


def _empty_wheel(dist: Path) -> None:
    next(dist.glob("*.whl")).write_bytes(_wheel({}))


def _empty_source(dist: Path) -> None:
    next(dist.glob("*.tar.gz")).write_bytes(_source({}))


def _no_folder(dist: Path) -> None:
    shutil.rmtree(dist)


@pytest.mark.parametrize(
    "change",
    [
        _no_wheel,
        _no_source,
        _two_wheels,
        _hidden_file,
        _damaged_wheel,
        _short_source,
        _empty_wheel,
        _empty_source,
        _no_folder,
    ],
)
def test_files_that_cannot_be_checked_stop_the_release(tmp_path, capsys, change) -> None:
    dist = _dist(tmp_path)
    change(dist)
    assert _run(tmp_path, dist) == 2
    assert "were not checked" in capsys.readouterr().out


@pytest.mark.parametrize(
    "program",
    [
        "",  # no report
        "raise SystemExit(1)",
        STAND_IN + "raise SystemExit(1)",
        STAND_IN.replace("json.dumps(found)", "''"),
        STAND_IN.replace("json.dumps(found)", "'null'"),
        STAND_IN.replace("json.dumps(found)", "'{}'"),
        STAND_IN.replace("json.dumps(found)", "'[{}]'"),
    ],
)
def test_a_failed_key_scan_stops_the_release(tmp_path, capsys, program) -> None:
    assert _run(tmp_path, _dist(tmp_path), program) == 2
    assert "gitleaks did not finish" in capsys.readouterr().out


def test_a_missing_key_scanner_stops_the_release(tmp_path) -> None:
    assert check.main([str(_dist(tmp_path))], program=(str(tmp_path / "none"),)) == 2


@pytest.mark.skipif(shutil.which("gitleaks") is None, reason="needs gitleaks")
def test_gitleaks_reads_each_file_of_the_archives(tmp_path, capsys) -> None:
    """With the real program: its default rules leave out the data folder of a wheel."""
    value = "gh" + "p_" + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5"
    files = {name: f"x = {value}\n".encode() for name in (f"{INFO}/METADATA", "tokenpak/a.svg")}
    assert check.main([str(_dist(tmp_path, wheel=files))]) == 1
    output = capsys.readouterr().out
    assert "METADATA:1: key" in output and "a.svg:1: key" in output
    assert value not in output


@pytest.mark.skipif(shutil.which("gitleaks") is None, reason="needs gitleaks")
def test_gitleaks_reports_a_clean_package_as_clean(tmp_path, capsys) -> None:
    """With the real program: its report without a finding is a list, and it is read as one."""
    assert check.main([str(_dist(tmp_path))]) == 0
    assert "no finding" in capsys.readouterr().out


# A new line, a tab and other characters as source code, JSON and links write them.
ESCAPES = ["\\n", "\\t", "\\r", "\\r\\n", "\\\\n", "\\x0a", "\\u000a", "\\u003c", "\\0", "\\012"]
ESCAPES += ["\\033[1m", "\\x1b[0;32m", "\\u001B[0m", "\\e[1m", "\x1b[1m", "%20", "%0A", "%3C"]


def _has_address(text: str) -> bool:
    findings, _ = check.check_entries([("wheel", "tokenpak/x.py", text.encode())])
    assert findings in ([], [("wheel", "tokenpak/x.py", 1, "e-mail address")])
    return bool(findings)


@pytest.mark.parametrize(
    "domain",
    ["corp-one.pt", "corp.fm", "corp.xyz", "corp.technology", "corp.museum", "163.com"]
    + ["mail.eu.corp.pt", "CORP.PT", "m\u00fcnchen.de", "corp.xn--p1ai", "corp.local"]
    # Almost an exception, but not one.
    + ["my-example.com", "example.com.pt", "example.pt", "tokenpak.ai", "tokenpak.ai.pt"]
    + ["2x.corp.pt", "2x.png.corp.pt", "v1.corp.pt", "1.0.corp.pt"],
)
def test_an_address_at_any_domain_is_found(domain) -> None:
    address = f"{PERSON}@{domain}"
    for text in (
        "{}",
        '"{}"',
        "<{}>",
        "mailto:{}?subject=x",
        "Ask {}.",
        "({}),",
        "a;{}|b",
        "\\t{}",
    ):
        assert _has_address(text.format(address)), text
    for escape in ESCAPES:
        assert _has_address(f'"Ask:{escape}{address}{escape}now"'), escape
    assert _has_address(f"{PERSON}+x@{domain}") and _has_address(f"?to={PERSON}%40{domain}")
    # An exception in the same line does not hide it.
    assert _has_address(f"{ALLOWED[0]} {address}") and _has_address(f"{address},{ALLOWED[1]}")


def test_an_address_with_an_escape_is_found() -> None:
    domain = "m\u00fcnchen.de"
    for text in (f"{PERSON}@{domain}", f"\u00e9lise@{domain}", f"{PERSON}\\u0040{domain}"):
        assert _has_address(json.dumps(text)) and _has_address(json.dumps(json.dumps(text)))


def test_only_the_whole_address_of_the_project_is_an_exception() -> None:
    for name in (f"{PERSON}.hello", "xhello", "hello+x"):
        assert _has_address(f"{name}@tokenpak.ai")
    assert _has_address("git" + "@corp.pt")


NO_PERSON = (
    [*ALLOWED, *(f'("{address}").' for address in ALLOWED)]
    + ["you" + "@mail.example.org", "you" + "@corp.test", "ssh://git" + "@corp.pt/project"]
    + [f"icon@{name}" for name in ("2x.png", "1.5x-dark.min.svg", "3x.jpeg")]
    + [f"tool@{version}" for version in ("1.0.0-beta.rc.1", "v2.1.0+build.x", "3.12", "4.4.0/a.js")]
    + ["@app.route", "+@pytest.fixture", "'\\n@property.setter'", "x = 1; @app.get", "a@b", "a@b.c"]
    + [
        "swagger-ui-dist@5/swagger-ui.css",
        "BLOCK_ID" + "@vN.tpkb",
        "{name}@{host}.com",
        "@@ -1 +1 @@",
    ]
)


@pytest.mark.parametrize("text", NO_PERSON)
def test_no_address_of_a_person(text) -> None:
    assert not _has_address(text)
    # The letter of an escape is not a part of the word after it or before it.
    for escape in ESCAPES:
        assert not _has_address(f'"Ask:{escape}{text}{escape}now"'), escape


HOME, USERS = "home", "Users"
ROOTS = [
    f"/{HOME}/",
    f"/{USERS}/",
    f"//{HOME}//",
    "/mnt/c" + f"/{USERS}/",
    f"\\/{HOME}\\/",
    f"c:/{USERS.lower()}/",
]
ROOTS += [
    "\\".join(["C:", USERS, ""]),
    "\\\\".join(["C:", USERS, ""]),
    "\\" * 2 + f"host\\{USERS}\\",
]
ROOTS += [("\\" * 4).join(["D:", USERS, ""])]
AFTER = [
    "",
    '"',
    "'",
    "`",
    ",",
    ";",
    ":",
    ".",
    "]",
    ")",
    "}",
    ">",
    "|",
    " x",
    "/x",
    "\\x",
    '\\"',
    "\t",
]


@pytest.mark.parametrize("root", ROOTS)
def test_a_private_home_folder_is_found(root) -> None:
    names = [
        "jroe",
        "jane.roe",
        "j",
        "j\u00fcrgen",
        "_jroe",
        "user1",
        "user.roe",
        "alice",
        "alice-roe",
        "foobar",
    ]
    for text in [f'HOME = "{root}{name}{after}' for name in names for after in AFTER]:
        assert safety.scan_text("tokenpak/x.py", text), text


@pytest.mark.parametrize("root", ROOTS)
def test_a_neutral_home_folder_is_none(root) -> None:
    names = ["user", "you", "me", "foo", "O'Neil", "runner", "tmp", "Public"]
    for text in [f'HOME = "{root}{name}{after}' for name in names for after in AFTER]:
        assert not safety.scan_text("tokenpak/x.py", text), text
    for name in ("<user>", "{name}", "$USER", "%USERNAME%", "...", "*", "(.+)", "[^/]+", '"'):
        assert not safety.scan_text("tokenpak/x.py", f"{root}{name}/x"), name


@pytest.mark.parametrize("root", [ROOTS[0], ROOTS[1], ROOTS[6]])
def test_a_private_home_folder_in_json_is_found(root) -> None:
    # Letters outside ASCII become escapes, also at the start of the name.
    for name in ("jroe", "\u00e9lise", "J\u00fcrgen", "\u674e", "\U00020bb7", "user\u00e9"):
        text = json.dumps({"home": f"{root}{name}", "next": 1})
        assert safety.scan_text("tokenpak/x.json", text), name
        assert safety.scan_text("tokenpak/x.json", json.dumps({"inner": text})), name
    for name in ("u1234", "u00e9x", "xaden"):
        assert safety.scan_text("tokenpak/x.py", f'HOME = r"{root}{name}"'), name


@pytest.mark.parametrize("root", [ROOTS[0], ROOTS[1], ROOTS[6]])
def test_a_neutral_home_folder_in_json_is_none(root) -> None:
    for name in ("user", "<user>", "\u2026", "\u2026/x", "{name}", ""):
        assert not safety.scan_text("tokenpak/x.json", json.dumps({"home": root + name})), name
    # Some programs write < and > as escapes too.
    text = json.dumps({"home": f"{root}<user>"}).replace("<", "\\u003c").replace(">", "\\u003e")
    assert not safety.scan_text("tokenpak/x.json", text)


@pytest.mark.parametrize("archive", ["wheel", "source"])
@pytest.mark.parametrize("root", [ROOTS[0], ROOTS[1], ROOTS[6]])
def test_a_private_home_folder_stops_the_release(tmp_path, capsys, archive, root) -> None:
    place = "tokenpak/x.py" if archive == "wheel" else f"{SOURCE}/tokenpak/x.py"
    dist = _dist(tmp_path, **{archive: {place: f'A = 1\nHOME = r"{root}jroe"\n'.encode()}})
    assert safety.main(["--dist", str(dist), "--profile", "release"]) == 1
    output = capsys.readouterr().out
    assert "tokenpak/x.py,line=2::public-safety[private-path]" in output
    assert "jroe" not in output


@pytest.mark.parametrize("mode", [0o000, 0o200, 0o644])
@pytest.mark.parametrize("scanner", [leaks, safety])
def test_permissions_in_the_archive_hide_no_file(tmp_path, capsys, scanner, mode) -> None:
    # On Linux, Python before 3.14 restores them, also for a folder that nobody can enter.
    dist = _dist(tmp_path)
    files = {f"{SOURCE}/": b"", f"{SOURCE}/tokenpak/": b"", f"{SOURCE}/tokenpak/x.py": b"A = 1\n"}
    (dist / "tokenpak-1.0.0.tar.gz").write_bytes(_source(files, mode))
    profile = ["--profile", "release"] if scanner is safety else []
    assert scanner.main(["--dist", str(dist), *profile]) == 0
    # Two files of the wheel and the one of the source archive.
    output = capsys.readouterr().out
    assert "scanned 3 " in output and "Not scanned" not in output
