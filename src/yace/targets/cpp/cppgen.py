# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: GPL-2.0-only

"""
The idiomatic C++ layer of the API, over the C API the C target generates,
which is its raw layer, as C++ includes C headers: handles as move-only RAII
classes, errors as ``std::system_error``, what is written through ``[out]``
pointers returned, ``std::span`` for arrays, ``std::string_view`` for strings,
``std::optional`` where NULL is allowed, and any callable for callbacks. See
:py:mod:`yace.targets.idiom` for what is derived from where.

The layer is generated for C++20 or for C++17. C++17 has no ``std::span``, so
the layer for C++17 declares :data:`SPAN`, the class ``detail::span``, and
names it where the layer for C++20 names ``std::span``.

Everything is in a namespace named for the prefix, its names without it, so
nothing clashes with the macros of the C API's ``#define`` constants; where the
C API has a declaration named as the prefix, the namespace is the prefix and
``_cpp``.
"""

import re
from functools import cached_property
from typing import Dict, List, Optional, Tuple

from yace.ir import decls, types
from yace.ir.doc import PROSE_TAGS
from yace.ir.masks import VALUE_KEY
from yace.ir.semantics import is_void_ptr
from yace.targets.capi import cgen
from yace.targets.capi.target import comment as uncommented
from yace.targets.idiom import (
    RELEASES,
    Arg,
    Call,
    Idioms,
    call_doc,
    copyable,
    is_opaque_ptr,
    local,
    strip,
    typedefs_used,
)

KEYWORDS = set(
    "alignas alignof and and_eq asm auto bitand bitor bool break case catch char"
    " char8_t char16_t char32_t class compl concept const consteval constexpr"
    " constinit const_cast continue co_await co_return co_yield decltype default"
    " delete do double dynamic_cast else enum explicit export extern false float"
    " for friend goto if inline int long mutable namespace new noexcept not not_eq"
    " nullptr operator or or_eq private protected public register reinterpret_cast"
    " requires return short signed sizeof static static_assert static_cast struct"
    " switch template this thread_local throw true try typedef typeid typename"
    " union unsigned using virtual void volatile wchar_t while xor xor_eq".split()
)


# What the namespace declares or names unqualified: printers and helpers
RESERVED = {"yaml", "json", "name", "detail", "std"}


def ident(name: str) -> str:
    """'name' usable in C++, and other than 'ret', the local of the result"""

    return f"{name}_" if name in KEYWORDS or name == "ret" else name


def comment(doc, indent: str = "", errors: str = "") -> List[str]:
    """'doc' as a Doxygen comment; 'errors' says when it throws"""

    lines = []
    if doc.brief:
        lines.append(doc.brief)
    for para in [p for p in doc.description.split("\n\n") if p]:
        lines += [""] + para.splitlines()
    tags = [f"@{tag} {doc.tags[tag]}".rstrip() for tag in PROSE_TAGS if tag in doc.tags]
    tags += [f"@param {name} {text}" for name, text in doc.params.items()]
    tags += [f"@return {doc.returns}"] if doc.returns else []
    tags += [f"@throws std::system_error {errors}"] if errors else []
    if tags:
        lines += [""] + tags
    if not lines:
        return []
    body = [f"{indent} * {uncommented(line)}".rstrip() for line in lines]
    return [f"{indent}/**"] + body + [f"{indent} */"]


HELPERS = r"""inline void
put_hex(std::string &out, std::uintmax_t value)
{
	char buf[32];
	int len = std::snprintf(buf, sizeof(buf), "0x%jx", value);
	out.append(buf, static_cast<std::size_t>(len));
}

/// How the integers are printed
enum class radix { dec, hex, quoted };

inline void
put_num(std::string &out, const char *sign, std::uintmax_t value, radix base)
{
	const char *quote = base == radix::quoted ? "\"" : "";

	out += quote;
	out += sign;
	if (base == radix::dec) {
		out += std::to_string(value);
	} else {
		put_hex(out, value);
	}
	out += quote;
}

inline void
put_int(std::string &out, std::intmax_t value, radix base)
{
	auto bits = static_cast<std::uintmax_t>(value);

	put_num(out, value < 0 ? "-" : "", value < 0 ? 0 - bits : bits, base);
}

inline void
put_uint(std::string &out, std::uintmax_t value, radix base)
{
	put_num(out, "", value, base);
}

/// Formats with C's snprintf() and "%g", as the C printers do
inline void
put_g(std::string &out, double value)
{
	char buf[32];
	int len = std::snprintf(buf, sizeof(buf), "%g", value);
	out.append(buf, static_cast<std::size_t>(len));
}

/// The bytes of the character at 'str', of at most 'len' bytes, and its code point in
/// 'code'; a byte that is not UTF-8 is a character of its own, with its value as code
inline std::size_t
utf8(const char *str, std::size_t len, std::uint32_t &code)
{
	auto at = [str](std::size_t i) { return static_cast<unsigned char>(str[i]); };
	const std::size_t size = at(0) < 0xe0 ? 2 : at(0) < 0xf0 ? 3 : 4;
	const std::uint32_t least = size == 2 ? 0x80 : size == 3 ? 0x800 : 0x10000;
	std::uint32_t value = at(0) & (0xffu >> (size + 1));

	code = at(0);
	if (at(0) < 0xc0 || at(0) > 0xf4 || len < size) {
		return 1;
	}
	for (std::size_t i = 1; i < size; ++i) {
		if ((at(i) & 0xc0) != 0x80) {
			return 1;
		}
		value = value << 6 | (at(i) & 0x3fu);
	}
	if (value < least || value > 0x10ffff || (value >= 0xd800 && value < 0xe000)) {
		return 1;
	}
	code = value;
	return size;
}

inline void
put_strn(std::string &out, const char *str, std::size_t len)
{
	if (!str) {
		out += "null";
		return;
	}
	out += '"';
	for (std::size_t i = 0, size = 0; i < len && str[i]; i += size) {
		std::uint32_t chr = 0;
		size = utf8(str + i, len - i, chr);
		const bool control = chr < 0x20 || (chr >= 0x7f && chr < 0xa0);
		if (chr == '"' || chr == '\\') {
			out += '\\';
			out += static_cast<char>(chr);
		} else if (control || (size == 1 && chr >= 0x80) || (chr | 1) == 0xffff) {
			char buf[16];
			std::snprintf(buf, sizeof(buf), "\\u%04x", static_cast<unsigned>(chr));
			out += buf;
		} else {
			out.append(str + i, size);
		}
	}
	out += '"';
}

inline void
put_str(std::string &out, const char *str)
{
	put_strn(out, str, SIZE_MAX);
}

inline void
put_ptr(std::string &out, std::uintptr_t addr)
{
	if (!addr) {
		out += "null";
		return;
	}
	out += '"';
	put_hex(out, addr);
	out += '"';
}""".splitlines()


def copied(expr: str, local: str, call: str) -> List[str]:
    """The statement 'call', formatted with a local, on a copy of 'expr' in it"""

    return ["{", f"\tconst auto {local} = {expr};", f"\t{call.format(local)};", "}"]


