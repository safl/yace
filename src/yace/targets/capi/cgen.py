# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: GPL-2.0-only

"""
C code for the IR: declarations of its types, and the statements of the pretty-
printers. The C target's templates lay out the files; cgen produces what goes in
them that depends on the types.
"""

import re
from typing import Dict, List, Optional

from yace.ir import decls, types
from yace.ir.cparser import CXX_KEYWORDS
from yace.ir.model import Model
from yace.ir.semantics import SIZED


def param_name(name: str) -> str:
    """The name of a parameter in the generated header, which C++ includes too"""

    return f"{name}_" if name in CXX_KEYWORDS else name


def c_ident(text: str) -> str:
    return re.sub(r"[^0-9A-Za-z_]", "_", text)


def decl(typ, inner: str = "", spelled: Optional[Dict[str, str]] = None) -> str:
    """The C declaration of 'inner' as a 'typ', such as ``int *x``; a record or
    enum named in 'spelled' is spelled as it says, rather than by tag and name"""

    spelled = spelled or {}

    def join(base: str, inner: str) -> str:
        return f"{base} {inner}" if inner else base

    const = "const " if getattr(typ, "const", False) else ""

    if isinstance(typ, types.Builtin):
        return join(f"{const}{typ.name}", inner)
    if isinstance(typ, types.Record):
        name = spelled.get(typ.name, f"{typ.tag} {typ.name}")
        return join(f"{const}{name}", inner)
    if isinstance(typ, types.EnumRef):
        name = spelled.get(typ.name, f"enum {typ.name}")
        return join(f"{const}{name}", inner)
    if isinstance(typ, types.TypedefRef):
        return join(f"{const}{typ.name}", inner)
    if isinstance(typ, types.Pointer):
        star = (
            "*const " + inner
            if typ.const and inner
            else "*const" if typ.const else "*" + inner
        )
        if isinstance(typ.to, (types.Array, types.FunctionType)):
            star = f"({star})"
        return decl(typ.to, star, spelled)
    if isinstance(typ, types.Array):
        length = "" if typ.length is None else str(typ.length)
        return decl(typ.of, f"{inner}[{length}]", spelled)
    if isinstance(typ, types.FunctionType):
        params = ", ".join(decl(p.typ, param_name(p.name), spelled) for p in typ.params)
        params = params or "void"
        if typ.variadic:
            params += ", ..."
        return decl(typ.ret, f"{inner}({params})", spelled)

    raise ValueError(f"no C spelling for {typ!r}")


def field_decl(field: decls.Field) -> str:
    text = decl(field.typ, field.name)
    return f"{text} : {field.bits}" if field.bits is not None else text


def signature(function: decls.Function) -> str:
    """The function's declaration, with the return type on a line of its own"""

    params = ", ".join(decl(p.typ, param_name(p.name)) for p in function.params)
    params = params or "void"
    if function.variadic:
        params += ", ..."
    declarator = f"{function.name}({params})"

    mark = "\0"
    ret = decl(function.ret, mark)
    if ret.endswith(" " + mark):
        return f"{ret[:-2]}\n{declarator}"
    if ret.endswith("*" + mark):
        return f"{ret[:-1]}\n{declarator}"
    return decl(function.ret, declarator)


def unsized(function: decls.Function) -> Optional[decls.Function]:
    """The static inline function that C calls in place of 'function': named
    without '_sized', and without the sizes of the @recparam records. None
    where 'function' takes no such record, or is variadic, as C cannot pass on
    the arguments of an ellipsis. A parameter without a name is named 'arg'
    and its index."""

    sizes = {p.size for p in function.params if p.size}
    if not sizes or function.variadic:
        return None
    records = {p.name for p in function.params if p.size}
    doc = function.doc.model_copy(
        update={
            "params": {k: v for k, v in function.doc.params.items() if k not in sizes},
            "records": [],
            "references": {
                k: v for k, v in function.doc.references.items() if k not in records
            },
        }
    )
    return function.model_copy(
        update={
            "name": function.name[: -len(SIZED)],
            "params": [
                p.model_copy(update={"size": None, "name": p.name or f"arg{idx}"})
                for idx, p in enumerate(function.params)
                if p.name not in sizes
            ],
            "doc": doc,
        }
    )


