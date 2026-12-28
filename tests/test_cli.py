# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: GPL-2.0-only

import json
import subprocess
import sys

from tests.conftest import HEADERS


def yace(*args):
    return subprocess.run(
        [sys.executable, "-m", "yace", *map(str, args)], capture_output=True, text=True
    )


def test_a_header_in_the_subset_passes(tmp_path):
    proc = yace(HEADERS / "valid.h", "--output", tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "valid.yaml").exists()
    assert (tmp_path / "valid.status").read_text().startswith("Parsed ")


def test_a_diagnostic_fails_the_run_unless_lenient_is_given(tmp_path):
    header = tmp_path / "bad.h"
    header.write_text("struct s { unsigned int a : 3; };\n")

    failed = yace(header, "--output", tmp_path / "failed", "--emit", "capi")
    assert failed.returncode == 1
    assert "bitfield" in failed.stderr
    assert "--lenient" in failed.stderr
    assert (tmp_path / "failed" / "bad.status").exists()
    assert not (tmp_path / "failed" / "capi").exists()

    lenient = yace(
        header, "--output", tmp_path / "lenient", "--emit", "capi", "--lenient"
    )
    assert lenient.returncode == 0, lenient.stderr
    assert "bitfield" in lenient.stderr
    assert (tmp_path / "lenient" / "capi").exists()


