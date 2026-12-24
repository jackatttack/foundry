"""Typst, the typesetting system, through wasmkit: Typst markup in, PDF out.

Role: run · Part of: wasmkit/typst · Entry

    from foundry import typst
    pdf = typst.compile(source)                    -> PDF bytes
    typst.write_pdf(source, 'out/sheet.pdf')       -> the path written
    typst.compile(source, inputs={'name': 'Sam'})  -> sys.inputs.name in the document
    typst.fonts()                                  -> fonts Typst has loaded

Fonts ship in engines/typst/fonts (Libertinus Serif, New Computer Modern
Math, DejaVu Sans Mono), so everything works offline. A document that does
not compile raises WasmkitError with Typst's own error text.
"""
import base64
import os

from foundry import load

# ---- Settings (editable) -------------------------------------------------------
# 'auto': WebKit's JIT off the UI thread, jsc on it. CeTZ-heavy pages need the
# JIT (14.2 s on jsc, 1.7 s on wk, 2026-12-01); plain text is fast on both.
HOST = 'auto'


def engine():
    return load('typst', host=HOST)


def compile(source, inputs=None, files=None):
    """PDF bytes for Typst source. files: {path: text} for #include/#import."""
    reply = engine().call('compile', source=source, format='pdf',
                          inputs=inputs or {}, files=files or {})
    return base64.b64decode(reply['base64'])


def write_pdf(source, path, inputs=None, files=None):
    pdf = compile(source, inputs=inputs, files=files)
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    with open(path, 'wb') as f:
        f.write(pdf)
    return path


def fonts():
    return engine().call('fonts')