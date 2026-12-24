"""Run a wasm engine in a JavaScriptCore context inside Pythonista.

Role: run · Part of: wasmkit/hosts

JscHost(spec, options) starts the engine at once and keeps it warm;
call(op, args) -> reply dict (contracts.py). Synchronous, from any thread,
with no page or view. Start costs about 1 s for Ruff's 10 MB module, most
of it decoding base64 in JS.

No JIT inside the app, so wasm runs interpreted: as fast as WebKit on small
inputs, about 6x slower on big ones (Ruff, 1,479 lines: format 66 ms here,
11 ms in WebKit; measured 2026-12-01).
"""
import base64
import json
import threading
import time

from . import engine_folders, scripts
from .contracts import WasmkitError


def ms_since(start):
    return round((time.perf_counter() - start) * 1000, 1)


class JscHost:
    name = 'jsc'

    def __init__(self, spec, options=None):
        from objc_util import ObjCClass
        self.spec = spec
        self.timings = {}
        self._lock = threading.Lock()
        started = time.perf_counter()
        self._context = ObjCClass('JSContext').alloc().init()
        if self._evaluate('typeof WebAssembly') != 'object':
            raise WasmkitError('this JavaScriptCore has no WebAssembly; use host="wk"')
        wasm = engine_folders.read_wasm(spec)
        glue = engine_folders.read_text(spec.glue_path) if spec.glue_path else None
        door = engine_folders.read_text(spec.door_path) if spec.door_path else None
        wasm_base64 = base64.b64encode(wasm).decode('ascii')
        assets = {name: base64.b64encode(data).decode('ascii')
                  for name, data in engine_folders.read_assets(spec).items()}
        for step, script in scripts.jsc_scripts(spec.kind, glue, door, wasm_base64, options, assets):
            step_started = time.perf_counter()
            try:
                self._evaluate(script)
            except WasmkitError as error:
                raise WasmkitError('%s engine failed to start at %s: %s' % (spec.name, step, error))
            self.timings[step.replace(' ', '_') + '_ms'] = ms_since(step_started)
        self._wait_until_open()
        self.timings['ready_ms'] = ms_since(started)

    def _evaluate(self, script):
        value = self._context.evaluateScript_(script)
        exception = self._context.exception()
        if exception:
            self._context.setException_(None)
            raise WasmkitError(str(exception.toString()))
        return '' if value is None else str(value.toString())

    def _wait_until_open(self, timeout=30):
        """Wait for a door that opens with a Promise. Each evaluation lets
        JavaScriptCore run the promise callbacks waiting on it."""
        started = time.perf_counter()
        deadline = time.time() + timeout
        state = self._evaluate('String(globalThis.wasmkitOpenState)')
        while state == 'pending' and time.time() < deadline:
            time.sleep(0.02)
            state = self._evaluate('String(globalThis.wasmkitOpenState)')
        self.timings['open_ms'] = ms_since(started)
        if state != 'ok':
            reason = 'still waiting after %s s' % timeout if state == 'pending' else state
            raise WasmkitError('%s engine did not open: %s' % (self.spec.name, reason))

    def call(self, op, args):
        script = 'wasmkitCall(%s, %s)' % (json.dumps(op), json.dumps(json.dumps(args)))
        with self._lock:
            if self._context is None:
                raise WasmkitError('%s engine is closed; wasmkit.load it again' % self.spec.name)
            return json.loads(self._evaluate(script))

    def close(self):
        with self._lock:
            self._context = None

    def is_open(self):
        return self._context is not None
