"""Foundry: Smithy's engines, and one way to call any of them.

Role: run · Part of: foundry · Entry

Every engine is a folder in foundry/engines/<name>/: engine.json
(what it is), its files, and engine.py (its friendly helpers).

    import foundry
    foundry.engines()                       # names of every engine
    foundry.info('typst')                   # its EngineSpec: title, kind, what, version
    foundry.available('clang')              # True when its folder reads (never starts it)
    foundry.get('typst').compile(source)    # the engine's helpers (its engine.py)
    foundry.call('ruff', 'format', code=s)  # any op, straight to the engine's door
    from foundry import ruff                # helpers by name work too
    foundry.unload()                        # close warm engines
    foundry.warm()                          # what is open now, least recently used first
    foundry.trim(keep=2)                    # close all but the 2 used last

JavaScript itself (run, check, outline) is foundry.js: from foundry import js.

Kinds: bindgen, plain, wasi and module are wasm engines, run on a host; web
engines are scripts for WebView pages (foundry.get('three').script_url()).
Apps are whole websites in a window (foundry.get('paint').open()); foundry.apps
adds them.

Hosts for wasm engines:
    'jsc'  JavaScriptCore inside Pythonista: synchronous, any thread, no page.
    'wk'   a hidden WKWebView: WebKit's JIT, fastest. It waits for answers,
           so use it from a background thread, never the UI thread.
    'auto' wk off the UI thread (Forge RUN, hand runs, jobs), jsc on it.

Every failure raises FoundryError (WasmkitError is the same class).
Foundry grew out of wasmkit (2026-12-06).
"""
import builtins
import importlib.util
import json
import os
import sys
import threading

from . import engine_folders
from .contracts import PAGE_KINDS, EngineSpec, FoundryError, WasmkitError

__all__ = ['Engine', 'EngineSpec', 'FoundryError', 'WasmkitError', 'HOSTS', 'engines', 'info',
           'available', 'get', 'call', 'load', 'unload', 'warm', 'trim']

HOSTS = ('jsc', 'wk')
HELPER_FILE = 'engine.py'       # an engine's friendly helpers, beside its engine.json
DEFAULT_HOST = 'auto'
MODULE_HOST = 'wk'              # module engines (clang, Pyodide) only run there
PACKAGE_PARTS = ('accelerate', 'app_page', 'app_shelf', 'apps', 'contracts', 'engine_folders', 'gpu',
                 'host_jsc', 'host_wk', 'js', 'scripts',
                 'wasi', 'wasi_shim', 'web')   # never engine names: they are Foundry's own

_warm = {}                    # (name, host, options JSON) -> Engine
_warm_lock = threading.Lock()



# ---- Live engines across reloads ---------------------------------------------
# Forge's RUN re-imports workspace modules, so every RUN gets a fresh copy of
# Foundry while engines opened by earlier copies stay alive: a wk host is a
# hidden WKWebView holding a 30-40 MB page. Every open host is listed in
# builtins (which outlives module reloads), and importing Foundry closes the
# hosts an earlier copy left open. load() reopens an engine that was closed
# underneath it, so a long-lived tool recovers.
LIVE_HOSTS_SLOT = '_foundry_live_hosts'


def _live_hosts():
    if not hasattr(builtins, LIVE_HOSTS_SLOT):
        setattr(builtins, LIVE_HOSTS_SLOT, [])
    return getattr(builtins, LIVE_HOSTS_SLOT)


def _close_leftover_hosts():
    leftovers = list(_live_hosts())
    del _live_hosts()[:]
    for host in leftovers:
        try:
            host.close()
        except Exception as error:
            print('foundry: could not close a leftover %s engine: %r' % (getattr(host, 'name', '?'), error))


_close_leftover_hosts()


class Engine:
    """A started engine, kept warm by foundry.load."""

    def __init__(self, spec, host):
        self.spec = spec      # EngineSpec: the engine's folder and files
        self.host = host      # JscHost or WkHost running it
        self.timeout = None   # seconds one call may take; None is the host's own

    @property
    def timings(self):
        """Start-up timings in ms, by step."""
        return dict(self.host.timings)

    def call(self, op, **args):
        """Run one op; returns its result or raises FoundryError."""
        reply = self.host.call(op, args, self.timeout)
        if not reply.get('ok'):
            raise FoundryError('%s %s failed: %s' % (self.spec.name, op, reply.get('error')))
        return reply.get('result')

    def close(self):
        self.host.close()


class _Plain:
    """The front end for an engine with no engine.py: call() only."""

    def __init__(self, spec):
        self.spec = spec

    def call(self, op, **args):
        return call(self.spec.name, op, **args)


class _EngineFinder:
    """Finds foundry.<engine> as that engine's engine.py, so import foundry.ty,
    from foundry import ty and importlib.reload(ty) all work."""

    tag = 'foundry-engine-finder'

    def find_spec(self, fullname, path=None, target=None):
        if not fullname.startswith('foundry.'):
            return None
        name = fullname[len('foundry.'):]
        if '.' in name or name in PACKAGE_PARTS:
            return None
        spec = engine_folders.find_engines().get(name)
        if spec is None:
            return None
        helper = os.path.join(spec.folder, HELPER_FILE)
        if not os.path.isfile(helper):
            return None
        return importlib.util.spec_from_file_location(fullname, helper)


