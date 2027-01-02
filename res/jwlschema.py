#!/usr/bin/env python3

"""
  Identify, validate and convert JW Library archives (already unzipped into a folder)

  JW Library still calls all of these v16; here they are told apart by their structure:
    16.1  up to December 2026 (also playlists and iOS archives)
    16.2  since January 2027: _sqlx_migrations, IX_Location_Key, independent-media/

  validate(folder)                  return '16.1' or '16.2', or raise SchemaError / OldSchemaError
  upgrade(folder)                   convert to 16.2 in place, with the media next to the database
  align(folder1, folder2)           make the locations of two upgraded folders match, before merging them
  export(folder, target, version)   write an archive ready to be zipped into target; folder isn't changed
"""

import hashlib, json, os, re, shutil, sqlite3

from collections import defaultdict
from pathlib import Path


RES_PATH = Path(__file__).resolve().parent

# Text and quoted names go first, so that a '--' inside them isn't taken for a comment
TOKENS = re.compile(r'''
    (?P<text>'(?:[^']|\'\')*')
    | "(?P<name1>[^"]*)" | `(?P<name2>[^`]*)` | \[(?P<name3>[^\]]*)\]
    | (?P<comment>--[^\n]*|/\*.*?\*/)
    | (?P<other>\w+|[<>=!|]{2}|\S)''', re.VERBOSE | re.DOTALL)

# Archives upgraded by JWLManager up to v13.0.4 have length(x) > 0 without the extra parentheses JW Library puts around it
EXTRA_PARENS = re.compile(r'\( (length \( \w+ \) > 0) \)')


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
    return EXTRA_PARENS.sub(r'\1', ' '.join(parts))

def _structure(conn):
    # Android adds android_metadata and iOS adds grdb_migrations, so archives from other devices may not have them;
    # _sqlx_migrations is checked in validate()
    rows = conn.execute("""
        SELECT type, name, sql FROM sqlite_master
        WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite~_%' ESCAPE '~' AND name NOT IN ('android_metadata', 'grdb_migrations', '_sqlx_migrations');""")
    return {(kind, name.lower()): _normalize(sql) for kind, name, sql in rows}

def _load(file):
    conn = sqlite3.connect(':memory:')
    conn.executescript((RES_PATH / file).read_text(encoding='utf-8-sig'))
    return conn

def _reference(file):
    conn = _load(file)
    try:
        return _structure(conn)
    finally:
        conn.close()


# Loaded on import, so that a missing file is noticed right away
FILES = {'16.1': 'schema_v16.sql', '16.2': 'schema_v16_2.sql'}
STRUCTURES = [
    ('16.1', _reference('schema_v16.sql')),
    ('16.1', _reference('playlist_schema_v16.sql')), # iOS archives have this one too
    ('16.2', _reference('schema_v16_2.sql'))]

DB_NAME = 'userData.db'
MEDIA_FOLDER = 'independent-media/'
THUMBNAIL = 'default_thumbnail.png' # always next to the database
UNKNOWN = '?UNKNOWN?'


class SchemaError(Exception):
    """Damaged, or not a JW Library archive that we know"""

class OldSchemaError(SchemaError):
    """Older than v16: it can be converted with JW Library"""


def validate(folder):
    try:
        with open(f'{folder}/manifest.json', 'rb') as json_file:
            manifest = json.load(json_file)
        manifest_version = manifest['version']
        if manifest_version not in (1, 2):
            raise SchemaError('unknown manifest version')
        schema_version = manifest['userDataBackup']['schemaVersion']
        if not os.path.isfile(f'{folder}/{DB_NAME}'):
            raise SchemaError('no database')
        conn = sqlite3.connect(f'{folder}/{DB_NAME}')
        try:
            db_version = conn.execute('PRAGMA user_version;').fetchone()[0]
            structure = _structure(conn)
            migrations = conn.execute("SELECT 1 FROM sqlite_master WHERE name = '_sqlx_migrations';").fetchone()
            media = _media_names(conn) if ('table', 'playlistitem') in structure and ('table', 'independentmedia') in structure else ()
        finally:
            conn.close()
    except SchemaError:
        raise
    except Exception as ex: # damaged, or not a database
        raise SchemaError(str(ex)) from ex
    if type(schema_version) is not int or type(db_version) is not int:
        raise SchemaError('invalid version')
    if schema_version < 0 or db_version < 0 or max(schema_version, db_version) > 16:
        raise SchemaError('invalid version')
    if schema_version and db_version:
        if schema_version != db_version:
            raise SchemaError('the manifest and the database have different versions')
        if db_version < 16:
            raise OldSchemaError(f'v{db_version}')
    for version, reference in STRUCTURES:
        if structure == reference and bool(migrations) == (version == '16.2'):
            break
    else:
        raise SchemaError('unknown structure')
    for name in media:
        name = name.removeprefix(MEDIA_FOLDER)
        if name in ('', '.', '..') or '/' in name or '\\' in name:
            raise SchemaError('invalid media path')
    return version


