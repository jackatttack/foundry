"""The JavaScript wasmkit runs inside a host, built as text.

Role: clean · Part of: wasmkit · Pure

jsc_scripts(kind, glue, door, wasm_base64, options) -> [(step, script)]
    scripts a bare JavaScriptCore context runs in order.
wk_page(kind, glue, door, wasm_base64, options) -> HTML for a WKWebView.

Both leave the same runtime behind: globalThis.wasmkitCall(op, argsJson)
returns a reply JSON string (shape in contracts.py). The page also sets
window.wasmkitReady to 'ok', or 'error: ...', once it has started.
"""
import json
import re

from .wasi_shim import WASI_DOOR_JS, WASI_SHIM_JS

# A bare JavaScriptCore context has no TextEncoder or TextDecoder, which
# wasm-bindgen glue needs for every string. Small UTF-8 versions of both.
POLYFILL_JS = r'''
if (typeof TextEncoder === 'undefined') {
  globalThis.TextEncoder = function TextEncoder() { this.encoding = 'utf-8'; };
  TextEncoder.prototype.encode = function (text) {
    text = text === undefined ? '' : String(text);
    var out = new Uint8Array(text.length * 3);
    var n = 0;
    for (var i = 0; i < text.length; i++) {
      var c = text.charCodeAt(i);
      if (c >= 0xD800 && c <= 0xDBFF && i + 1 < text.length) {
        var d = text.charCodeAt(i + 1);
        if (d >= 0xDC00 && d <= 0xDFFF) { c = 0x10000 + ((c - 0xD800) << 10) + (d - 0xDC00); i++; }
      }
      if (c < 0x80) { out[n++] = c; }
      else if (c < 0x800) { out[n++] = 0xC0 | (c >> 6); out[n++] = 0x80 | (c & 63); }
      else if (c < 0x10000) { out[n++] = 0xE0 | (c >> 12); out[n++] = 0x80 | ((c >> 6) & 63); out[n++] = 0x80 | (c & 63); }
      else { out[n++] = 0xF0 | (c >> 18); out[n++] = 0x80 | ((c >> 12) & 63); out[n++] = 0x80 | ((c >> 6) & 63); out[n++] = 0x80 | (c & 63); }
    }
    return out.slice(0, n);
  };
}
if (typeof TextDecoder === 'undefined') {
  globalThis.TextDecoder = function TextDecoder() { this.encoding = 'utf-8'; };
  TextDecoder.prototype.decode = function (bytes) {
    if (!bytes) return '';
    var units = [], parts = [];
    for (var i = 0; i < bytes.length; ) {
      var b = bytes[i++], c;
      if (b < 0x80) c = b;
      else if (b < 0xE0) c = ((b & 31) << 6) | (bytes[i++] & 63);
      else if (b < 0xF0) c = ((b & 15) << 12) | ((bytes[i++] & 63) << 6) | (bytes[i++] & 63);
      else c = ((b & 7) << 18) | ((bytes[i++] & 63) << 12) | ((bytes[i++] & 63) << 6) | (bytes[i++] & 63);
      if (c > 0xFFFF) { c -= 0x10000; units.push(0xD800 + (c >> 10), 0xDC00 + (c & 1023)); }
      else units.push(c);
      if (units.length >= 8192) { parts.push(String.fromCharCode.apply(null, units)); units = []; }
    }
    parts.push(String.fromCharCode.apply(null, units));
    return parts.join('');
  };
}
if (typeof queueMicrotask === 'undefined') {
  globalThis.queueMicrotask = function (callback) { Promise.resolve().then(callback); };
}
'''

# JavaScriptCore has no atob: base64 is decoded in JS. Passing bytes through
# the C API with ctypes crashed Pythonista (a design choice, 2026-12-01).
BASE64_JS = r'''
function wasmkitFromBase64(text) {
  var map = new Uint8Array(128);
  var alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
  for (var i = 0; i < 64; i++) map[alphabet.charCodeAt(i)] = i;
  var pad = text.endsWith('==') ? 2 : (text.endsWith('=') ? 1 : 0);
  var out = new Uint8Array(text.length / 4 * 3 - pad);
  var n = 0;
  for (var j = 0; j < text.length; j += 4) {
    var v = (map[text.charCodeAt(j)] << 18) | (map[text.charCodeAt(j + 1)] << 12)
          | (map[text.charCodeAt(j + 2)] << 6) | map[text.charCodeAt(j + 3)];
    out[n++] = v >> 16;
    if (n < out.length) out[n++] = (v >> 8) & 255;
    if (n < out.length) out[n++] = v & 255;
  }
  return out;
}
function wasmkitDecode(text) {
  return (typeof Uint8Array.fromBase64 === 'function') ? Uint8Array.fromBase64(text) : wasmkitFromBase64(text);
}
'''

