"""Run a wasm engine in a WKWebView that is never shown.

Role: run · Part of: wasmkit/hosts

WkHost(spec, options) builds one page holding the engine, loads it in a
WKWebView that is never added to a window, and waits until the page says it
is ready. call(op, args) -> reply dict (contracts.py). WebKit runs the page
in its own process with a JIT: Ruff formats 1,479 lines in ~11 ms
(2026-12-01). Off-window pages are not throttled.

Loading (LOAD_MODE, 2026-12-05):
- 'scheme' (default): a WKURLSchemeHandler answers wasmkit://<engine>/<file>
  from the engine's own folder, and the page fetches the wasm (streamed into
  compileStreaming), the glue and the assets by URL. Nothing is inlined, so
  engine size stops mattering: ty ready in 187 ms instead of 429 ms
  (labs/scheme_probe.py). Files are mapped from disk, never read into Python.
- 'inline': the wasm and assets base64 inside the page, the old way.

Threads: an engine with "threads": true gets its page from wasmkit:// too,
with the headers that make WebKit allow shared memory. Its workers must be
files in the engine folder: a blob worker loses the isolation.

Waiting for WebKit means waiting on the UI thread, so WkHost refuses to start
or call on the UI thread: use it from a background thread (a hand run,
ui.in_background), or use the jsc host.

Talking to the page (design choices, 2026-12-01, both after crashes):
- Python sends with evaluateJavaScript and no completion, as editorkit's
  code tile does. A Python ObjCBlock as the completion crashed Pythonista.
- The page answers by posting {id, ok, value} to a WKScriptMessageHandler, a
  small ObjC class made once per app run with create_objc_class. The class
  reaches Python through builtins, so reloading this module swaps the
  handler. The scheme handler and the navigation delegate work the same way.

iOS may kill a hidden page's web process (memory, or Pythonista in the
background). The navigation delegate hears webViewWebContentProcessDidTerminate
and marks the host dead, so the next call fails at once with a clear message
and wasmkit.load opens the engine again, instead of a call waiting out its
timeout on a page that is gone.
"""
import base64
import builtins
import ctypes
import json
import os
import threading
import time
from urllib.parse import unquote

from . import engine_folders, scripts
from .contracts import WasmkitError

# ---- Settings (editable) -------------------------------------------------------
READY_TIMEOUT = 40          # seconds to wait for the page to start the engine
CALL_TIMEOUT = 20           # seconds to wait for one answer from the page
LOAD_MODE = 'scheme'        # 'scheme': files by URL from disk · 'inline': base64 in the page
CHUNK_BYTES = 4 * 1024 * 1024   # bytes handed to WebKit at a time when serving a file

# ---- Rules (do not tune) -------------------------------------------------------
REPLY_HANDLER_CLASS = 'WasmkitReplyHandler'       # ObjC class names, made once per app run
SCHEME_HANDLER_CLASS = 'WasmkitSchemeHandler'
DELEGATE_CLASS = 'WasmkitNavigationDelegate'
REPLY_CHANNEL = 'wasmkit'                         # window.webkit.messageHandlers.<this>
SCHEME = 'wasmkit'                                # wasmkit://<engine>/<file>
REPLY_SLOT = '_wasmkit_reply'                     # builtins attributes the classes call
SCHEME_SLOT = '_wasmkit_scheme'
DELEGATE_SLOT = '_wasmkit_page_died'
SCHEME_ROOTS_SLOT = '_wasmkit_scheme_roots'       # builtins: {engine name: folder}
THREAD_PAGES_SLOT = '_foundry_thread_pages'       # builtins: {engine name: its page's HTML, or
                                                  # '' for an app, whose page is a file}
THREAD_PAGE = 'foundry-page.html'                 # where that page is served
MAPPED_IF_SAFE = 1                                # NSDataReadingMappedIfSafe
ISOLATION_HEADERS = {'Cross-Origin-Opener-Policy': 'same-origin',
                     'Cross-Origin-Embedder-Policy': 'require-corp',
                     'Cross-Origin-Resource-Policy': 'same-origin'}
LIVE_PAGES_SLOT = '_wasmkit_live_pages'           # builtins: {web view pointer: WkHost}
MIME_TYPES = {'.wasm': 'application/wasm', '.js': 'text/javascript',
              '.mjs': 'text/javascript', '.json': 'application/json',
              '.html': 'text/html; charset=utf-8', '.htm': 'text/html; charset=utf-8',
              '.css': 'text/css; charset=utf-8', '.svg': 'image/svg+xml',
              '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
              '.gif': 'image/gif', '.webp': 'image/webp', '.ico': 'image/x-icon',
              '.mp3': 'audio/mpeg', '.wav': 'audio/wav', '.ogg': 'audio/ogg',
              '.mp4': 'video/mp4', '.webmanifest': 'application/manifest+json',
              '.woff': 'font/woff', '.txt': 'text/plain', '.ttf': 'font/ttf',
              '.otf': 'font/otf', '.woff2': 'font/woff2'}