def upgrade(folder):
    """Return the annotations that couldn't be kept: [(TextTag, Value), …]; normally none"""
    lost = []
    version = validate(folder)
    db = f'{folder}/{DB_NAME}'
    conn = sqlite3.connect(db)
    try:
        conn.execute('PRAGMA journal_mode = DELETE;').fetchone() # Android may leave the latest changes in a -wal file
    finally:
        conn.close()
    if version == '16.1':
        lost = _convert(db, f'{db}.new', '16.2')
        os.replace(f'{db}.new', db)
    _flatten_media(folder)
    _update_manifest(folder, '16.2')
    return lost


def export(folder, target, version='16.2'):
    """Return the same as upgrade()"""
    lost = []
    os.makedirs(target, exist_ok=True)
    source_db, target_db = f'{folder}/{DB_NAME}', f'{target}/{DB_NAME}'
    if version == '16.1':
        lost = _convert(source_db, target_db, '16.1')
        nested = set()
    else:
        _copy_db(source_db, target_db)
        nested = _nest_media(target_db)
    for entry in os.scandir(folder):
        if not entry.is_file() or entry.name.startswith(DB_NAME):
            continue
        name = entry.name
        if name in nested:
            os.makedirs(f'{target}/{MEDIA_FOLDER}', exist_ok=True)
            name = MEDIA_FOLDER + name
        shutil.copyfile(entry.path, f'{target}/{name}')
    _update_manifest(target, version)
    return lost


def align(folder1, folder2):
    # Specialty and Edition aren't always filled in the same way on every device (NULL, ?UNKNOWN? or the actual
    # value). For jwlCore those are different locations, and everything in them would be duplicated. It also fails on
    # empty values, and on symbols that only differ in upper/lower case.

    spelling = {}

    def known(row): # each field on its own, as only one of them may be missing
        return tuple(None if x in (None, '', UNKNOWN) else x.lower() for x in row)

    def fits(a, b):
        return all(x is None or y is None or x == y for x, y in zip(a, b))

    def target(details, every):
        options = {x for x in every if fits(details, x)}
        if any(not fits(x, y) for x in options for y in options): # more than one edition: no guessing
            return details
        return tuple(next((x[n] for x in options if x[n]), None) for n in (0, 1))

    conns = [sqlite3.connect(f'{folder}/{DB_NAME}') for folder in (folder1, folder2)]
    try:
        groups = defaultdict(lambda: ([], []))
        for n, conn in enumerate(conns):
            for row in conn.execute("""
                SELECT LocationId, Specialty, Edition, KeySymbol, LOWER(KeySymbol), Type, IssueTagNumber, MepsLanguage,
                    COALESCE(DocumentId, 0), COALESCE(Track, 0), COALESCE(BookNumber, 0), COALESCE(ChapterNumber, 0)
                FROM Location ORDER BY LocationId;"""):
                groups[row[4:]][n].append(row[:4])
                for value in row[1:3]:
                    if value:
                        spelling.setdefault(value.lower(), value)
        updates = ([], [])
        for rows in groups.values():
            values = {x[1:] for x in rows[0] + rows[1]}
            if not all(rows) or (len(values) == 1 and not any('' in x for x in values)):
                continue
            every = {known(x[:2]) for x in values}
            blank = [UNKNOWN if any(x[n] == UNKNOWN for x in values) else None for n in (0, 1)]
            symbol = rows[0][0][3]
            for n in (0, 1):
                used = set()
                for row in sorted(rows[n], key=lambda x: known(x[1:3]).count(None)): # the most complete one first
                    details = target(known(row[1:3]), every)
                    if details not in used:
                        used.add(details)
                        updates[n].append((*(spelling[x] if x else blank[i] for i, x in enumerate(details)), symbol, row[0]))
        for conn, rows in zip(conns, updates):
            conn.executemany('UPDATE OR IGNORE Location SET Specialty = ?, Edition = ?, KeySymbol = ? WHERE LocationId = ?;', rows)
            conn.commit()
    finally:
        for conn in conns:
            conn.close()


