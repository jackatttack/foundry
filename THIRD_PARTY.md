# What Foundry bundles, and its licences

Foundry's own code is under the MIT licence in `LICENSE`. The files below were
made by other people and keep their own licences. Nothing here has been changed
from the original except where it says so. Full texts are in `licences/`.

| Bundled in `engines/typst/` | Version | Licence |
| --- | --- | --- |
| Typst compiler, inside `typst_ts_web_compiler_bg.wasm` | 0.14.2 | Apache 2.0, with `NOTICE-typst.txt` |
| typst.ts, `typst_ts_web_compiler.mjs` and the same wasm | 0.7.0 | Apache 2.0 |
| CeTZ, `packages/preview/cetz` | 0.5.2 | LGPL 3.0 or later |
| CeTZ-Plot, `packages/preview/cetz-plot` | 0.1.4 | LGPL 3.0 or later |
| oxifmt, `packages/preview/oxifmt` | 1.0.0 | MIT or Apache 2.0 |
| Libertinus Serif | 7.051 | SIL Open Font License 1.1 |
| New Computer Modern Math | 4.0 | GUST Font License |
| DejaVu Sans Mono | 2.37 | DejaVu Fonts License |
| Fira Sans | 4.203 | SIL Open Font License 1.1 |
| Fira Math | 0.3.4 | SIL Open Font License 1.1 |

The licences for Libertinus, New Computer Modern and DejaVu are in
`NOTICE-typst-assets-and-fonts.txt`.

Where the originals live:

- Typst: https://github.com/typst/typst
- typst.ts: https://github.com/Myriad-Dreamin/typst.ts
- CeTZ, including the source of `cetz_core.wasm`: https://github.com/cetz-package/cetz
- CeTZ-Plot: https://github.com/cetz-package/cetz-plot
- oxifmt: https://github.com/PgBiel/typst-oxifmt

CeTZ and CeTZ-Plot are ordinary folders of Typst source. You can replace them
with your own versions.