# The one way into an engine, the same in both hosts.
RUNTIME_JS = r'''
globalThis.wasmkitOpenState = 'not started';
globalThis.wasmkitToBase64 = function (bytes) {
  if (typeof bytes.toBase64 === 'function') return bytes.toBase64();
  var alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
  var out = [], i, v;
  for (i = 0; i + 2 < bytes.length; i += 3) {
    v = (bytes[i] << 16) | (bytes[i + 1] << 8) | bytes[i + 2];
    out.push(alphabet[(v >> 18) & 63] + alphabet[(v >> 12) & 63] + alphabet[(v >> 6) & 63] + alphabet[v & 63]);
  }
  if (bytes.length - i === 1) {
    v = bytes[i] << 16;
    out.push(alphabet[(v >> 18) & 63] + alphabet[(v >> 12) & 63] + '==');
  } else if (bytes.length - i === 2) {
    v = (bytes[i] << 16) | (bytes[i + 1] << 8);
    out.push(alphabet[(v >> 18) & 63] + alphabet[(v >> 12) & 63] + alphabet[(v >> 6) & 63] + '=');
  }
  return out.join('');
};
// The reply JSON, or a Promise of it when the door answers with a Promise.
globalThis.wasmkitCall = function (op, argsJson) {
  function good(result) {
    return JSON.stringify({ok: true, result: result === undefined ? null : result});
  }
  function bad(e) {
    return JSON.stringify({ok: false, error: String((e && e.message) || e)});
  }
  try {
    var result = wasmkitHandle(globalThis.wasmkitState, op, JSON.parse(argsJson));
    if (result && typeof result.then === 'function') return result.then(good).catch(bad);
    return good(result);
  } catch (e) {
    return bad(e);
  }
};
// For a host that cannot be called back (jsc): the reply, or '' while it is
// still coming, when wasmkitAnswer(id) collects it.
globalThis.wasmkitAnswers = {};
globalThis.wasmkitAsk = function (id, op, argsJson) {
  var reply = wasmkitCall(op, argsJson);
  if (typeof reply === 'string') return reply;
  wasmkitAnswers[id] = '';
  reply.then(function (text) { if (id in wasmkitAnswers) wasmkitAnswers[id] = text; });
  return '';
};
globalThis.wasmkitAnswer = function (id, last) {
  var text = wasmkitAnswers[id];
  if (text || last) delete wasmkitAnswers[id];
  return text;
};
'''

WK_PAGE = '''<!doctype html><html><head><meta charset="utf-8"></head><body>
<!-- wasmkit engine page: built by wasmkit/scripts.py and never shown. -->
<script>
window.wasmkitReady = undefined;
function wasmkitBytesFromBase64(text) {
  var raw = atob(text);
  var out = new Uint8Array(raw.length);
  for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
  return out;
}
</script>
<script type="module">
__ENGINE_SCRIPTS__
try {
  var wasmkitBytes = wasmkitBytesFromBase64("__WASM_BASE64__");
  var wasmkitAssets = {};
  __ASSETS__
  __START__
  window.wasmkitReady = 'ok';
} catch (e) {
  window.wasmkitReady = 'error: ' + String((e && e.message) || e);
}
</script></body></html>'''


def glue_as_script(glue):
    """wasm-bindgen's ES-module glue as a plain script, for a context with no modules."""
    text = re.sub(r'(?m)^export\s+(?=(?:async\s+)?(?:function|class|const|let|var)\b)', '', glue)
    text = re.sub(r'(?ms)^export\s*\{.*?\};?[ \t]*$', '', text)
    text = re.sub(r'(?m)^export\s+default\s+[^;\n]*;?[ \t]*$', '', text)
    text = text.replace('import.meta.url', '"about:blank"')
    leftover = re.findall(r'(?m)^\s*(?:export|import)\b.*$', text)
    if leftover:
        raise ValueError('glue still has module lines after conversion: %r' % leftover[:3])
    return text


# Opening the door: a Promise leaves wasmkitOpenState 'pending' until it
# settles (Typst's compiler builds asynchronously); hosts wait for 'ok'.
OPEN_JS = r'''
var wasmkitOpened = wasmkitOpen(__OPTIONS__, wasmkitExports, wasmkitAssets);
if (wasmkitOpened && typeof wasmkitOpened.then === 'function') {
  globalThis.wasmkitOpenState = 'pending';
  wasmkitOpened.then(
    function (state) { globalThis.wasmkitState = state; globalThis.wasmkitOpenState = 'ok'; },
    function (e) { globalThis.wasmkitOpenState = 'error: ' + String((e && e.message) || e); });
} else {
  globalThis.wasmkitState = wasmkitOpened;
  globalThis.wasmkitOpenState = 'ok';
}
wasmkitBytes = null;
wasmkitAssets = null;
'''


