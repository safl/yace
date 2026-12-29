# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: GPL-2.0-only

"""
rgen produces the Rust code that depends on the IR: names, the Rust type of
each IR type, and the statements of the pretty-printers. The templates of the
Rust target lay out the crate around that code.
"""

import ctypes
import re
from typing import Dict, List, Optional, Sequence

from yace.ir import decls, types
from yace.ir.masks import VALUE_KEY
from yace.ir.model import Model
from yace.targets.capi.target import string_literal
from yace.targets.layout import bitfield
from yace.targets.python.pygen import CTYPES, camel

RUST_TYPES = {
    "bool": "bool",
    "char": "c_char",
    "signed char": "c_schar",
    "unsigned char": "c_uchar",
    "short": "c_short",
    "unsigned short": "c_ushort",
    "int": "c_int",
    "unsigned int": "c_uint",
    "long": "c_long",
    "unsigned long": "c_ulong",
    "long long": "c_longlong",
    "unsigned long long": "c_ulonglong",
    "float": "c_float",
    "double": "c_double",
    "int8_t": "i8",
    "int16_t": "i16",
    "int32_t": "i32",
    "int64_t": "i64",
    "uint8_t": "u8",
    "uint16_t": "u16",
    "uint32_t": "u32",
    "uint64_t": "u64",
    "intptr_t": "isize",
    "uintptr_t": "usize",
    "size_t": "usize",
    "ssize_t": "isize",
    "ptrdiff_t": "isize",
}

KEYWORDS = set(
    "as async await break const continue crate dyn else enum extern false fn for"
    " if impl in let loop match mod move mut pub ref return self Self static struct"
    " super trait true type unsafe use where while abstract become box do final gen"
    " macro override priv try typeof unsized virtual yield".split()
)
NOT_RAW = {"crate", "self", "Self", "super"}  # keywords r# cannot escape


def ident(name: str) -> str:
    """Return 'name', escaped for Rust"""

    if name in NOT_RAW:
        return f"{name}_"
    return f"r#{name}" if name in KEYWORDS else name


def doc_lines(doc, errors: str = "", lead: Sequence[str] = ()) -> List[str]:
    """Return 'doc' as the lines of a Rust doc comment, without the '///'.
    'lead' is a paragraph before the sections; 'errors' says when the function
    fails."""

    lines = []
    if doc.brief:
        lines.append(doc.brief)
    for para in [p for p in doc.description.split("\n\n") if p]:
        lines += [""] + para.splitlines()
    for line in doc.prose():
        lines += ["", line]
    if lead:
        lines += ([""] if lines else []) + list(lead)
    if doc.params:
        lines += ["", "# Parameters", ""]
        lines += [f"* `{name}`: {text}" for name, text in doc.params.items()]
    if doc.returns:
        lines += ["", "# Returns", "", doc.returns]
    if errors:
        lines += ["", "# Errors", "", errors]
    return lines


