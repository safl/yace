# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: GPL-2.0-only

"""
The C target: an idiomatic C header for the API, pretty-printers for every
struct, union and enum, and a check program asserting the layout recorded in
the IR and exercising the pretty-printers

Emits, into ``<output>/capi``:

* ``lib<prefix>.h``, the C API
* ``<prefix>_pp.c``, the pretty-printers
* ``<prefix>_check.c``, the check program
* ``<prefix>_signatures.c``, the check of the signatures against the headers

The ``capi_pp`` target emits the pretty-printers alone, into ``<output>/capi_pp``,
for an API to compile into its own library:

* ``lib<prefix>_pp.h``, the declarations of the printers, including the headers
  the IR was parsed from
* ``<prefix>_pp.c``, the pretty-printers
* ``<prefix>_check.c``, the check program
"""

import json
import logging as log
import subprocess
import textwrap
from pathlib import Path
from typing import Sequence

import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined

from yace import formatter, toolchain
from yace.ir import decls
from yace.ir.cparser import STANDARD_HEADERS
from yace.ir.masks import VALUE_KEY
from yace.ir.model import Model, host_abi
from yace.targets.target import Target

from . import cgen

# _DEFAULT_SOURCE declares what the parser saw. GCC gives some warnings, such
# as those on format arguments, only when it optimizes.
CFLAGS = [
    "-std=c11",
    "-D_DEFAULT_SOURCE",
    "-pedantic-errors",
    "-O2",
    "-Wall",
    "-Wextra",
    "-Werror",
]


def comment(text: str) -> str:
    """Make 'text' safe inside a C block comment"""

    return text.replace("/*", "/ *").replace("*/", "* /")


def record_doc(record):
    """The doc of 'record', with its @size_at as the last paragraph"""

    if not getattr(record, "sized", None):
        return record.doc
    unit = f",{record.unit}" if record.unit > 1 else ""
    total = "+".join(record.sized + [str(record.added)] * bool(record.added))
    text = f"@size_at{{{total}{unit}}}"
    found = [part for part in (record.doc.description, text) if part]
    return record.doc.model_copy(update={"description": "\n\n".join(found)})


def docblock(doc, indent: str = "", params: Sequence[decls.Param] = ()) -> str:
    """'doc' as a wrapped Doxygen comment, or '' when 'doc' is empty; 'params'
    are the parameters of the function documented"""

    if doc.is_empty():
        return ""

    width = 80 - len(indent.expandtabs()) - 3

    def para(text, prefix=""):
        lines = textwrap.wrap(
            comment(text),
            width,
            initial_indent=prefix,
            subsequent_indent="  " if prefix else "",
        )
        return [f" * {line}" for line in lines] or [f" * {prefix}".rstrip()]

    def item(text):
        """A line of a paragraph, its continuation indented as Doxygen reads
        the continuation of an item of a list"""

        lines = textwrap.wrap(comment(text), width, subsequent_indent="  ")
        return [f" * {line}" for line in lines]

    body = []
    if doc.brief:
        body += para(doc.brief)
    for paragraph in [p for p in doc.description.split("\n\n") if p]:
        lines = paragraph.splitlines()
        body += [" *"] + (para(paragraph) if len(lines) == 1 else [])
        if len(lines) > 1:
            body += [line for text in lines for line in item(text)]

    def param(name: str) -> str:
        tag = "param"
        if name in doc.records:
            tag = "recparam"
        elif name in doc.arrays:
            tag = "arrparam"
        return f"{tag}[{doc.directions[name]}]" if name in doc.directions else tag

    def references(name: str) -> str:
        found = dict(doc.references.get(name, {}))
        param = next((p for p in params if p.name == name), None)
        if param and cgen.param_name(name) != name:
            # A renamed parameter no longer matches the suffix convention
            named = {"nbytes_at": param.size, "len_at": param.length}
            named["nwritten_at"] = param.count
            found.update({cmd: to for cmd, to in named.items() if to})
        return "".join(f" @{cmd}{{{cgen.param_name(to)}}}" for cmd, to in found.items())

    tags = [
        (param(name), f"{cgen.param_name(name)} {text}{references(name)}")
        for name, text in doc.params.items()
    ]
    tags += [("return", doc.returns)] if doc.returns else []
    tags += list(doc.tags.items())
    if tags:
        body.append(" *")
    for tag, text in tags:
        body += para(text, f"@{tag} ")

    lines = ["/**"] + body + [" */"]
    return "\n" + "\n".join(f"{indent}{line}".rstrip() for line in lines)


