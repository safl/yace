# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: GPL-2.0-only

import errno
import json
import subprocess

import yaml

from tests.conftest import (
    BIT_FIELDS,
    BITS,
    ESCAPED,
    ESCAPED_VALUE,
    HEADERS,
    PACKED,
    PACKED_PRINTED,
    SKIPPED,
    bit_fields_in_c,
    needs_cc,
    needs_zig,
)
from tests.test_capi import SIGNED
from tests.test_rust import (
    BITS_PRINTED,
    BITS_UNION,
    EDGES,
    HANDLE_NAMED_AS_PREFIX,
    doc,
    misindented_docs,
)
from yace.compiler import process
from yace.ir import types

pytestmark = needs_zig


def json_lines(text):
    return [json.loads(line) for line in text.splitlines()]


@needs_cc
def test_the_subset_prints_as_the_c_api_does(parser, tmp_path):
    model, _ = parser.parse(HEADERS / "valid.h")
    assert process(model, ["capi", "zig"], tmp_path) == []

    for fmt, load in (("yaml", yaml.safe_load_all), ("json", json_lines)):
        c_out = (tmp_path / "capi" / f"check.{fmt}").read_text()
        zig_out = (tmp_path / "zig" / f"check.{fmt}").read_text()
        assert list(load(zig_out)) == list(load(c_out))


@needs_cc
def test_floats_print_as_printf_g_does(parse, tmp_path):
    values = [0.1, -2.5e-5, 1e-4, 123456.0, 1234567.0, 1e300, -0.0, 0.5, 99999.95]
    model, _ = parse("/** Values */\nstruct api_f { double d; float f; };\n")
    assert process(model, ["zig"], tmp_path) == []

    main = tmp_path / "main.zig"
    main.write_text(
        'const std = @import("std");\nconst api = @import("api.zig");\n'
        "pub fn main(init: std.process.Init) !void {\n"
        "    var buf: [4096]u8 = undefined;\n"
        "    var out = std.Io.File.stdout().writer(init.io, &buf);\n"
        + "".join(
            f'    try out.interface.print("{{f}}", .{{api.ApiF{{ .d = {v!r},'
            f" .f = @floatCast(@as(f64, {v!r})) }}}});\n"
            for v in values
        )
        + "    try out.interface.flush();\n}\n"
    )
    (tmp_path / "api.zig").write_text((tmp_path / "zig" / "api.zig").read_text())
    cache = str(tmp_path / ".cache")
    zig = subprocess.run(
        ["zig", "run", "-lc", str(main), "--cache-dir", cache]
        + ["--global-cache-dir", cache],
        capture_output=True,
        text=True,
    )
    assert zig.returncode == 0, zig.stderr

    program = tmp_path / "g.c"
    program.write_text(
        "#include <stdio.h>\nint main(void) {\n"
        + "".join(
            f'\tprintf("api_f:\\n  d: %g\\n  f: %g\\n", {v!r}, (double)(float){v!r});\n'
            for v in values
        )
        + "\treturn 0;\n}\n"
    )
    subprocess.run(["cc", str(program), "-o", str(tmp_path / "g")], check=True)
    c = subprocess.run([str(tmp_path / "g")], capture_output=True, text=True).stdout

    assert zig.stdout == c


def test_the_idiomatic_layer_compiles_for_every_kind_of_parameter(parse, tmp_path):
    model, _ = parse(EDGES)
    assert process(model, ["zig"], tmp_path) == []

    module = (tmp_path / "zig" / "api.zig").read_text()
    assert "pub fn open(name: ?[*:0]const u8) anyerror!H {" in module
    assert "pub fn step(self: H, pos: *usize) anyerror!c_int {" in module
    assert "pub const deinit = close;" in module
    assert "/// `cb_context` must live until it has been called, once." in module
    assert "/// `cb_context` must live until the handle is destroyed." in module
    assert misindented_docs(module) == []


def test_strings_with_a_length_are_slices_of_bytes(parse, tmp_path):
    from tests.test_rust import COUNTED

    model, _ = parse(COUNTED)
    assert process(model, ["zig"], tmp_path) == []

    module = (tmp_path / "zig" / "api.zig").read_text()
    assert "pub fn put(buf: []const u8) usize {" in module
    assert "api_put(buf.ptr, @intCast(buf.len))" in module
    assert "pub fn pair(w: []const u8, v: []const c_int) usize {" in module