# The span of the layer for C++17, with the members and conversions of
# std::span that make a call compile alike for C++17 and for C++20
SPAN = r"""/**
 * The elements of an array that another object owns, with the members of
 * C++20's std::span declared below. The layer is generated for C++17.
 */
template <class T> class span {
public:
	using element_type = T;
	using value_type = std::remove_cv_t<T>;
	using size_type = std::size_t;
	using pointer = T *;
	using reference = T &;
	using iterator = T *;

	constexpr span() noexcept = default;

	constexpr span(T *data, std::size_t size) noexcept : data_(data), size_(size) {}

	template <std::size_t N>
	constexpr span(T (&array)[N]) noexcept : data_(array), size_(N)
	{
	}

	/// A container that has data() and size(), such as a std::vector; a
	/// temporary container only where T is const
	template <
		class C,
		class = std::enable_if_t<
			!std::is_same_v<std::decay_t<C>, span> &&
			(std::is_lvalue_reference_v<C> || std::is_const_v<T>) &&
			std::is_convertible_v<
				std::remove_pointer_t<decltype(std::declval<C &>().data())> (*)[],
				T (*)[]>>,
		class = decltype(std::declval<C &>().size())>
	constexpr span(C &&container) noexcept
		: data_(container.data()), size_(static_cast<std::size_t>(container.size()))
	{
	}

	constexpr T *data() const noexcept { return data_; }
	constexpr std::size_t size() const noexcept { return size_; }
	constexpr std::size_t size_bytes() const noexcept { return size_ * sizeof(T); }
	constexpr bool empty() const noexcept { return !size_; }
	constexpr T &operator[](std::size_t idx) const { return data_[idx]; }
	constexpr T &front() const { return data_[0]; }
	constexpr T &back() const { return data_[size_ - 1]; }
	constexpr T *begin() const noexcept { return data_; }
	constexpr T *end() const noexcept { return data_ + size_; }

	constexpr span first(std::size_t count) const { return {data_, count}; }

	constexpr span last(std::size_t count) const
	{
		return {data_ + (size_ - count), count};
	}

	/// Without 'count', the elements from 'offset' to the end
	constexpr span
	subspan(std::size_t offset, std::size_t count = static_cast<std::size_t>(-1)) const
	{
		return {data_ + offset,
			count == static_cast<std::size_t>(-1) ? size_ - offset : count};
	}

private:
	T *data_ = nullptr;
	std::size_t size_ = 0;
};""".splitlines()


BUFFER = r"""/**
 * Memory the library allocated, freed when destroyed with the arguments it was
 * allocated with, which must outlive it. The memory may be a device's, such as
 * a GPU's, which the CPU cannot read; bytes() is for memory of the host only.
 */
class buffer {
public:
	buffer(void *ptr, std::size_t size, std::function<void(void *)> free,
		std::function<void *(void *, std::size_t)> realloc) noexcept
		: ptr_(ptr), size_(size), free_(std::move(free)), realloc_(std::move(realloc))
	{
	}

	buffer(buffer &&other) noexcept
		: ptr_(std::exchange(other.ptr_, nullptr)),
		size_(std::exchange(other.size_, 0)), free_(std::move(other.free_)),
		realloc_(std::move(other.realloc_))
	{
	}

	buffer &operator=(buffer &&other) noexcept
	{
		if (this != &other) {
			release();
			ptr_ = std::exchange(other.ptr_, nullptr);
			size_ = std::exchange(other.size_, 0);
			free_ = std::move(other.free_);
			realloc_ = std::move(other.realloc_);
		}
		return *this;
	}

	buffer(const buffer &) = delete;
	buffer &operator=(const buffer &) = delete;

	~buffer() { release(); }

	void *data() const noexcept { return ptr_; }

	std::size_t size() const noexcept { return size_; }

	/// The memory as bytes; for memory of the host only
	{span}<std::byte> bytes() const noexcept
	{
		return {static_cast<std::byte *>(ptr_), size_};
	}

	/// Resize the memory to 'nbytes', keeping its bytes up to the smaller
	/// size; std::bad_alloc where it cannot, leaving the memory unchanged
	void realloc(std::size_t nbytes)
	{
		if (!realloc_) {
			throw std::logic_error("the buffer cannot be resized");
		}
		void *ptr = realloc_(ptr_, nbytes);
		if (!ptr) {
			throw std::bad_alloc();
		}
		ptr_ = ptr;
		size_ = nbytes;
	}

private:
	void release() noexcept
	{
		if (ptr_) {
			free_(std::exchange(ptr_, nullptr));
		}
	}

	void *ptr_;
	std::size_t size_;
	std::function<void(void *)> free_;
	std::function<void *(void *, std::size_t)> realloc_;
};""".splitlines()

REGISTRATION = r"""/**
 * Memory of the caller's that the library uses until it is unregistered, when
 * destroyed or by unregister(). The memory, and the handles it was registered
 * with, must outlive it.
 */
class registration {
public:
	registration({span}<std::byte> memory,
		std::function<void(void *)> unregister) noexcept
		: memory_(memory), unregister_(std::move(unregister))
	{
	}

	registration(registration &&other) noexcept
		: memory_(other.memory_), unregister_(std::exchange(other.unregister_, nullptr))
	{
	}

	registration &operator=(registration &&other) noexcept
	{
		if (this != &other) {
			release();
			memory_ = other.memory_;
			unregister_ = std::exchange(other.unregister_, nullptr);
		}
		return *this;
	}

	registration(const registration &) = delete;
	registration &operator=(const registration &) = delete;

	~registration() { release(); }

	{span}<std::byte> memory() const noexcept { return memory_; }

	/// Unregister the memory; std::system_error where unregistering fails
	void unregister()
	{
		if (auto unregister = std::exchange(unregister_, nullptr)) {
			unregister(memory_.data());
		}
	}

private:
	void release() noexcept
	{
		try {
			unregister();
		} catch (...) {
		}
	}

	{span}<std::byte> memory_;
	std::function<void(void *)> unregister_;
};""".splitlines()


def failure(errmsg: str) -> List[str]:
    """detail::failure, the exception of a failed call where the meta names
    'errmsg', the function of the library that returns its message. It
    overrides what(), since std::system_error appends the text of the errno,
    which the message of a library may end in already."""

    return [
        "/**",
        " * The error of a failed call: a std::system_error whose code() is the errno,",
        " * and whose what() is the name of the function and the message that",
        f" * {errmsg}() gives of the failure, or the text of the errno where it",
        " * gives none",
        " */",
        "class failure : public std::system_error {",
        "public:",
        "\tfailure(int ev, const char *function)",
        "\t\t: std::system_error(ev, std::generic_category()), what_(function)",
        "\t{",
        f"\t\tconst char *msg = ::{errmsg}();",
        '\t\twhat_ += ": ";',
        "\t\twhat_ += msg && *msg ? std::string(msg) : code().message();",
        "\t}",
        "",
        "\tconst char *what() const noexcept override { return what_.c_str(); }",
        "",
        "private:",
        "\tstd::string what_;",
        "};",
    ]


PARTIAL = [
    "/**",
    " * The error of a call that wrote its outputs before it failed",
    " */",
    "template <class T> class partial_error : public {base} {",
    "public:",
    "\tpartial_error(int ev, const char *what, T value)",
    "\t\t: {init},",
    "\t\t  value(std::move(value))",
    "\t{",
    "\t}",
    "",
    "\t/** What the call returns when it succeeds, with what it wrote */",
    "\tT value;",
    "};",
]