def string_literal(text: str, control: str = "\\{:03o}") -> str:
    """'text' as a string literal of C, and of the languages escaping as C does;
    'control' formats a control character, a byte that is not UTF-8, and a '?'
    followed by another, which C would read as a trigraph"""

    named = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\t": "\\t", "\r": "\\r"}

    def escape(idx: int, ch: str) -> str:
        code = ord(ch)
        if 0xDC80 <= code <= 0xDCFF:
            return control.format(code - 0xDC00)
        if code < 0x20 or code == 0x7F or text[idx : idx + 2] == "??":
            return control.format(code)
        return ch

    escaped = (named.get(ch) or escape(idx, ch) for idx, ch in enumerate(text))
    return '"' + "".join(escaped) + '"'


def define_value(value) -> str:
    if isinstance(value, decls.StrLiteral):
        return string_literal(value.value)
    if value.base == 16 and value.value >= 0:
        return hex(value.value)
    return str(value.value)


def header(model: Model) -> str:
    """The C API, lib<prefix>.h, as the C target emits it, for a target that
    includes it in what it emits"""

    template = CAPI.environment().get_template("header.h.template")
    return template.render(**CAPI.context(model))


class CAPI(Target):
    NAME = "capi"
    TOOLCHAINS = (toolchain.CC,)
    FORMATTERS = (formatter.CLANG_FORMAT,)
    CFLAGS = CFLAGS

    @staticmethod
    def environment() -> Environment:
        env = Environment(
            loader=FileSystemLoader(Path(__file__).parent),
            undefined=StrictUndefined,
            keep_trailing_newline=True,
        )
        env.filters.update(
            comment=comment,
            decl=cgen.decl,
            docblock=docblock,
            record_doc=record_doc,
            define_value=define_value,
            field_decl=cgen.field_decl,
            signature=cgen.signature,
            sized_call=cgen.sized_call,
            unsized=cgen.unsized,
            pointer_type=cgen.pointer_type,
            tag=cgen.tag,
            counted=decls.counted,
        )
        return env

    @staticmethod
    def context(model: Model) -> dict:
        prefix = cgen.c_ident(model.meta.prefix).upper()
        entities = model.entities
        printer = cgen.Printer(model)
        records = [e for e in entities if isinstance(e, decls.RECORDS)]
        defaults = {"stdbool.h", "stddef.h", "stdint.h", "stdio.h"}
        return {
            "meta": model.meta,
            "PREFIX": prefix,
            "prefix": cgen.c_ident(model.meta.prefix),
            # What the format enum and the options of the printers are named by
            "PROJECT": prefix,
            "project": cgen.c_ident(model.meta.prefix),
            "shared": False,
            "guard": f"LIB{prefix}_H",
            "api_header": f"lib{model.meta.prefix}.h",
            "includes": [
                f"<{name}>" for name in model.meta.prelude if name not in defaults
            ]
            + [
                f"<{e.name}>" if e.system else f'"{e.name}"'
                for e in entities
                if isinstance(e, decls.Include) and e.name not in defaults
            ],
            "defines": [e for e in entities if isinstance(e, decls.Define)],
            "enums": [e for e in entities if isinstance(e, decls.Enum)],
            "records": records,
            "complete": cgen.ordered_records(model),
            "typedefs": [e for e in entities if isinstance(e, decls.Typedef)],
            "functions": [e for e in entities if isinstance(e, decls.Function)],
            "printer": printer,
            "variable": cgen.variable(model),
            "helpers": printer.helpers(cgen.ordered_records(model)),
            # The header form of capi_pp makes the printers static inline
            "header_form": False,
            "storage": "",
            "static": "static",
            "value_key": VALUE_KEY,
            "layout": model.meta.abi == host_abi(),
            "spelled": cgen.spellings(model),
            "standard": list(STANDARD_HEADERS),
        }

    def emit(self, model: Model) -> list:
        prefix = model.meta.prefix
        return self.render(
            model,
            [
                (f"lib{prefix}.h", "header.h.template"),
                (f"{prefix}_pp.c", "pp.c.template"),
                (f"{prefix}_check.c", "check.c.template"),
                (f"{prefix}_signatures.c", "signatures.c.template"),
            ],
        )

    def context_of(self, model: Model) -> dict:
        """The context the templates are rendered in, by the target's options"""

        return self.context(model)

    def sources(self, model: Model) -> list:
        """The C files the check program is compiled from"""

        prefix = model.meta.prefix
        return [self.output / f"{prefix}_pp.c", self.output / f"{prefix}_check.c"]

    def render(self, model: Model, files: list) -> list:
        """Write each (filename, template) of 'files'; returns the paths"""

        env = self.environment()
        context = self.context_of(model)
        paths = []
        for filename, template in files:
            path = self.output / filename
            path.write_text(env.get_template(template).render(**context))
            paths.append(path)

        return paths

    def check(self, model: Model) -> list:
        """Build and run the check program, and return the list of failures"""

        failures = toolchain.missing(self.TOOLCHAINS)
        if failures:
            return failures
        cc = toolchain.CC.command()

        binary, failures = self.build(model, cc)
        if failures:
            return failures

        return self.signatures(model, cc) + self.run(binary)

    def build(self, model: Model, cc: str):
        """Compile the printers and the check program; returns the program, and
        what failed"""

        prefix = model.meta.prefix
        binary = self.output / f"{prefix}_check"
        cmd = [cc, *self.CFLAGS, "-I", str(self.output)]
        cmd += [f"-I{path}" for path in self.include]
        cmd += [str(path) for path in self.sources(model)]
        cmd += ["-o", str(binary)]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        (self.output / "cc.log").write_text(
            f"{' '.join(cmd)}\n{proc.stdout}{proc.stderr}"
        )
        if proc.returncode:
            return binary, [f"compiling the check failed:\n{proc.stderr}"]
        return binary, []

    def run(self, binary: Path) -> list:
        """Run the check program, printing YAML and JSON, and parse what it
        prints; returns what failed"""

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

    def signatures(self, model: Model, cc: str) -> list:
        """Compile the check of the signatures with the headers the IR was
        parsed from. Where a header is not found, the signatures are not
        checked, and a warning says so."""

        log_path = self.output / "signatures.log"
        note = self.headers_unchecked(model)
        if note:
            log_path.write_text(f"{note}\n")
            log.warning("capi: %s", note)
            return []

        source = self.output / f"{model.meta.prefix}_signatures.c"
        cmd = [cc, "-std=gnu11", "-fsyntax-only"]
        cmd += [f"-I{path}" for path in self.include] + [str(source)]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        log_path.write_text(f"{' '.join(cmd)}\n{proc.stdout}{proc.stderr}")
        if proc.returncode:
            return [f"the signatures disagree with the headers:\n{proc.stderr}"]
        return []


