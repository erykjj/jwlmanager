#!/usr/bin/env python3

"""
  Compare the structure of a database with the valid JW Library schema

  Both checks take an open SQLite connection, only read from it, and return
  True (same structure) or False (anything else).
"""

import re, sqlite3

from pathlib import Path


RES_PATH = Path(__file__).resolve().parent / 'res'

# Text and quoted names go first, so that a '--' inside them isn't taken for a comment
TOKENS = re.compile(r'''
    (?P<text>'(?:[^']|\'\')*')
    | "(?P<name1>[^"]*)" | `(?P<name2>[^`]*)` | \[(?P<name3>[^\]]*)\]
    | (?P<comment>--[^\n]*|/\*.*?\*/)
    | (?P<other>\w+|[<>=!|]{2}|\S)''', re.VERBOSE | re.DOTALL)


def _normalize(sql):
    # Ignore what doesn't change the schema: comments, spacing, upper/lower case and quotes around names
    parts = []
    for token in TOKENS.finditer(sql):
        kind, value = token.lastgroup, token[token.lastgroup]
        if kind == 'comment':
            continue
        if kind.startswith('name') and not value.isidentifier():
            value = f'"{value}"'
        parts.append(value if kind == 'text' else value.lower())
    return parts

def _structure(conn):
    # Android adds android_metadata by itself, so archives from other devices may not have it
    rows = conn.execute("""
        SELECT type, name, sql FROM sqlite_master
        WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite~_%' ESCAPE '~' AND name != 'android_metadata';""")
    return {(kind, name.lower()): _normalize(sql) for kind, name, sql in rows}

def _reference(file):
    conn = sqlite3.connect(':memory:')
    try:
        conn.executescript((RES_PATH / file).read_text(encoding='utf-8-sig'))
        return _structure(conn)
    finally:
        conn.close()

def _matches(conn, reference):
    try:
        return _structure(conn) == reference
    except (sqlite3.DatabaseError, UnicodeDecodeError): # damaged, or not a database
        return False


# Loaded on import, so that a missing file is noticed right away and not with the first v17 archive
SCHEMA = _reference('schema_v16.sql')
PLAYLIST_SCHEMA = _reference('playlist_schema_v16.sql')

def check_schema(conn):
    return _matches(conn, SCHEMA)

def check_playlist(conn):
    return _matches(conn, PLAYLIST_SCHEMA)
