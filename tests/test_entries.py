# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: GPL-2.0-only

"""
The flexible arrays whose length a member of the record holds: what the parser
checks, and what the printers print of the entries that follow a record
"""

import json
import os
import struct
import subprocess
import sys

import pytest
import yaml

from tests.conftest import needs_cargo, needs_cc, needs_cython, needs_go, needs_zig
from tests.test_rust import run_with_crate
from yace.compiler import process

# The shapes of xNVMe's log pages: entries counted from one, entries counted from
# zero, and entries of a size that each entry gives
ENTRIES = """#include <stdint.h>
/** A range */
struct __attribute__((packed)) api_range {
	uint16_t id;     ///< Identifier
	uint8_t rsvd[2]; ///< Reserved @reserved
};
/** Counted from one; the array starts in what would be padding */
struct api_list {
	uint32_t n; ///< Number of ranges
	uint8_t k;  ///< Kind
	uint8_t v[]; ///< Values @len_at{n}
};
/** The index of the last */
struct __attribute__((packed)) api_last {
	uint16_t n;           ///< Number of ranges, 0's based
	struct api_range r[]; ///< Ranges @last_at{n}
};
/** A set of ranges */
struct __attribute__((packed)) api_set {
	uint8_t id;           ///< Identifier
	uint8_t nr;           ///< Number of ranges
	struct api_range r[]; ///< Ranges @len_at{nr}
};
/** The sets */
struct __attribute__((packed)) api_sets {
	uint32_t n;     ///< Number of sets
	uint8_t sets[]; ///< Sets @len_at{n} @entry{struct api_set}
};
/**
 * A descriptor that says its size, as bytes that are no range may end it
 *
 * @size_at{size}
 */
struct __attribute__((packed)) api_desc {
	uint16_t size;        ///< Size in bytes
	uint8_t nr;           ///< Number of ranges
	struct api_range r[]; ///< Ranges @len_at{nr}
};
/** The descriptors */
struct __attribute__((packed)) api_descs {
	uint8_t n;       ///< Number of descriptors, 0's based
	uint8_t descs[]; ///< Descriptors @last_at{n} @entry{struct api_desc}
};
/** An element, of a size in dwords @size_at{ndw, 4} */
struct __attribute__((packed)) api_elem {
	uint8_t kind;   ///< Kind
	uint64_t ndw;   ///< Size in dwords
};
/** The elements */
struct __attribute__((packed)) api_elems {
	uint8_t n;       ///< Number of elements
	uint8_t elems[]; ///< Elements @len_at{n} @entry{struct api_elem}
};
/** A name */
struct api_name {
	uint32_t len; ///< Length
	char text[];  ///< Text @len_at{len}
};
"""


def ranges(*ids) -> bytes:
    return b"".join(struct.pack("<HH", i, 0xFFFF) for i in ids)


def shown(*ids) -> list:
    return [{"id": i} for i in ids]


SETS = b"\3\0\0\0" + b"\x07\2" + ranges(1, 2) + b"\x08\0" + b"\x09\1" + ranges(3)
SET_7 = {"id": 7, "nr": 2, "r": shown(1, 2)}
SET_8 = {"id": 8, "nr": 0, "r": []}

DESCS = b"\1" + b"\x0c\0\1" + ranges(1) + b"\xee" * 5 + b"\7\0\1" + ranges(2)
DESC_1 = {"size": 12, "nr": 1, "r": shown(1)}


def elem(kind: int, ndw: int, room: int = 0) -> bytes:
    return struct.pack("<BQ", kind, ndw) + b"\xee" * room