_pending = {}                 # call id -> {'done': Event, 'reply': dict}
_pending_lock = threading.Lock()
_last_call_id = [0]


def ms_since(start):
    return round((time.perf_counter() - start) * 1000, 1)


def on_ui_thread():
    """True on iOS's UI thread. (threading.main_thread() is not it in Pythonista.)"""
    from objc_util import ObjCClass
    return bool(ObjCClass('NSThread').isMainThread())


def shared(slot):
    """A dict kept in builtins, so it outlives reloads of this module."""
    if not hasattr(builtins, slot):
        setattr(builtins, slot, {})
    return getattr(builtins, slot)


def pointer(objc_object):
    """The integer address of an ObjC object (the key WebKit callbacks give back)."""
    value = objc_object.ptr
    return value.value if hasattr(value, 'value') else int(value)


# ---- Reply channel -------------------------------------------------------------
def receive_reply(body):
    """Runs on the UI thread when the page posts a reply."""
    message = json.loads(body)
    with _pending_lock:
        waiter = _pending.pop(message.get('id'), None)
    if waiter is not None:
        waiter['reply'] = message
        waiter['done'].set()


def reply_handler_class():
    """The ObjC class WebKit posts page messages to (made once per app run)."""
    from objc_util import ObjCClass, ObjCInstance, create_objc_class
    setattr(builtins, REPLY_SLOT, receive_reply)
    try:
        return ObjCClass(REPLY_HANDLER_CLASS)
    except Exception:
        pass

    def userContentController_didReceiveScriptMessage_(_self, _cmd, _controller, message):
        import builtins
        handler = getattr(builtins, REPLY_SLOT, None)
        if handler is not None:
            handler(str(ObjCInstance(message).body()))
    userContentController_didReceiveScriptMessage_.restype = None
    userContentController_didReceiveScriptMessage_.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    return create_objc_class(REPLY_HANDLER_CLASS,
                             methods=[userContentController_didReceiveScriptMessage_],
                             protocols=['WKScriptMessageHandler'])


def evaluate(web, script, timeout=None, wait=False):
    """Run script in the page and wait for its value, always a string.
    timeout None means CALL_TIMEOUT as it is now (callers may raise it). With
    wait, a script that gives a Promise is answered when it settles."""
    if on_ui_thread():
        raise WasmkitError('WebKit replies require a background thread')
    timeout = CALL_TIMEOUT if timeout is None else timeout
    from objc_util import ns, on_main_thread
    with _pending_lock:
        _last_call_id[0] += 1
        call_id = _last_call_id[0]
        waiter = {'done': threading.Event()}
    wrapped = scripts.send_js(script, call_id, REPLY_CHANNEL, wait)

    @on_main_thread
    def send():
        web.evaluateJavaScript_completionHandler_(ns(wrapped), None)

    with _pending_lock:
        _pending[call_id] = waiter
    try:
        send()
        if not waiter['done'].wait(timeout):
            raise WasmkitError('no answer from the engine page in %s s' % timeout)
    finally:
        with _pending_lock:
            _pending.pop(call_id, None)
    reply = waiter['reply']
    if not reply.get('ok'):
        raise WasmkitError('page script failed: %s' % reply.get('value'))
    return reply.get('value')


# ---- Scheme handler: engine files by URL ---------------------------------------
def scheme_file(url_text):
    """wasmkit://<engine>/<file> -> that file's absolute path, or None.
    Only files inside a live engine's own folder are ever served."""
    rest = url_text.split('://', 1)[-1].split('?', 1)[0].split('#', 1)[0]
    engine, _, relative = rest.partition('/')
    folder = shared(SCHEME_ROOTS_SLOT).get(engine)
    if not folder or not relative:
        return None
    folder = os.path.normpath(folder)
    path = os.path.normpath(os.path.join(folder, unquote(relative)))
    if not path.startswith(folder + os.sep) or not os.path.isfile(path):
        return None
    return path


def scheme_answer(url_text):
    """(status, NSData, MIME type, extra headers) for one page request."""
    from objc_util import ObjCClass, ns
    engine, _, name = url_text.split('://', 1)[-1].split('?', 1)[0].partition('/')
    page = shared(THREAD_PAGES_SLOT).get(engine)
    extra = {} if page is None else ISOLATION_HEADERS
    try:
        if page and name == THREAD_PAGE:
            return 200, ns(page.encode('utf-8')), 'text/html; charset=utf-8', extra
        path = scheme_file(url_text)
        if path is None:
            return 404, ns(b'not found'), 'text/plain', extra
        data = ObjCClass('NSData').dataWithContentsOfFile_options_error_(
            path, MAPPED_IF_SAFE, None)
        if data is None:
            return 500, ns(b'cannot read the file'), 'text/plain', extra
        mime = MIME_TYPES.get(os.path.splitext(path)[1].lower(), 'application/octet-stream')
        return 200, data, mime, extra
    except Exception as error:
        return 500, ns(str(error).encode('utf-8')), 'text/plain', extra


