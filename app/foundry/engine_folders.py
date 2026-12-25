"""Find Foundry's engines on disk and read their files.

Role: gather · Part of: foundry · Pure

find_engines() -> {name: EngineSpec} for every folder under ENGINE_FOLDERS
that holds an engine.json; find_engine(name) picks one or raises. A folder
whose engine.json is broken is left out and its error kept in PROBLEMS, so
one bad engine never hides the others. read_wasm(spec) and read_text(path)
read an engine's files. Folder layout and engine.json fields: contracts.py.
"""
import json
import os

from .contracts import KINDS, EngineSpec, FoundryError

# ---- Settings (editable) -------------------------------------------------------
# Folders searched for engines, in order; the first engine of a name wins.
_DOCUMENTS = os.path.expanduser('~/Documents')
ENGINE_FOLDERS = [
    os.path.join(_DOCUMENTS, 'foundry', 'engines'),     # every engine lives here
]

# ---- Rules (do not tune) -------------------------------------------------------
ENGINE_FILE = 'engine.json'
WASM_MAGIC = b'\0asm'   # every wasm module starts with these four bytes

PROBLEMS = {}           # name -> error text, for engine folders that did not read


def files_under(folder):
    """Every plain file under folder, sorted, hidden names left out. Links are
    never followed or listed, so nothing outside the folder can appear and
    each file needs no path check of its own (Typst has 90 of them)."""
    with os.scandir(folder) as entries:
        items = sorted((entry for entry in entries if not entry.name.startswith('.')),
                       key=lambda entry: entry.name)
    found = [entry.path for entry in items if entry.is_file(follow_symlinks=False)]
    for entry in items:
        if entry.is_dir(follow_symlinks=False):
            found += files_under(entry.path)
    return found


def find_engines():
    """Every engine on disk that reads cleanly, by name."""
    found = {}
    PROBLEMS.clear()
    for root in ENGINE_FOLDERS:
        if not os.path.isdir(root):
            continue
        for entry in sorted(os.listdir(root)):
            folder = os.path.join(root, entry)
            if entry in found or entry in PROBLEMS:
                continue
            if os.path.isfile(os.path.join(folder, ENGINE_FILE)):
                try:
                    found[entry] = load_spec(folder)
                except FoundryError as error:
                    PROBLEMS[entry] = str(error)
    return found


def find_engine(name):
    """Read just the requested engine, respecting discovery order."""
    if not isinstance(name, str) or not name or name in ('.', '..'):
        raise FoundryError('invalid engine name %r' % (name,))
    if '/' in name or '\\' in name or '\0' in name:
        raise FoundryError('invalid engine name %r' % name)
    for root in ENGINE_FOLDERS:
        folder = os.path.join(root, name)
        if os.path.isfile(os.path.join(folder, ENGINE_FILE)):
            return load_spec(folder)
    engines = find_engines()
    raise FoundryError('no engine named %r (found: %s). Engines live in: %s'
                       % (name, ', '.join(sorted(engines)) or 'none',
                          ', '.join(ENGINE_FOLDERS)))


def load_spec(folder):
    """Read one engine folder's engine.json into an EngineSpec."""
    path = os.path.join(folder, ENGINE_FILE)
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError) as error:
        raise FoundryError('cannot read %s: %s' % (path, error))
    if not isinstance(data, dict):
        raise FoundryError('%s: engine.json must contain an object' % path)
    name = os.path.basename(os.path.normpath(folder))
    if data.get('name', name) != name:
        raise FoundryError('%s: name %r must match its folder %r' % (path, data['name'], name))
    kind = data.get('kind', 'bindgen')
    if kind not in KINDS:
        raise FoundryError('%s: kind %r must be one of %s' % (path, kind, ', '.join(KINDS)))

    def local_path(value, key):
        if not isinstance(value, str) or not value or '\0' in value:
            raise FoundryError('%s: invalid %s filename %r' % (path, key, value))
        if os.path.isabs(value):
            raise FoundryError('%s: %s must be relative' % (path, key))
        full = os.path.join(folder, value)
        root = os.path.realpath(folder)
        resolved = os.path.realpath(full)
        if not resolved.startswith(root + os.sep):
            raise FoundryError('%s: %s must stay inside its engine folder' % (path, key))
        return full

    def file_named(key, default=None):
        value = data.get(key, default)
        if not value:
            raise FoundryError('%s: missing %r' % (path, key))
        full = local_path(value, key)
        if not os.path.isfile(full):
            raise FoundryError('%s: %s file %r not found in the engine folder' % (path, key, value))
        return full

    assets = data.get('assets', [])
    if not isinstance(assets, list):
        raise FoundryError('%s: assets must be a list of file names' % path)
    asset_paths = []
    for asset in assets:
        full = local_path(asset, 'asset')
        if os.path.isdir(full):
            # A folder brings every file under it (hidden files left out).
            asset_paths += files_under(full)
        elif os.path.isfile(full):
            asset_paths.append(full)
        else:
            raise FoundryError('%s: asset %r not found in the engine folder' % (path, asset))

    common = dict(
        name=name,
        title=str(data.get('title', name)),
        kind=kind,
        folder=folder,
        version=str(data.get('version', '')),
        source=str(data.get('source', '')),
        asset_paths=tuple(asset_paths),
        what=str(data.get('what', '')),
        host=str(data.get('host', '')),
        threads=data.get('threads') is True,
        emoji=str(data.get('emoji', '')),
        width=int(data.get('width') or 0),
    )

    if kind == 'app':
        return EngineSpec(wasm_path=None, door_path=None, glue_path=None,
                          page_path=file_named('page', 'index.html'), **common)

    if kind == 'web':
        return EngineSpec(wasm_path=None, door_path=None, glue_path=None,
                          script_path=file_named('script'), **common)

    if kind == 'wasi' and 'door' not in data:
        default_door = os.path.join(folder, 'door.js')
        door_path = default_door if os.path.isfile(default_door) else None
    else:
        door_path = file_named('door', 'door.js')

    return EngineSpec(
        wasm_path=file_named('wasm'),
        door_path=door_path,
        glue_path=file_named('glue') if kind in ('bindgen', 'module') else None,
        **common
    )


def check_wasm(spec):
    """Raise unless the engine's module starts like one. Reads four bytes."""
    if not spec.wasm_path:
        raise FoundryError('%s is a %s engine: it has no wasm module' % (spec.name, spec.kind))
    with open(spec.wasm_path, 'rb') as f:
        if f.read(4) != WASM_MAGIC:
            raise FoundryError('%s is not a wasm module (a failed download is often an HTML page)'
                               % spec.wasm_path)


def read_wasm(spec):
    check_wasm(spec)
    with open(spec.wasm_path, 'rb') as f:
        return f.read()


def read_text(path):
    with open(path, encoding='utf-8') as f:
        return f.read()


def read_assets(spec):
    """{file name relative to the engine folder: bytes} for engine.json's assets."""
    assets = {}
    for path in spec.asset_paths:
        with open(path, 'rb') as f:
            assets[os.path.relpath(path, spec.folder)] = f.read()
    return assets