class Printer(object):
    """The C++ statements that print a value into the std::string 'out', as
    the pretty-printers of the C API print the value"""

    def __init__(self, model):
        self.typedefs = model.typedefs()
        self.records = {name: r for name, r in model.records().items() if r.fields}

    def resolve(self, typ):
        while isinstance(typ, types.TypedefRef) and typ.name in self.typedefs:
            typ = self.typedefs[typ.name].typ
        return typ

    def named(self, record) -> list:
        """The fields printed"""

        return [f for f in record.fields if f.printed]

    def value(self, typ, expr: str, depth: int = 0, packed: bool = False) -> List[str]:
        """Statements printing 'expr'; of a field of a 'packed' record, a record
        is printed through a copy, as a reference to it may not be aligned"""

        typ = self.resolve(typ)
        null = ['out += "null";']

        if isinstance(typ, types.Builtin):
            name = typ.name
            if name == "bool":
                return [f'out += {expr} ? "true" : "false";']
            if name in ("float", "double"):
                return [f"detail::put_g(out, static_cast<double>({expr}));"]
            if name.startswith(("unsigned", "uint")) or name == "size_t":
                return [
                    f"detail::put_uint(out, static_cast<std::uintmax_t>({expr}), base);"
                ]
            if name == "void":
                return null
            return [f"detail::put_int(out, static_cast<std::intmax_t>({expr}), base);"]

        if isinstance(typ, types.EnumRef):
            return [f"detail::put_int(out, static_cast<std::intmax_t>({expr}), base);"]

        if isinstance(typ, types.Pointer):
            if types.is_string(typ):
                return [f"detail::put_str(out, {expr});"]
            return [f"detail::put_ptr(out, reinterpret_cast<std::uintptr_t>({expr}));"]

        if isinstance(typ, types.Array):
            if typ.length is None:
                return null
            elem = self.resolve(typ.of)
            if isinstance(elem, types.Builtin) and elem.name == "char":
                return [f"detail::put_strn(out, {expr}, {typ.length});"]
            idx = f"i{depth}"
            lines = [
                "out += '[';",
                f"for (std::size_t {idx} = 0; {idx} < {typ.length}; ++{idx}) {{",
                f'\tout += {idx} ? ", " : "";',
            ]
            lines += [
                "\t" + line
                for line in self.value(elem, f"{expr}[{idx}]", depth + 1, packed)
            ]
            return lines + ["}", "out += ']';"]

        if isinstance(typ, types.Record) and typ.name in self.records:
            if packed:
                return copied(expr, f"v{depth}", "detail::json(out, {}, base)")
            return [f"detail::json(out, {expr}, base);"]

        return null

    def record_of(self, typ):
        typ = self.resolve(typ)
        if isinstance(typ, types.Record):
            return self.records.get(typ.name)
        return None

    def parts(self, field, expr: str, base: str, quote: str) -> List[str]:
        """The value of a field of bits and of each of its parts, as a mapping
        on one line, with the keys quoted by 'quote', the values in 'base'"""

        value = f"static_cast<std::uintmax_t>({expr})"
        lines = [
            f'out += "{{{quote}{VALUE_KEY}{quote}: ";',
            f"detail::put_uint(out, {value}, {base});",
        ]
        for mask in field.masks:
            lines += [
                f'out += ", {quote}{mask.name}{quote}: ";',
                f"detail::put_uint(out, ({value} & {mask.value:#x}u) >> {mask.lo},"
                f" {base});",
            ]
        return lines + ["out += '}';"]

    def json_body(self, record) -> List[str]:
        lines = ["out += '{';"]
        for idx, field in enumerate(self.named(record)):
            sep = ", " if idx else ""
            lines.append(f'out += "{sep}\\"{field.name}\\": ";')
            if field.masks:
                lines += self.parts(field, f"obj.{field.name}", "base", '\\"')
            else:
                lines += self.value(
                    field.typ, f"obj.{field.name}", packed=record.packed
                )
        return lines + ["out += '}';"]

    def yaml_body(self, record) -> List[str]:
        lines = []
        for field in self.named(record):
            lines.append("out.append(indent, ' ');")
            nested = self.record_of(field.typ) if field.bits is None else None
            if nested is not None:
                lines.append(f'out += "{field.name}:\\n";')
                call = "detail::yaml(out, {}, indent + 2, base)"
                if record.packed:
                    lines += copied(f"obj.{field.name}", "v0", call)
                else:
                    lines.append(f"{call.format('obj.' + field.name)};")
                continue
            lines.append(f'out += "{field.name}: ";')
            if field.masks:
                lines += self.parts(field, f"obj.{field.name}", "radix::hex", "")
            else:
                lines += self.value(
                    field.typ, f"obj.{field.name}", packed=record.packed
                )
            lines.append("out += '\\n';")
        return lines


