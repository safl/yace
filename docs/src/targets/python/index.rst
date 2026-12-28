.. SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
..
.. SPDX-License-Identifier: GPL-2.0-only

.. _sec-targets-python:

python
======

The Python target, ``python``, generates bindings of the API through
:py:mod:`ctypes`, into ``<output>/python``:

``<prefix>.py``
  The bindings, a module with no dependencies outside the standard library;
  ``<prefix>_.py`` where the prefix names a module of the standard library,
  such as ``zlib``, which the bindings would otherwise hide or be hidden by.

``<prefix>_check.py``
  The check, not part of the API: it asserts that every record has the size,
  alignment and field offsets recorded in the IR, then prints a zeroed instance
  of every record, as YAML or JSON.

The check is run with the Python running **yace**. It loads no library, so it
needs none built. **yace** then parses what it printed, as YAML and as JSON. As
for the C API, the layout is asserted only on the platform it was recorded on.

The Cython target compiles the same API with Cython and generates the
``.pxd`` for Cython code, see :ref:`sec-targets-cython`.

The libraries that the bindings are used with, such as NumPy, PyTorch and
vLLM, set requirements on them, which :ref:`sec-targets-python-consumers`
surveys.

.. toctree::
   :hidden:

   consumers.rst

The bindings
------------

Names are those of the C API, so its documentation applies, as with the modules
of Python's own library that bind C APIs. Only types are renamed, to CamelCase,
as Python names classes: ``struct foo_point`` is ``FooPoint``, as is
``typedef struct foo_point foo_point;``, and the callback type
``foo_visit_cb`` is ``FooVisitCb``. Where two C names would get the same
Python name, both keep their C names. A name that is a Python keyword gets a
trailing underscore.

Constants
  ``#define`` constants, by their names.

Enumerations
  Each enum is an :py:class:`enum.IntEnum`, with members by their C names, also
  given as constants of the module, as :py:mod:`signal` and :py:mod:`socket`
  do. ``Kind(value).name`` is the name of a value.

Records
  Each struct and union is a :py:class:`ctypes.Structure` or
  :py:class:`ctypes.Union`, a packed one with ``_pack_ = 1``. Each that has
  fields has the pretty-printers: ``to_dict()``, its fields as plain values,
  ``fpr(stream, obj, format, indent=0, hex=False)`` and
  ``pr(obj, format, indent=0, hex=False)``, printing ``obj``, an instance, a pointer to one, or
  ``None``, as the C API's ``<name>_fpr()`` and ``<name>_pr()`` do with the same
  options. ``str()`` of
  a record is its YAML, and ``repr()`` is as its constructor is called,
  ``FooPoint(x=3, y=4)``: arrays as lists, a field typed as an enum by the name
  of its member, every member of a union. An opaque record is an empty
  structure, used through pointers. Each part of a field of bits, see
  :ref:`sec-ir-csubset`, is a property, ``<field>_<part>``, such as
  ``status.code_type``, reading the part shifted down and writing it in its
  place, raising :py:class:`ValueError` for a value that does not fit its
  bits; the field itself is there as before.

Callbacks
  A function pointer type is a :py:func:`ctypes.CFUNCTYPE`. The caller keeps
  the callback alive as long as C may call it.

Functions
  Each function is a Python function of the same name and parameters. A
  ``const char *`` parameter takes a :py:class:`str`, or :py:class:`bytes`, and
  a ``const char *`` returned, or written through an ``[out]`` pointer, is a
  :py:class:`str`. A pointer returned is ``None`` when NULL. Out-parameters are
  passed with :py:func:`ctypes.byref`, as in C; a record passed where a pointer
  to it is expected is passed by reference. A function without a
  ``const char *`` parameter is the ctypes function itself, once the library is
  loaded, so a call through the module reaches ctypes directly. It keeps the
  docstring, and :py:func:`inspect.signature` still gives its parameters. It
  takes its arguments by position only, as C does. A name imported with
  ``from ... import`` before the library is loaded stays a Python wrapper, which
  is slower.

The idiomatic layer
-------------------

Over the raw functions, the module has an idiomatic layer, from what the header
says beyond C, see :ref:`sec-ir-csubset`. Its names lose the prefix of the
API:

Handles
  An opaque record is a class, named without the prefix: ``struct foo_handle``
  is ``Handle``. Its constructor is a function of the module, ``foo.open()``,
  its destructor the method ``close()``, raising ``OSError`` where it has
  ``@errno``, also called on leaving a ``with``-block, or when collected, and
  the functions taking it first are its methods:
  ``handle.point_add(point)`` calls ``foo_point_add(handle, point)``.

Buffers
  A buffer that ``<stem>_alloc`` allocates, see the buffer pattern in
  :ref:`sec-ir-csubset`, is returned as a ``Buffer``: ``dev.buf_alloc(4096)``.
  Its memory is given through the buffer protocol, so ``memoryview(buf)``,
  ``numpy.frombuffer(buf, numpy.uint8)`` and ``torch.frombuffer(buf,
  dtype=torch.uint8)`` use it without a copy, and a ``void *`` ``@arrparam``
  takes it. ``len(buf)`` and ``buf.nbytes`` are its size, and ``buf.address``
  its address. ``buf.close()``, also called on leaving a ``with``-block or when
  collected, frees it with ``<stem>_free``, which is given the arguments the
  buffer was allocated with; ``buf.realloc(nbytes)`` resizes it with
  ``<stem>_realloc``. Both raise :py:class:`BufferError` while a view of the
  buffer exists. ``<stem>_free`` and ``<stem>_realloc`` have no names of their
  own in the layer. The class is ``Buffer_`` where the API names a type or a
  handle ``Buffer``. The memory may be a device's, such as GPU memory, which
  the CPU cannot read, and nothing in the API says which; such a buffer is
  for passing to C only. Close a buffer before what it was allocated with: a
  buffer collected after that is not freed.

