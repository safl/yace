# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: GPL-2.0-only

"""
The strings that the pretty-printers print: a byte that is not UTF-8, as a drive may
have in its serial number, leaves the YAML and the JSON valid in every target
"""

import json
import os
import subprocess
import sys

import yaml

from tests.conftest import needs_cargo, needs_cc, needs_cython, needs_go, needs_zig
from tests.test_go import program, run_go
from tests.test_rust import run_with_crate
from tests.test_zig import run_zig
from yace.compiler import process

HEADER = """#include <stdint.h>
/** An identification */
struct api_id {
	char sn[12]; ///< Serial number
	const char *mn; ///< Model number
};
"""

# The bytes of a string, and the text printed for them
TEXTS = [
    (b"plain", "plain"),
    (b"A\xe9B", "A\u00e9B"),
    (b"\xc3\xa9\xe2\x82\xac\xf0\x9f\x98\x80", "\u00e9\u20ac\U0001f600"),
    # Continuation bytes alone, and characters cut by a letter or by the end
    (b"\x80\xbf|\xe2\x82|\xf0\x9f", "\x80\xbf|\u00e2\x82|\u00f0\x9f"),
    # The array has room for the first two bytes of the last character
    (b"0123456789\xe2\x82", "0123456789\u00e2\x82"),
    # Overlong, a surrogate, past U+10FFFF, and bytes that start no character
    (b"\xc0\xaf\xe0\x80\xaf", "\u00c0\u00af\u00e0\x80\u00af"),
    (b"\xed\xa0\x80\xf4\x90\x80\x80", "\u00ed\u00a0\x80\u00f4\x90\x80\x80"),
    (b"\xf5\xff\xfe", "\u00f5\u00ff\u00fe"),
    # UTF-8 that YAML does not allow unescaped
    (b"\xc2\x80\xef\xbf\xbe\x7f\x01", "\x80\ufffe\x7f\x01"),
    (b'"\\\t', '"\\\t'),
]


def assert_printed(out: bytes):
    """Assert that 'out' is each of TEXTS as YAML, then each as JSON"""

    documents, lines = out.decode().split("===\n")
    records = [{"sn": text, "mn": text} for _, text in TEXTS]
    assert list(yaml.safe_load_all(documents)) == [{"api_id": r} for r in records]
    assert [json.loads(line) for line in lines.splitlines()] == records


def literal(data: bytes) -> str:
    """'data' as a string literal of C, C++ and Go, in octal"""

    return '"' + "".join(f"\\{byte:03o}" for byte in data) + '"'


def run(cmd, **kwargs) -> bytes:
    done = subprocess.run(cmd, capture_output=True, **kwargs)
    assert done.returncode == 0, done.stderr.decode()
    return done.stdout


@needs_cc
def test_c(parse, tmp_path):
    model, _ = parse(HEADER)
    options = {"capi_pp": {"form": "header"}}
    done = process(model, ["capi_pp"], tmp_path, include=[tmp_path], options=options)
    assert done == []
    texts = ", ".join(literal(data) for data, _ in TEXTS)
    (tmp_path / "main.c").write_text(
        "#include <stdlib.h>\n#include <string.h>\n#include <libapi_pp.h>\n"
        f"static const char *texts[] = {{{texts}}};\n"
        "static void print(uint32_t format)\n{\n"
        "\tstruct api_pr_opts opts = {format, 0, false};\n"
        "\tfor (size_t i = 0; i < sizeof(texts) / sizeof(*texts); ++i) {\n"
        "\t\tstruct api_id id = {.mn = texts[i]};\n"
        "\t\tmemcpy(id.sn, texts[i], strnlen(texts[i], sizeof(id.sn)));\n"
        '\t\tif (format != API_PR_JSON) printf("---\\n");\n'
        "\t\tapi_id_pr(&id, &opts);\n\t}\n}\n"
        "int main(void)\n{\n\tprint(API_PR_YAML);\n"
        '\tprintf("===\\n");\n\tprint(API_PR_JSON);\n\treturn 0;\n}\n'
    )
    cmd = ["cc", "-std=gnu11", "-Wall", "-Wextra", "-Werror"]
    cmd += ["-fsanitize=address,undefined", "-fno-sanitize-recover=all"]
    cmd += ["-I", str(tmp_path), "-I", str(tmp_path / "capi_pp")]
    run([*cmd, str(tmp_path / "main.c"), "-o", str(tmp_path / "main")])
    assert_printed(run([str(tmp_path / "main")]))


@needs_cc
def test_cpp(parse, tmp_path):
    model, _ = parse(HEADER)
    assert process(model, ["cpp"], tmp_path) == []
    texts = ", ".join(literal(data) for data, _ in TEXTS)
    (tmp_path / "main.cpp").write_text(
        "#include <cstring>\n#include <iostream>\n#include <api.hpp>\n"
        f"static const char *texts[] = {{{texts}}};\n"
        "int main()\n{\n\tfor (bool json : {false, true}) {\n"
        '\t\tif (json) std::cout << "===\\n";\n'
        "\t\tfor (const char *text : texts) {\n\t\t\tstruct ::api_id id{};\n"
        "\t\t\tstd::memcpy(id.sn, text, strnlen(text, sizeof(id.sn)));\n"
        "\t\t\tid.mn = text;\n"
        "\t\t\tif (json) std::cout << api::json(id);\n"
        '\t\t\telse std::cout << "---\\n" << api::yaml(id);\n\t\t}\n\t}\n}\n'
    )
    cmd = ["c++", "-std=c++17", "-Wall", "-Wextra", "-Werror"]
    cmd += ["-I", str(tmp_path / "cpp"), "-I", str(tmp_path / "capi")]
    run([*cmd, str(tmp_path / "main.cpp"), "-o", str(tmp_path / "main")])
    assert_printed(run([str(tmp_path / "main")]))


