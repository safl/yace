# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: GPL-2.0-only

"""
The C++ target: the idiomatic C++ layer of the API, over the C API, which is
its raw layer, as C++ includes C headers

Emits, into ``<output>/cpp``:

* ``<prefix>.hpp``, the layer, header-only
* ``<prefix>_check.cpp``, the check program

for the C++ standard that the option ``std`` names, ``c++20`` or ``c++17``,
and the C API into ``<output>/capi``, as the C target does, which the layer
includes; the layer has printers of its own, printing what the C API's
pretty-printers print.
"""

import json
import subprocess
from pathlib import Path

import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined

from yace import formatter, toolchain
from yace.ir import decls
from yace.ir.model import Model, host_abi
from yace.targets.capi import cgen
from yace.targets.capi.target import CAPI, comment
from yace.targets.target import Target

from . import cppgen


def cxxflags(std: str) -> list:
    """The flags that the check is built with, as the C++ standard 'std'"""

    return [f"-std={std}", "-pedantic-errors", "-Wall", "-Wextra", "-Werror"]


CXXFLAGS = cxxflags("c++20")


class CPP(Target):
    NAME = "cpp"
    TOOLCHAINS = (toolchain.CXX,)
    FORMATTERS = (formatter.CLANG_FORMAT,)
    OPTIONS = {"std": ("c++20", "c++17")}

    def __init__(self, output: Path, include=None, options=None):
        super().__init__(output, include, options)
        self.capi = CAPI(output, include)

    def emit(self, model: Model) -> list:
        paths = self.capi.emit(model)

        env = Environment(
            loader=FileSystemLoader(Path(__file__).parent),
            undefined=StrictUndefined,
            keep_trailing_newline=True,
        )
        env.filters.update(comment=comment, counted=decls.counted, tag=cgen.tag)
        renderer = cppgen.Renderer(model, self.options["std"])
        prefix = cgen.c_ident(model.meta.prefix)
        context = {
            "meta": model.meta,
            "std": self.options["std"],
            "ns": renderer.ns,
            "guard": f"{prefix.upper()}_HPP",
            "body": renderer.render(),
            "operators": "\n".join(renderer.operators()),
            "complete": cgen.ordered_records(model),
            "layout": model.meta.abi == host_abi(),
        }
        for filename, template in [
            (f"{prefix}.hpp", "header.hpp.template"),
            (f"{prefix}_check.cpp", "check.cpp.template"),
        ]:
            path = self.output / filename
            path.write_text(env.get_template(template).render(**context))
            paths.append(path)

        return paths

    def check(self, model: Model) -> list:
        """Build and run the check program, and return the list of failures"""

        failures = toolchain.missing(self.TOOLCHAINS)
        if failures:
            return failures
        cxx = toolchain.CXX.command()

        prefix = cgen.c_ident(model.meta.prefix)
        includes = ["-I", str(self.capi.output), "-I", str(self.output)]
        includes += [f"-I{path}" for path in self.include]
        binary = self.output / f"{prefix}_check"
        flags = cxxflags(self.options["std"])
        cmd = [cxx, *flags, *includes, str(self.output / f"{prefix}_check.cpp")]
        cmd += ["-o", str(binary)]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        (self.output / "cc.log").write_text(
            f"{' '.join(cmd)}\n{proc.stdout}{proc.stderr}"
        )
        if proc.returncode:
            return [f"compiling the check failed:\n{proc.stderr}"]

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
                failures.append(f"the printers print invalid {fmt}: {exc}")

        return failures