Registrations
  Memory that ``<stem>_register`` registers, see the registration pattern in
  :ref:`sec-ir-csubset`, is given as an object, which the function takes in
  place of the ``void *`` and its size: ``dev.buf_register(tensor)``. The
  object is any that a ``void *`` ``@arrparam`` takes and that is writable.
  The function returns a ``Registration``, which holds the object, so its
  memory is neither freed nor resized while registered. ``reg.address`` and
  ``reg.nbytes`` are the address and size of the memory.
  ``reg.close()``, also called on leaving a ``with``-block or when collected,
  unregisters the memory with ``<stem>_unregister``, which is given the
  arguments the memory was registered with, and has no name of its own in the
  layer. The class is ``Registration_`` where the API names a type or a handle
  ``Registration``. Close a registration before what it was registered with:
  where unregistering fails, the memory stays held.

Errors
  A function documented ``@errno`` raises :py:class:`OSError`, with the errno,
  when it returns a negative value. One returning ``int`` returns nothing
  otherwise; one returning another integer, such as a count, or an ``int``
  documented ``@errno count``, returns it. Where the meta names the function
  of the library that returns the message of the
  call that failed last, as ``errmsg: foo_errmsg``, the ``strerror`` of the
  :py:class:`OSError` is that message, and the text of the errno where the
  function returns none.

Results
  What a function writes through an ``[out]`` pointer is returned rather than
  passed: ``foo.figure_fill(shape)`` returns the figure. An ``[out]`` array is
  returned as a list of as many elements as the function says it wrote. A
  function returning a pointer to a record that the caller may write returns
  that record, which C is given back as the same record. A function returning
  a pointer to a ``const`` record returns a copy of the record. Where the
  ``const`` record ends in a flexible array, a copy would not hold the
  elements, and the function returns the record of the library. An ``[out]``
  array of pointers to records is returned as a list of the records, by the
  same rule.

Arguments
  A string with a length is a ``str``, and the length is that of its UTF-8
  bytes. An array read through a pointer is given as a sequence, its length not
  given; sequences sharing one length must be as long, or ``ValueError`` is
  raised. One that is ``[in,out]`` is a list, written back. A ``void *``
  ``@arrparam`` is any object that gives its memory: a buffer, such as bytes,
  an :py:class:`array.array` or a NumPy array, a DLPack tensor, by
  ``__dlpack__``, such as a PyTorch tensor, or a CUDA array, by
  ``__cuda_array_interface__``. C is given the memory itself, not a copy, and
  its length is its size in bytes. The memory must be one contiguous range,
  and may be a device's, such as GPU memory, which the layer does not read;
  the caller synchronizes the device before the call. Where the array is
  ``[in,out]``, C writes the memory, so it must be writable. Any other object,
  such as a list of integers, is copied into bytes, where C only reads it.
  A length or a capacity that its C type cannot hold raises ``OverflowError``.
  The size of a ``@recparam`` record is not given; the layer passes
  ``ctypes.sizeof()`` of the record's type. A handle given is its class. A
  callback is given as any callable, without the ``void *`` context, which the
  layer gives C; pointers to records it receives are the records, and strings
  ``str``. One of ``@lifetime once`` (see :ref:`sec-ir-lifetimes`) is kept until
  called, or until the call fails; one of ``@lifetime handle``, unless the call
  fails, until the handle is closed or collected, and for good where destroying
  it fails or nothing destroys it, as C may still hold it; a handle the layer
  only borrows keeps them, as nothing tells it when the handle is destroyed. A
  ``@nullable`` parameter defaults to ``None`` where those after it do too.

The idiomatic layer uses the raw functions and records, so the two mix: a record
returned by one is given to the other. A name the idiomatic layer would take
from the raw one, where there is no prefix to strip, or that two functions would
share, keeps the C name. A module-level function named ``ctypes`` or ``enum``,
or beginning with ``_``, and a constructor that keeps its C name, get the suffix
``_``; so does a parameter named as what the function names, such as ``self``,
``ret``, a raw function or a class, or beginning or ending with ``_``, so no two
parameters share a name.

The library is loaded on the first call of a function. Its path is the
environment variable ``<PREFIX>_LIBRARY``, or the library is found by
:py:func:`ctypes.util.find_library` from the name in the IR's meta, without the
``lib`` prefix.

A variadic function is not bound: calling one through ctypes is not portable.
Types declared outside the headers, such as ``FILE``, are empty structures,
usable through pointers. These are outside the C subset; the diagnostics of the
header say so.

Example
-------

.. literalinclude:: 200_yace.cmd
   :language: bash
   :lines: 1-

.. literalinclude:: 300_output.out
   :language: text
   :lines: 1-

The fixture library is called through the raw layer by
``examples/libfoo/checks/python/check.py``, and through the idiomatic layer by:

.. literalinclude:: ../../../../examples/libfoo/checks/python/idiomatic.py
   :language: python
   :caption:
   :lines: 1-

Bindings
~~~~~~~~

.. literalinclude:: ../../../../output/python/foo.py
   :language: python
   :caption:
   :lines: 1-

Implementation
--------------

.. automodule:: yace.targets.python.target
   :members:

.. automodule:: yace.targets.python.pygen
   :members:

.. automodule:: yace.targets.python.idiomatic
   :members:
