# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: GPL-2.0-only

"""
The options of the pretty-printers, the format, the indent and hexadecimal, which
print the same in every target, and the names that several runs of capi_pp share
"""

import json
import os
import struct
import subprocess
import sys

import pytest
import yaml

from tests.conftest import (
    BITS,
    needs_cargo,
    needs_cc,
    needs_cython,
    needs_go,
    needs_zig,
)
from tests.test_go import program, run_go
from tests.test_rust import run_with_crate
from tests.test_zig import run_zig
from yace.compiler import process
from yace.targets.cpp.target import CXXFLAGS

OPTS = BITS + (
    "#include <stdbool.h>\n"
    "/** E */\nenum api_e { API_E_NEG = -2, API_E_POS = 1 };\n"
    "/** In */\nstruct api_in {\n\tint16_t a; ///< A\n\tuint8_t b[2]; ///< B\n};\n"
    "/** O */\nstruct api_o {\n"
    "\tuint64_t u; ///< U\n\tint64_t i; ///< I\n"
    "\tstruct api_status one; ///< One\n\tstruct api_status many[1]; ///< Many\n"
    "\tstruct api_in in; ///< In\n\tstruct api_in ins[2]; ///< Ins\n"
    "\tfloat f; ///< F\n\tenum api_e e; ///< E\n\tuint8_t z; ///< Zero\n"
    "\tbool t; ///< T\n\tuint8_t pad[2]; ///< Padding @reserved\n"
    "\tuint32_t tail; ///< Tail\n};\n"
)

STATUS = struct.pack("<H6xQ", 0x8A05, 0x8000000100000002)
DATA = (
    struct.pack("<Qq", 2**64 - 1, -(2**63))
    + STATUS * 2
    + struct.pack("<hBB", -26, 0, 255)
    + struct.pack("<hBBhBB", 1, 2, 3, -4, 5, 6)
    + struct.pack("<fiB?2xI4x", 1.5, -2, 0, True, 10)
)

PARTS = "val: 0x8a05, type: 0x5, delay: 0xa, dnr: 0x1"
WIDE = "val: 0x8000000100000002, low: 0x2, top: 0x1"


def quoted(line: str) -> str:
    """'line', a mapping of YAML, as JSON with the integers as strings"""

    pairs = [pair.split(": ") for pair in line.split(", ")]
    return ", ".join(f'"{key}": "{value}"' for key, value in pairs)


def plain(line: str) -> str:
    """'line', a mapping of YAML, with its keys quoted, as in a list in YAML"""

    pairs = [pair.split(": ") for pair in line.split(", ")]
    return ", ".join(f'"{key}": {value}' for key, value in pairs)


HEX_YAML = (
    "    api_o:\n"
    "      u: 0xffffffffffffffff\n"
    "      i: -0x8000000000000000\n"
    "      one:\n"
    f"        code: {{{PARTS}}}\n"
    f"        wide: {{{WIDE}}}\n"
    f'      many: [{{"code": {{{plain(PARTS)}}}, "wide": {{{plain(WIDE)}}}}}]\n'
    "      in:\n"
    "        a: -0x1a\n"
    "        b: [0x0, 0xff]\n"
    '      ins: [{"a": 0x1, "b": [0x2, 0x3]}, {"a": -0x4, "b": [0x5, 0x6]}]\n'
    "      f: 1.5\n"
    "      e: -0x2\n"
    "      z: 0x0\n"
    "      t: true\n"
    "      tail: 0xa\n"
)
STATUS_JSON = f'{{"code": {{{quoted(PARTS)}}}, "wide": {{{quoted(WIDE)}}}}}'
HEX_JSON = (
    '{"u": "0xffffffffffffffff", "i": "-0x8000000000000000",'
    f' "one": {STATUS_JSON}, "many": [{STATUS_JSON}],'
    ' "in": {"a": "-0x1a", "b": ["0x0", "0xff"]},'
    ' "ins": [{"a": "0x1", "b": ["0x2", "0x3"]}, {"a": "-0x4", "b": ["0x5", "0x6"]}],'
    ' "f": 1.5, "e": "-0x2", "z": "0x0", "t": true, "tail": "0xa"}\n'
)
# A record in hexadecimal and indented, as JSON, which has no indent, and as YAML,
# and null likewise
PRINTED = HEX_JSON + HEX_YAML
NULLS = "null\n    api_o: ~\n"

BYTES = ", ".join(map(str, DATA))


def test_the_hexadecimal_output_reads_as_the_same_values():
    found = yaml.safe_load(HEX_YAML)["api_o"]
    assert found["i"] == -(2**63) and found["ins"][1] == {"a": -4, "b": [5, 6]}
    assert found["many"][0]["code"]["delay"] == 10
    assert json.loads(HEX_JSON)["in"] == {"a": "-0x1a", "b": ["0x0", "0xff"]}


