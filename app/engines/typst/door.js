/* Typst's door for wasmkit: compile Typst markup to PDF on the phone.
   Role: contracts · Part of: wasmkit/engines/typst
   Ops: compile {source, format?: "pdf" | "vector", inputs?: {key: text},
                 files?: {path: text}}
          -> {format, base64, diagnostics: [text]}; throws with Typst's
             errors when the document does not compile.
        fonts {} -> names of the fonts Typst has loaded.
   Opening: every .otf/.ttf among the engine's assets becomes a font, and
   every file under packages/<namespace>/<name>/<version>/ is mapped into
   Typst's in-memory file system at /@packages/..., where the package
   registry points #import "@preview/name:version". Everything works
   offline. Inputs reach the document as sys.inputs. */

var WASMKIT_PACKAGES = '/@packages';

function wasmkitPackagePath(spec) {
  if (typeof spec === 'string') {
    var match = /^@([^/]+)\/([^:]+):(.+)$/.exec(spec);
    spec = {namespace: match[1], name: match[2], version: match[3]};
  }
  var version = spec.version;
  if (version && typeof version === 'object') {
    version = version.major + '.' + version.minor + '.' + version.patch;
  }
  return WASMKIT_PACKAGES + '/' + spec.namespace + '/' + spec.name + '/' + version;
}

async function wasmkitOpen(options, exports, assets) {
  var builder = new TypstCompilerBuilder();
  builder.set_dummy_access_model();
  await builder.set_package_registry({}, function (spec) { return wasmkitPackagePath(spec); });
  var names = Object.keys(assets || {});
  for (var i = 0; i < names.length; i++) {
    if (/^fonts\/.*\.(otf|ttf)$/i.test(names[i])) await builder.add_raw_font(assets[names[i]]);
  }
  var compiler = await builder.build();
  var packageFiles = 0;
  names.forEach(function (name) {
    var match = /^packages\/(.+)$/.exec(name);
    if (match) {
      compiler.map_shadow(WASMKIT_PACKAGES + '/' + match[1], assets[name]);
      packageFiles += 1;
    }
  });
  return {compiler: compiler, userFiles: [], packageFiles: packageFiles};
}

function wasmkitTypstText(problem) {
  if (problem === null || problem === undefined) return '';
  if (typeof problem === 'string') return problem;
  if (Array.isArray(problem)) return problem.map(wasmkitTypstText).join('\n');
  if (problem.message) return String(problem.message) + (problem.range ? ' (' + problem.range + ')' : '');
  try { return JSON.stringify(problem); } catch (e) { return String(problem); }
}

function wasmkitHandle(state, op, args) {
  var compiler = state.compiler;
  if (op === 'fonts') return compiler.get_loaded_fonts();
  if (op === 'packages') return state.packageFiles;
  if (op !== 'compile') throw new Error('typst has no op ' + op + ' (ops: compile, fonts, packages)');
  // Forget the last document's own files; package files stay mapped.
  state.userFiles.forEach(function (path) { compiler.unmap_shadow(path); });
  state.userFiles = [];
  var main = '/main.typ';
  compiler.add_source(main, String(args.source || ''));
  state.userFiles.push(main);
  var files = args.files || {};
  Object.keys(files).forEach(function (path) {
    var full = path.charAt(0) === '/' ? path : '/' + path;
    compiler.add_source(full, String(files[path]));
    state.userFiles.push(full);
  });
  var given = args.inputs || {};
  var inputs = Object.keys(given).map(function (key) { return [key, String(given[key])]; });
  var format = args.format || 'pdf';
  var output;
  try {
    output = compiler.compile(main, inputs.length ? inputs : null, format, 1);
  } catch (e) {
    throw new Error(wasmkitTypstText(e) || 'Typst could not compile the document');
  }
  var bytes = output instanceof Uint8Array ? output : (output && output.result);
  var diagnostics = (output && !(output instanceof Uint8Array) && output.diagnostics) || [];
  if (!Array.isArray(diagnostics)) diagnostics = [diagnostics];
  if (!bytes) throw new Error(wasmkitTypstText(diagnostics) || 'Typst gave no output');
  return {format: format, base64: wasmkitToBase64(bytes), diagnostics: diagnostics.map(wasmkitTypstText)};
}