class Renderer(object):
    def __init__(self, model, std="c++20"):
        self.model = model
        self.std = std
        self.span = "std::span" if std == "c++20" else "detail::span"
        self.errmsg = model.errmsg()
        self.idioms = Idioms(model)
        self.prefix = model.meta.prefix
        self.typedefs = model.typedefs()
        # The C header also defines an inline function for each function that
        # takes @recparam records
        inlines = [
            cgen.unsized(e) for e in model.entities if isinstance(e, decls.Function)
        ]
        self.c_names = {getattr(e, "name", None) for e in model.entities}
        self.c_names |= {f.name for f in inlines if f}
        ns = cgen.c_ident(self.prefix)
        self.ns = f"{ns}_cpp" if ns in self.c_names else ns
        self.classes = [
            name for name in self.idioms.handles if any(self.idioms.of(name).values())
        ]

    def name(self, cname: str) -> str:
        """The name in the namespace: without the prefix. A name that would hide
        a C name the generated code uses is suffixed, as is a handle's class
        whose name would be its own struct's"""

        name = strip(cname, self.prefix)
        other = name != cname and name in self.c_names or name in RESERVED
        if cname in self.idioms.handles and (name == cname or other):
            name += "_handle"
        elif other:
            name += "_"
        return ident(name)

    def c(self, typ, inner: str = "") -> str:
        """The C declaration of 'inner' as a 'typ', from C++: its names
        qualified, as one the namespace declares, such as an enum class, would
        be found first"""

        def qualified(typ):
            if isinstance(typ, (types.Record, types.EnumRef, types.TypedefRef)):
                return typ.model_copy(update={"name": f"::{typ.name}"})
            if isinstance(typ, types.Pointer):
                return typ.model_copy(update={"to": qualified(typ.to)})
            if isinstance(typ, types.Array):
                return typ.model_copy(update={"of": qualified(typ.of)})
            if isinstance(typ, types.FunctionType):
                params = [
                    p.model_copy(update={"typ": qualified(p.typ)}) for p in typ.params
                ]
                return typ.model_copy(
                    update={"ret": qualified(typ.ret), "params": params}
                )
            return typ

        return cgen.decl(qualified(typ), inner)

    def callback(self, typ) -> Optional[types.FunctionType]:
        while isinstance(typ, types.TypedefRef) and typ.name in self.typedefs:
            typ = self.typedefs[typ.name].typ
        if isinstance(typ, types.Pointer) and isinstance(typ.to, types.FunctionType):
            return typ.to
        return None

    def param_type(self, arg: Arg, call: Optional[Call] = None) -> Optional[str]:
        """The C++ type of a parameter the caller gives, None when hidden; an
        [out] array of 'call' is a buffer the caller gives, as a span"""

        typ = arg.typ
        if call and self.makes(call) == "register":
            if arg.param == call.memory.ptr:
                return f"{self.span}<std::byte>"
            if arg.param == call.memory.nbytes:
                return None  # the size of the span
        if arg.kind == "out" and call and call.out(arg.param).kind == "array":
            return f"{self.span}<{self.elem(call.out(arg.param).typ)}>"
        if arg.kind == "string":
            return "const char *" if arg.nullable else "const std::string &"
        if arg.kind == "sequence":
            return f"{self.span}<{self.elem(typ.to)}>"
        if arg.kind == "callback":
            return "F &&"
        if arg.kind != "value":
            return None
        handle = is_opaque_ptr(typ, self.idioms.handles)
        if handle in self.classes:
            # const as the C parameter is: a function given a pointer to a
            # handle that is not const may change the handle
            cls = f"{'const ' if typ.to.const else ''}{self.name(handle)}"
            return f"{cls} *" if arg.nullable else f"{cls} &"
        if (
            isinstance(typ, types.Pointer)
            and not is_void_ptr(typ)
            and isinstance(typ.to, (types.Record, types.Builtin))
            and not arg.nullable
        ):
            return f"{self.c(typ.to)} &"
        return self.c(typ)

    def elem(self, typ) -> str:
        """The C++ type of an element of an array, std::byte for void"""

        if isinstance(typ, types.Builtin) and typ.name == "void":
            return "const std::byte" if typ.const else "std::byte"
        return self.c(typ)

    @cached_property
    def reserved(self) -> set:
        """What a body names unqualified: the result, std, the namespace's
        helpers, C names, among them typedefs from other headers, and its
        classes"""

        classes = {self.name(c) for c in self.classes}
        used = set(typedefs_used(self.model.entities))
        return {"ret", "std", "detail"} | self.c_names | used | classes

    def pname(self, name: str) -> str:
        """A parameter's name, other than a keyword or a name the body uses; one
        ending in '_' gets another '_' appended, so no two parameters, and no
        member such as ptr_, share a name"""

        if name in KEYWORDS or name in self.reserved or name.endswith("_"):
            return f"{name}_"
        return name

    def local(self, call: Call, param: str, suffix: str) -> str:
        """The local made for 'param', other than the name of a parameter or of
        what the body names unqualified"""

        taken = {self.pname(a.param) for a in call.args} | self.reserved
        return local(self.pname(param), suffix, taken)

    def tparam(self, call: Call, arg: Arg) -> str:
        """The template parameter of the callable given for a callback, other
        than the names of the call's parameters, of the handle classes, of the
        C names, of the call itself and of the methods of its class, which an
        out-of-class definition finds first"""

        callbacks = [a for a in call.args if a.kind == "callback"]
        taken = {self.pname(a.param) for a in call.args}
        taken |= {self.name(c) for c in self.classes} | self.c_names
        taken |= {self.fn_name(call), self.method_name(call)}
        taken |= {
            self.method_name(c)
            for c in self.idioms.calls
            if c.handle == call.handle and c.kind in ("method", "destructor")
        }
        stem = "F"
        while True:
            names = (
                [stem]
                if len(callbacks) == 1
                else [f"{stem}{i}" for i in range(len(callbacks))]
            )
            if not taken & set(names):
                return names[callbacks.index(arg)]
            stem += "_"

    def nulled(self, call: Call, arg: Arg) -> bool:
        """Whether 'arg' is a nullable callback, or its context"""

        if arg.kind == "context":
            arg = next(a for a in call.args if a.param == arg.of)
        return arg.kind == "callback" and arg.nullable

    def param_expr(self, call: Call, arg: Arg, null: bool = False) -> str:
        name = self.pname(arg.param)
        if null and self.nulled(call, arg):
            return "nullptr"
        if self.makes(call) == "register" and arg.param == call.memory.ptr:
            return f"{name}.data()"
        if self.makes(call) == "register" and arg.param == call.memory.nbytes:
            ptr = self.pname(call.memory.ptr)
            return f"static_cast<{self.c(arg.typ)}>({ptr}.size())"
        if arg.kind == "self":
            return "ptr_.get()"
        if arg.kind == "string":
            return name if arg.nullable else f"{name}.c_str()"
        if arg.kind == "sequence":
            return f"{name}.data()"
        if arg.kind == "length":
            return f"{self.pname(arg.of)}.size()"
        if arg.kind == "capacity":
            return f"static_cast<{self.c(arg.typ)}>({self.pname(arg.of)}.size())"
        if arg.kind == "size":
            size = f"sizeof({self.c(call.sized(arg))})"
            return f"static_cast<{self.c(arg.typ)}>({size})"
        if arg.kind == "count":
            return f"&{self.local(call, arg.param, 'out')}"
        if arg.kind == "out":
            out = next(o for o in call.outs if o.param == arg.param)
            made = self.local(call, arg.param, "out")
            return f"{name}.data()" if out.kind == "array" else f"&{made}"
        if arg.kind == "callback":
            return self.local(call, arg.param, "cb")
        if arg.kind == "context":
            return self.local(call, arg.of, "ctx")
        if arg.kind == "value" and is_opaque_ptr(arg.typ, self.idioms.handles) in (
            self.classes
        ):
            return (
                f"({name} ? {name}->native_handle() : nullptr)"
                if arg.nullable
                else f"{name}.native_handle()"
            )
        if arg.kind == "value" and self.param_type(arg) != self.c(arg.typ):
            return f"&{name}"
        return name

    def results(self, call: Call):
        if self.makes(call) == "register":
            return [(self.registration_class, self.made(call))]
        found = []
        count = "ret" if call.returns == "count" else None
        for out in call.outs:
            name = self.local(call, out.param, "out")  # the parameter may name a type
            if out.kind == "array":
                buffer = self.pname(out.param)
                written = out.count or count
                if not out.count:
                    count = None  # the count is that of the array, not returned too
                found.append(
                    (
                        f"{self.span}<{self.elem(out.typ)}>",
                        (
                            f"{buffer}.first({self.local(call, out.param, 'len')})"
                            if written
                            else buffer
                        ),
                    )
                )
            elif out.kind == "handle" and not call.errno:
                cls = self.name(out.typ.to.name)
                found.append(
                    (
                        f"std::optional<{cls}>",
                        f"{name} ? std::optional<{cls}>(std::in_place, {name})"
                        " : std::nullopt",
                    )
                )
            elif out.kind == "handle":
                found.append(
                    (
                        self.name(out.typ.to.name),
                        f"{self.name(out.typ.to.name)}({name})",
                    )
                )
            elif types.is_string(out.typ):
                view = "std::optional<std::string_view>"
                found.append((view, f"{name} ? {view}({name}) : std::nullopt"))
            else:
                found.append((self.c(out.typ), name))
        if count:
            found.append(("std::size_t", "static_cast<std::size_t>(ret)"))

        ret = call.ret
        if self.makes(call) == "alloc" and call.nullable:
            cls = f"std::optional<{self.buffer_class}>"
            found.append((cls, f"ret ? {cls}({self.made(call)}) : std::nullopt"))
        elif self.makes(call) == "alloc":
            found.append((self.buffer_class, self.made(call)))
        elif call.returns == "value":
            found.append((self.c(ret), "ret"))
        elif call.returns == "string":
            if call.nullable:
                found.append(
                    (
                        "std::optional<std::string_view>",
                        "ret ? std::optional<std::string_view>(ret) : std::nullopt",
                    )
                )
            else:
                found.append(("std::string_view", "std::string_view(ret)"))
        elif (
            call.returns == "pointer"
            and isinstance(ret.to, (types.Record, types.Builtin))
            and not is_void_ptr(ret)
            and copyable(self.model, ret.to)
        ):
            typ = self.c(
                types.Pointer(to=ret.to.model_copy(update={"const": False})).to
            )
            if call.nullable:
                found.append(
                    (
                        f"std::optional<{typ}>",
                        f"ret ? std::optional<{typ}>(*ret) : std::nullopt",
                    )
                )
            else:
                found.append((typ, "*ret"))
        elif call.returns in ("pointer", "handle"):
            found.append((self.c(ret), "ret"))
        return found

    def signature(self, call: Call, owner: Optional[str] = None) -> tuple:
        """(template line, return type, name, params, const) of 'call'"""

        params, template = [], ""
        callbacks = [a for a in call.args if a.kind == "callback"]
        for arg in call.args:
            typ = self.param_type(arg, call)
            if arg.kind == "callback":
                typ = f"{self.tparam(call, arg)} &&"
            if typ is None or arg.kind == "self":
                continue
            name = self.pname(arg.param)
            if typ == self.c(arg.typ):
                params.append(self.c(arg.typ, name))
            else:
                params.append(f"{typ}{'' if typ.endswith(('&', '*')) else ' '}{name}")
        if callbacks:
            names = ", ".join(f"class {self.tparam(call, a)}" for a in callbacks)
            template = f"template <{names}>"
        results = self.results(call)
        if not results:
            rtype = "void"
        elif len(results) == 1:
            rtype = results[0][0]
        else:
            rtype = f"std::tuple<{', '.join(t for t, _ in results)}>"
        this = next((a for a in call.args if a.kind == "self"), None)
        const = bool(this and this.typ.to.const)
        return (
            template,
            rtype,
            self.fn_name(call) if owner is None else self.method_name(call),
            params,
            const,
        )

    def error(self, function: str) -> str:
        """The expression of the exception of a failed call of 'function',
        which returned the negative errno 'ret'"""

        code = "static_cast<int>(-ret)"
        if self.errmsg:
            return f'detail::failure({code}, "{function}")'
        return f'std::system_error({code}, std::generic_category(), "{function}")'

    def body(self, call: Call, null: bool = False) -> List[str]:
        """The statements of 'call'; with 'null', for no callback at all"""

        lines: List[str] = []
        for arg in call.args:
            if arg.kind not in ("length", "capacity"):
                continue
            count = f"{self.pname(arg.of)}.size()"
            for other in arg.shared:
                lines += [
                    f"if ({self.pname(other)}.size() != {count}) {{",
                    f"\tthrow std::invalid_argument(\"'{other}' does not have the"
                    f" count '{arg.param}'\");",
                    "}",
                ]
        for arg in call.args:
            name = self.pname(arg.param)
            if arg.kind == "count":
                made = self.local(call, arg.param, "out")
                lines.append(f"{self.c(arg.typ.to)} {made}{{}};")
            elif arg.kind == "out":
                out = next(o for o in call.outs if o.param == arg.param)
                made = self.local(call, arg.param, "out")
                if out.kind == "array":
                    continue  # the caller's buffer
                elif out.kind == "handle":
                    lines.append(f"{self.c(out.typ)} {made} = nullptr;")
                else:
                    lines.append(f"{self.c(out.typ)} {made}{{}};")
            elif arg.kind == "callback" and not (null and arg.nullable):
                func = self.callback(arg.typ)
                params, passed, ctx = [], [], None
                for i, param in enumerate(func.params):
                    pname = f"a{i}"
                    params.append(self.c(param.typ, pname))
                    if is_void_ptr(param.typ):
                        ctx = pname
                    elif isinstance(param.typ, types.Pointer) and isinstance(
                        param.typ.to, types.Record
                    ):
                        passed.append(f"*{pname}")
                    else:
                        passed.append(pname)
                ret = self.c(func.ret)
                given = self.tparam(call, arg)
                if arg.lifetime in ("once", "handle"):
                    lines += self.held(call, arg, given, params, passed, ctx, ret)
                    continue
                fn_t, ref, tramp, cb, made = (
                    self.local(call, arg.param, s)
                    for s in ("fn", "ref", "tramp", "cb", "ctx")
                )
                call_expr = f"(*static_cast<{fn_t} *>({ctx}))({', '.join(passed)})"
                bare = f"std::remove_reference_t<{given}>"
                lines += [
                    f"std::conditional_t<std::is_function_v<{bare}>,"
                    f" std::decay_t<{given}>, {bare} &> {ref} = {name};",
                    f"using {fn_t} = std::remove_reference_t<decltype({ref})>;",
                    f"auto {tramp} = []({', '.join(params)}) noexcept -> {ret} {{",
                    f"\treturn {call_expr};" if ret != "void" else f"\t{call_expr};",
                    "};",
                    f"{self.c(arg.typ, cb)} = {tramp};",
                    f"void *{made} = const_cast<void *>(",
                    f"\tstatic_cast<const void *>(std::addressof({ref})));",
                ]
        args = ", ".join(self.param_expr(call, a, null) for a in call.args)
        named = {self.pname(a.param) for a in call.args}
        results = self.results(call)
        uses_ret = call.errno or call.returns != "nothing"
        raw = f"::{call.function}({args});"
        lines.append(f"auto ret = {raw}" if uses_ret else raw)
        failed: List[str] = []
        if call.errno:
            released: List[str] = []
            for arg in call.args:
                if arg.kind != "callback" or (null and self.nulled(call, arg)):
                    continue
                if arg.lifetime == "once":
                    held_t = self.local(call, arg.param, "t")
                    ctx = self.local(call, arg.param, "ctx")
                    released.append(f"\tdelete static_cast<{held_t} *>({ctx});")
                elif arg.lifetime == "handle":
                    released.append("\tkeep_.pop_back();")
            if call.partial:
                rtype = self.signature(call)[1]
                # A local is moved; a temporary, such as a part of a buffer, is not
                moved = [
                    f"std::move({e})" if e.isidentifier() else e for _, e in results
                ]
                value = (
                    moved[0] if len(moved) == 1 else f"{rtype}{{{', '.join(moved)}}}"
                )
                error = (
                    f"partial_error<{rtype}>(static_cast<int>(-ret),"
                    f' "{call.function}", {value})'
                )
            else:
                error = self.error(call.function)
            failed.append("if (ret < 0) {")
            if self.errmsg and released:
                # The exception reads the message of the library, so it is made
                # before a callable is destroyed: the destructor of a callable
                # may call the library, and a call that fails replaces the message
                made = local("call", "error", self.reserved | named)
                failed += [f"\tauto {made} = {error};", *released, f"\tthrow {made};"]
            else:
                failed += [*released, f"\tthrow {error};"]
            failed.append("}")
        returned: Optional[str] = "ret" if call.returns == "count" else None
        for out in call.outs:
            if out.kind != "array":
                continue
            written = self.local(call, out.count, "out") if out.count else returned
            if not out.count:
                returned = None  # the count is that of the array, not returned too
            if written:
                buffer = self.pname(out.param)
                lines.append(
                    f"const auto {self.local(call, out.param, 'len')} = std::min("
                    f"static_cast<std::size_t>({written}), {buffer}.size());"
                )
        if not call.partial:
            lines += failed
        if call.partial:
            lines += failed
        if self.makes(call) == "alloc" and not call.nullable:
            lines += ["if (!ret) {", "\tthrow std::bad_alloc();", "}"]
        if len(results) == 1:
            lines.append(f"return {results[0][1]};")
        elif results:
            lines.append(f"return {{{', '.join(e for _, e in results)}}};")
        return lines

    def functions(self) -> set:
        """The names of the functions of the namespace"""

        return {
            self.fn_name(c)
            for c in self.idioms.calls
            if c.kind in ("function", "constructor") and self.usable(c)
        }

    def fn_name(self, call: Call) -> str:
        """The name of a function of the namespace, which is no C name the
        generated code uses and no class it defines. A constructor is named
        as its function without the name of the handle, such as open(); where
        that is a keyword, the name of the handle stays, as in req_new()."""

        name = call.name
        if call.kind == "constructor" and name in KEYWORDS:
            name = strip(call.function, self.prefix)
        name = ident(name)
        enums = [e.name for e in self.model.entities if isinstance(e, decls.Enum)]
        typed = {self.name(n) for n in enums + list(self.classes)}
        taken = self.c_names - {call.function} | typed | RESERVED
        while name in taken:
            name += "_"
        return name

    def method_name(self, call: Call) -> str:
        """The name of a method, other than what its class has, the raw pointer
        native_handle() and the deleter, and than the handle classes"""

        name = ident(call.name)
        classes = {self.name(c) for c in self.classes}
        if name in {"native_handle", "deleter"} | classes:
            return f"{name}_"
        return name

    def held(
        self, call: Call, arg: Arg, given: str, params, passed, ctx, ret
    ) -> List[str]:
        """Statements moving the callable of a callback the library keeps to the
        heap: for a callback of @lifetime once, the trampoline deletes it; else
        the handle keeps it"""

        name = self.pname(arg.param)
        held_t, tramp, cb, made, kept = (
            self.local(call, arg.param, s) for s in ("t", "tramp", "cb", "ctx", "held")
        )
        held = f"static_cast<{held_t} *>({ctx})"
        if arg.lifetime == "once":
            invoke = [f"\tstd::unique_ptr<{held_t}> f({held});"]
            call_expr = f"(*f)({', '.join(passed)})"
            store = [f"void *{made} = new {held_t}(std::forward<{given}>({name}));"]
        else:
            invoke = []
            call_expr = f"(*{held})({', '.join(passed)})"
            store = [
                f"auto {kept} =",
                f"\tstd::make_shared<{held_t}>(std::forward<{given}>({name}));",
                f"void *{made} = {kept}.get();",
                f"keep_.push_back({kept});",
            ]
        return (
            [
                f"using {held_t} = std::decay_t<{given}>;",
                f"auto {tramp} = []({', '.join(params)}) noexcept -> {ret} {{",
            ]
            + invoke
            + [
                f"\treturn {call_expr};" if ret != "void" else f"\t{call_expr};",
                "};",
                f"{self.c(arg.typ, cb)} = {tramp};",
            ]
            + store
        )

    def keeps(self, record: str) -> bool:
        """Whether the handle keeps callables, for its methods to give"""

        return any(
            a.kind == "callback" and a.lifetime == "handle"
            for call in self.idioms.of(record)["method"]
            for a in call.args
            if self.usable(call)
        )

    def again(self, call: Call, partner: Optional[Call]) -> Optional[List[str]]:
        """The expressions of the arguments of 'partner', computed from those
        of 'call', with 'p' as the address and 'n' as the new size; None where
        'partner' takes what 'call' has no value of that a lambda can copy"""

        if partner is None or partner.memory is None:
            return None
        given = {a.param: a for a in call.args}
        found = []
        for param in self.idioms.decl(partner.function).params:
            arg = given.get(param.name)
            if param.name == partner.memory.ptr:
                found.append("p")
            elif param.name == partner.memory.nbytes:
                found.append(f"static_cast<{self.c(param.typ)}>(n)")
            elif arg is not None and arg.kind == "self":
                found.append("ptr_.get()")
            elif arg is not None and arg.kind == "value":
                handle = is_opaque_ptr(arg.typ, self.idioms.handles)
                if self.param_type(arg) != self.c(arg.typ) and handle not in (
                    self.classes
                ):
                    return None  # a reference to what the caller holds
                found.append(self.param_expr(call, arg))
            else:
                return None
        return found

    def makes(self, call: Call) -> Optional[str]:
        """'alloc' where 'call' returns a buffer, 'register' where it returns a
        registration: where the class can release what 'call' made"""

        if call.memory is None or call.memory.role not in ("alloc", "register"):
            return None
        role = "free" if call.memory.role == "alloc" else "unregister"
        if self.again(call, self.idioms.partner(call, role)) is None:
            return None
        return call.memory.role

    def bound(self, call: Call) -> bool:
        """Whether 'call' is bound by a name of its own, not only through the
        class of the buffer pattern that calls it"""

        if call.memory is None or call.memory.role not in RELEASES:
            return True
        owner = self.idioms.owner(call)
        return owner is None or not self.makes(owner)

    def lambda_(self, call: Call, role: str) -> Optional[str]:
        """A lambda calling the partner of the role 'role' with the arguments
        'call' was given, None where there is no such partner"""

        partner = self.idioms.partner(call, role)
        args = self.again(call, partner)
        if partner is None or args is None:
            return None
        captures = []
        for i, expr in enumerate(args):
            if expr != "p" and not expr.endswith("(n)"):
                captures.append(f"a{i} = {expr}")
                args[i] = f"a{i}"
        raw = f"::{partner.function}({', '.join(args)})"
        head = f"[{', '.join(captures)}]"
        if role == "realloc":
            return f"{head}(void *p, std::size_t n) {{ return {raw}; }}"
        if role == "unregister" and partner.errno:
            return (
                f"{head}(void *p) {{ auto ret = {raw}; if (ret < 0) {{"
                f" throw {self.error(partner.function)}; }} }}"
            )
        return f"{head}(void *p) {{ (void){raw}; }}"

    def made(self, call: Call) -> str:
        """The expression of the buffer or the registration 'call' made"""

        if self.makes(call) == "register":
            memory = self.pname(call.memory.ptr)
            unregister = self.lambda_(call, "unregister")
            return f"{self.registration_class}({memory}, {unregister})"
        free = self.lambda_(call, "free")
        realloc = self.lambda_(call, "realloc") or "nullptr"
        nbytes = self.pname(call.memory.nbytes)
        return f"{self.buffer_class}(ret, {nbytes}, {free}, {realloc})"

    def available(self, name: str) -> str:
        """'name', or 'name_' where the namespace or C names it"""

        named = {self.name(n) for n in self.c_names if n}
        taken = self.c_names | named | RESERVED | {self.name(c) for c in self.classes}
        return f"{name}_" if name in taken else name

    @cached_property
    def buffer_class(self) -> str:
        return self.available("buffer")

    @cached_property
    def registration_class(self) -> str:
        return self.available("registration")

    def usable(self, call: Call) -> bool:
        if (
            call.kind in ("method", "destructor", "constructor")
            and call.handle not in self.classes
        ):
            return False
        for arg in call.args:
            if arg.kind == "callback" and self.callback(arg.typ) is None:
                return False
        return self.bound(call)

    def nulled_signature(self, call: Call, params: List[str]) -> tuple:
        """(template, params) of the overload taking nullptr for every nullable
        callback"""

        nulled = {
            f"{self.tparam(call, a)} &&{self.pname(a.param)}"
            for a in call.args
            if a.kind == "callback" and a.nullable
        }
        kept = [
            f"class {self.tparam(call, a)}"
            for a in call.args
            if a.kind == "callback" and not a.nullable
        ]
        nparams = ["std::nullptr_t" if p in nulled else p for p in params]
        return (f"template <{', '.join(kept)}>" if kept else "", nparams)

    def definition(self, call: Call, owner: Optional[str] = None) -> List[str]:
        template, rtype, name, params, const = self.signature(call, owner)
        qual = f"{self.name(owner)}::" if owner else ""
        lines = [template] if template else []
        cv = " const" if const else ""
        lines.append(f"inline {rtype}\n{qual}{name}({', '.join(params)}){cv}")
        lines.append("{")
        lines += [f"\t{line}" for line in self.body(call)]
        lines.append("}")
        if any(a.kind == "callback" and a.nullable for a in call.args):
            # An overload for no callback, as nullptr is no callable for F
            ntemplate, nparams = self.nulled_signature(call, params)
            lines += (
                [""]
                + ([ntemplate] if ntemplate else [])
                + [
                    f"inline {rtype}\n{qual}{name}({', '.join(nparams)})"
                    + (" const" if const else ""),
                    "{",
                ]
            )
            lines += [f"\t{line}" for line in self.body(call, null=True)]
            lines.append("}")
        return lines

    def call_comment(self, call: Call, indent: str = "") -> List[str]:
        """The comment of 'call'; a destructor returns nothing, and throws only
        where the function that destroys the handle is documented @errno"""

        shown, errors = call_doc(
            call,
            self.idioms.decl(call.function).doc,
            self.pname,
            "The exception is a partial_error, whose value is what the call returns"
            " when it succeeds, with what was written before it failed.",
            buffers=True,
        )
        if call.kind == "destructor":
            shown = shown.model_copy(update={"returns": ""})
        if self.makes(call) == "register":
            params = dict(shown.params)
            params.pop(self.pname(call.memory.nbytes), None)
            shown = shown.model_copy(update={"params": params})
        folded = self.folded(call, shown, errors)
        if folded:
            note = f"{shown.tags.get('note', '')} {folded}".strip()
            shown = shown.model_copy(update={"tags": {**shown.tags, "note": note}})
        return comment(shown, indent, errors)

    def folded(self, call: Call, doc, errors: str) -> str:
        """A sentence for the comment of 'call', saying what the signature has
        in place of each parameter of the C function that the signature does not
        have and that the text of 'doc' or 'errors' names in quotes: a count is
        the size of a span, the size of a @recparam record is that of its type,
        and what is written through an [out] pointer is returned. The text is
        the C function's, and yace cannot reword it"""

        text = "\n".join(
            [
                doc.brief,
                doc.description,
                errors,
                *doc.params.values(),
                *doc.tags.values(),
            ]
        )
        said = []
        for arg in call.args:
            if f"'{arg.param}'" not in text:
                continue
            if arg.kind in ("length", "capacity"):
                said.append(f"'{arg.param}' is the size of '{self.pname(arg.of)}'")
            elif arg.kind == "count":
                said.append(
                    f"'{arg.param}' is the size of the part of"
                    f" '{self.pname(arg.of)}' returned"
                )
            elif arg.kind == "size":
                said.append(
                    f"'{arg.param}' is the size of the type of '{self.pname(arg.of)}'"
                )
            elif arg.kind == "out" and call.out(arg.param).kind != "array":
                said.append(f"'{arg.param}' is returned")
        return f"In this signature: {'; '.join(said)}." if said else ""

    def declaration(self, call: Call, owner: str) -> List[str]:
        template, rtype, name, params, const = self.signature(call, owner)
        lines = self.call_comment(call, "\t")
        if template:
            lines.append(f"\t{template}")
        lines.append(
            f"\t{rtype} {name}({', '.join(params)}){' const' if const else ''};"
        )
        if any(a.kind == "callback" and a.nullable for a in call.args):
            ntemplate, nparams = self.nulled_signature(call, params)
            if ntemplate:
                lines.append(f"\t{ntemplate}")
            lines.append(
                f"\t{rtype} {name}({', '.join(nparams)}){' const' if const else ''};"
            )
        return lines

    def handle_class(self, record: str) -> List[str]:
        calls = self.idioms.of(record)
        cls = self.name(record)
        raw = f"{cgen.tag(self.model.find(record, decls.RECORDS))} ::{record}"
        destructor = calls["destructor"][0] if calls["destructor"] else None
        lines = comment(self.model.find(record, decls.RECORDS).doc)
        lines += [
            f"class {cls} {{",
            "public:",
            f"\texplicit {cls}({raw} *ptr) noexcept : ptr_(ptr) {{}}",
            "",
            "\t/// The raw pointer, which this object still owns",
            f"\t{raw} *native_handle() const noexcept {{ return ptr_.get(); }}",
        ]
        if self.keeps(record):
            # C may call the closures until the handle is destroyed; where it
            # is not destroyed, or destroying it fails, they are leaked
            leak: List[str] = []
            if not destructor or destructor.errno:
                test = (
                    f"ptr_ && ::{destructor.function}(ptr_.release()) < 0"
                    if destructor
                    else "ptr_"
                )
                leak = [
                    f"\t\tif ({test}) {{",
                    "\t\t\t(void)new decltype(keep_)(std::move(keep_));",
                    "\t\t}",
                ]
                lines += ["", f"\t~{cls}()", "\t{", *leak, "\t}"]
            lines += [
                "",
                f"\t{cls}({cls} &&) noexcept = default;",
                f"\t{cls} &operator=({cls} &&other) noexcept",
                "\t{",
                "\t\tif (this != &other) {",
                *("\t" + line for line in leak),
                "\t\t\tptr_ = std::move(other.ptr_);",
                "\t\t\tkeep_ = std::move(other.keep_);",
                "\t\t}",
                "\t\treturn *this;",
                "\t}",
            ]
        for call in calls["method"]:
            if self.usable(call):
                lines += [""] + self.declaration(call, record)
        if destructor:
            lines += [""] + self.call_comment(destructor, "\t")
            close_rtype = "void"
            lines.append(f"\t{close_rtype} {self.method_name(destructor)}();")
        lines += [
            "",
            "private:",
            "\tstruct deleter {",
            f"\t\tvoid operator()({raw} *ptr) const noexcept",
            "\t\t{",
            "\t\t\t"
            + (f"(void)::{destructor.function}(ptr);" if destructor else "(void)ptr;"),
            "\t\t}",
            "\t};",
        ]
        if self.keeps(record):
            lines.append("\tmutable std::vector<std::shared_ptr<void>> keep_;")
        lines += [
            f"\tstd::unique_ptr<{raw}, deleter> ptr_;",
            "};",
        ]
        return lines

    def destructor(self, record: str) -> List[str]:
        calls = self.idioms.of(record)
        if not calls["destructor"]:
            return []
        call = calls["destructor"][0]
        cls = self.name(record)
        lines = [f"inline void\n{cls}::{self.method_name(call)}()", "{"]
        if call.errno:
            lines += [
                "\tif (!ptr_) {",
                "\t\treturn;",
                "\t}",
                "\tauto ret = ::" + call.function + "(ptr_.release());",
                "\tif (ret < 0) {",
            ]
            if self.keeps(record):
                lines.append("\t\t(void)new decltype(keep_)(std::move(keep_));")
            lines += [f"\t\tthrow {self.error(call.function)};", "\t}"]
            if self.keeps(record):
                lines.append("\tkeep_.clear();")
        else:
            lines.append("\tptr_.reset();")
            if self.keeps(record):
                lines.append("\tkeep_.clear();")
        lines.append("}")
        return lines

    def enum(self, enum: decls.Enum) -> List[str]:
        name = self.name(enum.name)
        underlying = cgen.decl(enum.underlying) if enum.underlying else "int"
        member_prefix = enum.name.upper()
        lines = comment(enum.doc)
        lines.append(f"enum class {name} : {underlying} {{")
        named: Dict[int, Tuple[str, str]] = {}
        for member in enum.members:
            mname = ident(strip(member.name, member_prefix).lower())
            if mname[:1].isdigit():
                mname = ident(member.name.lower())
            lines.append(f"\t{mname} = ::{member.name},")
            named.setdefault(member.value, (mname, member.name))
        lines += ["};", ""]
        lines += [
            "/// The C name of the value, none when it is none of those named",
            "inline std::optional<std::string_view>",
            f"name({name} value)",
            "{",
            "\tswitch (value) {",
        ]
        for mname, cname in named.values():
            lines += [f"\tcase {name}::{mname}:", f'\t\treturn "{cname}";']
        lines += ["\tdefault:", "\t\treturn std::nullopt;", "\t}", "}"]
        return lines

    def printers(self) -> List[str]:
        """yaml() and json() of every record with fields, printing what the
        pretty-printers of the C API print, without calling them"""

        printer = Printer(self.model)
        records = cgen.ordered_records(self.model)
        lines = ["namespace detail {", ""]
        if self.std != "c++20":
            lines += SPAN + [""]
        lines += HELPERS
        if self.errmsg:
            lines += [""] + failure(self.errmsg.name)
        for record in records:
            raw = f"{cgen.tag(record)} ::{record.name}"
            lines += [
                "",
                f"inline void json(std::string &out, const {raw} &obj, radix base);",
                f"inline void yaml(std::string &out, const {raw} &obj,"
                " std::size_t indent, radix base);",
            ]
        for record in records:
            raw = f"{cgen.tag(record)} ::{record.name}"
            unused = "" if printer.named(record) else "[[maybe_unused]] "
            lines += [
                "",
                "inline void",
                f"json(std::string &out, {unused}const {raw} &obj,"
                " [[maybe_unused]] radix base)",
                "{",
                *["\t" + line for line in printer.json_body(record)],
                "}",
                "",
                "inline void",
                f"yaml({unused}std::string &out, {unused}const {raw} &obj,"
                f" {unused}std::size_t indent, [[maybe_unused]] radix base)",
                "{",
                *["\t" + line for line in printer.yaml_body(record)],
                "}",
            ]
        lines += ["", "} // namespace detail"]
        for record in records:
            raw = f"{cgen.tag(record)} ::{record.name}"
            lines += [
                "",
                f"/// The YAML of a {cgen.tag(record)} {record.name},"
                f" as {record.name}_pr() prints it;",
                "/// 'indent' is the number of spaces before each line, and 'hex'",
                "/// prints integers in hexadecimal",
                "inline std::string",
                f"yaml(const {raw} &obj, std::size_t indent = 0, bool hex = false)",
                "{",
                "\tstd::string out(indent, ' ');",
                "",
                f'\tout += "{record.name}:\\n";',
                "\tdetail::yaml(out, obj, indent + 2,"
                " hex ? detail::radix::hex : detail::radix::dec);",
                "\treturn out;",
                "}",
                "",
                f"/// The JSON of a {cgen.tag(record)} {record.name}, on one line,"
                f" as {record.name}_pr() prints it;",
                "/// 'hex' prints integers in hexadecimal, as strings",
                "inline std::string",
                f"json(const {raw} &obj, bool hex = false)",
                "{",
                "\tstd::string out;",
                "\tdetail::json(out, obj,"
                " hex ? detail::radix::quoted : detail::radix::dec);",
                "\treturn out += '\\n';",
                "}",
            ]
        return lines

    def accessors(self, record) -> List[str]:
        """Functions reading and writing the parts of the fields of bits of
        'record', overloaded on it; the C records are C's, without methods"""

        records = [e.name for e in self.model.entities if isinstance(e, decls.RECORDS)]
        enums = [e.name for e in self.model.entities if isinstance(e, decls.Enum)]
        typed = {self.name(n) for n in records + enums + list(self.classes)}
        raw = f"{cgen.tag(record)} ::{record.name}"
        lines: List[str] = []
        for field in record.fields:
            typ = self.c(field.typ)
            for mask in field.masks:
                name = ident(f"{field.name}_{mask.name}")
                while name in typed | RESERVED:
                    name += "_"
                bits = f"{mask.width} bit{'s' * (mask.width > 1)}"
                lines += comment(mask.doc)
                lines += [
                    f"inline {typ}",
                    f"{name}(const {raw} &obj) noexcept",
                    "{",
                    f"\treturn static_cast<{typ}>((obj.{field.name} & {mask.value:#x}u)"
                    f" >> {mask.lo});",
                    "}",
                    "",
                    f"/// Set the part of '{field.name}' that {name}() reads;",
                    f"/// throws std::out_of_range when 'value' does not fit in {bits}",
                    "inline void",
                    f"set_{name}({raw} &obj, {typ} value)",
                    "{",
                    f"\tif (value > {mask.largest:#x}u) {{",
                    f'\t\tthrow std::out_of_range("{name} is {bits}");',
                    "\t}",
                    f"\tconst {typ} mask = {mask.value:#x}u;",
                    f"\tobj.{field.name} = static_cast<{typ}>((obj.{field.name}"
                    f" & static_cast<{typ}>(~mask)) | static_cast<{typ}>(value <<"
                    f" {mask.lo}));",
                    "}",
                    "",
                ]
        return lines

    def operators(self) -> List[str]:
        """operator<<, in the global namespace, where the records are, for ADL"""

        lines = []
        for record in cgen.ordered_records(self.model):
            lines += [
                "",
                "inline std::ostream &",
                "operator<<(std::ostream &os,"
                f" const {cgen.tag(record)} ::{record.name} &obj)",
                "{",
                f"\treturn os << {self.ns}::yaml(obj);",
                "}",
            ]
        return lines

    def render(self) -> str:
        out: List[str] = self.printers() + [""]
        if any(c.partial and self.usable(c) for c in self.idioms.calls):
            base, init = "std::system_error", "(ev, std::generic_category(), what)"
            if self.errmsg:
                base, init = "detail::failure", "(ev, what)"
            out += [
                line.replace("{init}", base + init).replace("{base}", base)
                for line in PARTIAL
            ] + [""]
        for enum in [e for e in self.model.entities if isinstance(e, decls.Enum)]:
            out += self.enum(enum) + [""]
        for record in [e for e in self.model.entities if isinstance(e, decls.RECORDS)]:
            if record.name in self.idioms.handles:
                continue
            alias = self.name(record.name)
            if strip(record.name, self.prefix) == record.name:
                continue
            if alias not in self.functions():
                out.append(f"using {alias} = {cgen.tag(record)} ::{record.name};")
        out.append("")
        for record in cgen.ordered_records(self.model):
            out += self.accessors(record)
        made = {self.makes(c) for c in self.idioms.calls if self.usable(c)}
        for role, text, cls, name in [
            ("alloc", BUFFER, self.buffer_class, "buffer"),
            ("register", REGISTRATION, self.registration_class, "registration"),
        ]:
            if role in made:
                text = [
                    re.sub(rf"\b{name}\b", cls, ln).replace("{span}", self.span)
                    for ln in text
                ]
                out += text + [""]
        out += [f"class {self.name(record)};" for record in self.classes]
        if self.classes:
            out.append("")
        for record in self.classes:
            out += self.handle_class(record) + [""]
        for record in self.classes:
            for call in self.idioms.of(record)["method"]:
                if self.usable(call):
                    out += self.definition(call, record) + [""]
            out += self.destructor(record) + [""]
        for call in self.idioms.calls:
            if call.kind == "constructor" and self.usable(call):
                out += self.call_comment(call)
                out += self.definition(call) + [""]
        for call in self.idioms.functions():
            if self.usable(call):
                out += self.call_comment(call)
                out += self.definition(call) + [""]
        return "\n".join(out).rstrip() + "\n"