class Namer(object):
    """Maps the C name of a type to its Rust name: CamelCase, or the C name
    where two would share one"""

    def __init__(self, model: Model):
        self.records = model.records()
        self.typedefs = model.typedefs()
        self.enums = model.enums()
        self.stubs: Dict[str, str] = {}

        self.aliases = {
            name
            for name, typedef in self.typedefs.items()
            if isinstance(typedef.typ, (types.Record, types.EnumRef))
            and typedef.typ.name == name
        }
        wanted: Dict[str, List[str]] = {}
        named = [*self.records, *self.enums]
        for name in named + [t for t in self.typedefs if t not in self.aliases]:
            wanted.setdefault(camel(name), []).append(name)
        self.names = {}
        for rust, cnames in wanted.items():
            for cname in cnames:
                self.names[cname] = ident(rust if len(cnames) == 1 else cname)

    def __call__(self, cname: str) -> str:
        if cname in self.names:
            return self.names[cname]
        if cname not in self.stubs:
            self.stubs[cname] = ident(camel(cname) or cname)
        return self.stubs[cname]

    def resolve(self, typ):
        while isinstance(typ, types.TypedefRef) and typ.name in self.typedefs:
            typ = self.typedefs[typ.name].typ
        return typ

    def rtype(self, typ, param: bool = False) -> str:
        """Return the Rust type of 'typ'; with 'param', an array is a pointer"""

        if isinstance(typ, types.Builtin):
            return "c_void" if typ.name == "void" else RUST_TYPES[typ.name]

        if isinstance(typ, types.Pointer):
            to = typ.to
            if isinstance(to, types.FunctionType):
                return self.function(to)
            if isinstance(to, types.TypedefRef) and isinstance(
                self.resolve(to), types.FunctionType
            ):
                return self(to.name)
            mut = "const" if getattr(to, "const", False) else "mut"
            return f"*{mut} {self.rtype(to)}"

        if isinstance(typ, types.Array):
            if param:
                mut = "const" if getattr(typ.of, "const", False) else "mut"
                return f"*{mut} {self.rtype(typ.of)}"
            return f"[{self.rtype(typ.of)}; {typ.length or 0}]"

        if isinstance(typ, (types.Record, types.EnumRef, types.TypedefRef)):
            if isinstance(typ, types.EnumRef) and typ.name not in self.enums:
                return "c_int"
            return self(typ.name)

        if isinstance(typ, types.FunctionType):
            return self.function(typ)

        raise ValueError(f"no Rust type for {typ!r}")

    def function(self, typ: types.FunctionType) -> str:
        """Return the nullable function pointer type of 'typ'"""

        params = [self.rtype(p.typ, True) for p in typ.params]
        if typ.variadic:
            params.append("...")
        ret = self.ret(typ.ret)
        return f'Option<unsafe extern "C" fn({", ".join(params)}){ret}>'

    def ret(self, typ) -> str:
        if isinstance(typ, types.Builtin) and typ.name == "void":
            return ""
        return f" -> {self.rtype(typ)}"

    def underlying(self, enum: decls.Enum) -> str:
        return self.rtype(enum.underlying) if enum.underlying else "c_int"


def define_type(value) -> str:
    """Return the type of a #define's constant"""

    if isinstance(value, decls.StrLiteral):
        return "&CStr"
    if -(2**31) <= value.value < 2**31:
        return "i32"
    if -(2**63) <= value.value < 2**63:
        return "i64"
    return "u64"


def define_value(value) -> str:
    if isinstance(value, decls.StrLiteral):
        return "c" + string_literal(value.value, "\\x{:02x}")
    if value.base == 16 and value.value >= 0:
        return hex(value.value)
    return str(value.value)


PRINTER_METHODS = {"yace_json", "yace_yaml", "yace_json_of", "yace_yaml_of"}
PRINTER_METHODS |= {"yace_len", "fpr_bytes", "pr_bytes"}


def accessors(record, namer: Namer) -> List[str]:
    """Return the methods that read and write the parts of the fields of bits
    of 'record'; a union's field is read in unsafe"""

    union = isinstance(record, decls.Union)
    lines: List[str] = []
    for field in record.fields:
        typ = namer.rtype(field.typ)
        place = f"self.{ident(field.name)}"
        read = f"unsafe {{ {place} }}" if union else place
        for mask in field.masks:
            name = f"{field.name}_{mask.name}"
            if name in PRINTER_METHODS:
                name += "_"
            bits = f"{mask.width} bit{'s' * (mask.width > 1)}"
            lines += [""] if lines else []
            lines += [f"    /// {line}".rstrip() for line in doc_lines(mask.doc)]
            lines += [
                f"    pub fn {name}(&self) -> {typ} {{",
                f"        ({read} & {mask.value:#x}) >> {mask.lo}",
                "    }",
                "",
                f"    /// Sets the part of '{field.name}' that {name}() reads;",
                f"    /// panics when 'value' does not fit in {bits}",
                f"    pub fn set_{name}(&mut self, value: {typ}) {{",
                f'        assert!(value <= {mask.largest:#x}, "{name} is {bits}");',
                f"        {place} = ({read} & !{mask.value:#x})"
                f" | (value << {mask.lo});",
                "    }",
            ]
    return lines