@needs_cc
@pytest.mark.parametrize("form", ["library", "header"])
def test_the_c_printers_take_the_options(parse, tmp_path, form):
    model, _ = parse(OPTS)
    out = tmp_path / "out"
    options = {"capi_pp": {"form": form, "project": "own"}}
    assert process(model, ["capi_pp"], out, include=[tmp_path], options=options) == []

    main = tmp_path / "main.c"
    main.write_text(
        "#include <string.h>\n#include <libapi_pp.h>\n"
        f"static const uint8_t bytes[] = {{{BYTES}}};\n"
        "int\nmain(void)\n{\n\tstruct own_pr_opts opts = {OWN_PR_JSON, 4, true};\n"
        "\tstruct api_o o;\n\n\tmemcpy(&o, bytes, sizeof(o));\n"
        "\tapi_o_pr(&o, &opts);\n\topts.format = OWN_PR_DEF;\n\tapi_o_pr(&o, &opts);\n"
        "\topts.format = OWN_PR_JSON;\n\tapi_o_pr(NULL, &opts);\n"
        "\topts.format = OWN_PR_YAML;\n\tapi_o_pr(NULL, &opts);\n"
        "\tapi_in_pr(&o.in, NULL);\n\treturn 0;\n}\n"
    )
    pp = [str(out / "capi_pp" / "api_pp.c")] if form == "library" else []
    cmd = ["cc", "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-fsanitize=undefined"]
    cmd += ["-I", str(tmp_path), "-I", str(out / "capi_pp"), str(main), *pp]
    subprocess.run([*cmd, "-o", str(tmp_path / "main")], check=True)
    run = subprocess.run([str(tmp_path / "main")], capture_output=True, text=True)
    assert run.returncode == 0 and run.stderr == ""
    assert run.stdout == PRINTED + NULLS + "api_in:\n  a: -26\n  b: [0, 255]\n"


@needs_cc
def test_the_cpp_printers_take_the_options(parse, tmp_path):
    model, _ = parse(OPTS)
    assert process(model, ["cpp"], tmp_path) == []
    main = tmp_path / "main.cpp"
    main.write_text(
        "#include <cstring>\n#include <iostream>\n#include <api.hpp>\n"
        f"static const unsigned char bytes[] = {{{BYTES}}};\n"
        "int main()\n{\n\tstruct api_o o;\n\tstd::memcpy(&o, bytes, sizeof(o));\n"
        "\tstd::cout << api::json(o, true) << api::yaml(o, 4, true);\n}\n"
    )
    cmd = ["c++", *CXXFLAGS, "-I", str(tmp_path / "cpp"), "-I", str(tmp_path / "capi")]
    subprocess.run([*cmd, str(main), "-o", str(tmp_path / "main")], check=True)
    run = subprocess.run([str(tmp_path / "main")], capture_output=True, text=True)
    assert run.stdout == PRINTED


PYTHON_CALLS = (
    "for obj in (o, None):\n"
    "    api.ApiO.pr(obj, api.API_PR_JSON, indent=4, hex=True)\n"
    "    api.ApiO.pr(obj, indent=4, hex=True)\n"
)


def run_python(path, main: str) -> str:
    env = {**os.environ, "PYTHONPATH": str(path)}
    cmd = [sys.executable, "-c", main]
    run = subprocess.run(cmd, capture_output=True, text=True, env=env)
    assert run.returncode == 0, run.stderr
    return run.stdout


def test_the_ctypes_printers_take_the_options(parse, tmp_path):
    model, _ = parse(OPTS)
    assert process(model, ["python"], tmp_path) == []
    main = f"import api\no = api.ApiO.from_buffer_copy({DATA!r})\n{PYTHON_CALLS}"
    assert run_python(tmp_path / "python", main) == PRINTED + NULLS


@needs_cython
def test_the_cython_printers_take_the_options(parse, tmp_path):
    model, _ = parse(OPTS)
    assert process(model, ["cython"], tmp_path) == []
    main = (
        "import api\n"
        "status = api.ApiStatus(code=0x8a05, wide=0x8000000100000002)\n"
        "o = api.ApiO(u=2**64 - 1, i=-2**63, one=status, many=(status,),\n"
        "    **{'in': api.ApiIn(-26, (0, 255))} if hasattr(api.ApiO, 'in') else\n"
        "    {'in_': api.ApiIn(-26, (0, 255))},\n"
        "    ins=(api.ApiIn(1, (2, 3)), api.ApiIn(-4, (5, 6))),\n"
        f"    f=1.5, e=-2, z=0, t=True, tail=10)\n{PYTHON_CALLS}"
    )
    assert run_python(tmp_path / "cython", main) == PRINTED + NULLS