def _copy_db(source, target):
    conn, copy = sqlite3.connect(source), sqlite3.connect(target)
    try:
        conn.backup(copy)
    finally:
        conn.close()
        copy.close()

def _convert(source, target, version):
    # Build a new database from the .sql file and copy the data, so that the result always has the exact structure
    work = f'{target}.work'
    for file in (work, target):
        if os.path.exists(file):
            os.remove(file)
    _copy_db(source, work)
    conn = sqlite3.connect(work)
    reference = _load(FILES[version])
    try:
        objects = reference.execute("SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite~_%' ESCAPE '~';").fetchall()
        conn.execute('PRAGMA foreign_keys = OFF;')
        for kind, name in conn.execute("SELECT type, name FROM sqlite_master WHERE type IN ('trigger', 'index') AND sql IS NOT NULL;").fetchall():
            conn.execute(f'DROP {kind} "{name}";')
        lost = _prepare_locations(conn, version)
        conn.commit()
        conn.execute('ATTACH ? AS new;', (target,))
        for kind in ('table', 'index', 'trigger'):
            for name, sql in [x[1:] for x in objects if x[0] == kind]:
                conn.execute(re.sub(r'^(CREATE\s+(?:UNIQUE\s+)?\w+\s+)', r'\1new.', sql, count=1))
                if kind == 'table':
                    _copy_table(conn, reference, name)
        conn.execute('PRAGMA new.user_version = 16;')
        conn.commit()
    finally:
        reference.close()
        conn.close()
        os.remove(work)
    return lost

def _copy_table(conn, reference, table):
    columns = [row[1] for row in conn.execute(f'PRAGMA new.table_info("{table}");')]
    existing = {row[1] for row in conn.execute(f'PRAGMA main.table_info("{table}");')}
    if existing:
        names = ', '.join(x for x in columns if x in existing)
        # only 16.2 forbids the same item twice in a playlist
        conn.execute(f'INSERT {"OR IGNORE " if table == "TagMap" else ""}INTO new."{table}" ({names}) SELECT {names} FROM main."{table}";')
    elif table == 'android_metadata':
        conn.execute("INSERT INTO new.android_metadata VALUES ('en_US');")
    else: # _sqlx_migrations
        for row in reference.execute(f'SELECT * FROM "{table}";').fetchall():
            conn.execute(f'INSERT INTO new."{table}" VALUES ({", ".join("?" * len(row))});', row)

def _prepare_locations(conn, version):
    # Each version allows locations that the other one doesn't: those are joined

    lost = []

    def join(columns, condition=''):
        rows = conn.execute(f'SELECT LocationId, {columns} FROM Location {condition} ORDER BY LocationId;').fetchall()
        groups = defaultdict(list)
        for row in rows:
            groups[row[1:]].append(row[0])
        for keep, *others in groups.values():
            for other in others:
                lost.extend(_join_locations(conn, keep, other))

    key = """LOWER(COALESCE(KeySymbol, '')), COALESCE(MepsLanguage, ''), COALESCE(DocumentId, ''), COALESCE(Track, ''),
        COALESCE(BookNumber, ''), COALESCE(ChapterNumber, ''), LOWER(COALESCE(Specialty, '')), LOWER(COALESCE(Edition, '')), IssueTagNumber, Type"""
    if version == '16.2':
        # the same as in archives already converted by JW Library, where Bible chapters stay NULL
        conn.execute("UPDATE Location SET Specialty = ?, Edition = ? WHERE COALESCE(Specialty, '') = '' AND COALESCE(Edition, '') = '' AND COALESCE(BookNumber, 0) = 0;", (UNKNOWN, UNKNOWN))
        join(key)
    else:
        for column in ('Specialty', 'Edition'):
            conn.execute(f"UPDATE Location SET {column} = NULL WHERE {column} IN ('', ?);", (UNKNOWN,))
        join(key)
        join('BookNumber, ChapterNumber, KeySymbol, MepsLanguage, Type', 'WHERE BookNumber IS NOT NULL AND ChapterNumber IS NOT NULL AND KeySymbol IS NOT NULL AND MepsLanguage IS NOT NULL')
    return lost