def test_notes_do_not_fail_the_run(tmp_path):
    header = tmp_path / "noted.h"
    header.write_text(
        "#define TWICE(x) ((x) * 2)\n"
        "static inline int twice(int x) { return x * 2; }\n"
        '_Static_assert(sizeof(int) == 4, "int");\n'
    )

    proc = yace(header, "--output", tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    status = (tmp_path / "noted.status").read_text().splitlines()
    assert status[0] == "Parsed 0 entities, 0 diagnostics, 3 notes"
    assert all(": note: " in line for line in status[1:])


def test_meta_is_applied(tmp_path):
    meta = tmp_path / "meta.yaml"
    meta.write_text("name: Valid\nprefix: val\nlicense: MIT\n")
    proc = yace(HEADERS / "valid.h", "--output", tmp_path, "--meta", meta)
    assert proc.returncode == 0, proc.stderr
    assert "prefix: val" in (tmp_path / "val.yaml").read_text()


def test_schema_prints_the_json_schema_of_the_ir(tmp_path):
    proc = yace("--schema")
    assert proc.returncode == 0
    assert "Struct" in json.loads(proc.stdout)["$defs"]


def test_an_unknown_target_fails_the_run(tmp_path):
    proc = yace(HEADERS / "valid.h", "--output", tmp_path, "--emit", "nope")
    assert proc.returncode == 1
    assert "no target" in proc.stderr


def test_the_headers_given_are_parsed_as_one_ir(tmp_path):
    a = tmp_path / "api_a.h"
    a.write_text("#pragma once\n/** A */\nstruct api_a {\n\tint n; ///< N\n};\n")
    b = tmp_path / "api_b.h"
    b.write_text(
        '#include "api_a.h"\n/**\n * B\n *\n * @param a A\n * @return N\n */\n'
        "int api_b(struct api_a *a);\n"
    )
    out = tmp_path / "out"
    proc = yace(a, b, "--output", out)

    assert proc.returncode == 0, proc.stderr
    assert sorted(p.name for p in out.iterdir()) == ["api_a.status", "api_a.yaml"]
    assert "api_b" in (out / "api_a.yaml").read_text()


def test_the_ir_and_status_are_named_by_the_prefix_of_the_meta(tmp_path):
    a = tmp_path / "api_a.h"
    a.write_text("/** A */\nstruct api_a {\n\tint n; ///< N\n};\n")
    b = tmp_path / "api_b.h"
    b.write_text("/** B */\nstruct api_b {\n\tint n; ///< N\n};\n")
    meta = tmp_path / "meta.yaml"
    meta.write_text("name: libapi\nprefix: api\n")
    out = tmp_path / "out"
    proc = yace(a, b, "--meta", meta, "--output", out)

    assert proc.returncode == 0, proc.stderr
    assert sorted(p.name for p in out.iterdir()) == ["api.status", "api.yaml"]


def test_headers_including_nothing_pass_and_build(tmp_path):
    a = tmp_path / "api_a.h"
    a.write_text("/** A */\nstruct api_a {\n\tuint64_t n; ///< N\n};\n")
    b = tmp_path / "api_b.h"
    b.write_text(
        "/**\n * B\n *\n * @param a A\n * @return N\n */\n"
        "size_t api_b(struct api_a *a);\n"
    )
    out = tmp_path / "out"
    proc = yace(a, b, "--output", out, "--emit", "capi")

    assert proc.returncode == 0, proc.stderr


def test_a_prelude_supplies_what_the_headers_do_not_include(tmp_path):
    header = tmp_path / "api_v.h"
    header.write_text(
        "/**\n * V\n *\n * @param f F\n * @param iov Vector\n * @return N\n */\n"
        "ssize_t api_v(FILE *f, const struct iovec *iov);\n"
    )
    out = tmp_path / "out"
    preludes = ["--prelude", "stdio.h", "--prelude", "sys/uio.h"]
    proc = yace(header, "--output", out, *preludes, "--emit", "capi", "--lenient")

    assert proc.returncode == 0, proc.stderr
    assert "parse-error" not in proc.stderr
    assert "'FILE' is declared outside the headers" in proc.stderr
    assert "'struct iovec' is declared outside the headers" in proc.stderr


def test_toolchains_are_those_the_checks_build_with(monkeypatch):
    monkeypatch.setenv("GO", "/nonexistent/go")
    monkeypatch.setenv("CC", sys.executable)

    proc = yace("--toolchains")
    assert proc.returncode == 0, proc.stderr
    found = json.loads(proc.stdout)
    targets = {"capi", "capi_pp", "cpp", "cython", "go", "python", "rust", "zig"}
    assert set(found) == targets
    assert all(found[name] for name in found)
    go = found["go"][0]
    assert (go["env"], go["command"], go["present"]) == ("GO", "/nonexistent/go", False)
    cc = found["capi"][0]
    assert cc["present"] and cc["command"] == cc["path"] == sys.executable
    assert cc["version"].startswith("Python ")

    assert set(json.loads(yace("--toolchains", "--emit", "go").stdout)) == {"go"}


def test_a_check_without_its_toolchain_fails_naming_it(tmp_path, monkeypatch):
    monkeypatch.setenv("CXX", "/nonexistent/c++")
    header = tmp_path / "one.h"
    header.write_text("/** One @return 1 */\nint one_get(void);\n")
    meta = tmp_path / "meta.yaml"
    meta.write_text("name: one\nprefix: one\n")

    proc = yace(header, "--meta", meta, "--output", tmp_path, "--emit", "cpp")
    assert proc.returncode == 1
    assert "cpp: no C++ compiler ('/nonexistent/c++'); set CXX" in proc.stderr


def test_a_missing_header_that_yace_includes_stops_the_run_before_any_output(tmp_path):
    """A header that yace includes can be missing, as 'stdbool.h' is where
    clang's own headers are not found. Parsing without it would guess every
    layout, and the bindings would build with the wrong layouts."""

    header = tmp_path / "api_m.h"
    header.write_text("/** M */\nstruct api_m { bool b; };\n")
    out = tmp_path / "out"
    proc = yace(
        header, "--output", out, "--prelude", "yace_nowhere.h", "--emit", "capi"
    )

    assert proc.returncode == 1
    assert "'yace_nowhere.h' file not found. yace includes this header" in proc.stderr
    assert not (out / "capi").exists()


def test_a_target_option_reaches_its_target(tmp_path):
    proc = yace(
        HEADERS / "valid.h",
        "--output",
        tmp_path,
        "--emit",
        "capi_pp",
        "--target-option",
        "capi_pp.form=header",
        "--no-check",
    )
    assert proc.returncode == 0, proc.stderr
    assert not (tmp_path / "capi_pp" / "valid_pp.c").exists()
    assert "static inline" in (tmp_path / "capi_pp" / "libvalid_pp.h").read_text()


def test_a_target_option_not_taken_is_an_error_before_parsing(tmp_path):
    for option, error in [
        ("capi_pp.form", "is not <target>.<key>=<value>"),
        (
            "capi_pp.shape=header",
            "capi_pp takes no option 'shape'; takes: form, project",
        ),
        ("capi_pp.form=both", "capi_pp.form is one of library, header, not 'both'"),
        ("capi_pp.project=a-b", "capi_pp.project is a C identifier, not 'a-b'"),
        ("capi.form=header", "capi takes no option 'form'; takes: none"),
        ("rust.form=header", "options of targets not emitted: rust"),
    ]:
        args = ["--emit", "capi_pp", "capi", "--target-option", option]
        proc = yace(HEADERS / "valid.h", "--output", tmp_path, *args)
        assert proc.returncode == 1, option
        assert error in proc.stderr, proc.stderr
    assert not (tmp_path / "valid.yaml").exists()


def test_an_ir_whose_meta_names_no_function_as_errmsg_fails_the_run(tmp_path):
    header = tmp_path / "api.h"
    header.write_text("/** The message */\nconst char *api_errmsg(void);\n")
    meta = tmp_path / "meta.yaml"
    meta.write_text("name: api\nprefix: api\nerrmsg: api_errmsg\n")
    proc = yace(header, "--output", tmp_path, "--meta", meta)
    assert proc.returncode == 0, proc.stderr

    ir = tmp_path / "api.yaml"
    ir.write_text(ir.read_text().replace("errmsg: api_errmsg", "errmsg: api_nope"))
    proc = yace(ir, "--output", tmp_path / "out", "--emit", "capi", "--no-check")
    assert proc.returncode == 1
    assert "meta: 'errmsg' names 'api_nope', which is no function" in proc.stderr
    assert not (tmp_path / "out" / "capi").exists()

    meta.write_text("name: api\nprefix: api\nerrmsg: api_nope\n")
    proc = yace(header, "--output", tmp_path, "--meta", meta)
    assert proc.returncode == 1
    assert "meta: 'errmsg' names 'api_nope', which is no function" in proc.stderr


def test_the_cpp_target_takes_the_standard_as_an_option(tmp_path):
    args = [HEADERS / "valid.h", "--emit", "cpp", "--no-check"]
    proc = yace(*args, "--output", tmp_path / "20")
    assert proc.returncode == 0, proc.stderr
    assert "#include <span>" in (tmp_path / "20" / "cpp" / "valid.hpp").read_text()

    option = ["--target-option", "cpp.std=c++17"]
    proc = yace(*args, "--output", tmp_path / "17", *option)
    assert proc.returncode == 0, proc.stderr
    assert "#include <span>" not in (tmp_path / "17" / "cpp" / "valid.hpp").read_text()

    option = ["--target-option", "cpp.std=c++14"]
    proc = yace(*args, "--output", tmp_path / "14", *option)
    assert proc.returncode == 1
    assert "cpp.std is one of c++20, c++17, not 'c++14'" in proc.stderr
