# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: GPL-2.0-only

import json
import os
import re
import shutil
import subprocess
import sys

import pytest
import yaml

from tests.conftest import (
    HEADERS,
    needs_cargo,
    needs_cc,
    needs_cython,
    needs_go,
    needs_zig,
)
from yace import formatter
from yace.compiler import process
from yace.ir import decls
from yace.targets import target as targets


def test_every_target_checks_with_a_relative_output(parser, tmp_path, monkeypatch):
    """The checks run tools in the output directory, which is given as a
    relative path"""

    model, _ = parser.parse(HEADERS / "valid.h")
    monkeypatch.chdir(tmp_path)
    installed = sorted(targets.targets())
    failures = process(model, installed, "out", include=[HEADERS])
    assert [
        f for f in failures if "toolchain" not in f and "no compiler" not in f
    ] == []
    assert os.path.isdir(tmp_path / "out")


def formattable():
    """The targets whose formatters are found, as no other is emitted"""

    return [
        name
        for name in sorted(targets.targets())
        if not formatter.missing(targets.load(name).FORMATTERS)
    ]


def emitted(root, seed):
    """Run 'yace --emit' of every target in a process of its own with the hash
    seed 'seed', on a copy of valid.h under 'root'. Return the files written,
    by their path relative to the output directory."""

    include, output = root / "include", root / "out"
    include.mkdir(parents=True)
    shutil.copy(HEADERS / "valid.h", include)
    cmd = [sys.executable, "-m", "yace", "valid.h", "-I", ".", "--no-check"]
    cmd += ["--emit", *formattable(), "--output", str(output)]
    env = {**os.environ, "PYTHONHASHSEED": str(seed)}
    proc = subprocess.run(cmd, cwd=include, env=env, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return {
        str(path.relative_to(output)): path.read_bytes()
        for path in sorted(output.rglob("*"))
        if path.is_file()
    }


def test_every_target_emits_the_same_bytes_in_two_processes(tmp_path):
    """Python orders a set of strings by a hash that differs per process
    unless PYTHONHASHSEED is set, so two emits in one process cannot show
    output that depends on that order. The two processes differ in the hash
    seed and in the paths of the header and the output."""

    first = emitted(tmp_path / "a", 1)
    second = emitted(tmp_path / "elsewhere" / "b", 2)
    assert first
    assert first.keys() == second.keys()
    assert [name for name in first if first[name] != second[name]] == []


def test_every_target_emits_code_as_its_formatters_lay_it_out(parser, tmp_path):
    """Formatting the emitted code again changes no byte of it"""

    model, _ = parser.parse(HEADERS / "valid.h")
    names = formattable()
    assert process(model, names, tmp_path, check=False) == []
    for name in names:
        paths = sorted(p for p in (tmp_path / name).rglob("*") if p.is_file())
        before = [path.read_bytes() for path in paths]
        assert formatter.format_all(targets.load(name).FORMATTERS, paths) == []
        assert [path.read_bytes() for path in paths] == before, name


@needs_go
def test_the_go_target_writes_only_its_own_directory(parser, tmp_path):
    model, _ = parser.parse(HEADERS / "valid.h")
    assert process(model, ["go"], tmp_path, check=False) == []
    assert [path.name for path in tmp_path.iterdir()] == ["go"]
    assert (tmp_path / "go" / "libvalid.h").is_file()


def test_a_packed_record_holding_bit_fields_checks_in_every_target(parse, tmp_path):
    """A packed record holds a record of bit-fields directly and inside a
    union, as xNVMe's records do. Most targets represent the record of
    bit-fields as its bytes."""

    model, _ = parse(
        "#include <stdint.h>\n"
        "/** F */\nstruct api_f {\n\tuint8_t a : 4; ///< A\n"
        "\tuint8_t b : 4; ///< B\n};\n"
        "/** W, aligned to 4 */\nstruct api_w {\n\tuint32_t a : 4; ///< A\n"
        "\tuint32_t b : 28; ///< B\n};\n"
        "/** U */\nunion api_u {\n\tstruct api_f f; ///< F\n"
        "\tuint8_t val; ///< Val\n};\n"
        "/** H */\nstruct __attribute__((packed)) api_h {\n\tuint8_t t; ///< T\n"
        "\tstruct api_f f; ///< F\n\tunion api_u u; ///< U\n\tuint32_t v; ///< V\n"
        "\tstruct api_w w; ///< W\n};\n"
    )
    failures = process(
        model, sorted(targets.targets()), tmp_path / "out", include=[tmp_path]
    )
    assert [
        f for f in failures if "toolchain" not in f and "no compiler" not in f
    ] == []


DOCUMENTED = (
    "#include <stddef.h>\nstruct api_h;\n"
    "/**\n * Open\n *\n * @param[in] name The name\n * @param[out] h Set to it\n"
    " *\n * @return 0 on success, -EINVAL when 'name' is NULL\n *\n"
    " * @note Not thread-safe\n * @see api_close()\n * @errno\n */\n"
    "int api_open(const char *name, struct api_h **h);\n"
    "/**\n * Close\n *\n * @param h The handle\n *\n * @destroys h\n */\n"
    "void api_close(struct api_h *h);\n"
    "/**\n * Count\n *\n * @param h The handle\n *\n * @return How many\n"
    " *\n * @deprecated\n */\n"
    "size_t api_count(const struct api_h *h);\n"
)

# The docs that each idiomatic layer writes for api_open() and api_count()
DOCUMENTED_AS = {
    "cpp": [
        " * @note Not thread-safe\n * @see api_close()\n * @param name The name\n"
        " * @throws std::system_error api_open() returns: 0 on success, -EINVAL",
        "\t * @deprecated\n\t * @return How many\n",
    ],
    "python": [
        "Note: Not thread-safe\n\n    See also: api_close()\n\n    Args:\n"
        "        name: The name\n\n    Raises:\n        OSError: api_open() returns:",
        "Deprecated\n\n        Returns:\n            How many\n",
    ],
    "rust": [
        "/// Note: Not thread-safe\n        ///\n        /// See also: api_close()\n"
        "        ///\n        /// Calls [`super::api_open`].\n        ///\n"
        "        /// # Parameters\n        ///\n        /// * `name`: The name\n"
        "        ///\n        /// # Errors\n        ///\n"
        "        /// api_open() returns:",
        "/// Deprecated\n        ///\n        /// Calls [`super::api_count`].\n"
        "        ///\n        /// # Returns\n        ///\n        /// How many\n",
    ],
    "zig": [
        "/// Note: Not thread-safe\n    ///\n    /// See also: api_close()\n    ///\n"
        "    /// Parameters:\n    ///\n    /// * `name`: The name\n    ///\n"
        "    /// Errors: api_open() returns:",
        "/// Deprecated\n    ///\n    /// Returns How many\n",
    ],
    "go": [
        "// Note: Not thread-safe.\n//\n// See also: api_close().\n//\n// Parameters:\n"
        "//\n//   - name: The name\n//\n// Errors: api_open() returns:",
        "// Deprecated.\n//\n// Returns How many.\n",
    ],
}


def test_every_target_documents_the_call_it_generates(parse, tmp_path):
    model, _ = parse(DOCUMENTED)
    for name, wanted in DOCUMENTED_AS.items():
        if name not in formattable():
            continue
        assert process(model, [name], tmp_path, check=False) == []
        generated = "\n".join(
            path.read_text() for path in (tmp_path / name).iterdir() if path.is_file()
        )
        for text in wanted:
            assert text in generated, name


LISTED = (
    "/**\n * Run\n *\n * It fails with:\n *\n * - -EINTR: interrupted\n"
    " * - -EAGAIN: no resources\n *\n * @return 0\n */\nint api_run(void);\n"
)

LISTED_AS = {
    "capi": " * - -EINTR: interrupted\n * - -EAGAIN: no resources\n",
    "python": "    - -EINTR: interrupted\n    - -EAGAIN: no resources\n",
    "rust": "/// - -EINTR: interrupted\n    /// - -EAGAIN: no resources\n",
    "zig": "/// - -EINTR: interrupted\n/// - -EAGAIN: no resources\n",
    "cpp": " * - -EINTR: interrupted\n * - -EAGAIN: no resources\n",
    "go": "//   - -EINTR: interrupted\n//   - -EAGAIN: no resources\n",
}


def test_every_target_keeps_the_items_of_a_list_on_lines_of_their_own(parse, tmp_path):
    model, _ = parse(LISTED)
    for name, wanted in LISTED_AS.items():
        if name not in formattable():
            continue
        assert process(model, [name], tmp_path, check=False) == []
        generated = "\n".join(
            path.read_text() for path in (tmp_path / name).iterdir() if path.is_file()
        )
        assert wanted in generated, name


def test_every_target_but_capi_pp_builds_an_api_that_declares_its_own_printers(
    parse, tmp_path
):
    from tests.test_cparser import OWN_PRINTERS

    model, _ = parse(OWN_PRINTERS)
    # capi_pp would generate printers with the names of the printers that it includes
    names = [name for name in sorted(targets.targets()) if name != "capi_pp"]
    failures = process(model, names, tmp_path)
    assert [
        f for f in failures if "toolchain" not in f and "no compiler" not in f
    ] == []


def test_every_target_builds_an_api_whose_own_printers_are_tagged_nobind(
    parse, tmp_path
):
    """NOBIND declares three functions tagged @nobind, two of them with the
    names of generated printers and two taking a FILE *. No target binds them,
    and their names do not clash with the generated printers."""
    from tests.test_cparser import NOBIND

    model, _ = parse(NOBIND)
    assert not [e for e in model.entities if isinstance(e, decls.Function)]
    failures = process(
        model, sorted(targets.targets()), tmp_path / "out", include=[tmp_path]
    )
    assert [
        f for f in failures if "toolchain" not in f and "no compiler" not in f
    ] == []


def test_every_target_builds_an_out_array_of_handles(parse, tmp_path):
    """An @arrparam[out] of handle pointers is an array of the pointers, as an
    @arrparam[out] of any other pointer is, and not one handle"""
    from tests.test_idiom import HANDLES

    model, _ = parse(HANDLES)
    failures = process(
        model, sorted(targets.targets()), tmp_path / "out", include=[tmp_path]
    )
    assert [
        f for f in failures if "toolchain" not in f and "no compiler" not in f
    ] == []


RESERVED = (
    "#include <stdint.h>\n"
    "/** Format */\nstruct __attribute__((packed)) api_format {\n"
    "\tuint8_t ds; ///< Data Size, byte 0\n"
    "\tuint8_t rsvd1[14]; ///< Reserved, bytes 14:1 @reserved\n"
    "\tuint8_t at; ///< Attributes, byte 15\n};\n"
    "/** Nothing yet */\nstruct api_none {\n"
    "\tuint32_t rsvd0; ///< Reserved, bytes 3:0 @reserved\n};\n"
    "/** Identify */\nstruct api_idfy {\n"
    "\tuint8_t rsvd0; ///< Reserved, byte 0 @reserved\n"
    "\tuint8_t nf; ///< Number of Formats, byte 1\n"
    "\tuint16_t rsvd2; ///< Reserved, bytes 3:2 @reserved\n"
    "\tstruct api_none none; ///< None, bytes 7:4\n"
    "\tstruct api_format f[2]; ///< Formats, bytes 39:8\n};\n"
)
RESERVED_PRINTED = [
    {"api_format": {"ds": 0, "at": 0}},
    {"api_none": None},
    {"api_idfy": {"nf": 0, "none": None, "f": [{"ds": 0, "at": 0}] * 2}},
]


@pytest.mark.parametrize(
    "target",
    [
        pytest.param("capi", marks=needs_cc),
        "python",
        pytest.param("cython", marks=needs_cython),
        pytest.param("cpp", marks=needs_cc),
        pytest.param("rust", marks=needs_cargo),
        pytest.param("zig", marks=needs_zig),
        pytest.param("go", marks=needs_go),
    ],
)
def test_reserved_members_are_laid_out_and_not_printed(parse, tmp_path, target):
    model, diagnostics = parse(RESERVED)
    assert diagnostics == []
    assert process(model, [target], tmp_path) == []

    printed = (tmp_path / target / "check.yaml").read_text()
    assert list(yaml.safe_load_all(printed)) == RESERVED_PRINTED
    lines = (tmp_path / target / "check.json").read_text().splitlines()
    assert [json.loads(line) for line in lines] == [
        {"ds": 0, "at": 0},
        {},
        {"nf": 0, "none": {}, "f": [{"ds": 0, "at": 0}] * 2},
    ]


def test_the_generated_c_header_keeps_the_reserved_tag(parse, tmp_path):
    model, _ = parse(RESERVED)
    process(model, ["capi"], tmp_path)
    header = (tmp_path / "capi" / "libapi.h").read_text()
    assert re.search(r"rsvd2; +///< Reserved, bytes 3:2 @reserved\n", header)


def test_reserved_on_what_is_no_member_of_a_record_is_reported(parse):
    _, diagnostics = parse(
        "/** S @reserved */\nstruct api_s {\n\tint x; ///< X\n};\n"
        "/** E */\nenum api_e {\n\tAPI_E_A = 1, ///< A @reserved\n};\n"
        "/** F @reserved */\nint api_f(void);\n"
    )
    assert [(d.rule, d.message) for d in diagnostics] == [
        (
            "annotation",
            f"'{name}': @reserved is in the comment of no member of a record",
        )
        for name in ("api_s", "api_e", "api_f")
    ]
