"""Run a wasm engine in a JavaScriptCore context inside Pythonista.

Role: run · Part of: wasmkit/hosts

JscHost(spec, options) starts the engine at once and keeps it warm;
call(op, args) -> reply dict (contracts.py). Synchronous, from any thread,
with no page or view. The wasm lives in Pythonista's own memory here, so a
big engine belongs on the wk host. Files are mapped from disk and handed over
as base64 through a property, one at a time, and dropped once decoded.

A door may answer with a Promise. There are no timers or network here, so
that suits code that is only written as async.

No JIT inside the app, so wasm runs interpreted: as fast as WebKit on small
inputs, about 6x slower on big ones (Ruff, 1,479 lines: format 66 ms here,
11 ms in WebKit; measured 2026-12-01).
"""
import itertools
import json
import os
import threading
import time

from . import engine_folders, scripts
from .contracts import WasmkitError

ANSWER_TIMEOUT = 20     # seconds to wait for a door that answers with a Promise
MAPPED_IF_SAFE = 1      # NSDataReadingMappedIfSafe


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
        engine_folders.check_wasm(spec)
        glue = engine_folders.read_text(spec.glue_path) if spec.glue_path else None
        door = engine_folders.read_text(spec.door_path) if spec.door_path else None
        self._ids = itertools.count(1)
        for step, script in scripts.jsc_scripts(spec.kind, glue, door, None, options):
            step_started = time.perf_counter()
            try:
                self._evaluate(script)
                if step == 'files':
                    self._hand_over_files()
            except WasmkitError as error:
                raise WasmkitError('%s engine failed to start at %s: %s' % (spec.name, step, error))
            self.timings[step.replace(' ', '_') + '_ms'] = ms_since(step_started)
        self._wait_until_open()
        self.timings['ready_ms'] = ms_since(started)

    def _hand_over_files(self):
        self._hand_over(self.spec.wasm_path, scripts.TAKE_WASM_JS)
        for path in self.spec.asset_paths:
            name = os.path.relpath(path, self.spec.folder)
            self._hand_over(path, scripts.take_asset_js(name))

    def _hand_over(self, path, take):
        from objc_util import ObjCClass
        data = ObjCClass('NSData').dataWithContentsOfFile_options_error_(path, MAPPED_IF_SAFE, None)
        if data is None:
            raise WasmkitError('cannot read %s' % path)
        context = self._context
        if context is None:
            raise WasmkitError('%s engine closed while it was starting' % self.spec.name)
        context.setObject_forKeyedSubscript_(
            data.base64EncodedStringWithOptions_(0), 'wasmkitIncoming')
        self._evaluate(take)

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

    def call(self, op, args, timeout=None):
        with self._lock:
            if self._context is None:
                raise WasmkitError('%s engine is closed; wasmkit.load it again' % self.spec.name)
            call_id = next(self._ids)
            reply = self._evaluate('wasmkitAsk(%d, %s, %s)' % (
                call_id, json.dumps(op), json.dumps(json.dumps(args))))
            return json.loads(reply or self._answer(call_id, op, timeout or ANSWER_TIMEOUT))

    def _answer(self, call_id, op, timeout):
        """Wait for a door that answers with a Promise. Each evaluation lets
        JavaScriptCore run the promise callbacks waiting on it."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            reply = self._evaluate('wasmkitAnswer(%d, false)' % call_id)
            if reply:
                return reply
            time.sleep(0.005)
        self._evaluate('wasmkitAnswer(%d, true)' % call_id)
        raise WasmkitError('%s %s gave no answer in %s s on the jsc host, which has no timers '
                           'or network; try host="wk"' % (self.spec.name, op, timeout))

    def close(self):
        with self._lock:
            self._context = None

    def is_open(self):
        return self._context is not None
