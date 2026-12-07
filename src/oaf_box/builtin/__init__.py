# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The platform's own tool package, ``oaf/builtin`` (M05; ADR 0002 rule 9; phase 3 Task 1c).

The tools ship in the same format as any extension package: a manifest (``oaf-extension.json``),
a wheelhouse holding one pure-Python wheel, an identity digest, and a detached signature by the
platform publisher ``oaf``, whose key certificate chains to the platform root pinned by default.
The library verifies the archive and builds a fresh venv from it at every box start, like any
other package, and runs each tool in a child process given only its own routes.

The modules beside this file are the wheel's code, packed under the top-level name
``oaf_builtin``: each family (``http``, ``web``, ``rss``, ``gmail``, ``calendar``, ``github``) is
one module, ``_route`` is what they share, and **all of them use the standard library only**, so
the wheelhouse needs no other wheel and the code runs on any CPython 3.12 the box carries.
``build`` (packing, signing, verifying) is not part of the wheel.
"""
