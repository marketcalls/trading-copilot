"""Thin data access functions.

Convention: repository functions take a Session, may ``flush`` to obtain ids,
and never ``commit``. Services own the transaction boundary.
"""
