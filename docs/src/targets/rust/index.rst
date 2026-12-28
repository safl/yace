.. SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
..
.. SPDX-License-Identifier: GPL-2.0-only

.. _sec-targets-rust:

rust
====

The Rust target, ``rust``, generates a crate binding the API, in the manner of
a ``-sys`` crate, into ``<output>/rust``:

``Cargo.toml`` and ``build.rs``
  The crate. The build script links the library, named in the IR's meta without
  the ``lib`` prefix, searching the directory in ``<PREFIX>_LIB_DIR`` when set.
  With ``<PREFIX>_NO_LINK`` set it links nothing, for what uses only the types.

``lib.rs`` and ``bindings.rs``
  ``bindings.rs`` holds the bindings and uses nothing outside the standard
  library. ``lib.rs`` is the root of the crate: it sets the attributes of the
  crate and includes ``bindings.rs``. Another crate can include ``bindings.rs``
  with ``include!()``, for example from a build script. That crate must allow
  ``non_camel_case_types``, ``non_snake_case``, ``non_upper_case_globals`` and
  ``clippy::all``, as ``lib.rs`` does. The crate takes its name from the
  prefix, or from ``crate`` in the IR's meta, such as ``foo-sys``.

``check.rs``
  The check, an example of the crate rather than part of it: it asserts at
  compile time that every record has the size, alignment and field offsets
  recorded in the IR, then prints a zeroed instance of every record, as YAML or
  JSON.

The check is built with ``$CARGO``, by default ``cargo``, offline, and run;
**yace** then parses what it printed, as YAML and as JSON. It calls no function
of the library, so needs it neither built nor linked. As for the C API, the
layout is asserted only on the platform it was recorded on. The crate needs
Rust 1.81 or later, where a panic unwinding out of a callback aborts.

The bindings
------------

Names are those of the C API, so its documentation applies. Only types are
renamed, to CamelCase, as Rust names types: ``struct foo_point`` is
``FooPoint``, and ``typedef struct foo_point foo_point;`` is that type. Where
two C names would get the same Rust name, both keep their C names. A name that
is a Rust keyword is a raw identifier, ``r#type``, or, for those that cannot
be, gets a trailing underscore, ``self_``. So does a parameter named ``ret``,
the local of the result, ``Some``, ``None``, ``Ok`` or ``Err``, as a type of
the crate, or ending in ``_`` or ``_trampoline``, so no two parameters share a
name.

Constants
  ``#define`` constants, as ``pub const``: strings as ``&CStr``, integers as
  ``i32``, or ``i64`` or ``u64`` when that does not hold them.

Enumerations
  Each enum is a ``#[repr(transparent)]`` integer newtype, with its members as
  associated constants, also given as constants of the crate. C does not
  restrict an enum to its members, and a Rust enum holding another value is
  undefined behaviour, so the enum is an integer. ``name()`` is the name of a
  value, ``None`` when it has none.

Records
  Each struct and union is ``#[repr(C)]``, ``Clone`` and ``Copy``, and has a
  ``Default`` of all zeros. Each has the pretty-printers:
  ``fpr(w, obj, opts)`` and ``pr(obj, opts)``, with ``opts`` a ``<Prefix>PrOpts``
  whose ``Default`` is YAML, printing ``obj``, or null for
  ``None``, as the C API's ``<name>_fpr()`` and ``<name>_pr()`` do, and
  ``Display``, printing YAML; those of a record of bit-fields kept as bytes
  read each bit-field from the bytes, see :ref:`sec-ir-background`. ``Debug``
  shows a struct by its C fields; a union, or a record of bit-fields kept as
  bytes, shows none,
  ``FooValue { .. }``, as which member of a union is meant is not known. An
  opaque record is a zero-sized type that cannot be constructed, used through
  pointers. Each part of a field of bits, see :ref:`sec-ir-csubset`, has a
  getter and a setter, ``code_type()`` and ``set_code_type(value)``, of the
  field's type; the setter panics on a value that does not fit the part's
  bits. The field itself is there as before; a getter of a union's field is
  safe, as every value of an integer is one. Reading a member of a union is
  unsafe in Rust, as its bytes may not be a value of the member's type. Where
  every member of a union is as large as the union and has no padding, every
  byte of the union is initialised however it was written, by C or by Rust,
  and each member of a type for which every bit pattern is a value has a safe
  getter of its name, ``value.u()``: integers, floats, raw pointers, enums,
  and arrays and records of those. A ``bool`` or a function pointer is not
  such a type, and keeps the unsafe read. The crate asserts the sizes this
  relies on when it is compiled. A packed record is
  ``#[repr(C, packed)]``: a reference to one of its fields may not be aligned,
  which Rust does not allow, so ``Debug``, the printers and the getters read
  each field by a copy.

Callbacks
  A function pointer type is an ``Option`` of an ``unsafe extern "C" fn``, the
  nullable function pointer of Rust.

Functions
  Declared in an ``extern "C"`` block, by their C names and parameters, and so
  unsafe to call, as calling C is. A pointer to const is ``*const``, any other
  ``*mut``.

The idiomatic layer
-------------------

Over the raw functions, the module ``safe`` is the idiomatic layer, from what
the header says beyond C, see :ref:`sec-ir-csubset`. Its names lose the prefix
of the API:

