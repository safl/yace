# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: GPL-2.0-only

"""
Declarations in the **yace** IR, the entities of a :class:`yace.ir.model.Model`

Each is one top-level declaration of the header, in the order they appear:

* :class:`.Include`, ``#include <stdint.h>``
* :class:`.Define`, ``#define FOO_MAX 42``
* :class:`.Enum`, ``enum foo_opt { ... };``
* :class:`.Struct` and :class:`.Union`, ``struct foo { ... };``
* :class:`.Typedef`, ``typedef int (*foo_cb)(void *arg);``
* :class:`.Function`, ``int foo_open(const char *path);``

Struct and union carry their layout, size and alignment in bytes and the offset
of each field in bits, as the compiler that parsed the header laid them out.
Targets check what they generate against that layout. A record declared with
``__attribute__((packed))``, or under ``#pragma pack(1)``, is 'packed': its
fields are not aligned, and nor is the record.
"""

import typing
from typing import Annotated, List, Literal, Optional

from pydantic import Field as PydanticField

from .doc import Direction, Doc
from .types import Builtin, Node, Type


class Include(Node):
    key: Literal["include"] = "include"
    name: str
    system: bool = True  # <name>, rather than "name"


class IntLiteral(Node):
    key: Literal["int"] = "int"
    value: int
    base: Literal[10, 16] = 10


class StrLiteral(Node):
    key: Literal["str"] = "str"
    value: str


class Define(Node):
    key: Literal["define"] = "define"
    name: str
    value: Annotated[
        typing.Union[IntLiteral, StrLiteral], PydanticField(discriminator="key")
    ]
    doc: Doc = Doc()


class EnumMember(Node):
    name: str
    value: int
    doc: Doc = Doc()


class Enum(Node):
    key: Literal["enum_decl"] = "enum_decl"
    name: str
    members: List[EnumMember]
    underlying: Optional[Builtin] = None
    # The typedef that names the type, when it is anonymous
    spelled: str = ""
    doc: Doc = Doc()


class Mask(Node):
    """
    A named part of an integer field: the bits the ``#define`` named 'define'
    masks, 'width' of them from bit 'lo'; see :py:mod:`yace.ir.masks`
    """

    name: str  # the part, in lower case, such as 'format'
    define: str
    lo: int
    width: int
    doc: Doc = Doc()

    @property
    def value(self) -> int:
        """The mask, the bits in their place"""

        return self.largest << self.lo

    @property
    def largest(self) -> int:
        """The largest value of the part"""

        return (1 << self.width) - 1


class Field(Node):
    name: str
    typ: Type
    bits: Optional[int] = None  # the width of a bit-field
    offset: Optional[int] = None  # in bits, from the start of the record
    masks: List[Mask] = []  # the named parts of an integer field, by bit
    # Of a flexible array: the member holding its number of entries, or, where 'last' is
    # set, the index of its last entry; and the record that its bytes are entries of,
    # each as long as the entry itself says
    length: Optional[str] = None
    last: bool = False
    entry: Optional[str] = None
    # Of an array of a fixed length with an 'entry': the member of the entry that is 0
    # where the entries end
    end: Optional[str] = None
    reserved: bool = False  # documented @reserved: laid out, but not printed
    doc: Doc = Doc()

    @property
    def printed(self) -> bool:
        """Whether the pretty-printers print the field: neither a padding
        bit-field, which has no name, nor a reserved field"""

        return bool(self.name) and not self.reserved


class Struct(Node):
    key: Literal["struct_decl"] = "struct_decl"
    name: str
    fields: List[Field]
    size: Optional[int] = None  # bytes
    align: Optional[int] = None  # bytes
    packed: bool = False
    # The members whose sum, in units of 'unit' bytes, and 'added' bytes are the size of
    # the struct with what follows it
    sized: List[str] = []
    unit: int = 1
    added: int = 0
    # The typedef that names the type, when it is anonymous
    spelled: str = ""
    doc: Doc = Doc()


class Union(Node):
    key: Literal["union_decl"] = "union_decl"
    name: str
    fields: List[Field]
    size: Optional[int] = None
    align: Optional[int] = None
    packed: bool = False
    # The typedef that names the type, when it is anonymous
    spelled: str = ""
    doc: Doc = Doc()


class Typedef(Node):
    key: Literal["typedef_decl"] = "typedef_decl"
    name: str
    typ: Type
    doc: Doc = Doc()


Lifetime = Literal["call", "once", "handle"]


class Param(Node):
    """
    A parameter, with what C cannot say about it, from its documentation: whether
    the function reads it, writes it, or both, whether it may be NULL, which
    parameter holds its length, or the size of the record it points to, which
    [out] parameter the function writes the number of elements it wrote to,
    which callback a ``void *`` is the context of, and how long a callback may
    be invoked
    """

    name: str = ""
    typ: Type
    direction: Direction = "in"
    nullable: bool = False
    length: Optional[str] = None  # the parameter holding its number of elements
    count: Optional[str] = None  # the [out] parameter of the number written
    size: Optional[str] = None  # the size of its record, with @recparam
    context: Optional[str] = None  # the callback parameter it is given back to
    lifetime: Optional[Lifetime] = None


MemoryRole = Literal["alloc", "free", "realloc", "register", "unregister"]


class Memory(Node):
    """
    What a function does with a buffer of memory, by the names of the buffer
    pattern: ``<stem>_alloc`` returns a buffer of ``nbytes`` bytes, which
    ``<stem>_free`` frees and ``<stem>_realloc`` resizes, and
    ``<stem>_register`` registers ``nbytes`` bytes of the caller's at ``ptr``,
    until ``<stem>_unregister``
    """

    role: MemoryRole
    stem: str
    ptr: Optional[str] = None  # the void * parameter of the buffer, if any
    nbytes: Optional[str] = None  # the parameter of its size, if any


class Function(Node):
    """
    A function, with what C cannot say about it, from its documentation: whether
    it returns a negative errno on failure, whether the int it returns on
    success is a count, and whether it writes its [out] parameters also on
    failure, which parameter's handle it destroys, whether the
    pointer it returns may be NULL, and what it does with a buffer of memory
    """

    key: Literal["function_decl"] = "function_decl"
    name: str
    ret: Type
    params: List[Param] = []
    variadic: bool = False
    errno: bool = False
    counted: bool = False
    partial: bool = False
    destroys: Optional[str] = None
    nullable: bool = False
    memory: Optional[Memory] = None
    doc: Doc = Doc()


Entity = Annotated[
    typing.Union[Include, Define, Enum, Struct, Union, Typedef, Function],
    PydanticField(discriminator="key"),
]

RECORDS = (Struct, Union)


def counted(record) -> Optional[Field]:
    """The flexible array that ends 'record', where a member holds its length"""

    last = record.fields[-1] if record.fields else None
    return last if last is not None and last.length else None