def debug(record, namer: Namer, blob: bool) -> List[str]:
    """Return an impl of Debug for 'record', or nothing where derive(Debug)
    names the fields as C does. It shows no field of a union, as reading the
    wrong member may be unsound, nor of a blob, which has none to read."""

    name = namer(record.name)
    union = isinstance(record, decls.Union)
    renamed = [f for f in record.fields if ident(f.name).removeprefix("r#") != f.name]
    if not (union or blob or renamed):
        return []
    lines = [
        f"impl fmt::Debug for {name} {{",
        "    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {",
        f'        f.debug_struct("{name}")',
    ]
    if union or blob:
        lines.append("            .finish_non_exhaustive()")
    else:
        lines += [
            f'            .field("{field.name}", &{place(record, field)})'
            for field in record.fields
        ]
        lines.append("            .finish()")
    return lines + ["    }", "}"]


def place(record, field, of: str = "self") -> str:
    """Return the expression of 'field' of 'of', a 'record'; a copy for a packed
    record, whose fields may be unaligned"""

    expr = f"{of}.{ident(field.name)}"
    return f"{{ {expr} }}" if record.packed else expr


def receiver(expr: str) -> str:
    """Return 'expr' as a method receiver in a statement, in parentheses if a block"""

    return f"({expr})" if expr.startswith("{") else expr


def integer(expr: str) -> str:
    """Return the statement printing the integer 'expr', as 'hex' says"""

    if " >> " in expr or expr.startswith("if "):
        expr = f"({expr})"
    return f"yace_pp::int(w, {expr} as i128, hex)?;"


def used(lines: List[str]) -> List[str]:
    """Return 'lines', the body of a printer, discarding 'hex' when unused"""

    code = [re.sub(r'"(?:[^"\\]|\\.)*"', '""', line) for line in lines]
    if any(re.search(r"\bhex\b", line) for line in code):
        return lines
    return ["let _ = hex;"] + lines


