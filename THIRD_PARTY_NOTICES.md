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

## Graphiti

- **What:** the rules of the record contradiction check.
- **Where:** `src/echomancer/record_judge.py`: the constant
  `RECORD_JUDGE_GUIDE`.
- **Source:** Graphiti, <https://github.com/getzep/graphiti>, the edge
  contradiction prompt in `graphiti_core/prompts/dedupe_edges.py`
  (commit `343a7bb`).
- **Changes:** the guide is written for ECHOMANCER's records and adapted, not
  copied whole. The rules that a contradiction needs both statements to be
  unable to be true, that recency and meeting or snapshot dates alone never
  make one, and that progress or work on something never contradicts who
  owns or decided it, follow Graphiti's prompt. The input format, the other
  exclusions, the `time_varying | fixed` labels (an idea from Cognee's
  conflict review, Apache-2.0, no text taken) and the output format were
  written for ECHOMANCER. No Graphiti code is included.
- **Licence:** Apache-2.0.

    Copyright 2024, Zep Software, Inc.

    Licensed under the Apache License, Version 2.0 (the "License");
    you may not use this file except in compliance with the License.
    You may obtain a copy of the License at

        http://www.apache.org/licenses/LICENSE-2.0

    Unless required by applicable law or agreed to in writing, software
    distributed under the License is distributed on an "AS IS" BASIS,
    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
    See the License for the specific language governing permissions and
    limitations under the License.

The typed-record model also takes ideas, with no code or text copied, from
Vexa's claim book (`core/agent/control_plane/claims.py`, Apache-2.0: proposed
claims, verdicts `confirmed | corrected | rejected`, a correction keeps the
original), Cognee's conflict objects (`cognee/modules/conflicts/models.py`,
Apache-2.0) and Letta Code's Markdown memory files (Apache-2.0: the readable
export).