def test_names_that_clash_in_zig_are_made_distinct(parse, tmp_path):
    model, _ = parse(
        HANDLE_NAMED_AS_PREFIX
        + doc("Self", "@errno")
        + "int api_self(struct api *h);\n"
        + doc("Ret", "@param[out] data D", "@errno")
        + "int api_ret(struct api *h, int *data);\n"
        + doc("Data", "@param[out] ret R", "@errno")
        + "int api_data(struct api *h, int *ret);\n"
    )
    assert process(model, ["zig"], tmp_path) == []

    module = (tmp_path / "zig" / "api.zig").read_text()
    assert "pub const ApiHandle = struct {" in module
    assert "pub fn self_(self: ApiHandle) anyerror!void {" in module


def test_a_layout_other_than_recorded_fails_the_check(parser, tmp_path):
    model, _ = parser.parse(HEADERS / "valid.h")
    model.find("valid_point").size = 12

    failures = process(model, ["zig"], tmp_path)
    assert failures and "building the check failed" in failures[0]


def test_a_layout_of_bit_fields_other_than_recorded_fails_the_check(parse, tmp_path):
    """The module declares a record of bit-fields as an array of its recorded
    size in bytes, aligned to its recorded alignment. Zig pads the size to a
    multiple of the alignment, so a recorded size of 6 at alignment 4 fails."""

    model, _ = parse(
        "#include <stdint.h>\n/** W */\nstruct api_w {\n"
        "\tuint32_t a : 4; ///< A\n\tuint32_t b : 28; ///< B\n};\n"
    )
    assert process(model, ["zig"], tmp_path / "recorded") == []
    check = (tmp_path / "recorded" / "zig" / "api_check.zig").read_text()
    assert "std.debug.assert(@sizeOf(api.ApiW) == 4);" in check
    assert "std.debug.assert(@alignOf(api.ApiW) == 4);" in check

    model.find("api_w").size = 6
    failures = process(model, ["zig"], tmp_path / "other")
    assert failures and "building the check failed" in failures[0]


