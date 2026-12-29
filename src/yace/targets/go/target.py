# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: GPL-2.0-only

"""
The Go target emits a cgo package that binds the API in two layers: the raw
layer declares the C API with its C names, and the idiomatic layer wraps it.
Every struct and union has pretty-printers, and a program checks the package.

The target writes a Go module into ``<output>/go``:

* ``go.mod``, the module, named as the prefix
* ``<prefix>.go``, the bindings
* ``<prefix>_link.go``, which links the library unless built with the tag
  ``<prefix>_no_link``
* ``<prefix>_no_link.c``, linked in place of the library with that tag
* ``<prefix>_callbacks.c``, the C side of the closures given as callbacks
* ``lib<prefix>.h``, the C API as the C target emits it
* ``check/main.go``, the check program

The module needs Go 1.22 and a C compiler, as cgo does.
"""

import json
import os
import re
import subprocess
from pathlib import Path
from typing import List

import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined

from yace import formatter, toolchain
from yace.ir import decls
from yace.ir.model import Model, host_abi
from yace.targets.capi import cgen
from yace.targets.capi.target import header
from yace.targets.idiom import Idioms
from yace.targets.target import Target

from . import ggen
from .idiomatic import Renderer
from .raw import Raw

# The Go of Ubuntu 24.04
GO_VERSION = "1.22"

HELPERS = r"""
func yaceIndent(out []byte, indent int) []byte {
	for ; indent > 0; indent-- {
		out = append(out, ' ')
	}
	return out
}

// yaceHex is how the integers are printed
type yaceHex int

const (
	yaceHexNone yaceHex = iota
	yaceHexPlain
	yaceHexQuoted
)

func yaceUint(out []byte, value uint64, hex yaceHex) []byte {
	switch hex {
	case yaceHexPlain:
		return strconv.AppendUint(append(out, "0x"...), value, 16)
	case yaceHexQuoted:
		return append(strconv.AppendUint(append(out, `"0x`...), value, 16), '"')
	}
	return strconv.AppendUint(out, value, 10)
}

func yaceInt(out []byte, value int64, hex yaceHex) []byte {
	switch {
	case hex == yaceHexNone:
		return strconv.AppendInt(out, value, 10)
	case value >= 0:
		return yaceUint(out, uint64(value), hex)
	case hex == yaceHexQuoted:
		out = strconv.AppendUint(append(out, `"-0x`...), -uint64(value), 16)
		return append(out, '"')
	}
	return strconv.AppendUint(append(out, "-0x"...), -uint64(value), 16)
}

func yaceBool(out []byte, value bool) []byte {
	if value {
		return append(out, "true"...)
	}
	return append(out, "false"...)
}

// yaceG appends value as C's printf() prints it with "%g"
func yaceG(out []byte, value float64) []byte {
	switch {
	case math.IsNaN(value) && math.Signbit(value):
		return append(out, "-nan"...)
	case math.IsNaN(value):
		return append(out, "nan"...)
	case math.IsInf(value, 1):
		return append(out, "inf"...)
	case math.IsInf(value, -1):
		return append(out, "-inf"...)
	}
	return strconv.AppendFloat(out, value, 'g', 6, 64)
}

// yaceStrn appends chars, up to the first NUL, as a JSON string; a byte that is
// not UTF-8 is escaped as the character of its value
func yaceStrn(out []byte, chars []byte) []byte {
	const hex = "0123456789abcdef"
	out = append(out, '"')
	for len(chars) > 0 && chars[0] != 0 {
		chr, size := utf8.DecodeRune(chars)
		if size == 1 {
			chr = rune(chars[0])
		}
		switch {
		case chr == '"' || chr == '\\':
			out = append(out, '\\', byte(chr))
		case chr < 0x20 || chr >= 0x7f && (size == 1 || chr < 0xa0) || chr|1 == 0xffff:
			out = append(out, '\\', 'u', hex[chr>>12], hex[chr>>8&0xf])
			out = append(out, hex[chr>>4&0xf], hex[chr&0xf])
		default:
			out = append(out, chars[:size]...)
		}
		chars = chars[size:]
	}
	return append(out, '"')
}

func yaceStr(out []byte, ptr unsafe.Pointer) []byte {
	if ptr == nil {
		return append(out, "null"...)
	}
	return yaceStrn(out, []byte(C.GoString((*C.char)(ptr))))
}

// yaceGet copies, because b need not be aligned for a T
func yaceGet[T any](b []byte) T {
	var v T
	copy(unsafe.Slice((*byte)(unsafe.Pointer(&v)), unsafe.Sizeof(v)), b)
	return v
}

func yaceSet[T any](b []byte, v T) {
	copy(b, unsafe.Slice((*byte)(unsafe.Pointer(&v)), unsafe.Sizeof(v)))
}

// yaceBits reads a bit-field as C lays one out on a little-endian platform
func yaceBits(b []byte, shift, width uint) uint64 {
	var value uint64
	for i, v := range b {
		if at := 8*i - int(shift); at < 0 {
			value |= uint64(v) >> uint(-at)
		} else {
			value |= uint64(v) << uint(at)
		}
	}
	if width < 64 {
		value &= 1<<width - 1
	}
	return value
}

func yaceSBits(b []byte, shift, width uint) int64 {
	unused := 64 - width
	return int64(yaceBits(b, shift, width)<<unused) >> unused
}

// yaceCBits reads a bit-field of type char, signed where C's char is
func yaceCBits(b []byte, shift, width uint) int64 {
	if ^C.char(0) < 0 {
		return yaceSBits(b, shift, width)
	}
	return int64(yaceBits(b, shift, width))
}

func yacePtr(out []byte, addr uintptr) []byte {
	if addr == 0 {
		return append(out, "null"...)
	}
	out = strconv.AppendUint(append(out, `"0x`...), uint64(addr), 16)
	return append(out, '"')
}
""".strip("\n")