class Printer(object):
    """Produces the Rust statements that print a record"""

    def __init__(self, model: Model, namer: Namer):
        self.namer = namer
        self.records = {name: r for name, r in model.records().items() if r.fields}
        self.enums = model.enums()
        self.blobs: set = set()  # names of the records declared as their bytes

    def value(self, typ, expr: str, depth: int = 0) -> List[str]:
        """Return the statements printing 'expr'"""

        typ = self.namer.resolve(typ)

        if isinstance(typ, types.Builtin):
            if typ.name in ("float", "double"):
                return [f"w.write_all(yace_pp::g({expr} as f64).as_bytes())?;"]
            if typ.name == "void":
                return ['w.write_all(b"null")?;']
            if typ.name == "bool":
                return [f'write!(w, "{{}}", {expr})?;']
            return [integer(expr)]

        if isinstance(typ, types.EnumRef):
            return [integer(f"{expr}.0")]

        if isinstance(typ, types.Pointer):
            if types.is_string(typ):
                # Passing by value copies the field, so the copying braces go
                bare = expr[2:-2] if expr.startswith("{ ") else expr
                return [f"yace_pp::str(w, {bare})?;"]
            if self.namer.rtype(typ).startswith("Option<"):
                return [f"yace_pp::ptr(w, {expr}.map_or(0, |f| f as usize))?;"]
            return [f"yace_pp::ptr(w, {expr} as usize)?;"]

        if isinstance(typ, types.Array):
            if not typ.length:
                return ['w.write_all(b"null")?;']
            elem = self.namer.resolve(typ.of)
            if isinstance(elem, types.Builtin) and elem.name == "char":
                return [f"yace_pp::strn(w, &{expr})?;"]
            idx, item = f"i{depth}", f"v{depth}"
            lines = [
                'w.write_all(b"[")?;',
                f"for ({idx}, {item}) in {expr}.iter().copied().enumerate() {{",
                f'    if {idx} > 0 {{ w.write_all(b", ")?; }}',
            ]
            lines += ["    " + ln for ln in self.value(elem, item, depth + 1)]
            lines += ["}", 'w.write_all(b"]")?;']
            return lines

        if isinstance(typ, types.Record):
            if typ.name in self.records:
                return [f"{receiver(expr)}.yace_json(w, hex)?;"]
            return ['w.write_all(b"null")?;']

        if isinstance(typ, types.TypedefRef):
            return ['w.write_all(b"null")?;']

        return ['w.write_all(b"null")?;']

    def record_of(self, typ):
        typ = self.namer.resolve(typ)
        if isinstance(typ, types.Record):
            return self.records.get(typ.name)
        return None

    def parts(self, field, expr: str, json: bool) -> List[str]:
        """Return the statements printing a field of bits and its parts as a
        mapping on one line, in YAML in hexadecimal"""

        def put(text: str, value: str) -> List[str]:
            if not json:
                return [f'write!(w, "{text}: {{:#x}}", {value})?;']
            key = text.replace("{{", "{")
            return [f'w.write_all(b"{key}: ")?;', integer(value)]

        quote = '\\"' if json else ""
        lines = put(f"{{{{{quote}{VALUE_KEY}{quote}", expr)
        for mask in field.masks:
            part = f"({expr} & {mask.value:#x}) >> {mask.lo}"
            lines += put(f", {quote}{mask.name}{quote}", part)
        lines.append('w.write_all(b"}")?;')
        return lines

    def bits(self, field) -> str:
        """Return the expression that reads the bit-field 'field' from 'bytes',
        as the integer type C prints"""

        typ = self.namer.resolve(field.typ)
        at = bitfield(field, typ, self.enums)
        if at is None:
            raise ValueError(f"'{field.name}' is not a bit-field with an offset")
        args = f"&bytes[{at.first}..{at.first + at.nbytes}], {at.shift}, {at.width}"
        if at.kind == "bool":
            return f"yace_pp::bits({args}) != 0"
        if at.kind == "signed":
            return f"yace_pp::sbits({args})"
        if at.kind == "char":
            # C prints a char with the signedness char has on the platform
            return (
                f"if c_char::MIN != 0 {{ yace_pp::sbits({args}) }}"
                f" else {{ yace_pp::bits({args}) as i64 }}"
            )
        return f"yace_pp::bits({args})"

    def fields(self, record) -> list:
        """Return the fields printed"""

        return [f for f in record.fields if f.printed]

    def entries(self, record, field) -> List[str]:
        """Return the statements printing the entries of the array 'field': of a
        flexible array from 'all', the bytes of the record with its entries, and
        of an array that ends at an entry from the array"""

        if field.end:
            held = f"let held = {self.expr_of(record, field)};"
            loop = self.walk(field, "held[..]", "")
            return ["{", *[f"    {line}" for line in ('w.write_all(b"[")?;', held)]] + [
                *[f"    {line}" for line in loop],
                '    w.write_all(b"]")?;',
                "}",
            ]
        count = f"{place(record, self.length_of(record, field))} as u64"
        most = "<=" if field.last else "<"
        if field.entry:
            loop = self.walk(
                field, f"all[{field.offset // 8}..]", f"i0 {most} {count} && "
            )
        else:
            elem = self.namer.resolve(field.typ.of)
            rtype = self.namer.rtype(field.typ.of)
            loop = [
                f"let rest = &all[{field.offset // 8}..];",
                f"let fit = (rest.len() / {SIZE_OF}<{rtype}>()) as u64;",
                f"let count = {count};",
                f"let count = if count < fit {{ count{' + 1' * field.last} }}"
                " else { fit } as usize;",
                f"let first = rest.as_ptr() as *const {rtype};",
            ]
            if isinstance(elem, types.Builtin) and elem.name == "char":
                loop.append(
                    "yace_pp::strn(w, std::slice::from_raw_parts(first, count))?;"
                )
                return self.known(loop)
            loop += [
                "for i0 in 0..count {",
                "    let v0 = std::ptr::read_unaligned(first.add(i0));",
                '    if i0 > 0 { w.write_all(b", ")?; }',
                *["    " + line for line in self.value(elem, "v0", 1)],
                "}",
            ]
        return self.known(
            ['w.write_all(b"[")?;', *loop, 'w.write_all(b"]")?;'],
        )

    def walk(self, field, source: str, more: str) -> List[str]:
        """Return the loop printing the entries of 'field' from the bytes
        'source', while the condition 'more' holds"""

        name = self.namer(field.entry)
        entry = self.records[field.entry]
        counted = decls.counted(entry)
        varies = counted or entry.sized
        size = "v0.yace_len(rest.len())" if varies else f"{SIZE_OF}<{name}>()"
        ends = ["size == 0"] if entry.sized else []
        if field.end:
            end = next(f for f in entry.fields if f.name == field.end)
            ends.insert(0, f"{place(entry, end, 'v0')} == 0")
        return [
            f"let mut rest = &{source};",
            "let mut i0 = 0u64;",
            f"while {more}rest.len() >= {SIZE_OF}<{name}>() {{",
            f"    let first = rest.as_ptr() as *const {name};",
            "    let v0 = std::ptr::read_unaligned(first);",
            f"    let size = {size};",
            *([f"    if {' || '.join(ends)} {{ break; }}"] if ends else []),
            '    if i0 > 0 { w.write_all(b", ")?; }',
            (
                "    v0.yace_json_of(w, hex, Some(&rest[..size]))?;"
                if counted
                else "    v0.yace_json(w, hex)?;"
            ),
            "    rest = &rest[size..];",
            "    i0 += 1;",
            "}",
        ]

    def known(self, lines: List[str]) -> List[str]:
        """Return 'lines' run where 'all' is given, else printing null"""

        return [
            "if let Some(all) = all {",
            *["    " + line for line in lines],
            "} else {",
            '    w.write_all(b"null")?;',
            "}",
        ]

    def length_of(self, record, field):
        """Return the member that holds the length of the array 'field'"""

        return next(f for f in record.fields if f.name == field.length)

    def length(self, record) -> List[str]:
        """Return the body of yace_len(), the size of a record with its
        entries or as its @size_at gives it, at most 'nbytes'"""

        if record.sized:
            lines = ["let mut size = 0usize;"]
            for name in record.sized:
                held = next(f for f in record.fields if f.name == name)
                lines += [
                    f"let part = {place(record, held)} as u64;",
                    f"if part > ((nbytes - size) / {record.unit}) as u64 {{",
                    "    return nbytes;",
                    "}",
                    f"size += part as usize * {record.unit};",
                ]
            if record.added:
                lines += [
                    f"if nbytes - size < {record.added} {{",
                    "    return nbytes;",
                    "}",
                    f"size += {record.added};",
                ]
            return lines + [
                f"if size < {SIZE_OF}<Self>() {{ 0 }} else {{ size }}",
            ]
        field = decls.counted(record)
        count = f"{place(record, self.length_of(record, field))} as u64"
        rtype = self.namer.rtype(field.typ.of)
        head = (field.offset or 0) // 8
        return [
            f"let size = {SIZE_OF}<{rtype}>();",
            f"let count = {count};",
            f"let fit = ((nbytes - {head}) / size) as u64;",
            f"if count {'>=' if field.last else '>'} fit {{",
            "    return nbytes;",
            "}",
            f"{head} + (count as usize{' + 1' * field.last}) * size",
        ]

    def safe(self, record, unions: "Unions") -> bool:
        """Return whether the printers read any bytes as 'record' soundly:
        every bit pattern is a value, and none is a string to follow"""

        def plain(typ) -> bool:
            typ = self.namer.resolve(typ)
            if isinstance(typ, types.Array):
                return plain(typ.of)
            if isinstance(typ, types.Record):
                found = self.records.get(typ.name)
                return found is not None and all(plain(f.typ) for f in found.fields)
            return not types.is_string(typ) and unions.any_bits(typ)

        array = decls.counted(record)
        entry = self.records[array.entry] if array.entry else None
        fields = record.fields + (entry.fields if entry else [])
        return all(plain(f.typ) for f in fields)

    def head(self, record) -> List[str]:
        """Return the statement binding 'bytes' to the bytes of a blob"""

        if record.name not in self.blobs:
            return []
        return [
            "let bytes = std::slice::from_raw_parts(",
            "    self as *const Self as *const u8,",
            "    std::mem::size_of::<Self>(),",
            ");",
        ]

    def expr_of(self, record, field) -> str:
        """Return the expression of 'field', not a bit-field; a copy from the
        bytes of a blob"""

        if record.name not in self.blobs:
            return place(record, field)
        rtype = self.namer.rtype(field.typ)
        return (
            f"std::ptr::read_unaligned(bytes.as_ptr().add({field.offset // 8})"
            f" as *const {rtype})"
        )

    def field_value(self, record, field) -> List[str]:
        """Return the statements printing 'field', read from a blob's bytes"""

        if record.name in self.blobs and field.bits is not None:
            value = self.bits(field)
            if value.endswith("!= 0"):
                return [f'write!(w, "{{}}", {value})?;']
            return [integer(value)]
        return self.value(field.typ, self.expr_of(record, field))

    def json_body(self, record) -> List[str]:
        lines = self.head(record) + ['w.write_all(b"{")?;']
        for idx, field in enumerate(self.fields(record)):
            sep = ", " if idx else ""
            lines.append(f'w.write_all(b"{sep}\\"{field.name}\\": ")?;')
            if field.masks:
                lines += self.parts(field, self.part_of(record, field), json=True)
                continue
            if field.length or field.end:
                lines += self.entries(record, field)
                continue
            lines += self.field_value(record, field)
        lines.append('w.write_all(b"}")?;')
        return used(lines)

    def part_of(self, record, field) -> str:
        """Return the expression of a field of bits, for its parts"""

        if record.name in self.blobs and field.bits is not None:
            return f"({self.bits(field)})"
        return self.expr_of(record, field)

    def yaml_body(self, record) -> List[str]:
        if not self.fields(record):
            return ["let _ = (w, indent, hex);"]
        lines = self.head(record)
        for field in self.fields(record):
            expr = self.expr_of(record, field)
            nested = self.record_of(field.typ) if field.bits is None else None
            if nested is not None:
                lines.append(f'writeln!(w, "{{:indent$}}{field.name}:", "")?;')
                lines.append(f"{receiver(expr)}.yace_yaml(w, indent + 2, hex)?;")
                continue
            lines.append(f'write!(w, "{{:indent$}}{field.name}: ", "")?;')
            if field.masks:
                lines += self.parts(field, self.part_of(record, field), json=False)
            elif field.length or field.end:
                lines += self.entries(record, field)
            else:
                lines += self.field_value(record, field)
            lines.append("writeln!(w)?;")
        return used(lines)