def assets_js(decoder, assets, declare):
    """JS filling wasmkitAssets from {file name: base64}, decoded by decoder."""
    lines = ['var wasmkitAssets = {};'] if declare else []
    for name, encoded in sorted((assets or {}).items()):
        lines.append('wasmkitAssets[%s] = %s("%s");' % (json.dumps(name), decoder, encoded))
    return '\n'.join(lines)


def start_js(kind, options):
    """Start the module from wasmkitBytes, then open the door (OPEN_JS)."""
    if kind == 'bindgen':
        boot = 'initSync({module: wasmkitBytes});\nvar wasmkitExports = undefined;'
    elif kind == 'wasi':
        boot = 'var wasmkitExports = new WebAssembly.Module(wasmkitBytes);'
    else:
        boot = ('var wasmkitExports = new WebAssembly.Instance('
                'new WebAssembly.Module(wasmkitBytes), {}).exports;')
    return boot + '\n' + OPEN_JS.replace('__OPTIONS__', json.dumps(options))


# How the jsc host hands over one file: it sets wasmkitIncoming to the file's
# base64, then runs one of these. The text never becomes script source, which
# JavaScriptCore would keep for the life of the engine.
TAKE_WASM_JS = 'wasmkitBytes = wasmkitDecode(wasmkitIncoming); wasmkitIncoming = null;'


def take_asset_js(name):
    return ('wasmkitAssets[%s] = wasmkitDecode(wasmkitIncoming); wasmkitIncoming = null;'
            % json.dumps(name))


def send_js(script, call_id, channel, wait=False):
    """JS that runs script in a page and posts {id, ok, value} to channel. With
    wait, a Promise is answered when it settles, not at once."""
    return ('(function () {'
            ' function post(ok, value) { window.webkit.messageHandlers.%s.postMessage('
            'JSON.stringify({id: %d, ok: ok, value: String(value)})); }'
            ' function fail(e) { post(false, (e && e.message) || e); }'
            ' try { var value = (0, eval)(%s);'
            ' if (%s && value && typeof value.then === "function")'
            ' value.then(function (v) { post(true, v); }, fail);'
            ' else post(true, value); } catch (e) { fail(e); } })();'
            % (channel, call_id, json.dumps(script), 'true' if wait else 'false'))


def jsc_scripts(kind, glue, door, wasm_base64, options, assets=None):
    """Scripts for a bare JavaScriptCore context, in order. assets is
    {file name: base64}. With wasm_base64 None the step 'files' only makes the
    places for them, and the host hands each file over after it."""
    steps = [
        ('polyfills', POLYFILL_JS),
        ('base64', BASE64_JS),
    ]
    if wasm_base64 is None:
        steps.append(('files', 'var wasmkitIncoming = null, wasmkitBytes = null, wasmkitAssets = {};'))
    else:
        steps += [('wasm bytes', 'var wasmkitBytes = wasmkitDecode("' + wasm_base64 + '");'),
                  ('assets', assets_js('wasmkitDecode', assets, declare=True))]
    if kind == 'bindgen':
        steps.append(('glue', glue_as_script(glue)))
    elif kind == 'wasi':
        steps.append(('wasi shim', WASI_SHIM_JS))
    door_js = door if door is not None else WASI_DOOR_JS
    steps += [('door', door_js), ('runtime', RUNTIME_JS), ('start', start_js(kind, options))]
    return steps


def wk_page(kind, glue, door, wasm_base64, options, assets=None):
    """One HTML page holding the engine. assets is {file name: base64}."""
    door_js = door if door is not None else WASI_DOOR_JS
    parts = []
    if kind == 'bindgen':
        parts.append(glue)
    elif kind == 'wasi':
        parts.append(WASI_SHIM_JS)
    parts += [door_js, RUNTIME_JS]
    engine_scripts = '\n'.join(parts).replace('</script', '<\\/script')
    page = WK_PAGE.replace('__START__', start_js(kind, options).replace('</script', '<\\/script'), 1)
    page = page.replace('__ASSETS__', assets_js('wasmkitBytesFromBase64', assets, declare=False), 1)
    page = page.replace('__WASM_BASE64__', wasm_base64, 1)
    return page.replace('__ENGINE_SCRIPTS__', engine_scripts, 1)