def serve(task):
    """Answer one page request (runs on the UI thread): a response, the data in
    chunks, then finish. A failed read answers 500, never hangs. The file is
    mapped, so a chunk is only in memory while WebKit takes it."""
    from objc_util import NSRange, ObjCClass, ns
    url = task.request().URL()
    status, data, mime, extra = scheme_answer(str(url.absoluteString()))
    size = int(data.length())
    headers = {'Content-Type': mime, 'Content-Length': str(size),
               'Access-Control-Allow-Origin': '*'}
    headers.update(extra)
    response = ObjCClass('NSHTTPURLResponse').alloc().initWithURL_statusCode_HTTPVersion_headerFields_(
        url, status, ns('HTTP/1.1'), ns(headers))
    task.didReceiveResponse_(response)
    for start in range(0, size, CHUNK_BYTES):
        part = NSRange(start, min(CHUNK_BYTES, size - start))
        task.didReceiveData_(data.subdataWithRange_(part))
    task.didFinish()


def scheme_handler_class():
    """The ObjC class WebKit asks for wasmkit:// requests (made once per app run)."""
    from objc_util import ObjCClass, ObjCInstance, create_objc_class
    setattr(builtins, SCHEME_SLOT, serve)
    try:
        return ObjCClass(SCHEME_HANDLER_CLASS)
    except Exception:
        pass

    def webView_startURLSchemeTask_(_self, _cmd, _web, task):
        import builtins
        handler = getattr(builtins, SCHEME_SLOT, None)
        if handler is not None:
            handler(ObjCInstance(task))

    def webView_stopURLSchemeTask_(_self, _cmd, _web, _task):
        pass    # every request is answered in full inside start: nothing left to stop

    for method in (webView_startURLSchemeTask_, webView_stopURLSchemeTask_):
        method.restype = None
        method.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    return create_objc_class(SCHEME_HANDLER_CLASS,
                             methods=[webView_startURLSchemeTask_, webView_stopURLSchemeTask_],
                             protocols=['WKURLSchemeHandler'])


# ---- Navigation delegate: noticing a dead page ---------------------------------
def page_died(web_pointer):
    """Runs on the UI thread when iOS kills a page's web process."""
    host = shared(LIVE_PAGES_SLOT).pop(web_pointer, None)
    if host is not None:
        host.mark_dead()


def navigation_delegate_class():
    """The ObjC class that hears a page's web process die (made once per app run)."""
    from objc_util import ObjCClass, create_objc_class
    setattr(builtins, DELEGATE_SLOT, page_died)
    try:
        return ObjCClass(DELEGATE_CLASS)
    except Exception:
        pass

    def webViewWebContentProcessDidTerminate_(_self, _cmd, web):
        import builtins
        handler = getattr(builtins, DELEGATE_SLOT, None)
        if handler is not None:
            handler(web)
    webViewWebContentProcessDidTerminate_.restype = None
    webViewWebContentProcessDidTerminate_.argtypes = [ctypes.c_void_p]
    return create_objc_class(DELEGATE_CLASS,
                             methods=[webViewWebContentProcessDidTerminate_],
                             protocols=['WKNavigationDelegate'])


