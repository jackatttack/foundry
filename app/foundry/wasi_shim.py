"""Pure-JS WASI preview1 shim and default door for wasmkit 'wasi' engines.

Role: clean · Part of: wasmkit · Pure

Compiles the .wasm module once at engine load time, then instantiates a fresh
WASI instance per call so CLI-style tools (Pandoc, XCC, jq, etc.) stay fast
and isolated with an in-memory virtual filesystem rooted at '/'.
"""

WASI_SHIM_JS = r'''
function wasmkitCreateWasi(opts) {
  opts = opts || {};
  var args = opts.args || ['prog'];
  var envObj = opts.env || {};
  var envList = Object.keys(envObj).map(function (k) { return k + '=' + envObj[k]; });
  var enc = new TextEncoder();
  var dec = new TextDecoder();

  var stdinBytes = opts.stdin instanceof Uint8Array ? opts.stdin : enc.encode(opts.stdin || '');
  var stdinPos = 0;
  var stdoutChunks = [];
  var stderrChunks = [];

  // In-memory filesystem: normPath -> Uint8Array (file) or null (directory)
  var fsFiles = Object.create(null);
  var fsDirs = Object.create(null);
  fsDirs['/'] = true;

  function normPath(p) {
    if (!p) return '/';
    var parts = String(p).split('/');
    var stack = [];
    for (var i = 0; i < parts.length; i++) {
      var seg = parts[i];
      if (!seg || seg === '.') continue;
      if (seg === '..') { if (stack.length) stack.pop(); }
      else stack.push(seg);
    }
    return '/' + stack.join('/');
  }

  // The file made longer, with room to spare, so many small writes stay quick.
  function grownTo(bytes, length) {
    if (bytes.byteOffset === 0 && bytes.buffer.byteLength >= length) {
      return new Uint8Array(bytes.buffer, 0, length);
    }
    var roomier = new Uint8Array(new ArrayBuffer(Math.max(length, bytes.length * 2)), 0, length);
    roomier.set(bytes, 0);
    return roomier;
  }

  // [name, is a folder] for everything directly inside a folder, '.' and '..' first.
  function listDir(path) {
    var prefix = path === '/' ? '/' : path + '/';
    var found = [['.', true], ['..', true]];
    [[fsDirs, true], [fsFiles, false]].forEach(function (pair) {
      Object.keys(pair[0]).forEach(function (full) {
        var rest = full.slice(prefix.length);
        if (full.indexOf(prefix) === 0 && rest && rest.indexOf('/') < 0) found.push([rest, pair[1]]);
      });
    });
    return found;
  }

  function ensureParentDirs(p) {
    var parts = normPath(p).split('/').filter(Boolean);
    var cur = '';
    for (var i = 0; i < parts.length - 1; i++) {
      cur += '/' + parts[i];
      fsDirs[cur] = true;
    }
  }

  var initFiles = opts.files || {};
  Object.keys(initFiles).forEach(function (k) {
    var p = normPath(k);
    ensureParentDirs(p);
    var v = initFiles[k];
    fsFiles[p] = v instanceof Uint8Array ? new Uint8Array(v) : enc.encode(String(v));
  });

  // File descriptors: 0=stdin, 1=stdout, 2=stderr, 3=preopen '/'
  var fds = Object.create(null);
  fds[0] = { kind: 'stdin' };
  fds[1] = { kind: 'stdout' };
  fds[2] = { kind: 'stderr' };
  fds[3] = { kind: 'dir', path: '/', preopen: true };
  var nextFd = 4;

  var memory = null;
  function memView() { return new DataView(memory.buffer); }
  function memU8() { return new Uint8Array(memory.buffer); }

  function WasiExit(code) { this.code = code; this.isWasiExit = true; }

  var ESUCCESS = 0, EBADF = 8, EEXIST = 20, EINVAL = 28, EISDIR = 31, ENOENT = 44, ENOSYS = 52, ENOTDIR = 54;
  var FILETYPE_UNKNOWN = 0, FILETYPE_CHARACTER_DEVICE = 2, FILETYPE_DIRECTORY = 3, FILETYPE_REGULAR_FILE = 4;

  function resolvePath(dirfd, rel) {
    var entry = fds[dirfd];
    if (!entry || entry.kind !== 'dir') return null;
    if (rel.startsWith('/')) return normPath(rel);
    return normPath((entry.path === '/' ? '' : entry.path) + '/' + rel);
  }

  function writeFilestat(view, ptr, isDir, size) {
    for (var i = 0; i < 64; i++) view.setUint8(ptr + i, 0);
    view.setUint8(ptr + 16, isDir ? FILETYPE_DIRECTORY : FILETYPE_REGULAR_FILE);
    view.setBigUint64(ptr + 24, BigInt(1), true);
    view.setBigUint64(ptr + 32, BigInt(size), true);
  }

  var imports = {
    args_sizes_get: function (argcPtr, argvBufSizePtr) {
      var view = memView();
      var total = 0;
      for (var i = 0; i < args.length; i++) total += enc.encode(args[i]).length + 1;
      view.setUint32(argcPtr, args.length, true);
      view.setUint32(argvBufSizePtr, total, true);
      return ESUCCESS;
    },
    args_get: function (argvPtr, argvBufPtr) {
      var view = memView();
      var u8 = memU8();
      var bufOff = argvBufPtr;
      for (var i = 0; i < args.length; i++) {
        view.setUint32(argvPtr + i * 4, bufOff, true);
        var b = enc.encode(args[i]);
        u8.set(b, bufOff);
        u8[bufOff + b.length] = 0;
        bufOff += b.length + 1;
      }
      return ESUCCESS;
    },
    environ_sizes_get: function (countPtr, bufSizePtr) {
      var view = memView();
      var total = 0;
      for (var i = 0; i < envList.length; i++) total += enc.encode(envList[i]).length + 1;
      view.setUint32(countPtr, envList.length, true);
      view.setUint32(bufSizePtr, total, true);
      return ESUCCESS;
    },
    environ_get: function (envPtr, envBufPtr) {
      var view = memView();
      var u8 = memU8();
      var bufOff = envBufPtr;
      for (var i = 0; i < envList.length; i++) {
        view.setUint32(envPtr + i * 4, bufOff, true);
        var b = enc.encode(envList[i]);
        u8.set(b, bufOff);
        u8[bufOff + b.length] = 0;
        bufOff += b.length + 1;
      }
      return ESUCCESS;
    },
    clock_res_get: function (id, resPtr) {
      memView().setBigUint64(resPtr, BigInt(1000000), true);
      return ESUCCESS;
    },
    clock_time_get: function (id, precision, timePtr) {
      var ns = BigInt(Math.floor(Date.now())) * BigInt(1000000);
      memView().setBigUint64(timePtr, ns, true);
      return ESUCCESS;
    },
    random_get: function (bufPtr, bufLen) {
      var u8 = memU8();
      if (typeof crypto !== 'undefined' && crypto.getRandomValues) {
        for (var at = 0; at < bufLen; at += 65536) {   // the most one request may ask for
          var part = new Uint8Array(Math.min(65536, bufLen - at));
          u8.set(crypto.getRandomValues(part), bufPtr + at);
        }
        return ESUCCESS;
      }
      for (var i = 0; i < bufLen; i++) u8[bufPtr + i] = (Math.random() * 256) | 0;
      return ESUCCESS;
    },
    fd_prestat_get: function (fd, bufPtr) {
      var entry = fds[fd];
      if (!entry || !entry.preopen) return EBADF;
      var view = memView();
      view.setUint8(bufPtr, 0); // preopentype dir
      view.setUint32(bufPtr + 4, enc.encode(entry.path).length, true);
      return ESUCCESS;
    },
    fd_prestat_dir_name: function (fd, pathPtr, pathLen) {
      var entry = fds[fd];
      if (!entry || !entry.preopen) return EBADF;
      var b = enc.encode(entry.path);
      memU8().set(b.subarray(0, pathLen), pathPtr);
      return ESUCCESS;
    },
    fd_fdstat_get: function (fd, bufPtr) {
      var entry = fds[fd];
      if (!entry) return EBADF;
      var view = memView();
      for (var i = 0; i < 24; i++) view.setUint8(bufPtr + i, 0);
      var ft = entry.kind === 'dir' ? FILETYPE_DIRECTORY
             : entry.kind === 'file' ? FILETYPE_REGULAR_FILE
             : FILETYPE_CHARACTER_DEVICE;
      view.setUint8(bufPtr, ft);
      view.setBigUint64(bufPtr + 8, BigInt('0xffffffff'), true);
      view.setBigUint64(bufPtr + 16, BigInt('0xffffffff'), true);
      return ESUCCESS;
    },
    fd_fdstat_set_flags: function (fd, flags) { return fds[fd] ? ESUCCESS : EBADF; },
    fd_filestat_get: function (fd, bufPtr) {
      var entry = fds[fd];
      if (!entry) return EBADF;
      if (entry.kind === 'dir') { writeFilestat(memView(), bufPtr, true, 0); return ESUCCESS; }
      if (entry.kind === 'file') {
        var data = fsFiles[entry.path] || new Uint8Array(0);
        writeFilestat(memView(), bufPtr, false, data.length);
        return ESUCCESS;
      }
      writeFilestat(memView(), bufPtr, false, 0);
      return ESUCCESS;
    },
    fd_write: function (fd, iovsPtr, iovsLen, nwrittenPtr) {
      var entry = fds[fd];
      if (!entry) return EBADF;
      var view = memView();
      var u8 = memU8();
      var written = 0;
      for (var i = 0; i < iovsLen; i++) {
        var ptr = view.getUint32(iovsPtr + i * 8, true);
        var len = view.getUint32(iovsPtr + i * 8 + 4, true);
        var chunk = u8.slice(ptr, ptr + len);
        written += len;
        if (entry.kind === 'stdout') {
          stdoutChunks.push(chunk);
        } else if (entry.kind === 'stderr') {
          stderrChunks.push(chunk);
        } else if (entry.kind === 'file') {
          var cur = fsFiles[entry.path] || new Uint8Array(0);
          if (entry.append) entry.pos = cur.length;
          var endPos = entry.pos + len;
          if (endPos > cur.length) cur = grownTo(cur, endPos);
          cur.set(chunk, entry.pos);
          fsFiles[entry.path] = cur;
          entry.pos = endPos;
        } else {
          return EBADF;
        }
      }
      view.setUint32(nwrittenPtr, written, true);
      return ESUCCESS;
    },
    fd_read: function (fd, iovsPtr, iovsLen, nreadPtr) {
      var entry = fds[fd];
      if (!entry) return EBADF;
      var view = memView();
      var u8 = memU8();
      var src, pos;
      if (entry.kind === 'stdin') { src = stdinBytes; pos = stdinPos; }
      else if (entry.kind === 'file') { src = fsFiles[entry.path] || new Uint8Array(0); pos = entry.pos; }
      else return EBADF;
      var total = 0;
      for (var i = 0; i < iovsLen; i++) {
        var ptr = view.getUint32(iovsPtr + i * 8, true);
        var len = view.getUint32(iovsPtr + i * 8 + 4, true);
        var avail = Math.max(0, src.length - pos);
        var take = Math.min(len, avail);
        if (take > 0) {
          u8.set(src.subarray(pos, pos + take), ptr);
          pos += take;
          total += take;
        }
      }
      if (entry.kind === 'stdin') stdinPos = pos;
      else entry.pos = pos;
      view.setUint32(nreadPtr, total, true);
      return ESUCCESS;
    },
    fd_seek: function (fd, offset, whence, newOffsetPtr) {
      var entry = fds[fd];
      if (!entry || entry.kind !== 'file') return EBADF;
      var size = (fsFiles[entry.path] || new Uint8Array(0)).length;
      var off = Number(offset);
      var next = whence === 0 ? off : whence === 1 ? entry.pos + off : size + off;
      if (next < 0) return EINVAL;
      entry.pos = next;
      memView().setBigUint64(newOffsetPtr, BigInt(next), true);
      return ESUCCESS;
    },
    fd_tell: function (fd, offsetPtr) {
      var entry = fds[fd];
      if (!entry || entry.kind !== 'file') return EBADF;
      memView().setBigUint64(offsetPtr, BigInt(entry.pos), true);
      return ESUCCESS;
    },
    fd_close: function (fd) {
      if (!fds[fd]) return EBADF;
      if (fd >= 4) delete fds[fd];
      return ESUCCESS;
    },
    fd_sync: function (fd) { return fds[fd] ? ESUCCESS : EBADF; },
    fd_datasync: function (fd) { return fds[fd] ? ESUCCESS : EBADF; },
    fd_readdir: function (fd, bufPtr, bufLen, cookie, bufUsedPtr) {
      // Entries are 24 bytes then the name. The last may be cut short: a full
      // buffer tells the program to ask again from that entry's cookie.
      var entry = fds[fd];
      if (!entry) return EBADF;
      if (entry.kind !== 'dir') return ENOTDIR;
      var start = Number(cookie);
      if (start === 0 || !entry.listing) entry.listing = listDir(entry.path);
      var u8 = memU8(), used = 0;
      for (var i = start; i < entry.listing.length && used < bufLen; i++) {
        var name = enc.encode(entry.listing[i][0]);
        var record = new Uint8Array(24 + name.length), head = new DataView(record.buffer);
        head.setBigUint64(0, BigInt(i + 1), true);    // cookie of the next entry
        head.setBigUint64(8, BigInt(1), true);        // inode, the same as filestat's
        head.setUint32(16, name.length, true);
        head.setUint8(20, entry.listing[i][1] ? FILETYPE_DIRECTORY : FILETYPE_REGULAR_FILE);
        record.set(name, 24);
        var take = Math.min(record.length, bufLen - used);
        u8.set(record.subarray(0, take), bufPtr + used);
        used += take;
      }
      memView().setUint32(bufUsedPtr, used, true);
      return ESUCCESS;
    },
    path_open: function (dirfd, dirflags, pathPtr, pathLen, oflags, rightsBase, rightsInheriting, fdflags, fdPtr) {
      var rel = dec.decode(memU8().subarray(pathPtr, pathPtr + pathLen));
      var full = resolvePath(dirfd, rel);
      if (!full) return EBADF;
      var oCreat = (oflags & 1) !== 0;
      var oDir = (oflags & 2) !== 0;
      var oExcl = (oflags & 4) !== 0;
      var oTrunc = (oflags & 8) !== 0;
      if (fsDirs[full]) {
        var dfd = nextFd++;
        fds[dfd] = { kind: 'dir', path: full };
        memView().setUint32(fdPtr, dfd, true);
        return ESUCCESS;
      }
      if (oDir) return ENOTDIR;
      var exists = Object.prototype.hasOwnProperty.call(fsFiles, full);
      if (exists && oCreat && oExcl) return EEXIST;
      if (!exists) {
        if (!oCreat) return ENOENT;
        ensureParentDirs(full);
        fsFiles[full] = new Uint8Array(0);
      } else if (oTrunc) {
        fsFiles[full] = new Uint8Array(0);
      }
      var nfd = nextFd++;
      fds[nfd] = { kind: 'file', path: full, pos: 0, append: (fdflags & 1) !== 0 };
      memView().setUint32(fdPtr, nfd, true);
      return ESUCCESS;
    },
    path_filestat_get: function (dirfd, flags, pathPtr, pathLen, bufPtr) {
      var rel = dec.decode(memU8().subarray(pathPtr, pathPtr + pathLen));
      var full = resolvePath(dirfd, rel);
      if (!full) return EBADF;
      if (fsDirs[full]) { writeFilestat(memView(), bufPtr, true, 0); return ESUCCESS; }
      if (Object.prototype.hasOwnProperty.call(fsFiles, full)) {
        writeFilestat(memView(), bufPtr, false, fsFiles[full].length);
        return ESUCCESS;
      }
      return ENOENT;
    },
    path_create_directory: function (dirfd, pathPtr, pathLen) {
      var rel = dec.decode(memU8().subarray(pathPtr, pathPtr + pathLen));
      var full = resolvePath(dirfd, rel);
      if (!full) return EBADF;
      ensureParentDirs(full);
      fsDirs[full] = true;
      return ESUCCESS;
    },
    path_remove_directory: function (dirfd, pathPtr, pathLen) {
      var rel = dec.decode(memU8().subarray(pathPtr, pathPtr + pathLen));
      var full = resolvePath(dirfd, rel);
      if (!full || !fsDirs[full]) return ENOENT;
      delete fsDirs[full];
      return ESUCCESS;
    },
    path_unlink_file: function (dirfd, pathPtr, pathLen) {
      var rel = dec.decode(memU8().subarray(pathPtr, pathPtr + pathLen));
      var full = resolvePath(dirfd, rel);
      if (!full || !Object.prototype.hasOwnProperty.call(fsFiles, full)) return ENOENT;
      delete fsFiles[full];
      return ESUCCESS;
    },
    path_rename: function (oldFd, oldPtr, oldLen, newFd, newPtr, newLen) {
      var oldP = resolvePath(oldFd, dec.decode(memU8().subarray(oldPtr, oldPtr + oldLen)));
      var newP = resolvePath(newFd, dec.decode(memU8().subarray(newPtr, newPtr + newLen)));
      if (!oldP || !newP || !Object.prototype.hasOwnProperty.call(fsFiles, oldP)) return ENOENT;
      ensureParentDirs(newP);
      fsFiles[newP] = fsFiles[oldP];
      delete fsFiles[oldP];
      return ESUCCESS;
    },
    fd_filestat_set_size: function (fd, size) {
      var entry = fds[fd];
      if (!entry || entry.kind !== 'file') return EBADF;
      var cur = fsFiles[entry.path] || new Uint8Array(0);
      var target = Number(size);
      var next = new Uint8Array(target);
      next.set(cur.subarray(0, Math.min(cur.length, target)), 0);
      fsFiles[entry.path] = next;
      return ESUCCESS;
    },
    fd_filestat_set_times: function (fd) { return fds[fd] ? ESUCCESS : EBADF; },
    fd_fdstat_set_rights: function (fd) { return fds[fd] ? ESUCCESS : EBADF; },
    fd_advise: function (fd) { return fds[fd] ? ESUCCESS : EBADF; },
    fd_allocate: function (fd) { return fds[fd] ? ESUCCESS : EBADF; },
    fd_renumber: function (fromFd, toFd) {
      if (!fds[fromFd]) return EBADF;
      fds[toFd] = fds[fromFd];
      delete fds[fromFd];
      return ESUCCESS;
    },
    fd_pread: function (fd, iovsPtr, iovsLen, offset, nreadPtr) {
      var entry = fds[fd];
      if (!entry || entry.kind !== 'file') return EBADF;
      var saved = entry.pos;
      entry.pos = Number(offset);
      var rc = imports.fd_read(fd, iovsPtr, iovsLen, nreadPtr);
      entry.pos = saved;
      return rc;
    },
    fd_pwrite: function (fd, iovsPtr, iovsLen, offset, nwrittenPtr) {
      var entry = fds[fd];
      if (!entry || entry.kind !== 'file') return EBADF;
      var saved = entry.pos;
      entry.pos = Number(offset);
      var rc = imports.fd_write(fd, iovsPtr, iovsLen, nwrittenPtr);
      entry.pos = saved;
      return rc;
    },
    path_filestat_set_times: function () { return ESUCCESS; },
    path_link: function () { return ENOSYS; },
    path_readlink: function () { return ENOENT; },
    path_symlink: function () { return ENOSYS; },
    proc_raise: function () { return ENOSYS; },
    sock_accept: function () { return ENOSYS; },
    sock_recv: function () { return ENOSYS; },
    sock_send: function () { return ENOSYS; },
    sock_shutdown: function () { return ENOSYS; },
    poll_oneoff: function () { return ENOSYS; },
    sched_yield: function () { return ESUCCESS; },
    proc_exit: function (code) { throw new WasiExit(code); }
  };

  function concat(chunks) {
    var total = 0;
    for (var i = 0; i < chunks.length; i++) total += chunks[i].length;
    var out = new Uint8Array(total);
    var off = 0;
    for (var j = 0; j < chunks.length; j++) { out.set(chunks[j], off); off += chunks[j].length; }
    return out;
  }

  return {
    imports: { wasi_snapshot_preview1: imports },
    start: function (instance) {
      memory = instance.exports.memory;
      var code = 0;
      try {
        if (typeof instance.exports._start === 'function') instance.exports._start();
      } catch (e) {
        if (e && e.isWasiExit) code = e.code;
        else throw e;
      }
      var filesOut = {};
      Object.keys(fsFiles).forEach(function (k) {
        filesOut[k.replace(/^\//, '')] = wasmkitToBase64(fsFiles[k]);
      });
      return {
        exit_code: code,
        stdout_b64: wasmkitToBase64(concat(stdoutChunks)),
        stderr_b64: wasmkitToBase64(concat(stderrChunks)),
        files: filesOut
      };
    }
  };
}
'''

WASI_DOOR_JS = r'''
function wasmkitOpen(options, module, assets) {
  return { module: module, assets: assets || {}, options: options || {} };
}

function wasmkitHandle(state, op, args) {
  if (op !== 'run') throw new Error('wasi engine only supports op "run", got ' + op);
  var files = {};
  Object.keys(state.assets).forEach(function (k) { files[k] = state.assets[k]; });
  var inFiles = (args && args.files) || {};
  Object.keys(inFiles).forEach(function (k) {
    files[k] = (typeof wasmkitDecode === 'function'
      ? wasmkitDecode(inFiles[k])
      : wasmkitBytesFromBase64(inFiles[k]));
  });
  var stdinBytes = new Uint8Array(0);
  if (args && args.stdin_b64) {
    stdinBytes = (typeof wasmkitDecode === 'function'
      ? wasmkitDecode(args.stdin_b64)
      : wasmkitBytesFromBase64(args.stdin_b64));
  }
  var wasi = wasmkitCreateWasi({
    args: (args && args.args) || ['prog'],
    env: (args && args.env) || {},
    stdin: stdinBytes,
    files: files
  });
  var instance = new WebAssembly.Instance(state.module, wasi.imports);
  return wasi.start(instance);
}
'''