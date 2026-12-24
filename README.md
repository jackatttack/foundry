# Foundry

Compiled engines that run inside Pythonista on iPhone and iPad.

This first release holds one engine: **Typst**, which turns markup into PDFs,
fully offline, with CeTZ for diagrams.

```python
import os, sys
sys.path.insert(0, os.path.expanduser('~/Documents/foundry'))
from foundry import typst
typst.write_pdf('= Hello', 'hello.pdf')
```

Foundry is installed for you by the apps that use it, such as
[QuestionBank](https://github.com/jackatttack/questionbank). It lives in
`Documents/foundry`.

Typst, CeTZ and the fonts are other people's work, under their own licences:
see [THIRD_PARTY.md](THIRD_PARTY.md).