def _install_finder():
    """One finder, even after Forge re-imports Foundry."""
    sys.meta_path[:] = [finder for finder in sys.meta_path
                        if getattr(finder, 'tag', None) != _EngineFinder.tag]
    sys.meta_path.append(_EngineFinder())


_install_finder()


# ---- The registry ----------------------------------------------------------------

def engines():
    """Names of the engines on disk."""
    return sorted(engine_folders.find_engines())


def info(name):
    """The named engine's EngineSpec (title, kind, what, version, folder)."""
    return engine_folders.find_engine(name)


def available(name):
    """True when the engine's folder reads cleanly. Never starts it."""
    try:
        engine_folders.find_engine(name)
        return True
    except FoundryError:
        return False


def get(name):
    """The engine's helpers: its engine.py as the module foundry.<name>, or
    a plain front end with call() when it has none."""
    if name in PACKAGE_PARTS:
        raise FoundryError('%r is part of Foundry itself, not an engine' % name)
    spec = info(name)
    if not os.path.isfile(os.path.join(spec.folder, HELPER_FILE)):
        if spec.kind == 'app':
            from .apps import App
            return App(spec)
        return _Plain(spec)
    full = 'foundry.' + name
    module = sys.modules.get(full) or importlib.import_module(full)
    globals().pop(name, None)   # lookups keep going through get(), which survives module clearing
    return module


def call(name, op, host=None, **args):
    """Run one op on a wasm engine, on its engine.json host unless host is
    given. Web engines have no ops: use get(name) for their script."""
    spec = info(name)
    if spec.kind in PAGE_KINDS:
        raise FoundryError('%s (kind %s) has no ops: use foundry.get(%r)'
                           % (name, spec.kind, name))
    host = host or spec.host or (MODULE_HOST if spec.kind == 'module' else DEFAULT_HOST)
    return load(name, host=host).call(op, **args)


def __getattr__(name):
    """from foundry import ruff: an engine's helpers by name."""
    if name.startswith('_') or name in PACKAGE_PARTS:
        raise AttributeError(name)
    spec = engine_folders.find_engines().get(name)
    if spec is None or not os.path.isfile(os.path.join(spec.folder, HELPER_FILE)):
        raise AttributeError('foundry has no engine helpers named %r' % name)
    return get(name)


# ---- Hosts -------------------------------------------------------------------------

def load(name, host='jsc', options=None):
    """The named engine on that host, started on first use and kept warm.

    options is JSON-able and handed to the engine's door (wasmkitOpen);
    each distinct options value gets its own warm engine.
    """
    if host == 'auto':
        from .host_wk import on_ui_thread
        host = 'jsc' if on_ui_thread() else 'wk'
    if host not in HOSTS:
        raise FoundryError('host must be auto or one of %s, not %r' % (', '.join(HOSTS), host))
    key = (name, host, json.dumps(options, sort_keys=True))
    with _warm_lock:
        engine = _warm.pop(key, None)   # put back last, so _warm runs oldest use first
        if engine is not None and not engine.host.is_open():
            live = _live_hosts()
            if engine.host in live:
                live.remove(engine.host)
            engine = None   # closed by a newer copy of Foundry, or unloaded: start again
        if engine is None:
            spec = engine_folders.find_engine(name)
            if spec.kind in PAGE_KINDS:
                raise FoundryError('%s (kind %s) is not started by a host: use foundry.get(%r)'
                                   % (name, spec.kind, name))
            if host == 'jsc':
                from .host_jsc import JscHost as Host
            else:
                from .host_wk import WkHost as Host
            engine = Engine(spec, Host(spec, options))
            _live_hosts().append(engine.host)
        _warm[key] = engine
    return engine


def warm():
    """(engine, host) for every open engine, least recently loaded first."""
    with _warm_lock:
        return [(key[0], key[1]) for key, engine in _warm.items() if engine.host.is_open()]


def trim(keep=2):
    """Close all but the keep engines loaded last, to give memory back. Only
    call it between jobs: an engine something is still using would close too."""
    if keep < 0:
        raise FoundryError('keep must be 0 or more, not %r' % keep)
    with _warm_lock:
        keys = list(_warm)[:max(0, len(_warm) - keep)]
    errors = _close_engines(keys)
    if errors:
        raise FoundryError('trim failed: ' + ' | '.join(errors))


def _close_engines(keys):
    """Close these warm engines; the errors met, as text."""
    with _warm_lock:
        closing = [_warm.pop(key) for key in keys if key in _warm]
    errors = []
    for engine in closing:
        try:
            engine.close()
        except Exception as error:
            errors.append(str(error))
        else:
            live = _live_hosts()
            if engine.host in live:
                live.remove(engine.host)
    return errors


def unload(name=None):
    """Close matching engines. A full unload also releases the GPU page."""
    with _warm_lock:
        keys = [key for key in _warm if name is None or key[0] == name]
    errors = _close_engines(keys)
    gpu_module = sys.modules.get(__name__ + '.gpu')
    if name is None and gpu_module is not None:
        try:
            gpu_module.close()
        except Exception as error:
            errors.append(str(error))
    if errors:
        raise FoundryError('unload failed: ' + ' | '.join(errors))