class CAPIPP(CAPI):
    """The C target's pretty-printers alone: ``lib<prefix>_pp.h`` includes the
    headers the IR was parsed from, rather than the C target's ``lib<prefix>.h``.
    The check compiles them with those headers, found in the include
    directories.

    The option ``form`` chooses how the printers are compiled. ``library``, the
    default, declares them in the header and defines them in ``<prefix>_pp.c``,
    for an API to compile into its own library. ``header`` defines the
    printers in the header, static inline, and the helpers they call, static,
    and emits no ``<prefix>_pp.c``. The helpers are under one include guard,
    so that the headers of several runs can be included together; each run
    needs a prefix of its own.

    The option ``project`` names the enum of the output formats and the struct
    of the options, ``<project>_pr`` and ``<project>_pr_opts``, in place of the
    prefix, so that several runs share them."""

    NAME = "capi_pp"
    OPTIONS = {"form": ("library", "header"), "project": ()}
    # GNU C11: the check program is compiled with the API's own headers
    CFLAGS = ["-std=gnu11", "-O2", "-Wall", "-Wextra", "-Werror"]

    @staticmethod
    def context(model: Model, form: str = "library", project: str = "") -> dict:
        context = CAPI.context(model)
        prefix = context["PREFIX"]
        context.update(
            guard=f"LIB{prefix}_PP_H",
            api_header=f"lib{model.meta.prefix}_pp.h",
            shared=True,
        )
        if project:
            context.update(PROJECT=project.upper(), project=project)
        if form == "header":
            context.update(
                header_form=True,
                storage="static inline ",
                static="static inline",
                helpers=set(cgen.HELPERS) if context["complete"] else set(),
            )
        return context

    def context_of(self, model: Model) -> dict:
        return self.context(model, self.options["form"], self.options["project"])

    def sources(self, model: Model) -> list:
        if self.options["form"] == "header":
            return [self.output / f"{model.meta.prefix}_check.c"]
        return super().sources(model)

    def emit(self, model: Model) -> list:
        prefix = model.meta.prefix
        files = [(f"lib{prefix}_pp.h", "pp.h.template")]
        if self.options["form"] == "library":
            files.append((f"{prefix}_pp.c", "pp.c.template"))
        files.append((f"{prefix}_check.c", "check.c.template"))
        return self.render(model, files)

    def check(self, model: Model) -> list:
        """Build and run the check program with the headers the IR was parsed
        from; returns what failed, also that a header is not found"""

        missing = self.headers_missing(model)
        if missing:
            return [f"the printers are not checked: {missing}"]

        failures = toolchain.missing(self.TOOLCHAINS)
        if failures:
            return failures

        binary, failures = self.build(model, toolchain.CC.command())
        return failures or self.run(binary)