def _join_locations(conn, keep, other):
    lost = []
    for table in ('Note', 'UserMark', 'Bookmark'):
        conn.execute(f'UPDATE {table} SET LocationId = ? WHERE LocationId = ?;', (keep, other))
    for table in ('TagMap', 'PlaylistItemLocationMap'):
        conn.execute(f'UPDATE OR IGNORE {table} SET LocationId = ? WHERE LocationId = ?;', (keep, other))
        conn.execute(f'DELETE FROM {table} WHERE LocationId = ?;', (other,))
    for bookmark, slot, *place in conn.execute('SELECT BookmarkId, Slot, LocationId, BlockType, BlockIdentifier FROM Bookmark WHERE PublicationLocationId = ? ORDER BY Slot;', (other,)).fetchall():
        current = {row[0]: list(row[1:]) for row in conn.execute('SELECT Slot, LocationId, BlockType, BlockIdentifier FROM Bookmark WHERE PublicationLocationId = ?;', (keep,))}
        if place in current.values(): # the same bookmark
            conn.execute('DELETE FROM Bookmark WHERE BookmarkId = ?;', (bookmark,))
            continue
        while slot in current:
            slot = next(x for x in range(len(current) + 1) if x not in current)
        conn.execute('UPDATE Bookmark SET PublicationLocationId = ?, Slot = ? WHERE BookmarkId = ?;', (keep, slot, bookmark))
    for tag, value in conn.execute('SELECT TextTag, Value FROM InputField WHERE LocationId = ?;', (other,)).fetchall():
        current = conn.execute('SELECT Value FROM InputField WHERE LocationId = ? AND TextTag = ?;', (keep, tag)).fetchone()
        if not current or not current[0]:
            conn.execute('INSERT OR REPLACE INTO InputField (LocationId, TextTag, Value) VALUES (?, ?, ?);', (keep, tag, value))
        elif value and value != current[0]:
            lost.append((tag, value))
    conn.execute('DELETE FROM InputField WHERE LocationId = ?;', (other,))
    conn.execute('UPDATE Location SET Title = (SELECT Title FROM Location WHERE LocationId = ?) WHERE LocationId = ? AND COALESCE(Title, \'\') = \'\';', (other, keep))
    conn.execute('DELETE FROM Location WHERE LocationId = ?;', (other,))
    return lost


def _media_names(conn):
    return {row[0] for row in conn.execute('SELECT FilePath FROM IndependentMedia UNION SELECT ThumbnailFilePath FROM PlaylistItem WHERE ThumbnailFilePath IS NOT NULL;')}

def _flatten_media(folder):
    path = f'{folder}/{MEDIA_FOLDER}'
    conn = sqlite3.connect(f'{folder}/{DB_NAME}')
    try:
        conn.execute('PRAGMA foreign_keys = OFF;')
        names = _media_names(conn)
        taken = names | set(os.listdir(folder))
        for name in sorted(x for x in names if x.startswith(MEDIA_FOLDER)):
            new = name[len(MEDIA_FOLDER):]
            if new in taken and new != THUMBNAIL:
                new = next(x for x in (f'{n}_{new}' for n in range(1, len(taken) + 2)) if x not in taken)
            taken.add(new)
            conn.execute('UPDATE IndependentMedia SET FilePath = ? WHERE FilePath = ?;', (new, name))
            conn.execute('UPDATE PlaylistItem SET ThumbnailFilePath = ? WHERE ThumbnailFilePath = ?;', (new, name))
            if os.path.isfile(f'{folder}/{name}'):
                os.replace(f'{folder}/{name}', f'{folder}/{new}')
        conn.commit()
    finally:
        conn.close()
    shutil.rmtree(path, ignore_errors=True) # only what the database doesn't use is left

def _nest_media(db):
    conn = sqlite3.connect(db)
    try:
        conn.execute('PRAGMA foreign_keys = OFF;')
        names = _media_names(conn) - {THUMBNAIL}
        for name in names:
            conn.execute('UPDATE IndependentMedia SET FilePath = ? WHERE FilePath = ?;', (MEDIA_FOLDER + name, name))
            conn.execute('UPDATE PlaylistItem SET ThumbnailFilePath = ? WHERE ThumbnailFilePath = ?;', (MEDIA_FOLDER + name, name))
        conn.commit()
    finally:
        conn.close()
    return names

def _update_manifest(folder, version):
    with open(f'{folder}/manifest.json', 'rb') as json_file:
        manifest = json.load(json_file)
    manifest['version'] = 2 if version == '16.2' else 1
    manifest['userDataBackup']['schemaVersion'] = 16
    with open(f'{folder}/{DB_NAME}', 'rb') as file:
        manifest['userDataBackup']['hash'] = hashlib.sha256(file.read()).hexdigest()
    with open(f'{folder}/manifest.json', 'w', encoding='utf-8') as json_file:
        json.dump(manifest, json_file, indent=None, separators=(',', ':'))
