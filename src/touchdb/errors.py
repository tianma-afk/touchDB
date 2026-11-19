"""Errors that can be shown directly to the command-line user."""


class DatabaseError(Exception):
    """Invalid SQL, unsupported features, or unavailable database files."""