# The record, its bytes, and what is printed: as many entries as the length says, or
# as the bytes hold where they are fewer
CASES = [
    ("list", struct.pack("<IB", 2, 5) + b"\1\2\3", {"n": 2, "k": 5, "v": [1, 2]}),
    ("list", struct.pack("<IB", 9, 5) + b"\1\2\3", {"n": 9, "k": 5, "v": [1, 2, 3]}),
    ("list", struct.pack("<IB", 2, 5), None),
    ("last", b"\0\0" + ranges(4, 5), {"n": 0, "r": shown(4)}),
    ("last", b"\1\0" + ranges(4, 5), {"n": 1, "r": shown(4, 5)}),
    ("last", b"\xff\xff" + ranges(4, 5) + b"\1", {"n": 65535, "r": shown(4, 5)}),
    ("sets", SETS, {"n": 3, "sets": [SET_7, SET_8, {"id": 9, "nr": 1, "r": shown(3)}]}),
    # Cut in the first range of the last set, and in the last range of the first set
    ("sets", SETS[:-1], {"n": 3, "sets": [SET_7, SET_8, {"id": 9, "nr": 1, "r": []}]}),
    ("sets", SETS[:12], {"n": 3, "sets": [{"id": 7, "nr": 2, "r": shown(1)}]}),
    ("sets", SETS[:5], {"n": 3, "sets": []}),
    ("sets", SETS[:3], None),
    ("descs", DESCS, {"n": 1, "descs": [DESC_1, {"size": 7, "nr": 1, "r": shown(2)}]}),
    # Cut in the last range, and in the bytes after the first range
    ("descs", DESCS[:-1], {"n": 1, "descs": [DESC_1, {"size": 7, "nr": 1, "r": []}]}),
    ("descs", DESCS[:10], {"n": 1, "descs": [DESC_1]}),
    # A size with no room for the ranges that the descriptor counts
    (
        "descs",
        b"\1" + b"\7\0\2" + ranges(1) + b"\4\0\1\xee",
        {
            "n": 1,
            "descs": [
                {"size": 7, "nr": 2, "r": shown(1)},
                {"size": 4, "nr": 1, "r": []},
            ],
        },
    ),
    # A size less than the struct, which would not lead to the next
    ("descs", b"\1" + b"\2\0\0" + b"\3\0\0", {"n": 1, "descs": []}),
    ("descs", b"\1" + b"\0\0\0" * 2, {"n": 1, "descs": []}),
    (
        "elems",
        b"\3" + elem(1, 4, 7) + elem(2, 3, 3) + elem(3, 2**64 - 1),
        {
            "n": 3,
            "elems": [
                {"kind": 1, "ndw": 4},
                {"kind": 2, "ndw": 3},
                {"kind": 3, "ndw": 2**64 - 1},
            ],
        },
    ),
    # A size in dwords that wraps around to one that fits
    (
        "elems",
        b"\2" + elem(1, 2**62 + 3, 3) + elem(2, 3),
        {"n": 2, "elems": [{"kind": 1, "ndw": 2**62 + 3}]},
    ),
    ("elems", b"\2" + elem(1, 2, 3) + elem(2, 3), {"n": 2, "elems": []}),
    ("name", b"\3\0\0\0abcd", {"len": 3, "text": "abc"}),
    ("name", b"\7\0\0\0ab", {"len": 7, "text": "ab"}),
]


def assert_printed(text: str):
    """Assert that 'text' is each of CASES, as a YAML document, then each as JSON"""

    documents, lines = text.split("===\n")
    assert list(yaml.safe_load_all(documents)) == [
        {f"api_{name}": value} for name, _, value in CASES
    ]
    assert [json.loads(line) for line in lines.splitlines()] == [c[2] for c in CASES]