PYTHON = f"""
import api
def show(fmt):
    for data in {[data for data, _ in TEXTS]!r}:
        obj = api.ApiId()
        obj.sn = data[:12]
        obj.mn = data
        if fmt != api.API_PR_JSON: print("---")
        api.ApiId.pr(obj, fmt)
show(api.API_PR_YAML)
print("===")
show(api.API_PR_JSON)
"""


def test_python(parse, tmp_path):
    model, _ = parse(HEADER)
    assert process(model, ["python"], tmp_path) == []
    env = {**os.environ, "PYTHONPATH": str(tmp_path / "python")}
    assert_printed(run([sys.executable, "-c", PYTHON], env=env))


@needs_cython
def test_cython(parse, tmp_path):
    model, _ = parse(HEADER)
    assert process(model, ["cython"], tmp_path) == []
    (built,) = [p for p in (tmp_path / "cython").rglob("api*.so")]
    env = {**os.environ, "PYTHONPATH": str(built.parent)}
    assert_printed(run([sys.executable, "-c", PYTHON], env=env))


@needs_cargo
def test_rust(parse, tmp_path):
    model, _ = parse(HEADER)
    assert process(model, ["rust"], tmp_path) == []
    texts = ", ".join(f"&{list(data + bytes(1))}" for data, _ in TEXTS)
    main = (
        "use api::*;\nfn show(format: i32) -> std::io::Result<()> {\n"
        f"    let texts: &[&[u8]] = &[{texts}];\n"
        "    for text in texts {\n"
        "        let mut id: ApiId = unsafe { std::mem::zeroed() };\n"
        "        for (to, from) in id.sn.iter_mut().zip(text.iter()) {\n"
        "            *to = *from as std::ffi::c_char;\n        }\n"
        "        id.mn = text.as_ptr() as *const std::ffi::c_char;\n"
        '        if format != API_PR_JSON { println!("---"); }\n'
        "        ApiId::pr(Some(&id), ApiPrOpts { format, ..Default::default() })?;\n"
        "    }\n    Ok(())\n}\n"
        "fn main() -> std::io::Result<()> {\n    show(API_PR_YAML)?;\n"
        '    println!("===");\n    show(API_PR_JSON)\n}\n'
    )
    assert_printed(run_with_crate(tmp_path, main, {"API_NO_LINK": "1"}).encode())


@needs_zig
def test_zig(parse, tmp_path):
    model, _ = parse(HEADER)
    assert process(model, ["zig"], tmp_path) == []
    texts = ", ".join(
        '"' + "".join(f"\\x{byte:02x}" for byte in data) + '"' for data, _ in TEXTS
    )
    body = (
        f"    const texts = [_][:0]const u8{{ {texts} }};\n"
        "    for ([_]c_int{ api.API_PR_YAML, api.API_PR_JSON }) |format| {\n"
        '        if (format == api.API_PR_JSON) try out.interface.writeAll("===\\n");\n'
        "        for (texts) |text| {\n"
        "            var id = std.mem.zeroes(api.ApiId);\n"
        "            const len = @min(text.len, id.sn.len);\n"
        "            @memcpy(id.sn[0..len], text[0..len]);\n"
        "            id.mn = text.ptr;\n"
        "            if (format != api.API_PR_JSON)"
        ' try out.interface.writeAll("---\\n");\n'
        "            try api.ApiId.fpr(&out.interface, &id, .{ .format = format });\n"
        "        }\n    }\n"
    )
    assert_printed(run_zig(tmp_path, body).encode())


@needs_go
def test_go(parse, tmp_path):
    model, _ = parse(HEADER)
    assert process(model, ["go"], tmp_path) == []
    texts = ", ".join(literal(data + bytes(1)) for data, _ in TEXTS)
    main = program(
        "\tfor _, format := range []int{api.API_PR_YAML, api.API_PR_JSON} {\n"
        '\t\tif format == api.API_PR_JSON {\n\t\t\tfmt.Println("===")\n\t\t}\n'
        f"\t\tfor _, text := range []string{{{texts}}} {{\n"
        "\t\t\tvar id api.ApiId\n\t\t\tmn := []byte(text)\n"
        "\t\t\tvar pin runtime.Pinner\n\t\t\tpin.Pin(&mn[0])\n"
        "\t\t\tcopy(unsafe.Slice((*byte)(unsafe.Pointer(&id.Sn)), 12), mn)\n"
        "\t\t\tid.Mn = (*byte)(unsafe.Pointer(&mn[0]))\n"
        '\t\t\tif format != api.API_PR_JSON {\n\t\t\t\tfmt.Println("---")\n\t\t\t}\n'
        "\t\t\tid.Fpr(os.Stdout, api.ApiPrOpts{Format: format})\n"
        "\t\t\tpin.Unpin()\n\t\t}\n\t}\n",
        imports=("fmt", "os", "runtime", "unsafe"),
    )
    assert_printed(run_go(tmp_path, main).encode())
