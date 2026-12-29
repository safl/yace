# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: GPL-2.0-only

"""
Diagnostics: the places where a header breaks a rule of the C subset

A header that breaks a rule is still parsed, and every such place is reported
as a :class:`.Diagnostic` that names the rule. The parser drops or changes
nothing without a diagnostic. A diagnostic fails the run, unless ``--lenient``
is given.

:data:`.RULES` holds the rules by name. A note, named in :data:`.NOTES`,
reports a declaration that is skipped without breaking a rule, and does not
fail the run.
"""

from pydantic import BaseModel, ConfigDict

RULES = {
    "anonymous-record": (
        "A struct, union or enum must have a tag. Anonymous ones have no name to"
        " refer to them by in other languages; a record is given a generated"
        " name, and the members of an anonymous enum are made constants"
    ),
    "nested-record": (
        "A struct or union must be defined at the top level, not inside another"
        " record; the record is hoisted to the top level"
    ),
    "bitfield": (
        "Bit-fields have no equivalent in Rust or Zig; use a fixed-width integer"
        " and document the bits"
    ),
    "bit-mask": (
        "A field of bits is an unsigned integer whose doc names the prefix of"
        " its masks, 'see <PREFIX>_*', and each mask a #define of contiguous"
        " bits that fit it, named by the prefix and the part, whose doc ends in"
        " 'bits <hi>:<lo> of '<field>'' or 'bit <n> of '<field>''; a mask that"
        " does not agree is not linked to the field"
    ),
    "flexible-array": (
        "A flexible array member says in its doc which member of the record holds"
        " its length, @len_at{member}, or the index of its last entry,"
        " @last_at{member}; otherwise, it has no length to bind. A record"
        " with one is allowed in no array and no struct, as ISO C requires; a"
        " flexible array of them is left out where that keeps the layout, and"
        " otherwise the record holding it is skipped"
    ),
    "attribute": (
        "Attributes other than packed, such as aligned, change the layout in"
        " ways the targets cannot all express. A record whose layout an"
        " attribute or '#pragma pack' changes, other than by packing it to one"
        " byte, is skipped; other attributes are ignored"
    ),
    "cxx-keyword": (
        "A name must not be a keyword of C++, as C++ code includes the generated C"
        " API unchanged; parameters are renamed, other names cannot be"
    ),
    "enum-value": (
        "An enumerator must fit an int, as C99 requires; compilers that allow"
        " more disagree on the type of the enum. The enumerator is left out"
    ),
    "array-parameter": ("An array parameter is a pointer in C; declare it as one"),
    "variadic-function": (
        "Variadic functions cannot be called idiomatically from other languages"
    ),
    "record-by-value": ("Pass and return structs and unions by pointer, not by value"),
    "enum-in-signature": (
        "Do not pass or return an enum; a C enum does not restrict the values,"
        " use an integer and document the enum it takes its values from"
    ),
    "typedef": (
        "Only function pointers may be typedef'd; refer to other types by"
        " their own name"
    ),
    "callback-name": (
        "A function pointer typedef must end in _cb, _callback, _fn, _fun,"
        " _func or _function"
    ),
    "callback-typedef": (
        "A function pointer must be named by a typedef, as a callback; one"
        " written inline is bound only as a raw function pointer"
    ),
    "callback-lifetime": (
        "A callback parameter must say with @lifetime how long the library may"
        " invoke the callback, which C cannot express; without @lifetime, the"
        " callback is bound only as a raw pointer"
    ),
    "callback-param-name": ("The parameters of a function pointer must be named"),
    "param-name": (
        "The parameters of a function must be named, for its documentation and"
        " the bindings to name them"
    ),
    "macro-value": (
        "A #define must be a string literal or an integer constant expression;"
        " others are skipped"
    ),
    "unsupported-type": (
        "The type has no equivalent across the targets; the declaration using"
        " it is skipped"
    ),
    "unsupported-declaration": (
        "Only types, functions and constants form the FFI boundary; variables"
        " and other declarations are skipped"
    ),
    "external-type": (
        "The type is declared outside the headers and outside the C subset, so"
        " other languages cannot bind it"
    ),
    "string-return": (
        "A returned string is borrowed, never the caller's to free, so it is"
        " returned as const char *"
    ),
    "callback-context": (
        "A callback takes exactly one void * context, and a function taking a"
        " callback takes its context as the next parameter, so other languages"
        " can pass a closure"
    ),
    "annotation": (
        "The documentation says what C cannot: @param[in], [out] or [in,out],"
        " @recparam, @arrparam, @nullable, @errno, @destroys, @lifetime and"
        " @nobind of a function, @size_at of a struct, and @reserved, @len_at,"
        " @last_at, @end_at and @entry of a member of a record; each must name what"
        " exists and fits"
    ),
    "handle-lifecycle": (
        "An opaque record a function creates through an [out] pointer must have"
        " a function that @destroys it, so other languages can release it"
    ),
    "buffer-lifecycle": (
        "A function '<stem>_alloc' that returns a void * buffer of size_t"
        " 'nbytes' bytes must have a '<stem>_free' that takes the buffer, and a"
        " '<stem>_register' of size_t 'nbytes' bytes at a void * must have a"
        " '<stem>_unregister' that takes it, so other languages can release"
        " the buffer and the registration"
    ),
    "meta": (
        "What the meta names must be what the headers declare: 'errmsg' names a"
        " function that takes void and returns const char *, the message of the"
        " call that failed last. A function that does not fit is not used"
    ),
    "missing-doc": ("Declarations on the FFI boundary must be documented"),
    "doc-comment": (
        "A declaration has one doc comment; adjacent ones are joined into one"
    ),
    "printer-name": (
        "The pretty-printers that yace generates declare the enum '<prefix>_pr'"
        " and the output formats '<PREFIX>_PR_DEF', '<PREFIX>_PR_YAML',"
        " '<PREFIX>_PR_TERSE' and '<PREFIX>_PR_JSON', and the struct"
        " '<prefix>_pr_opts', in every target. In the C"
        " API they also declare '<record>_pr' and '<record>_fpr' for each record"
        " and '<enum>_str' for each enum. yace skips a declaration of the"
        " headers that has one of these names, and every declaration that uses"
        " it. Such declarations come from the API's own printers, as in xNVMe's"
        " libxnvme_pp.h; tag such functions @nobind, or leave their header out,"
        " because the generated printers replace them"
    ),
    "parse-error": (
        "The compiler could not parse the headers, together in the order given;"
        " the result is incomplete. Every error is reported, each once"
    ),
    "internal-error": (
        "yace failed on this declaration; it is skipped. This is a bug in yace"
    ),
}


NOTES = {
    "function-like-macro": (
        "A function-like macro is code, not part of the FFI boundary; it is skipped"
    ),
    "inline-function": (
        "A static or inline function is code compiled into its callers, with no"
        " symbol for other languages to call; it is skipped"
    ),
    "static-assert": (
        "A static assertion is checked by the C compiler and declares nothing;"
        " it is skipped. The checks of the targets compare the layout of each"
        " record with the IR"
    ),
}


class Diagnostic(BaseModel):
    """Where a header breaks a rule of the C subset, and how, or a note"""

    model_config = ConfigDict(extra="forbid")

    rule: str
    message: str
    file: str = ""
    line: int = 0
    column: int = 0

    @property
    def note(self) -> bool:
        """Whether the diagnostic is a note, see :data:`.NOTES`"""

        return self.rule in NOTES

    def __str__(self):
        where = f"{self.file}:{self.line}:{self.column}" if self.file else "<header>"
        kind = "note: " if self.note else ""
        return f"{where}: {kind}{self.rule}: {self.message}"