def sized_call(function: decls.Function) -> str:
    """The statement of the function that unsized() describes: a call of
    'function', passing the size of each record"""

    records = {p.size: p.name for p in function.params if p.size}
    args = [
        (
            f"sizeof(*{param_name(records[p.name])})"
            if p.name in records
            else param_name(p.name or f"arg{idx}")
        )
        for idx, p in enumerate(function.params)
    ]
    call = f"{function.name}({', '.join(args)});"
    void = isinstance(function.ret, types.Builtin) and function.ret.name == "void"
    return call if void else f"return {call}"


def pointer_type(function: decls.Function, spelled: Dict[str, str]) -> str:
    """The type of a pointer to 'function', as the headers spell its types"""

    params = ", ".join(decl(p.typ, "", spelled) for p in function.params) or "void"
    if function.variadic:
        params += ", ..."
    return decl(function.ret, f"(*)({params})", spelled)


def spellings(model: Model) -> Dict[str, str]:
    """The records and enums the headers spell other than by tag and name"""

    kinds = (decls.Struct, decls.Union, decls.Enum)
    return {
        e.name: e.spelled for e in model.entities if isinstance(e, kinds) and e.spelled
    }


def record_deps(record, model: Model) -> List[str]:
    """The records 'record' contains by value, which must be complete before it"""

    typedefs = model.typedefs()
    found = []

    def visit(typ):
        if isinstance(typ, types.Record):
            found.append(typ.name)
        elif isinstance(typ, types.Array):
            visit(typ.of)
        elif isinstance(typ, types.TypedefRef) and typ.name in typedefs:
            visit(typedefs[typ.name].typ)

    for field in record.fields:
        visit(field.typ)
    return found


def ordered_records(model: Model) -> list:
    """The records with fields, each after those it contains by value"""

    records = {
        e.name: e for e in model.entities if isinstance(e, decls.RECORDS) and e.fields
    }
    ordered: list = []
    seen: set = set()

    def visit(name, stack=()):
        if name in seen or name not in records or name in stack:
            return
        for dep in record_deps(records[name], model):
            visit(dep, stack + (name,))
        seen.add(name)
        ordered.append(records[name])

    for name in records:
        visit(name)
    return ordered


def tag(record) -> str:
    return "union" if isinstance(record, decls.Union) else "struct"


# Every helper; the header form of capi_pp defines all of them
HELPERS = frozenset(
    "key eol null num bool int uint float ptr chr strn str nest list list_end bits part"
    " bits_end fit".split()
)

# The helpers that each helper calls, so that only the helpers used are generated
HELPER_DEPS = {
    "null": ("key", "eol"),
    "bool": ("key", "eol"),
    "int": ("key", "num", "eol"),
    "uint": ("key", "num", "eol"),
    "float": ("key", "eol"),
    "ptr": ("key", "eol"),
    "str": ("strn",),
    "strn": ("key", "chr", "eol"),
    "nest": ("key",),
    "list": ("key",),
    "list_end": ("eol",),
    "bits": ("key", "num"),
    "part": ("num",),
    "bits_end": ("eol",),
}