SIZE_OF = "std::mem::size_of::"

# Methods of a record that a getter of a union's member must not shadow
RECORD_METHODS = {"clone", "clone_from", "default", "fmt", "fpr", "pr", "to_string"}


class Unions:
    """Decides which members of a union safe code may read. Reading a member is
    unsafe in Rust because the bytes may not be a value of its type. Where
    every member is as large as the union and has no padding, a union written
    through any member has every byte initialised, and a member whose type has
    a value for every bit pattern reads soundly. The sizes are the host's; the
    crate asserts them at compile time."""

    def __init__(self, model: Model, namer: Namer, blobs):
        self.namer = namer
        self.records = {
            r.name: r for r in model.entities if isinstance(r, decls.RECORDS)
        }
        self.enums = {e.name: e for e in model.entities if isinstance(e, decls.Enum)}
        self.blobs = {r.name for r in blobs}

    def size(self, typ) -> Optional[int]:
        """Return the size in bytes of 'typ', None when not known"""

        typ = self.namer.resolve(typ)
        if isinstance(typ, types.Builtin):
            if typ.name == "void":
                return None
            return ctypes.sizeof(getattr(ctypes, CTYPES[typ.name].split(".")[1]))
        if isinstance(typ, types.Pointer):
            return ctypes.sizeof(ctypes.c_void_p)
        if isinstance(typ, types.Array):
            size = self.size(typ.of)
            return None if typ.length is None or size is None else typ.length * size
        if isinstance(typ, types.Record):
            record = self.records.get(typ.name)
            return record.size if record and record.fields else None
        if isinstance(typ, types.EnumRef):
            enum = self.enums.get(typ.name)
            if enum and enum.underlying:
                return self.size(enum.underlying)
            return ctypes.sizeof(ctypes.c_int)
        return None

    def dense(self, typ) -> bool:
        """Return whether a value of 'typ' has no padding"""

        typ = self.namer.resolve(typ)
        if isinstance(typ, (types.Builtin, types.Pointer, types.EnumRef)):
            return self.size(typ) is not None
        if isinstance(typ, types.Array):
            return typ.length is not None and self.dense(typ.of)
        if not isinstance(typ, types.Record):
            return False
        record = self.records.get(typ.name)
        if record is None or not record.fields:
            return False
        if record.name in self.blobs:
            return True
        if isinstance(record, decls.Union):
            return self.covered(record)
        end = 0
        for field in sorted(record.fields, key=lambda f: f.offset or 0):
            size = self.size(field.typ)
            if field.offset != 8 * end or size is None or not self.dense(field.typ):
                return False
            end += size
        return end == record.size

    def any_bits(self, typ) -> bool:
        """Return whether every bit pattern is a value of the Rust type of
        'typ', which it is not for a bool or a function pointer"""

        typ = self.namer.resolve(typ)
        if isinstance(typ, types.Builtin):
            return typ.name not in ("bool", "void")
        if isinstance(typ, types.Pointer):
            return not isinstance(self.namer.resolve(typ.to), types.FunctionType)
        if isinstance(typ, types.Array):
            return typ.length is not None and self.any_bits(typ.of)
        if isinstance(typ, types.EnumRef):
            return True
        if isinstance(typ, types.Record):
            record = self.records.get(typ.name)
            if record is None or not record.fields:
                return False
            if record.name in self.blobs:
                return True
            return all(self.any_bits(field.typ) for field in record.fields)
        return False

    def covered(self, union) -> bool:
        """Return whether every member of 'union' spans it, without padding"""

        return bool(union.fields) and all(
            self.size(f.typ) == union.size and self.dense(f.typ) for f in union.fields
        )

    def readable(self, record) -> List[decls.Field]:
        """Return the members of the union 'record' that safe code may read"""

        if (
            not isinstance(record, decls.Union)
            or record.name in self.blobs
            or not self.covered(record)
        ):
            return []
        return [f for f in record.fields if self.any_bits(f.typ)]

    def getters(self, record) -> List[str]:
        """Return the methods that read readable(record)"""

        taken = {
            f"{field.name}_{mask.name}"
            for field in record.fields
            for mask in field.masks
        }
        lines: List[str] = []
        for field in self.readable(record):
            name = field.name + ("_" if field.name in RECORD_METHODS else "")
            if name in taken or name in PRINTER_METHODS:
                continue
            lines += [""] if lines else []
            lines += [
                f"    pub fn {ident(name)}(&self) -> {self.namer.rtype(field.typ)} {{",
                f"        unsafe {{ self.{ident(field.name)} }}",
                "    }",
            ]
        return lines

    def asserts(self, record) -> List[str]:
        """Return the compile-time assertions of the sizes readable(record)
        relies on: each member as large as the union, each record within as
        large as its fields"""

        name = self.namer(record.name)
        sizes = [
            f"{SIZE_OF}<{self.namer.rtype(f.typ)}>() == {SIZE_OF}<{name}>()"
            for f in record.fields
        ]
        seen = set()

        def within(typ):
            typ = self.namer.resolve(typ)
            if isinstance(typ, types.Array):
                within(typ.of)
            if not isinstance(typ, types.Record) or typ.name in seen:
                return
            seen.add(typ.name)
            inner = self.records[typ.name]
            if inner.name in self.blobs:
                return
            rust = self.namer(inner.name)
            parts = [f"{SIZE_OF}<{self.namer.rtype(f.typ)}>()" for f in inner.fields]
            if isinstance(inner, decls.Union):
                sizes.extend(f"{part} == {SIZE_OF}<{rust}>()" for part in parts)
            else:
                sizes.append(f"{' + '.join(parts)} == {SIZE_OF}<{rust}>()")
            for field in inner.fields:
                within(field.typ)

        for field in record.fields:
            within(field.typ)
        return [f"const _: () = assert!({size});" for size in dict.fromkeys(sizes)]