# The head of <prefix>_callbacks.c
CALLBACKS = [
    "/**",
    " * The C trampolines of the callbacks of {name}: each passes its context to",
    " * the Go function exported for the callback.",
    " *",
    " * Generated by yace from {source}; do not edit.",
    " */",
    '#include "_cgo_export.h"',
]


def oneline(text: str) -> str:
    return " ".join(text.split())


# The path of each package imported by another path than its name
PATHS = {"cgo": "runtime/cgo", "utf8": "unicode/utf8"}


def imports(lines: List[str]) -> List[str]:
    """Return the packages that the code in 'lines' uses"""

    code = "\n".join(line for line in lines if not line.lstrip().startswith("//"))
    code = re.sub(r'"(?:[^"\\\n]|\\.)*"', '""', code)
    found = {PATHS.get(name, name) for name in ggen.IMPORTS}
    return sorted(
        name for name in found - {"C"} if re.search(rf"\b{name.split('/')[-1]}\.", code)
    )


class Go(Target):
    NAME = "go"
    TOOLCHAINS = (toolchain.GO,)
    FORMATTERS = (formatter.GO, formatter.GO_MOD, formatter.CLANG_FORMAT)

    def context(self, model: Model) -> dict:
        prefix = cgen.c_ident(model.meta.prefix)
        package = f"{prefix}_" if prefix in ggen.KEYWORDS else prefix
        namer = ggen.Namer(model)
        complete = cgen.ordered_records(model)
        records = ggen.Records(namer, complete)
        raw = Raw(model, namer, records)

        renderer = Renderer(Idioms(model), namer, raw)
        body = [""] + HELPERS.splitlines() + raw.render() + renderer.render()
        trampolines, definitions, _ = renderer.trampolines()

        library = model.meta.name or prefix
        if library.startswith("lib"):
            library = library[3:]

        def offsets(record):
            if isinstance(record, decls.Union) or records.is_bytes(record):
                return []
            names = records.field_names(record)
            return [
                (field, names[field.name])
                for field in record.fields
                if field.offset is not None and not records.is_flexible(record, field)
            ]

        asserts = []
        if model.meta.abi == host_abi():
            for record in complete:
                if not record.size:
                    continue
                name = f"{package}.{namer.type_name(record)}{{}}"
                asserts += [
                    f"unsafe.Sizeof({name}) ^ {record.size}",
                    f"unsafe.Alignof({name}) ^ {record.align}",
                ]
                asserts += [
                    f"unsafe.Offsetof({name}.{member}) ^ {field.offset // 8}"
                    for field, member in offsets(record)
                ]

        return {
            "meta": model.meta,
            "package": package,
            "module": prefix,
            "PREFIX": prefix.upper(),
            "PrOpts": ggen.pr_opts(prefix),
            "library": library,
            "no_link": f"{prefix}_no_link",
            "namer": namer,
            "trampolines": trampolines,
            "definitions": definitions,
            "imports": imports(body),
            "body": body,
            "functions": [f for f in raw.functions if raw.unbindable(f) is None],
            "printable": [r for r in complete if r.name in records.printable],
            "fpr": lambda record: records.method_names(record)["Fpr"],
            "asserts": asserts,
        }

    def emit(self, model: Model) -> list:
        env = Environment(
            loader=FileSystemLoader(Path(__file__).parent),
            undefined=StrictUndefined,
            keep_trailing_newline=True,
        )
        env.filters.update(oneline=oneline)
        context = self.context(model)
        prefix = cgen.c_ident(model.meta.prefix)

        paths = []
        gomod = self.output / "go.mod"
        gomod.write_text(f"module {context['module']}\n\ngo {GO_VERSION}\n")
        paths.append(gomod)
        (self.output / "check").mkdir(exist_ok=True)
        for filename, template in [
            (f"{prefix}.go", "package.go.template"),
            (f"{prefix}_link.go", "link.go.template"),
            (f"{prefix}_no_link.c", "no_link.c.template"),
            ("check/main.go", "check.go.template"),
        ]:
            path = self.output / filename
            path.write_text(env.get_template(template).render(**context))
            paths.append(path)

        if context["definitions"]:
            path = self.output / f"{prefix}_callbacks.c"
            head = "\n".join(CALLBACKS).format(
                name=model.meta.name, source=model.meta.source()
            )
            path.write_text("\n".join([head, *context["definitions"]]) + "\n")
            paths.append(path)

        path = self.output / f"lib{model.meta.prefix}.h"
        path.write_text(header(model))
        paths.append(path)

        return paths

    def check(self, model: Model) -> list:
        """Vet the package and the check, build and run the check, and return
        the failures"""

        failures = toolchain.missing(self.TOOLCHAINS)
        if failures:
            return failures
        go = toolchain.GO.command()

        prefix = cgen.c_ident(model.meta.prefix)
        out = self.output.resolve()
        binary = out / f"{prefix}_check"
        env = {**os.environ, "GOFLAGS": "-mod=mod", "GOTOOLCHAIN": "local"}
        env["CGO_ENABLED"] = "1"
        cflags = " ".join(f"-I{path.resolve()}" for path in self.include)
        if cflags:
            env["CGO_CFLAGS"] = f"{os.environ.get('CGO_CFLAGS', '-g -O2')} {cflags}"
        # 'go list std' runs in GOROOT/src: in the module of the package, a
        # name shared with a package of std is ambiguous
        goroot = subprocess.run(
            [go, "env", "GOROOT"], capture_output=True, text=True, env=env
        ).stdout.strip()
        std = ""
        if goroot and (Path(goroot) / "src").is_dir():
            std = subprocess.run(
                [go, "list", "std"],
                cwd=Path(goroot) / "src",
                capture_output=True,
                text=True,
                env={**env, "GOFLAGS": ""},
            ).stdout
        if prefix in std.split():
            return [
                f"the module '{prefix}', named as the prefix, is a package of Go's"
                " standard library, so an import of it is ambiguous"
            ]

        tags = ["-tags", f"{prefix}_no_link"]
        log = []
        for cmd in [
            [go, "vet", "-stdmethods=false", *tags, "./..."],
            [go, "build", "-buildvcs=false", *tags, "-o", str(binary), "./check"],
        ]:
            proc = subprocess.run(cmd, cwd=out, capture_output=True, text=True, env=env)
            log.append(f"{' '.join(cmd)}\n{proc.stdout}{proc.stderr}")
            (self.output / "go.log").write_text("\n".join(log))
            if proc.returncode:
                return [f"building the check failed:\n{proc.stderr}"]

        failures = []
        for fmt in ("yaml", "json"):
            proc = subprocess.run([str(binary), fmt], capture_output=True, text=True)
            (self.output / f"check.{fmt}").write_text(proc.stdout)
            if proc.returncode:
                failures.append(f"the check exited {proc.returncode} printing {fmt}")
                continue
            try:
                if fmt == "yaml":
                    list(yaml.safe_load_all(proc.stdout))
                else:
                    [json.loads(line) for line in proc.stdout.splitlines()]
            except (yaml.YAMLError, json.JSONDecodeError) as exc:
                failures.append(f"the pretty-printers print invalid {fmt}: {exc}")

        return failures