@needs_cargo
def test_the_rust_printers_take_the_options(parse, tmp_path):
    model, _ = parse(OPTS)
    assert process(model, ["rust"], tmp_path) == []
    main = (
        f"use api::*;\nstatic BYTES: [u8; {len(DATA)}] = [{BYTES}];\n"
        "fn main() -> std::io::Result<()> {\n"
        "    let o: ApiO = unsafe {\n"
        "        std::ptr::read_unaligned(BYTES.as_ptr() as *const ApiO)\n    };\n"
        "    let yaml = ApiPrOpts { indent: 4, hex: true, ..Default::default() };\n"
        "    let json = ApiPrOpts { format: API_PR_JSON, ..yaml };\n"
        "    for obj in [Some(&o), None] {\n"
        "        ApiO::pr(obj, json)?;\n        ApiO::pr(obj, yaml)?;\n    }\n"
        "    Ok(())\n}\n"
    )
    assert run_with_crate(tmp_path, main, {"API_NO_LINK": "1"}) == PRINTED + NULLS


@needs_zig
def test_the_zig_printers_take_the_options(parse, tmp_path):
    model, _ = parse(OPTS)
    assert process(model, ["zig"], tmp_path) == []
    calls = "".join(
        f"    try api.ApiO.fpr(&out.interface, {obj}, .{{ {fmt}.indent = 4,"
        " .hex = true });\n"
        for obj in ("&o", "null")
        for fmt in (".format = api.API_PR_JSON, ", "")
    )
    body = (
        f"    const bytes = [_]u8{{ {BYTES} }};\n"
        "    const o = std.mem.bytesToValue(api.ApiO, &bytes);\n"
    )
    assert run_zig(tmp_path, body + calls) == PRINTED + NULLS


@needs_go
def test_the_go_printers_take_the_options(parse, tmp_path):
    model, _ = parse(OPTS)
    assert process(model, ["go"], tmp_path) == []
    main = program(
        f"\to := *(*api.ApiO)(unsafe.Pointer(&[]byte{{{BYTES}}}[0]))\n"
        "\tfor _, obj := range []*api.ApiO{&o, nil} {\n"
        "\t\topts := api.ApiPrOpts{Format: api.API_PR_JSON, Indent: 4, Hex: true}\n"
        "\t\tobj.Fpr(os.Stdout, opts)\n\t\topts.Format = api.API_PR_DEF\n"
        "\t\tobj.Fpr(os.Stdout, opts)\n\t}\n",
        imports=("os", "unsafe"),
    )
    assert run_go(tmp_path, main) == PRINTED + NULLS


@needs_cc
@pytest.mark.parametrize("compiler", ["cc", "c++"])
def test_the_printer_headers_of_a_project_share_the_options(parse, tmp_path, compiler):
    """Two headers of one project and one of another in a single file: each project
    has its own format enum and options, defined once"""

    dirs = []
    for name, project in (("a", "own"), ("b", "own"), ("c", "")):
        text = f"/** S */\nstruct {name}_s {{\n\tint v; ///< V\n}};\n"
        model, _ = parse(text, f"{name}.h")
        out = tmp_path / f"out_{name}"
        options = {"capi_pp": {"form": "header"}}
        if project:
            options["capi_pp"]["project"] = project
        assert (
            process(model, ["capi_pp"], out, include=[tmp_path], options=options) == []
        )
        dirs.append(out / "capi_pp")

    main = tmp_path / ("main.c" if compiler == "cc" else "main.cpp")
    main.write_text(
        "#include <liba_pp.h>\n#include <libb_pp.h>\n#include <libc_pp.h>\n"
        "int\nmain(void)\n{\n\tstruct own_pr_opts own = {OWN_PR_JSON, 0, true};\n"
        "\tstruct c_pr_opts other = {C_PR_JSON, 0, false};\n"
        "\tstruct a_s a = {10};\n\tstruct b_s b = {11};\n\tstruct c_s c = {12};\n\n"
        "\ta_s_pr(&a, &own);\n\tb_s_pr(&b, &own);\n\tc_s_pr(&c, &other);\n"
        "\treturn 0;\n}\n"
    )
    cmd = [compiler, "-Wall", "-Wextra", "-Werror", str(main)]
    cmd += [f"-I{path}" for path in [tmp_path, *dirs]]
    subprocess.run([*cmd, "-o", str(tmp_path / "main")], check=True)
    run = subprocess.run([str(tmp_path / "main")], capture_output=True, text=True)
    assert run.stdout == '{"v": "0xa"}\n{"v": "0xb"}\n{"v": 12}\n'


def test_a_struct_named_as_the_options_is_skipped(parse):
    model, diagnostics = parse(
        "/** O */\nstruct api_pr_opts {\n\tint v; ///< V\n};\n"
        "/** S */\nstruct api_s {\n\tint v; ///< V\n};\n"
    )
    assert [d.rule for d in diagnostics] == ["printer-name"]
    assert "'api_pr_opts' declares struct api_pr_opts" in diagnostics[0].message
    assert [e.name for e in model.entities] == ["api_s"]
