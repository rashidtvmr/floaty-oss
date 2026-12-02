# HP independent-practice acceptance — 2026-11-29

## Main branch scope

This release integrates the independent practice tests from the HP integration
branch, without importing compositor capture-exclusion changes or automated
interview screen-reading changes. The original integration branch and its
reports remain intact. Intervue's local main contains the randomized
independent written/audio practice page and its regression tests.

The independent QA runner uses synthetic questions and owned local audio
fixtures. It checks explicit SocketStream questions, the existing local HTTP
provider contract, generated audio capture, the existing Rust workspace gates,
and browser practice regressions. No live proctored session is used.

## Run the local suite

From the Floaty checkout on the HP:

```sh
python3 scripts/run-practice-qa.py   --mock-root "$HOME/projects/ai-mock"   --node "$HOME/.local/share/floaty-mock-qa/node-v22.22.0-linux-x64/bin/node"   --pactl "$HOME/.local/share/floaty-hp-runtime-20261128/bin/pactl"   --seed 42   --report target/hp-acceptance/main-independent-practice-qa.json
```

This main-based suite is separate from the broader integration branch's
screen-session acceptance gate. The latter is not included or represented
as passing here. For the independent factual checks, a deterministic mock
validates the response transport and answer body; the conservative rubric
accepts common wording and notation variations but is not a general
semantic evaluator.

## Observed result

All 13 local gates passed, including formatting, Clippy, workspace tests,
the build, Intervue unit tests, randomized browser practice, four existing
browser regressions, eight factual mock answers, the local HTTP provider
contract, and generated audio capture/transcription. The owned server
was stopped. The report records the pre-commit source state and CLI hash.

Local report: `target/hp-acceptance/main-independent-practice-qa.json`.

An eligible saved OpenAI profile was detected without printing its key.
The attempted real-provider check was blocked before execution, so no
real inference pass is claimed. The opt-in real-model test retains
explicit credential input and a two-request cap. The saved provider
settings were not modified.

The earlier automatic duplicate-request defect and full shared-screen
behavior remain unverified or unresolved. The recovery and other
integration-only changes are not part of this main-based release.