class Printer(object):
    """The C statements printing the fields of a record, one call of a helper of
    the pretty-printers for each value, to the printing context ``pp``"""

    def __init__(self, model: Model):
        self.typedefs = model.typedefs()
        self.records = {name: r for name, r in model.records().items() if r.fields}

    def resolve(self, typ):
        """'typ', through typedefs declared in the IR"""

        while isinstance(typ, types.TypedefRef) and typ.name in self.typedefs:
            typ = self.typedefs[typ.name].typ
        return typ

    def value(
        self,
        typ,
        key: str,
        expr: str,
        pp: str = "pp",
        depth: int = 0,
        packed: bool = False,
    ) -> List[str]:
        """Statements printing 'expr' by 'key', a string literal, or NULL for an
        element of a list; of a field of a 'packed' record, a record is printed
        through a copy, as its address may not be aligned"""

        typ = self.resolve(typ)

        def call(helper: str, *args: str) -> List[str]:
            return [f"wrtn += yace_pp_{helper}(&{pp}, {', '.join((key,) + args)});"]

        if isinstance(typ, types.Builtin):
            name = typ.name
            if name == "bool":
                return call("bool", expr)
            if name in ("float", "double"):
                return call("float", f"(double){expr}")
            if (
                name.startswith("unsigned")
                or name.startswith("uint")
                or name == "size_t"
            ):
                return call("uint", f"(uintmax_t){expr}")
            if name == "void":
                return call("null")
            return call("int", f"(intmax_t){expr}")

        if isinstance(typ, types.EnumRef):
            return call("int", f"(intmax_t){expr}")

        if isinstance(typ, types.Pointer):
            if types.is_string(typ):
                return call("str", expr)
            # No cast through 'void *': a pointer to an external typedef may be
            # a function pointer
            return call("ptr", f"(uintptr_t){expr}")

        if isinstance(typ, types.Array):
            if typ.length is None:
                return call("null")
            elem = self.resolve(typ.of)
            if isinstance(elem, types.Builtin) and elem.name == "char":
                return call("strn", expr, str(typ.length))
            lst, idx = f"l{depth}", f"i{depth}"
            lines = [
                "{",
                f"\tstruct yace_pp {lst};",
                "",
                f"\twrtn += yace_pp_list(&{pp}, &{lst}, {key});",
                f"\tfor (size_t {idx} = 0; {idx} < {typ.length}; ++{idx}) {{",
            ]
            lines += [
                "\t\t" + line if line else line
                for line in self.value(
                    elem, "NULL", f"{expr}[{idx}]", lst, depth + 1, packed
                )
            ]
            lines += ["\t}", f"\twrtn += yace_pp_list_end(&{pp});", "}"]
            if depth:  # in the body of a loop, which is a block already
                return [line[1:] for line in lines[1:-1]]
            return lines

        if isinstance(typ, types.Record):
            if typ.name not in self.records:
                return call("null")
            nest = call("nest")
            counted = decls.counted(self.records[typ.name])

            def size(of: str) -> str:
                return f", sizeof({of})" if counted else ""

            if packed:
                local = f"v{depth}"
                return [
                    "{",
                    f"\tconst {typ.tag} {typ.name} {local} = {expr};",
                    "",
                    "\t" + nest[0],
                    f"\twrtn += yace_pp_rec_{typ.name}({pp}, &{local}{size(local)});",
                    "}",
                ]
            return nest + [
                f"wrtn += yace_pp_rec_{typ.name}({pp}, &{expr}{size(expr)});"
            ]

        return call("null")

    def body(self, record) -> List[str]:
        """The statements printing the named fields of 'record', at 'obj'"""

        named = [f for f in record.fields if f.printed]
        counted = decls.counted(record)
        unused = ["(void)nbytes;"] if counted and not counted.printed else []
        if not named:
            return ["(void)obj;"] + unused

        lines: List[str] = unused
        for field in named:
            key, expr = f'"{field.name}"', f"obj->{field.name}"
            if field is counted or field.end:
                lines += self.entries(record, field)
                continue
            if not field.masks:
                lines += self.value(field.typ, key, expr, packed=record.packed)
                continue
            lines.append(f"wrtn += yace_pp_bits(&pp, {key}, (uintmax_t){expr});")
            for mask in field.masks:
                part = f"((uintmax_t){expr} & {mask.define}) >> {mask.lo}"
                lines.append(f'wrtn += yace_pp_part(&pp, "{mask.name}", {part});')
            lines.append("wrtn += yace_pp_bits_end(&pp);")
        return lines

    def entries(self, record, field) -> List[str]:
        """The statements printing the entries of the array 'field': as many as
        its length says and as 'nbytes', the size of the record with its
        entries, has room for; or those up to its end"""

        key, expr = f'"{field.name}"', f"obj->{field.name}"
        room = f"nbytes - offsetof({tag(record)} {record.name}, {field.name})"
        if field.entry:
            entry = self.records[field.entry]
            spelled = f"{tag(entry)} {entry.name}"
            counted = decls.counted(entry)
            size = (
                f"yace_pp_len_{entry.name}(entry, room)"
                if counted or entry.sized
                else "sizeof(*entry)"
            )
            fits = f"room >= sizeof({spelled})"
            most = "<=" if field.last else "<"
            loop = (
                f"for (uintmax_t i0 = 0; i0 {most} obj->{field.length} && {fits}; ++i0)"
            )
            stop = ["\t\tif (!size) {", "\t\t\tbreak;", "\t\t}"] if entry.sized else []
            if field.end:
                room, loop = f"sizeof({expr})", f"while ({fits})"
                ended = f"!entry->{field.end}" + (" || !size" if entry.sized else "")
                stop = [f"\t\tif ({ended}) {{", "\t\t\tbreak;", "\t\t}"]
            return [
                "{",
                "\tstruct yace_pp l0;",
                f"\tconst uint8_t *at = {expr};",
                f"\tsize_t room = {room};",
                "",
                f"\twrtn += yace_pp_list(&pp, &l0, {key});",
                f"\t{loop} {{",
                f"\t\tconst {spelled} *entry = (const {spelled} *)at;",
                f"\t\tconst size_t size = {size};",
                "",
                *stop,
                "\t\twrtn += yace_pp_nest(&l0, NULL);",
                f"\t\twrtn += yace_pp_rec_{entry.name}(l0, entry"
                f"{', size' if counted else ''});",
                "\t\tat += size;",
                "\t\troom -= size;",
                "\t}",
                "\twrtn += yace_pp_list_end(&pp);",
                "}",
            ]
        fit = (
            f"yace_pp_fit(obj->{field.length}, {int(field.last)}, {room},"
            f" sizeof({expr}[0]))"
        )
        elem = self.resolve(field.typ.of)
        if isinstance(elem, types.Builtin) and elem.name == "char":
            return [f"wrtn += yace_pp_strn(&pp, {key}, {expr}, {fit});"]
        value = self.value(elem, "NULL", f"{expr}[i0]", "l0", 1, record.packed)
        return [
            "{",
            "\tstruct yace_pp l0;",
            f"\tconst size_t n0 = {fit};",
            "",
            f"\twrtn += yace_pp_list(&pp, &l0, {key});",
            "\tfor (size_t i0 = 0; i0 < n0; ++i0) {",
            *["\t\t" + line if line else line for line in value],
            "\t}",
            "\twrtn += yace_pp_list_end(&pp);",
            "}",
        ]

    def helpers(self, records) -> set:
        """The helpers the printers of 'records' call; clang warns of an unused
        static function, also an inline one"""

        text = "\n".join("\n".join(self.body(r)) for r in records)
        found = set(re.findall(r"\byace_pp_(\w+)\(", text))
        used: set = set()
        todo = [name for name in found if not name.startswith(("rec_", "len_"))]
        while todo:
            name = todo.pop()
            if name not in used:
                used.add(name)
                todo += HELPER_DEPS.get(name, ())
        return used


def variable(model: Model) -> set:
    """The names of the records whose size varies, by a counted array or as
    @size_at says, that are the entries of another record's array, so that the
    printers need their size"""

    records = [e for e in model.entities if isinstance(e, decls.RECORDS)]
    entries = {f.entry for r in records for f in r.fields if f.entry}
    return {
        r.name for r in records if r.name in entries and (r.sized or decls.counted(r))
    }
