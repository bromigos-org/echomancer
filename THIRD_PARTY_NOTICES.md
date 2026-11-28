# Third-party notices

ECHOMANCER contains material derived from the third-party work listed here. Each
entry says what was taken, where it is in this repository, what was changed,
and under which licence it is used. Dependencies installed from package
indexes (see `pyproject.toml` and `uv.lock`) are not bundled in this
repository and keep their own licences.

No benchmark dataset is included in this repository. LongMemEval and LOCOMO
are named in the documentation as the benchmarks ECHOMANCER was measured on; the
harness that runs them, and the notices for the scoring code and prompts it
takes from them, are in
[echomancer-bench](https://github.com/bromigos-org/echomancer-bench).

## EMem

- **What:** the memory-unit extraction prompt and its worked example.
- **Where:** `src/echomancer/fact_extraction.py`: the constant
  `_EXTRACTION_GUIDE` (the instructions for decomposing conversation turns into
  self-contained, dated memory units) and the one-shot exemplar
  `_EXEMPLAR_INPUT` / `_EXEMPLAR_OUTPUT`, which keeps the scenario of EMem's
  own exemplar.
- **Source:** EMem, <https://github.com/KevinSRR/EMem>, described in
  "A Simple Yet Strong Baseline for Long-Term Conversational Memory of LLM
  Agents" (arXiv:2511.17208).
- **Changes:** the prompt is adapted, not copied whole. The framing and the
  rules on self-contained units, reference resolution, coverage and absolute
  dates follow EMem's extraction prompt. The rules on event dates, source turn
  ids, entities, chat-platform content, temporal state, product category hints
  and assistant turns, and the JSON output format, were written for
  ECHOMANCER; the never-invent-dates rules among them were inspired by
  Graphiti's extraction prompts and mem0's guidance, with no text taken from
  either. The exemplar follows EMem's scenario, extended with assistant-side
  turns and the output fields ECHOMANCER adds.
- **Licence:** MIT.

    MIT License

    Copyright (c) 2025 Sizhe Zhou

    Permission is hereby granted, free of charge, to any person obtaining a copy
    of this software and associated documentation files (the "Software"), to deal
    in the Software without restriction, including without limitation the rights
    to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
    copies of the Software, and to permit persons to whom the Software is
    furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in all
    copies or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
    IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
    FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
    AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
    LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
    OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
    SOFTWARE.