def test_string_defines_keep_their_value(parse, tmp_path):
    model, _ = parse(ESCAPED)
    assert process(model, ["zig"], tmp_path) == []

    main = tmp_path / "main.zig"
    main.write_text(
        'const std = @import("std");\nconst api = @import("api.zig");\n'
        "pub fn main(init: std.process.Init) !void {\n"
        "    try std.Io.File.stdout().writeStreamingAll(init.io, api.API_S);\n}\n"
    )
    (tmp_path / "api.zig").write_text((tmp_path / "zig" / "api.zig").read_text())
    cache = str(tmp_path / ".cache")
    run = subprocess.run(
        ["zig", "run", "-lc", str(main), "--cache-dir", cache]
        + ["--global-cache-dir", cache],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr
    assert run.stdout == ESCAPED_VALUE


@needs_cc
def test_shared_counts_handles_as_arguments_and_constructors_without_errno_work(
    parse, tmp_path
):
    from tests.test_rust import MORE, MORE_C

    model, _ = parse(MORE)
    assert process(model, ["zig"], tmp_path) == []
    (tmp_path / "impl.c").write_text(MORE + MORE_C)
    (tmp_path / "api.zig").write_text((tmp_path / "zig" / "api.zig").read_text())
    main = tmp_path / "main.zig"
    main.write_text(
        'const std = @import("std");\nconst api = @import("api.zig");\n'
        "pub fn main() !void {\n"
        "    const h = try api.H.open();\n"
        "    try h.copy(api.H.make().?);\n"
        "    const a = [_]c_int{ 1, 2 };\n"
        "    const b = [_]c_int{ 3, 4 };\n"
        "    var buf: [2]c_int = undefined;\n"
        "    const mapped = try api.map(&a, &buf);\n"
        '    std.debug.print("{} {} {s}\\n", .{ api.dot(&a, &b), mapped[1],'
        " (try h.label()).? });\n"
        "}\n"
    )
    cache = str(tmp_path / ".cache")
    run = subprocess.run(
        ["zig", "run", str(main), str(tmp_path / "impl.c"), "-lc"]
        + ["--cache-dir", cache, "--global-cache-dir", cache],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr
    assert run.stderr == "11 4 lbl\n"

    module = (tmp_path / "zig" / "api.zig").read_text()
    assert "if (b.len != a.len) @panic(" in module


def test_typedefs_of_handles_and_methods_named_deinit_build(parse, tmp_path):
    model, _ = parse(
        "struct api_h;\ntypedef struct api_h api_h_t;\n"
        "/**\n * Open\n * @param[out] h H\n * @errno\n */\n"
        "int api_open(struct api_h **h);\n"
        "/**\n * Close\n * @destroys h\n */\nvoid api_close(struct api_h *h);\n"
        "/**\n * Deinit\n */\nint api_h_deinit(struct api_h *h);\n"
        "/**\n * Use\n */\nint api_use(api_h_t *h);\n"
    )
    assert process(model, ["zig"], tmp_path) == []


@needs_cc
def test_an_out_count_bounds_the_result_and_the_error_holds_what_was_written(
    parse, tmp_path
):
    from tests.test_rust import REAP, REAP_C

    model, _ = parse(REAP)
    assert process(model, ["zig"], tmp_path) == []
    (tmp_path / "impl.c").write_text(REAP + REAP_C)
    (tmp_path / "api.zig").write_text((tmp_path / "zig" / "api.zig").read_text())
    main = tmp_path / "main.zig"
    main.write_text(
        'const std = @import("std");\nconst api = @import("api.zig");\n'
        "pub fn main() !void {\n"
        "    var buf: [4]i32 = undefined;\n"
        "    const done = try api.reap(0, &buf, null);\n"
        "    const last = done[done.len - 1];\n"
        "    var partial: []i32 = &.{};\n"
        f"    const failed = api.reap({errno.EAGAIN}, buf[0..2], &partial);\n"
        "    const err = if (failed) |_| error.Unexpected else |e| e;\n"
        '    std.debug.print("{} {} {} {any}\\n", .{ done.len, last,'
        f" api.errnoOf(err) == {errno.EAGAIN}, partial }});\n"
        "}\n"
    )
    cache = str(tmp_path / ".cache")
    run = subprocess.run(
        ["zig", "run", str(main), str(tmp_path / "impl.c"), "-lc"]
        + ["--cache-dir", cache, "--global-cache-dir", cache],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr
    assert run.stderr == "3 20 true { 0, 10 }\n"


@needs_cc
def test_a_recparam_record_is_passed_with_its_size_by_the_c_name(parse, tmp_path):
    from tests.test_rust import SIZED, SIZED_C

    model, _ = parse(SIZED)
    assert process(model, ["zig"], tmp_path) == []
    (tmp_path / "impl.c").write_text(SIZED + SIZED_C)
    (tmp_path / "api.zig").write_text((tmp_path / "zig" / "api.zig").read_text())
    main = tmp_path / "main.zig"
    main.write_text(
        'const std = @import("std");\nconst api = @import("api.zig");\n'
        "pub fn main() !void {\n"
        "    const args = api.ApiArgs{ .slba = 40, .nlb = 2 };\n"
        '    std.debug.print("{}\\n", .{try api.prep(&args)});\n'
        "}\n"
    )
    cache = str(tmp_path / ".cache")
    run = subprocess.run(
        ["zig", "run", str(main), str(tmp_path / "impl.c"), "-lc"]
        + ["--cache-dir", cache, "--global-cache-dir", cache],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr
    assert run.stderr == "42\n"


@needs_cc
def test_byte_slices_clones_and_an_out_named_retval_work(parse, tmp_path):
    from tests.test_rust import IO, IO_C, doc

    header = IO + doc("Get", "@param[out] retval R") + "void api_get(int *retval);\n"
    model, _ = parse(header)
    assert process(model, ["zig"], tmp_path) == []
    (tmp_path / "impl.c").write_text(
        header + IO_C + "void api_get(int *retval) { *retval = 42; }\n"
    )
    (tmp_path / "api.zig").write_text((tmp_path / "zig" / "api.zig").read_text())
    main = tmp_path / "main.zig"
    main.write_text(
        'const std = @import("std");\nconst api = @import("api.zig");\n'
        "pub fn main() !void {\n"
        "    var buf: [8]u8 = undefined;\n"
        "    const read = try api.read(&buf);\n"
        "    const h = try api.H.open();\n"
        "    const copy = try h.clone();\n"
        '    std.debug.print("{} {s} {} {}\\n", .{ api.write("abcd"), read, api.get(),'
        " copy.ptr == h.ptr });\n"
        "}\n"
    )
    cache = str(tmp_path / ".cache")
    run = subprocess.run(
        ["zig", "run", str(main), str(tmp_path / "impl.c"), "-lc"]
        + ["--cache-dir", cache, "--global-cache-dir", cache],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr
    assert run.stderr == "4 xyz 42 false\n"


@needs_cc
def test_functions_named_as_internals_nullable_slices_and_callback_strings_work(
    parse, tmp_path
):
    from tests.test_rust import doc

    header = (
        "#include <stddef.h>\ntypedef void (*api_seen_cb)(void *arg, const char *s);\n"
        + doc("Opts")
        + "int api_opts(void);\n"
        + doc("W")
        + "int api_w(int x);\n"
        + doc("Err")
        + "int api_err(void);\n"
        + doc("Sum", "@nullable v", "@arrparam v V @len_at{n}")
        + "int api_sum(const int *v, size_t n);\n"
        + doc("Seen", "@lifetime cb call")
        + "void api_seen(api_seen_cb cb, void *arg);\n"
    )
    model, _ = parse(header)
    assert process(model, ["zig"], tmp_path) == []
    (tmp_path / "impl.c").write_text(
        header + "int api_opts(void) { return 1; }\nint api_w(int x) { return x; }\n"
        "int api_err(void) { return 2; }\n"
        "int api_sum(const int *v, size_t n)\n"
        "{\n\tint s = 0;\n\tif (!v) return -1;\n"
        "\tfor (size_t i = 0; i < n; i++) s += v[i];\n\treturn s;\n}\n"
        'void api_seen(api_seen_cb cb, void *arg) { cb(arg, "hi"); }\n'
    )
    (tmp_path / "api.zig").write_text((tmp_path / "zig" / "api.zig").read_text())
    main = tmp_path / "main.zig"
    main.write_text(
        'const std = @import("std");\nconst api = @import("api.zig");\n'
        "const Seen = struct { len: usize = 0 };\n"
        "fn seen(s: *Seen, text: [*:0]const u8) void {\n"
        "    s.len = std.mem.span(text).len;\n}\n"
        "pub fn main() !void {\n"
        "    var got = Seen{};\n"
        "    api.seen(&got, seen);\n"
        "    const v = [_]c_int{ 1, 2, 3 };\n"
        '    std.debug.print("{} {} {} {} {} {}\\n", .{ api.opts_(), api.w_(5),'
        " api.err_(), api.sum(&v), api.sum(null), got.len });\n"
        "}\n"
    )
    cache = str(tmp_path / ".cache")
    run = subprocess.run(
        ["zig", "run", str(main), str(tmp_path / "impl.c"), "-lc"]
        + ["--cache-dir", cache, "--global-cache-dir", cache],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr
    assert run.stderr == "1 5 2 6 -1 2\n"


def test_names_of_the_module_and_of_its_locals_are_made_distinct(parse, tmp_path):
    from tests.test_rust import SHARED, doc

    model, _ = parse(
        SHARED
        + "#include <stddef.h>\nstruct api_h;\n"
        + "typedef int (*api_cb)(void *arg, int v);\n"
        + doc("Open", "@param[out] h H", "@errno")
        + "int api_open(struct api_h **h);\n"
        + doc("Errno of")
        + "int api_errno_of(int x);\n"
        + doc("Sum", "@nullable s", "@arrparam s S @len_at{n}")
        + "int api_sum(const int *s, size_t n);\n"
        + doc("Use", "@nullable h")
        + "int api_use(int context, struct api_h *h);\n"
        + doc("Each", "@lifetime cb call")
        + "int api_each(int a0, api_cb cb, void *arg);\n"
        + doc("Make", "@param[out] out O", "@errno")
        + "int api_make(int p, struct api_h **out);\n"
    )
    assert process(model, ["zig"], tmp_path) == []


def test_a_module_of_more_declarations_than_a_comptime_quota_builds(parse, tmp_path):
    """api_compile.zig refers to every declaration at comptime, and 1200
    declarations take more than the default quota of 1000 branches"""

    model, _ = parse("".join(f"/** F */\nint api_f{i}(int x);\n" for i in range(1200)))
    assert process(model, ["zig"], tmp_path) == []


def test_parameters_named_as_what_the_body_uses_build(parse, tmp_path):
    from tests.test_rust import HIDDEN

    model, _ = parse(HIDDEN)
    assert process(model, ["zig"], tmp_path) == []


def test_parameters_named_as_locals_of_the_layer_build(parse, tmp_path):
    from tests.test_rust import NAMES

    model, _ = parse(NAMES)
    assert process(model, ["zig"], tmp_path) == []


def test_a_method_named_as_the_pointer_of_its_handle_builds(parse, tmp_path):
    from tests.test_rust import doc

    model, _ = parse(
        "struct api_h;\n"
        + doc("Open", "@param[out] h H", "@errno")
        + "int api_open(struct api_h **h);\n"
        + doc("Ptr")
        + "int api_h_ptr(struct api_h *h);\n"
    )
    assert process(model, ["zig"], tmp_path) == []


def test_a_function_named_as_a_record_has_its_own_doc(parse, tmp_path):
    model, _ = parse("/** R */\nstruct api_tag;\n/** F */\nint api_tag(int v);\n")
    assert process(model, ["zig"], tmp_path) == []
    assert (
        "/// F\n///\n/// Calls `api_tag`.\npub fn tag_("
        in (tmp_path / "zig" / "api.zig").read_text()
    )


def test_kept_contexts_are_called(parse, tmp_path):
    from tests.test_rust import KEPT, KEPT_C

    model, _ = parse(KEPT)
    assert process(model, ["zig"], tmp_path) == []
    (tmp_path / "impl.c").write_text(KEPT + KEPT_C)
    (tmp_path / "api.zig").write_text((tmp_path / "zig" / "api.zig").read_text())
    main = tmp_path / "main.zig"
    main.write_text(
        'const std = @import("std");\nconst api = @import("api.zig");\n'
        "const Sum = struct { v: c_int = 0 };\n"
        "fn add(s: *Sum, v: c_int) c_int {\n    s.v += v;\n    return 0;\n}\n"
        "fn add100(s: *Sum, v: c_int) c_int {\n    s.v += 100 * v;\n    return 0;\n}\n"
        "pub fn main() !void {\n"
        "    var sum = Sum{};\n"
        "    var h = try api.H.open();\n"
        "    defer h.deinit();\n"
        "    try h.on(&sum, add);\n"
        "    const taken = if (h.on(&sum, add)) |_| false else |_| true;\n"
        "    try h.submit(&sum, add100);\n"
        "    const busy = if (h.submit(&sum, add100)) |_| false else |_| true;\n"
        "    const n = try h.poke();\n"
        "    try h.fire(5);\n"
        '    std.debug.print("{} {} {} {}\\n", .{ taken, busy, n, sum.v });\n'
        "}\n"
    )
    cache = str(tmp_path / ".cache")
    run = subprocess.run(
        ["zig", "run", str(main), str(tmp_path / "impl.c"), "-lc"]
        + ["--cache-dir", cache, "--global-cache-dir", cache],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr
    assert run.stderr == "true true 1 705\n"


def test_skipped_records_and_padding_bits_build(parse, tmp_path):
    model, _ = parse(SKIPPED)
    assert process(model, ["zig"], tmp_path) == []


def run_zig(tmp_path, body: str) -> str:
    """Run a Zig main() of 'body' against the module generated into
    'tmp_path' and return what it printed. 'body' writes to stdout through the
    writer 'out'."""

    json = "    const json = api.ApiPrOpts{ .format = api.API_PR_JSON };\n"
    json = json if ", json)" in body else ""
    main = tmp_path / "main.zig"
    main.write_text(
        'const std = @import("std");\nconst api = @import("api.zig");\n'
        "pub fn main(init: std.process.Init) !void {\n"
        "    var buf: [4096]u8 = undefined;\n"
        "    var out = std.Io.File.stdout().writer(init.io, &buf);\n"
        f"{json}"
        f"{body}"
        "    try out.interface.flush();\n}\n"
    )
    (tmp_path / "api.zig").write_text((tmp_path / "zig" / "api.zig").read_text())
    cache = str(tmp_path / ".cache")
    run = subprocess.run(
        ["zig", "run", "-lc", str(main), "--cache-dir", cache]
        + ["--global-cache-dir", cache],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr
    return run.stdout


@needs_cc
def test_a_record_of_bit_fields_prints_as_the_c_printers_print_it(parse, tmp_path):
    """The module keeps a record of bit-fields as its bytes, and its printers
    read each bit-field from them, as C lays it out"""

    model, _ = parse(BIT_FIELDS)
    bits, packed, printed = bit_fields_in_c(model, tmp_path)
    assert process(model, ["zig"], tmp_path) == []

    assert (
        run_zig(
            tmp_path,
            f"    const a: api.ApiBits = @bitCast([_]u8{{ {bits} }});\n"
            f"    const p: api.ApiPk = @bitCast([_]u8{{ {packed} }});\n"
            '    try out.interface.print("{f}{f}", .{ a, p });\n'
            "    try api.ApiBits.fpr(&out.interface, &a, json);\n"
            "    try api.ApiPk.fpr(&out.interface, &p, json);\n",
        )
        == printed
    )


def test_a_field_of_bits_prints_its_parts(parse, tmp_path):
    model, _ = parse(BITS)
    assert process(model, ["zig"], tmp_path) == []

    printed = run_zig(
        tmp_path,
        "    const s = api.ApiStatus{ .code = 0x8a05, .wide = 0x8000000100000002 };\n"
        '    try out.interface.print("{f}", .{s});\n'
        "    try api.ApiStatus.fpr(&out.interface, &s, json);\n",
    )
    assert printed == BITS_PRINTED


def test_the_parts_of_a_field_of_bits_are_methods(parse, tmp_path):
    model, _ = parse(
        BITS + BITS_UNION + "/** C */\nstruct api_c {\n"
        "\tuint8_t status; ///< Status, see API_C_STATUS_*\n"
        "\tuint8_t statusFlags; ///< Named as a getter in Zig\n};\n"
        "/** Flags; bits 7:6 of 'status' */\n#define API_C_STATUS_FLAGS 0xc0\n"
        "/** A function named as the parameter of a setter */\nint value(int x);\n"
    )
    assert process(model, ["zig"], tmp_path) == []

    printed = run_zig(
        tmp_path,
        "    var s = api.ApiStatus{ .code = 0x8a05, .wide = 0x8000000100000002 };\n"
        '    try out.interface.print("{d} {d} {d} {d} {d}\\n", .{ s.codeType(),'
        " s.codeDelay(), s.codeDnr(), s.wideLow(), s.wideTop() });\n"
        "    s.setCodeDelay(3);\n    s.setCodeDnr(0);\n"
        "    s.setWideTop(0);\n    s.setWideLow(0xffffffff);\n"
        '    try out.interface.print("0x{x} 0x{x}\\n", .{ s.code, s.wide });\n'
        "    var u = std.mem.zeroes(api.ApiU);\n    u.setTypeHi(0xabcd);\n"
        '    try out.interface.print("0x{x} 0x{x}\\n", .{ u.@"type", u.typeHi() });\n'
        "    var c = std.mem.zeroes(api.ApiC);\n    c.setStatusFlags(2);\n"
        '    try out.interface.print("0x{x} {d}\\n",'
        " .{ c.status, c.statusFlags_() });\n"
        '    try out.interface.print("{s}\\n",'
        " .{@typeName(@TypeOf(s.codeDelay()))});\n",
    )
    assert printed == "5 10 1 2 1\n0x305 0x1ffffffff\n0xabcd0000 0xabcd\n0x80 2\nu4\n"


def test_a_packed_record_is_an_extern_struct_of_fields_aligned_to_1(parse, tmp_path):
    model, _ = parse(PACKED)
    assert process(model, ["zig"], tmp_path) == []
    assert "    value: u32 align(1)," in (tmp_path / "zig" / "api.zig").read_text()

    printed = run_zig(
        tmp_path,
        "    const p = api.ApiP{ .x = 4, .y = 5 };\n"
        "    var k = api.ApiK{ .tag = 1, .value = 0xdeadbeef,"
        " .at = .{ .x = -2, .y = 3 }, .path = .{ p, .{ .x = 6, .y = 7 } },"
        ' .pair = .{ 8, 9 }, .@"type" = 0x10 };\n'
        "    k.setTypeLow(0xa);\n"
        '    try out.interface.print("{f}", .{k});\n'
        "    try api.ApiK.fpr(&out.interface, &k, json);\n"
        '    try out.interface.print("{d} {d}\\n", .{ @sizeOf(api.ApiKu),'
        " @alignOf(api.ApiKu) });\n",
    )
    assert printed == PACKED_PRINTED + "8 1\n"


def test_a_union_of_records_of_bit_fields_prints_them(parse, tmp_path):
    model, _ = parse(
        "/** F, kept as its bytes */\nstruct api_f {\n"
        "\tunsigned int a : 4; ///< A\n\tunsigned int b : 4; ///< B\n};\n"
        "/** E, one of its members named as the receiver */\n"
        "union api_e {\n\tstruct api_f self; ///< Self\n\tstruct api_f g; ///< G\n};\n"
    )
    assert process(model, ["zig"], tmp_path) == []

    printed = run_zig(
        tmp_path,
        "    const e = std.mem.zeroes(api.ApiE);\n"
        "    try api.ApiE.fpr(&out.interface, &e, json);\n"
        '    try out.interface.print("{f}", .{e});\n',
    )
    assert printed == (
        '{"self": {"a": 0, "b": 0}, "g": {"a": 0, "b": 0}}\n'
        "api_e:\n  self:\n    a: 0\n    b: 0\n  g:\n    a: 0\n    b: 0\n"
    )


# Zig translates the record of bit-fields api_flags as an opaque type, so the
# _Static_assert on its size fails when Zig imports the header
UNTRANSLATABLE = """
/** Flags */
struct api_flags {
	/** The low */
	unsigned lo : 3;
	/** The high */
	unsigned hi : 5;
};
_Static_assert(sizeof(struct api_flags) == 4, "api_flags");
"""


def test_the_signatures_are_checked_against_the_headers(parse, tmp_path):
    model, _ = parse(SIGNED)
    assert process(model, ["zig"], tmp_path / "out", include=[tmp_path]) == []

    source = (tmp_path / "out" / "zig" / "api_signatures.zig").read_text()
    assert '@cInclude("api.h");' in source
    assert 'agree("api_sum");' in source


def test_a_signature_the_header_does_not_have_fails(parse, tmp_path):
    model, _ = parse(SIGNED)
    model.find("api_sum").params[2].typ = types.Builtin(name="uint64_t")

    failures = process(model, ["zig"], tmp_path / "out", include=[tmp_path])
    assert len(failures) == 1
    assert "the signatures disagree with the headers" in failures[0]
    disagree = "the bindings and the headers disagree on parameter 2"
    assert f"api_sum: {disagree}" in failures[0]


def test_headers_zig_cannot_import_are_said_not_checked(parse, tmp_path, caplog):
    model, _ = parse(SIGNED + UNTRANSLATABLE)
    assert process(model, ["zig"], tmp_path / "out", include=[tmp_path]) == []

    note = "the signatures are not checked: Zig cannot import the headers"
    assert note in caplog.text


def test_without_the_headers_the_signatures_are_said_not_checked(
    parse, tmp_path, caplog
):
    model, _ = parse(SIGNED)
    assert process(model, ["zig"], tmp_path / "out") == []

    note = "the signatures are not checked: api.h not found; give its directory with -I"
    assert note in caplog.text
    assert (tmp_path / "out" / "zig" / "signatures.log").read_text() == f"{note}\n"


def test_a_function_that_does_not_return_is_checked(parse, tmp_path, caplog):
    model, _ = parse(SIGNED + "/** Exit */\n_Noreturn void api_die(int code);\n")
    assert process(model, ["zig"], tmp_path / "out", include=[tmp_path]) == []

    assert "not checked" not in caplog.text


def test_a_float_where_the_header_has_an_integer_fails(parse, tmp_path):
    model, _ = parse(SIGNED)
    model.find("api_sum").params[1].typ = types.Builtin(name="float")

    failures = process(model, ["zig"], tmp_path / "out", include=[tmp_path])
    assert len(failures) == 1
    disagree = "the bindings and the headers disagree on parameter 1"
    assert f"api_sum: {disagree}" in failures[0]


def test_a_function_the_headers_do_not_declare_fails(parse, tmp_path):
    model, _ = parse(SIGNED)
    model.find("api_sum").name = "api_other"

    failures = process(model, ["zig"], tmp_path / "out", include=[tmp_path])
    assert len(failures) == 1
    disagree = "the bindings and the headers disagree on whether it is declared"
    assert f"api_other: {disagree}" in failures[0]


def test_a_layout_of_more_asserts_than_a_comptime_quota_is_checked(parse, tmp_path):
    """The check asserts the layout of 300 records at comptime, and the asserts
    take more than the default quota of 1000 branches"""

    records = "".join(
        f"/** R */\nstruct api_r{i} {{\n"
        "\t/** A */\n\tint a;\n\t/** B */\n\tint b;\n}};\n"
        for i in range(300)
    )
    model, _ = parse(records)
    assert process(model, ["zig"], tmp_path) == []


def test_a_record_the_caller_may_write_is_not_copied(parse, tmp_path):
    from tests.test_rust import POOL

    model, _ = parse(POOL)
    assert process(model, ["zig"], tmp_path) == []
    source = (tmp_path / "zig" / "api.zig").read_text()
    assert "pub fn get(self: Q) [*c]ApiCmd {" in source
    assert "pub fn peek(self: Q) ApiCmd {" in source


def run_with_library(tmp_path, source: str, main: str) -> str:
    """Run the Zig 'main' against the generated module and the C 'source',
    and return what it printed to stderr"""

    (tmp_path / "impl.c").write_text(source)
    (tmp_path / "api.zig").write_text((tmp_path / "zig" / "api.zig").read_text())
    (tmp_path / "main.zig").write_text(main)
    cache = str(tmp_path / ".cache")
    run = subprocess.run(
        ["zig", "run", str(tmp_path / "main.zig"), str(tmp_path / "impl.c"), "-lc"]
        + ["--cache-dir", cache, "--global-cache-dir", cache],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr
    return run.stderr


def test_an_allocated_buffer_is_freed_by_deinit(parse, tmp_path):
    from tests.test_python import BUFFERS, BUFFERS_C

    model, _ = parse(BUFFERS)
    assert process(model, ["zig"], tmp_path) == []
    source = (tmp_path / "zig" / "api.zig").read_text()
    assert "pub fn bufFree(" not in source and "pub fn bufRealloc(" not in source
    printed = run_with_library(
        tmp_path,
        BUFFERS + BUFFERS_C,
        'const std = @import("std");\nconst api = @import("api.zig");\n'
        "pub fn main() !void {\n"
        "    const dev = try api.Dev.open();\n"
        "    defer dev.deinit();\n"
        "    var buf = dev.bufAlloc(4).?;\n"
        "    @memcpy(buf.slice(), &[_]u8{ 1, 2, 3, 4 });\n"
        '    std.debug.print("{} {}\\n", .{ buf.len, api.sum(buf.slice()) });\n'
        "    try buf.realloc(8);\n"
        '    std.debug.print("{} {any}\\n", .{ buf.len, buf.slice()[0..4] });\n'
        "    buf.deinit();\n"
        '    std.debug.print("{}\\n", .{api.freed()});\n'
        "}\n",
    )
    assert printed == "4 10\n8 { 1, 2, 3, 4 }\n1\n"


def test_an_allocation_returns_its_out_values_with_the_buffer(parse, tmp_path):
    from tests.test_python import PHYS, PHYS_C

    model, _ = parse(PHYS)
    assert process(model, ["zig"], tmp_path) == []
    assert "pub fn bufRealloc(" not in (tmp_path / "zig" / "api.zig").read_text()
    printed = run_with_library(
        tmp_path,
        PHYS + PHYS_C,
        'const std = @import("std");\nconst api = @import("api.zig");\n'
        "pub fn main() !void {\n"
        "    const dev = try api.Dev.open();\n"
        "    defer dev.deinit();\n"
        "    const phys, var buf = dev.bufAlloc(16);\n"
        "    const none_phys, const none = dev.bufAlloc(2048);\n"
        "    const fixed = if (buf.?.realloc(32)) |_| false"
        " else |err| err == error.Unsupported;\n"
        '    std.debug.print("{} {} {} {} {}\\n",'
        " .{ phys, buf.?.len, none_phys, none == null, fixed });\n"
        "    buf.?.deinit();\n"
        '    std.debug.print("{}\\n", .{api.freed()});\n'
        "}\n",
    )
    assert printed == "4096 16 0 true true\n1\n"


def test_an_out_string_is_returned_as_an_optional_slice(parse, tmp_path):
    from tests.test_python import OUT_STRING, OUT_STRING_C

    model, _ = parse(OUT_STRING)
    assert process(model, ["zig"], tmp_path) == []
    printed = run_with_library(
        tmp_path,
        OUT_STRING + OUT_STRING_C,
        'const std = @import("std");\nconst api = @import("api.zig");\n'
        "pub fn main() !void {\n"
        "    const known = try api.version(1);\n"
        "    const unknown = try api.version(0);\n"
        '    std.debug.print("{s} {} {}\\n",'
        " .{ known.?, known.?.len, unknown == null });\n"
        "}\n",
    )
    assert printed == "1.2 3 true\n"


def test_registered_memory_is_unregistered_by_deinit(parse, tmp_path):
    from tests.test_python import REGISTRATIONS, REGISTRATIONS_C

    model, _ = parse(REGISTRATIONS)
    assert process(model, ["zig"], tmp_path) == []
    source = (tmp_path / "zig" / "api.zig").read_text()
    assert "pub fn bufUnregister(" not in source
    printed = run_with_library(
        tmp_path,
        REGISTRATIONS + REGISTRATIONS_C,
        'const std = @import("std");\nconst api = @import("api.zig");\n'
        "pub fn main() !void {\n"
        "    const dev = try api.Dev.open();\n"
        "    defer dev.deinit();\n"
        "    var memory = [_]u8{0} ** 16;\n"
        "    const reg = try dev.bufRegister(&memory);\n"
        "    const at = @intFromPtr(&memory);\n"
        '    std.debug.print("{} {}\\n",'
        " .{ api.registered() == at, api.registeredNbytes() });\n"
        "    var other = [_]u8{0} ** 8;\n"
        "    const busy = if (dev.bufRegister(&other)) |_| false"
        " else |err| err == error.BUSY;\n"
        "    reg.deinit();\n"
        "    const again = try dev.bufRegister(&memory);\n"
        "    try again.unregister();\n"
        "    const unknown = if (again.unregister()) |_| false"
        " else |err| err == error.INVAL;\n"
        '    std.debug.print("{} {} {}\\n", .{ busy, api.registered(), unknown });\n'
        "}\n",
    )
    assert printed == "true 16\ntrue 0 true\n"