Handles
  An opaque record is a type owning a pointer to it, named without the prefix:
  ``struct foo_handle`` is ``safe::Handle``, with ``Handle`` appended where the
  name is a raw type's or one the module uses from std, as ``Option``. Its
  constructor is an associated function, ``Handle::open()``, returning an
  ``Option`` where it has no ``@errno``; its destructor is called when it is
  dropped, or by ``close()``; the functions taking it first are its methods,
  taking ``&self`` where the pointer is to const and it keeps no closure,
  ``&mut self`` otherwise. ``as_ptr()`` is the raw pointer, for the raw
  functions; a method named ``as_ptr`` is ``as_ptr_()``. It is neither ``Send``
  nor ``Sync``: the header does not say it may be, and the closures it keeps
  run on the thread that calls it, so they need not be ``Send``.

Buffers
  A buffer that ``<stem>_alloc`` allocates, see the buffer pattern in
  :ref:`sec-ir-csubset`, is returned as a ``safe::Buffer``, an ``Option``
  where ``@nullable``: ``dev.buf_alloc(4096)``. ``as_ptr()`` and ``len()`` are
  its address and size in bytes, and ``realloc(nbytes)`` resizes it with
  ``<stem>_realloc``. Dropping it frees it with ``<stem>_free``, which is given
  the arguments it was allocated with; neither has a name of its own in the
  layer. The ``Buffer`` borrows the handles it was allocated with, so they
  outlive it; the method that allocates takes ``&self``, so that the handle
  allocates several buffers. The memory may be a device's, such as GPU memory,
  which the CPU cannot read, and nothing in the API says which; so
  ``as_slice()`` and ``as_mut_slice()`` are ``unsafe``, requiring the memory to
  be the host's. The type is ``Buffer_`` where the API names a type or a
  handle ``Buffer``.

Registrations
  Memory that ``<stem>_register`` registers, see the registration pattern in
  :ref:`sec-ir-csubset`, is given as a ``&mut [u8]``, whose length is the size:
  ``dev.buf_register(&mut memory)``. The function returns a
  ``safe::Registration``, which borrows the slice and the handles it was
  registered with, and dereferences to the slice. Dropping it, or calling
  ``unregister()``, which returns the error, unregisters the memory with
  ``<stem>_unregister``, which has no name of its own in the layer. The method
  that registers takes ``&self``, as the one that allocates does. The type is
  ``Registration_`` where the API names a type or a handle ``Registration``.

Errors
  A function documented ``@errno`` returns ``io::Result``, its error made by
  ``io::Error::from_raw_os_error()``. One returning ``int`` returns ``()``
  otherwise; one returning another integer, such as a count, or an ``int``
  documented ``@errno count``, a ``usize``.

Results
  What a function writes through an ``[out]`` pointer is returned rather than
  passed. An ``[out]`` array is written to a slice the caller gives, whose
  length is the capacity, and the part written is returned, as a slice of as
  many elements as the function says it wrote; nothing is allocated, as with
  ``std::io::Read::read()``. A returned string is a ``&CStr`` borrowed from the
  handle, from the one reference given, or ``'static`` when none is; with more
  than one, the function is ``unsafe``. A string written through an ``[out]``
  pointer is borrowed the same way, an ``Option`` of a ``&CStr``, ``None``
  where C wrote NULL. A buffer given for an ``[out]`` array is not counted as a
  reference. A returned pointer to a record is a copy of
  it, an ``Option`` where ``@nullable``.

Arguments
  A string is a ``&CStr``; a string with a length, which C reads as bytes rather
  than to a NUL, is a ``&str``, and the length is that of its bytes. An array
  read through a pointer is a slice; slices sharing one length must be as long,
  or the call panics; a ``@nullable`` one is an ``Option``, ``None`` passing
  NULL. A ``void *`` ``@arrparam`` is a slice of ``u8``. The size of a
  ``@recparam`` record is not given; the layer passes ``size_of`` of the
  record's type. A handle given is a reference to its type. A callback is a
  ``&mut dyn FnMut`` closure, called through a generated trampoline with the
  ``void *`` context; the pointers to records it receives are references. One of
  ``@lifetime once`` (see :ref:`sec-ir-lifetimes`) is a ``Box<dyn FnOnce>``,
  freed once called, or when the call fails, and ``Send`` where the function is
  not a method, as any later call, from any thread, may run it; one of
  ``@lifetime handle`` a ``Box<dyn FnMut>``, which the handle keeps, unless the
  call fails, until it is dropped, and for good where destroying it fails or
  nothing destroys it, as C may still hold it. A ``@nullable`` pointer is an
  ``Option``.

A function is safe where everything a caller gives is checked by the types: a
function taking a raw pointer, or a record holding one, is ``unsafe``, as safe
Rust can make those point anywhere. A panic in a closure aborts, as unwinding
cannot cross C.

A record with bit-fields, which Rust has none of, keeps only its size and
alignment, as an array of integers as wide as its alignment, and its printers
read each bit-field from that array. Its alignment is that of the integers, not
``repr(align)``, which a packed record may not hold. Types declared outside the
header, such as ``FILE``, are opaque types, usable through pointers. These are
outside the C subset; the diagnostics of the header say so.

Example
-------

.. literalinclude:: 200_yace.cmd
   :language: bash
   :lines: 1-

.. literalinclude:: 300_output.out
   :language: text
   :lines: 1-

The fixture library is called through the raw layer by
``examples/libfoo/checks/rust/check.rs``, and through the idiomatic layer by:

.. literalinclude:: ../../../../examples/libfoo/checks/rust/idiomatic.rs
   :language: rust
   :caption:
   :lines: 1-

Bindings
~~~~~~~~

.. literalinclude:: ../../../../output/rust/bindings.rs
   :language: rust
   :caption:
   :lines: 1-

Implementation
--------------

.. automodule:: yace.targets.rust.target
   :members:

.. automodule:: yace.targets.rust.rgen
   :members:

.. automodule:: yace.targets.rust.idiomatic
   :members:
