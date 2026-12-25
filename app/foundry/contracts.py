"""The shapes Foundry passes around: engine folders, doors, replies, errors.

Role: contracts · Part of: foundry · Pure

An engine is a folder in foundry/engines holding engine.json, the
engine's files and engine.py (its friendly helpers). engine.json fields:

    name     id for foundry.get(name); must match the folder name
    title    name for people
    what     one line on what it does, for people (Smithy's Foundry page)
    kind     "bindgen": wasm-bindgen glue starts the module (initSync)
             "plain": no glue; the module's exports go straight to the door
             "module": glue is an ES module that loads its own wasm (e.g.
             YoWASP Clang); its exports go to the door. wk host, scheme mode only
             "wasi": a WASI command-line program (foundry.wasi.run)
             "app": a whole built website, opened in an editorkit window
             (foundry.apps). It has a page and no wasm or door of its own
             "web": a script for WebView pages (Three.js, Phaser). Foundry
             never starts it, so it has no wasm or door
    host     the host foundry.call uses: "jsc", "wk" or "auto" (default: wk
             for module engines, auto for the rest)
    wasm     file name of the .wasm module (not for web)
    glue     file name of the glue .js (bindgen and module)
    door     file name of the door script (default door.js)
    script   file name of the page script (web only)
    page     the page an app starts at (app only, default index.html)
    emoji    the app's mark in its window (app only)
    width    the least width the app is laid out for, in points: a narrower
             window shows it scaled down. 0 uses the window's own (app only)
    threads  true gives the engine's page wasm threads (shared memory and
             workers). wk host, scheme mode only
    version  upstream version, for people
    source   where the build comes from, for people
    assets   optional list of extra files in the folder (fonts, data),
             handed to the door as bytes; a folder name brings every file
             under it

The door script defines two functions, which run inside the host:

    wasmkitOpen(options, exports, assets) -> state, or a Promise of it
        once, after the module starts. options is the JSON given to
        foundry.load; exports is the module's exports for "plain" engines;
        assets is {file name: Uint8Array} for engine.json's assets. Hosts
        wait for a Promise to settle before the engine counts as started.
    wasmkitHandle(state, op, args) -> result
        every call. args is an object; result must be JSON-able; throw to fail.
        It may return a Promise (or be an async function): Python waits for it.

(The door functions keep their wasmkit names, so every door still works.)

Every call crosses back to Python as a reply:

    {"ok": true, "result": ...}   or   {"ok": false, "error": "message"}
"""
from dataclasses import dataclass
from typing import Optional

KINDS = ('bindgen', 'plain', 'wasi', 'module', 'web', 'app')
PAGE_KINDS = ('web', 'app')     # pages load these; no host ever starts them


@dataclass(frozen=True)
class EngineSpec:
    name: str                   # id for foundry.get(name), same as the folder name
    title: str                  # name for people
    kind: str                   # one of KINDS (see the module docstring)
    folder: str                 # absolute path of the engine folder
    wasm_path: Optional[str]    # absolute path of the .wasm module, None for web
    door_path: Optional[str]    # absolute path of the door script, None for web or default wasi door
    glue_path: Optional[str]    # absolute path of the glue, None for plain, wasi and web
    version: str                # upstream version, for people
    source: str                 # where the build comes from, for people
    asset_paths: tuple = ()     # absolute paths of engine.json's assets, in its order
    what: str = ''              # one line on what it does, for people
    host: str = ''              # host foundry.call uses; '' means the default for its kind
    script_path: Optional[str] = None   # absolute path of the page script (web only)
    page_path: Optional[str] = None     # absolute path of the first page (app only)
    emoji: str = ''             # its mark in its window (app only)
    width: int = 0              # least layout width in points, 0 for the window's (app only)
    threads: bool = False       # its page is isolated, so wasm threads work (wk only)


class FoundryError(Exception):
    """A Foundry failure. The message names what failed and what to do."""


WasmkitError = FoundryError     # the old name, for code written against wasmkit