# The scheme-mode page: every engine file comes from the engine folder through
# wasmkit://<engine>/ (host_wk's scheme handler), so nothing is inlined. The
# glue is imported by URL and its exports copied to globalThis, so doors see
# the same names (Workspace, initSync, ...) as on the inline page.
WK_SCHEME_PAGE = '''<!doctype html><html><head><meta charset="utf-8"></head><body>
<!-- wasmkit engine page (scheme mode): built by wasmkit/scripts.py and never shown. -->
<script type="module">
window.wasmkitReady = undefined;
if (self.crossOriginIsolated && typeof SharedArrayBuffer === 'undefined') {
  // WebKit hides the name on wasmkit:// pages, but shared memory works there
  // (labs/threads_probe.py), and threaded builds look for the name.
  globalThis.SharedArrayBuffer =
    new WebAssembly.Memory({initial: 1, maximum: 1, shared: true}).buffer.constructor;
}
function wasmkitBytesFromBase64(text) {
  var raw = atob(text || '');
  var out = new Uint8Array(raw.length);
  for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
  return out;
}
globalThis.wasmkitBytesFromBase64 = wasmkitBytesFromBase64;
__ENGINE_SCRIPTS__
const wasmkitBase = __BASE__;
async function wasmkitFetchBytes(name) {
  const response = await fetch(wasmkitBase + encodeURI(name));
  if (!response.ok) throw new Error(name + ': HTTP ' + response.status);
  return new Uint8Array(await response.arrayBuffer());
}
globalThis.wasmkitFetchBytes = wasmkitFetchBytes;
async function wasmkitCompile(name) {
  try {
    return await WebAssembly.compileStreaming(fetch(wasmkitBase + encodeURI(name)));
  } catch (streamError) {
    return await WebAssembly.compile(await wasmkitFetchBytes(name));
  }
}
try {
  // Assets are asked for all at once, while the wasm compiles.
  const wasmkitNames = __ASSETS__;
  const wasmkitFiles = Promise.all(wasmkitNames.map(wasmkitFetchBytes));
  wasmkitFiles.catch(function () {});   // a failure is reported where it is awaited
  __GLUE__
  __COMPILE__
  __BOOT__
  var wasmkitAssets = {};
  (await wasmkitFiles).forEach(function (bytes, at) { wasmkitAssets[wasmkitNames[at]] = bytes; });
  var wasmkitBytes = null;
  __OPEN__
  window.wasmkitReady = 'ok';
} catch (e) {
  window.wasmkitReady = 'error: ' + String((e && e.message) || e);
}
</script></body></html>'''


def wk_scheme_page(kind, base_url, wasm_name, glue_name, door, options, asset_names=()):
    """One HTML page that fetches the engine's files through base_url
    (wasmkit://<engine>/). Names are relative to the engine folder. A 'module'
    engine's entry (glue_name) is an ES module that loads its own wasm, so the
    page compiles nothing itself and hands the module's exports to the door."""
    door_js = door if door is not None else WASI_DOOR_JS
    parts = [WASI_SHIM_JS] if kind == 'wasi' else []
    parts += [door_js, RUNTIME_JS]
    engine_scripts = '\n'.join(parts).replace('</script', '<\\/script')
    glue = ''
    if kind in ('bindgen', 'module'):
        glue = ('const wasmkitGlue = await import(wasmkitBase + encodeURI(%s));\n'
                'for (const key of Object.keys(wasmkitGlue)) {\n'
                '  if (key !== "default") globalThis[key] = wasmkitGlue[key];\n'
                '}' % json.dumps(glue_name))
    compile_js = ('' if kind == 'module' else
                  'const wasmkitModule = await wasmkitCompile(%s);' % json.dumps(wasm_name))
    if kind == 'bindgen':
        boot = 'wasmkitGlue.initSync({module: wasmkitModule});\nvar wasmkitExports = undefined;'
    elif kind == 'module':
        boot = 'var wasmkitExports = wasmkitGlue;'
    elif kind == 'wasi':
        boot = 'var wasmkitExports = wasmkitModule;'
    else:
        boot = 'var wasmkitExports = new WebAssembly.Instance(wasmkitModule, {}).exports;'
    open_js = OPEN_JS.replace('__OPTIONS__', json.dumps(options)).replace('</script', '<\\/script')
    page = WK_SCHEME_PAGE
    for marker, text in (('__BASE__', json.dumps(base_url)), ('__GLUE__', glue),
                         ('__COMPILE__', compile_js), ('__BOOT__', boot),
                         ('__ASSETS__', json.dumps(list(asset_names))), ('__OPEN__', open_js)):
        page = page.replace(marker, text, 1)
    return page.replace('__ENGINE_SCRIPTS__', engine_scripts, 1)