# ---- Host ----------------------------------------------------------------------
class WkHost:
    name = 'wk'

    def __init__(self, spec, options=None):
        if on_ui_thread():
            raise WasmkitError('the wk host waits for WebKit, so it cannot start on the UI '
                               'thread: call it from a background thread, or use host="jsc"')
        from objc_util import ObjCClass, CGRect, CGPoint, CGSize, on_main_thread
        self.spec = spec
        self.timings = {'mode': LOAD_MODE}
        self._web = None
        self._died = False
        self._delegate = None     # WebKit holds its navigation delegate weakly: keep it here
        started = time.perf_counter()
        if spec.threads and LOAD_MODE != 'scheme':
            raise WasmkitError('%s uses threads, so it needs host_wk.LOAD_MODE = "scheme"'
                               % spec.name)
        if LOAD_MODE == 'scheme':
            page, base_url = self._scheme_page(options)
            if spec.threads:
                shared(THREAD_PAGES_SLOT)[spec.name] = page
            else:
                shared(THREAD_PAGES_SLOT).pop(spec.name, None)
        else:
            page, base_url = self._inline_page(options), None
        self.timings['page_ms'] = ms_since(started)
        holder = {}

        @on_main_thread
        def create():
            config = ObjCClass('WKWebViewConfiguration').new()
            reply = reply_handler_class().new()
            config.userContentController().addScriptMessageHandler_name_(reply, REPLY_CHANNEL)
            if base_url:
                config.setURLSchemeHandler_forURLScheme_(scheme_handler_class().new(), SCHEME)
            frame = CGRect(CGPoint(0, 0), CGSize(1, 1))
            web = ObjCClass('WKWebView').alloc().initWithFrame_configuration_(frame, config)
            delegate = navigation_delegate_class().new()
            web.setNavigationDelegate_(delegate)
            NSURL = ObjCClass('NSURL')
            if spec.threads:
                web.loadRequest_(ObjCClass('NSURLRequest').requestWithURL_(
                    NSURL.URLWithString_(base_url + THREAD_PAGE)))
            else:
                web.loadHTMLString_baseURL_(
                    page, NSURL.URLWithString_(base_url) if base_url else None)
            holder['web'], holder['delegate'] = web, delegate

        create()
        self._web, self._delegate = holder['web'], holder['delegate']
        shared(LIVE_PAGES_SLOT)[pointer(self._web)] = self
        try:
            self._wait_until_ready()
        except Exception:
            self.close()
            raise
        self.timings['ready_ms'] = ms_since(started)

    def _inline_page(self, options):
        """The old page: wasm and assets base64 inside it."""
        spec = self.spec
        if spec.kind == 'module':
            raise WasmkitError('%s is a module engine: it loads its own files by URL, so it '
                               'needs host_wk.LOAD_MODE = "scheme"' % spec.name)
        wasm = engine_folders.read_wasm(spec)
        glue = engine_folders.read_text(spec.glue_path) if spec.glue_path else None
        door = engine_folders.read_text(spec.door_path) if spec.door_path else None
        assets = {name: base64.b64encode(data).decode('ascii')
                  for name, data in engine_folders.read_assets(spec).items()}
        return scripts.wk_page(spec.kind, glue, door, base64.b64encode(wasm).decode('ascii'),
                               options, assets)

    def _scheme_page(self, options):
        """(page, base URL): the page fetches the engine's files by URL."""
        spec = self.spec
        engine_folders.check_wasm(spec)
        shared(SCHEME_ROOTS_SLOT)[spec.name] = spec.folder
        door = engine_folders.read_text(spec.door_path) if spec.door_path else None

        def relative(path):
            return os.path.relpath(path, spec.folder).replace(os.sep, '/')

        base_url = '%s://%s/' % (SCHEME, spec.name)
        page = scripts.wk_scheme_page(spec.kind, base_url, relative(spec.wasm_path),
                                      relative(spec.glue_path) if spec.glue_path else None,
                                      door, options, [relative(path) for path in spec.asset_paths])
        return page, base_url

    def _wait_until_ready(self):
        state = 'undefined'
        deadline = time.time() + READY_TIMEOUT
        while time.time() < deadline:
            if self._web is None:
                state = 'its WebKit page died while starting'
                break
            # 'ok' once the page script ran; then the door's own open state decides.
            state = evaluate(self._web, 'String(window.wasmkitReady === "ok"'
                                        ' ? globalThis.wasmkitOpenState : window.wasmkitReady)')
            if state not in ('undefined', 'pending'):
                break
            time.sleep(0.05)
        if state != 'ok':
            self.close()
            reason = 'no answer in %s s' % READY_TIMEOUT if state == 'undefined' else state
            raise WasmkitError('%s engine did not start in WebKit: %s' % (self.spec.name, reason))

    def mark_dead(self):
        """iOS killed this page's web process: drop it, so load() opens a new one."""
        self._died = True
        self._web = None

    def call(self, op, args, timeout=None):
        if self._web is None:
            if self._died:
                raise WasmkitError('%s engine page died (iOS reclaimed WebKit), so no answer '
                                   'will come; wasmkit.load opens it again' % self.spec.name)
            raise WasmkitError('%s engine is closed; wasmkit.load it again' % self.spec.name)
        if on_ui_thread():
            raise WasmkitError('the wk host cannot be called on the UI thread; '
                               'call it from a background thread, or use host="jsc"')
        script = 'wasmkitCall(%s, %s)' % (json.dumps(op), json.dumps(json.dumps(args)))
        return json.loads(evaluate(self._web, script, timeout, wait=True))

    def close(self):
        from objc_util import on_main_thread
        web, self._web = self._web, None
        if web is None:
            return
        shared(LIVE_PAGES_SLOT).pop(pointer(web), None)

        @on_main_thread
        def remove():
            web.stopLoading()
            web.setNavigationDelegate_(None)
            web.configuration().userContentController().removeScriptMessageHandlerForName_(REPLY_CHANNEL)
            web.removeFromSuperview()

        remove()

    def is_open(self):
        return self._web is not None