@needs_cc
@pytest.mark.parametrize("form", ["library", "header"])
def test_the_c_printers_print_the_entries_that_fit(parse, tmp_path, form):
    model, diagnostics = parse(ENTRIES)
    assert diagnostics == []
    out = tmp_path / "out"
    options = {"capi_pp": {"form": form}}
    assert process(model, ["capi_pp"], out, include=[tmp_path], options=options) == []

    # Each buffer is on the heap and as large as the bytes, for the sanitizer to
    # catch a read past them
    calls = []
    for name, data, _ in CASES:
        chars = ", ".join(map(str, data))
        calls.append(
            f"\t{{\n\t\tstatic const uint8_t bytes[] = {{{chars}}};\n"
            "\t\tvoid *buf = malloc(sizeof(bytes));\n\n"
            "\t\tmemcpy(buf, bytes, sizeof(bytes));\n"
            '\t\tif (format != API_PR_JSON) printf("---\\n");\n'
            f"\t\tapi_{name}_pr(buf, sizeof(bytes), &opts);\n\t\tfree(buf);\n\t}}\n"
        )
    main = tmp_path / "main.c"
    main.write_text(
        "#include <stdlib.h>\n#include <string.h>\n#include <libapi_pp.h>\n"
        f"static void\nprint(uint32_t format)\n{{\n"
        "\tconst struct api_pr_opts opts = {.format = format};\n\n"
        f"{''.join(calls)}}}\n"
        "int\nmain(void)\n{\n\tprint(API_PR_YAML);\n"
        '\tprintf("===\\n");\n\tprint(API_PR_JSON);\n\treturn 0;\n}\n'
    )
    pp = [str(out / "capi_pp" / "api_pp.c")] if form == "library" else []
    cmd = ["cc", "-std=gnu11", "-g", "-Wall", "-Wextra", "-Werror"]
    cmd += ["-fsanitize=address,undefined", "-fno-sanitize-recover=all"]
    cmd += ["-I", str(tmp_path), "-I", str(out / "capi_pp"), str(main), *pp]
    subprocess.run([*cmd, "-o", str(tmp_path / "main")], check=True)
    run = subprocess.run([str(tmp_path / "main")], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert_printed(run.stdout)


def test_the_ctypes_printers_print_the_entries_that_fit(parse, tmp_path):
    model, _ = parse(ENTRIES)
    assert process(model, ["python"], tmp_path) == []
    cases = [(f"Api{name.capitalize()}", data) for name, data, _ in CASES]
    main = (
        "import ctypes, api\n"
        f"CASES = {cases!r}\n"
        "def show(fmt):\n"
        "    for name, data in CASES:\n"
        "        cls = getattr(api, name)\n"
        "        buf = ctypes.create_string_buffer(data, max(len(data), 8))\n"
        "        obj = ctypes.cast(buf, ctypes.POINTER(cls))\n"
        "        if fmt != api.API_PR_JSON: print('---')\n"
        "        cls.pr(obj, fmt, nbytes=len(data))\n"
        "show(api.API_PR_YAML)\nprint('===')\nshow(api.API_PR_JSON)\n"
        "assert api.ApiLast(n=1).to_dict() == {'n': 1, 'r': None}\n"
    )
    env = {**os.environ, "PYTHONPATH": str(tmp_path / "python")}
    run = subprocess.run(
        [sys.executable, "-c", main], capture_output=True, text=True, env=env
    )
    assert run.returncode == 0, run.stderr
    assert_printed(run.stdout)


@needs_cargo
def test_the_rust_printers_print_the_entries_that_fit(parse, tmp_path):
    model, _ = parse(ENTRIES)
    assert process(model, ["rust"], tmp_path) == []
    calls = [
        '    if opts.format != API_PR_JSON { println!("---"); }\n'
        f"    Api{name.capitalize()}::pr_bytes(&{list(data)}, opts)?;\n"
        for name, data, _ in CASES
    ]
    main = (
        "use api::*;\nfn show(format: i32) -> std::io::Result<()> {\n"
        "    let opts = ApiPrOpts { format, ..Default::default() };\n"
        f"{''.join(calls)}    Ok(())\n}}\n"
        "fn main() -> std::io::Result<()> {\n    show(API_PR_YAML)?;\n"
        '    println!("===");\n    show(API_PR_JSON)\n}\n'
    )
    assert_printed(run_with_crate(tmp_path, main, {"API_NO_LINK": "1"}))


@needs_cargo
def test_printing_bytes_as_a_record_with_a_bool_or_a_string_is_unsafe(parse, tmp_path):
    model, _ = parse(
        "#include <stdbool.h>\n#include <stdint.h>\n"
        "/** B */\nstruct api_b {\n\tuint32_t n; ///< N\n\tbool b; ///< B\n"
        "\tuint8_t v[]; ///< V @len_at{n}\n};\n"
        "/** S */\nstruct api_s {\n\tuint64_t n; ///< N\n"
        "\tconst char *v[]; ///< V @len_at{n}\n};\n"
    )
    assert process(model, ["rust"], tmp_path) == []
    source = "".join(p.read_text() for p in (tmp_path / "rust").rglob("bindings.rs"))
    assert source.count("pub unsafe fn fpr_bytes") == 2


@pytest.mark.parametrize(
    "target",
    [
        pytest.param("capi", marks=needs_cc),
        pytest.param("cython", marks=needs_cython),
        pytest.param("cpp", marks=needs_cc),
        pytest.param("zig", marks=needs_zig),
        pytest.param("go", marks=needs_go),
    ],
)
def test_every_other_target_binds_the_records(parse, tmp_path, target):
    model, _ = parse(ENTRIES)
    assert process(model, [target], tmp_path) == []


def test_the_generated_c_header_keeps_the_tags(parse, tmp_path):
    model, _ = parse(ENTRIES)
    process(model, ["capi"], tmp_path / "out")
    header = (tmp_path / "out" / "capi" / "libapi.h").read_text()
    again, diagnostics = parse(header, "again.h")
    assert [
        d.rule for d in diagnostics if d.rule in ("annotation", "flexible-array")
    ] == []
    for name in ("api_list", "api_last", "api_set", "api_sets", "api_name"):
        assert again.find(name).fields == model.find(name).fields
    for name, sized in (("api_desc", ("size", 1)), ("api_elem", ("ndw", 4))):
        for found in (model.find(name), again.find(name)):
            assert (found.sized, found.unit) == sized
            assert "size_at" not in found.doc.brief + found.doc.description


HEAD = "#include <stdint.h>\n/** E */\nstruct api_e {\n\tuint32_t x; ///< X\n};\n"
S = "/** S */\nstruct __attribute__((packed)) api_s {\n\tuint32_t n; ///< N\n"


@pytest.mark.parametrize(
    "member, message",
    [
        ("uint8_t v[]; ///< V @len_at{m}", "which names 'm', no member of the record"),
        (
            "int32_t i; ///< I\n\tuint8_t v[]; ///< V @len_at{i}",
            "not an unsigned integer",
        ),
        ("uint8_t v[4]; ///< V @len_at{n}", "but is no flexible array"),
        ("uint8_t v[]; ///< V @len_at{n} @last_at{n}", "both @len_at and @last_at"),
        ("uint8_t v[]; ///< V @len_at{n} @entry{struct api_x}", "no struct defined"),
        ("uint8_t v[]; ///< V @len_at{n} @entry{struct api_s}", "no struct defined"),
        ("uint8_t v[]; ///< V @len_at{n} @entry{struct api_e}", "is not packed"),
        ("uint32_t v[]; ///< V @len_at{n} @entry{struct api_e}", "array of uint8_t"),
        ("uint8_t v[]; ///< V @entry{struct api_e}", "neither @len_at nor @last_at"),
        (
            "uint8_t v[]; ///< V @len_at{n} @len_at{n}",
            "is in the comment of no function",
        ),
        ("uint8_t v[]; ///< V @len_at", "is in the comment of no function"),
    ],
)
def test_a_tag_that_does_not_fit_is_reported(parse, member, message):
    _, diagnostics = parse(f"{HEAD}{S}\t{member}\n}};\n")
    found = [d.message for d in diagnostics if d.rule == "annotation"]
    assert len(found) == 1 and message in found[0]


@pytest.mark.parametrize(
    "comment, message",
    [
        ("S @size_at{m}", "which names 'm', no member of it"),
        ("S @size_at{i}", "'i' is not an unsigned integer"),
        ("S @size_at{b}", "'b' is not an unsigned integer"),
        ("S @size_at{n,0}", "the unit '0', which is no number of bytes"),
        ("S @size_at{n,dw}", "the unit 'dw', which is no number of bytes"),
        ("S @size_at{n,}", "the unit '', which is no number of bytes"),
        ("S @size_at", "is in the comment of no struct"),
        ("S @size_at{n} @size_at{n}", "or is given twice"),
    ],
)
def test_a_size_that_does_not_fit_is_reported(parse, comment, message):
    model, diagnostics = parse(
        f"#include <stdint.h>\n/** {comment} */\nstruct api_s {{\n"
        "\tuint32_t n; ///< N\n\tint32_t i; ///< I\n\tuint32_t b : 4; ///< B\n};\n"
    )
    found = [d.message for d in diagnostics if d.rule == "annotation"]
    assert len(found) == 1 and message in found[0]


@pytest.mark.parametrize(
    "text",
    [
        "/** U @size_at{n} */\nunion api_u {\n\tuint32_t n; ///< N\n};\n",
        "/** S */\nstruct api_s {\n\tuint32_t n; ///< N @size_at{n}\n};\n",
        "/** F @size_at{n} */\nint api_f(uint32_t n);\n",
        "/** H @size_at{n} */\nstruct api_h;\n",
    ],
)
def test_a_size_of_what_is_no_struct_is_reported(parse, text):
    _, diagnostics = parse(f"#include <stdint.h>\n{text}")
    found = [d.message for d in diagnostics if d.rule == "annotation"]
    assert len(found) == 1 and "@size_at" in found[0]


def test_a_flexible_array_without_a_length_is_still_reported(parse):
    _, diagnostics = parse(f"{HEAD}{S}\tuint8_t v[]; ///< V\n}};\n")
    assert [d.rule for d in diagnostics] == ["flexible-array"]


def test_the_tags_of_a_member_are_reported_in_the_comment_of_a_function(parse):
    _, diagnostics = parse(
        "#include <stdint.h>\n/**\n * F\n *\n * @arrparam v V @last_at{v_len}\n */\n"
        "int api_f(const int *v, uint32_t v_len);\n"
    )
    assert [d.rule for d in diagnostics] == ["annotation"]
