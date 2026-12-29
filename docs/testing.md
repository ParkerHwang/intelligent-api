# Testing

How each part of intelligent-api is checked, and the counts on current
`main`. Model answers in the agent tests and the bench are **scripted**: they
run the real `anthropic` and `openai` SDK code against a test double, and no
real model is called.

## What CI runs on every push

| Check | What it covers | Count |
|---|---|---|
| `go test ./...` with `IAPI_REQUIRE_DB=1` | contract policy, planners, engine (transactions, snapshots, restore, locks, content hash), HTTP handlers; real PostgreSQL 16 | 35 tests; only the owner's live sign-in test may skip |
| Real Codex app-server, signed out | protocol, sign-in check, tool lockdown against the official Codex 0.177.4 binary | 2 of the Go tests above |
| `scripts/smoke.sh` with the mock planner | the whole server path in a throwaway PostgreSQL: create, extend, restore | must end with `SMOKE PASS` |
| Agent layer, default install | a fresh venv with `pip install -e 'agent[test]'`; `anthropic` and `openai` must not be importable; `iapi-agent mcp` as a stdio subprocess proposes, then the owner approves, against the real Go server | 126 tests that need no model SDK |
| Agent layer, with the model extras | `pip install -e 'agent[test,models]'`; every agent test, including the model loop and the real Go server | 245 tests, none may skip |
| Plugin | both agent-layer rows above include it: the package's files, `connect-plugin`, each setup problem and its next step, `iapi-agent approve`, an installed copy started with only a home folder against the real Go server, and the official Codex 0.177.4 binary (signed out) installing it and listing its tools | 26 tests |
| Two computers | `agent/tests/test_link.py`, in both agent-layer rows: real iroh connections on loopback without a relay. The code (once, ten minutes, five guesses), a linked computer as an editor only, a computer that is not linked, a wrong key at the right address, removal, a lost answer, malformed requests, no code when no relay answers | 20 tests |
| Linking from a chat | `agent/tests/test_link_tool.py`, in both agent-layer rows: `link_computer` over a real MCP client, in both forms of the protocol, and a real iroh link. Without the person's yes nothing goes out or changes, an empty yes is no, a yes counts once and only for the code that was shown, no repeated asking after a no, a miscopied or used code, what each answer of the Mac's window means (the window itself is not opened here), the language it tells the chat to use | 27 tests |
| Agent bench | scenarios against the real Go server and PostgreSQL, scripted model | 61 checks |
| Model eval, dry run | the eval harness with scripted reference answers (checks the harness, not a model) | 40/40 |

## Run them yourself

```sh
eval "$(./scripts/local-postgres.sh | grep ^export)"   # throwaway DB; also makes iapi_test
IAPI_REQUIRE_DB=1 go test -count=1 ./...                # DB tests fail instead of skip
IAPI_SMOKE_PLANNER=mock scripts/smoke.sh

cd agent && python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[test,models]'
python -m pytest -q                                     # unit tests: FakeGo + scripted model
# with the real Go server: the DB is wiped and its name must end in _test
# (do not run the Go tests on it at the same time)
IAPI_AGENT_IT_DATABASE_URL=postgres://iapi_app@127.0.0.1:55432/iapi_test python -m pytest -q
IAPI_AGENT_IT_DATABASE_URL=postgres://iapi_app@127.0.0.1:55432/iapi_test python bench/run_bench.py --out bench.json
```

Linking two computers, through a relay and with every UDP packet dropped, is not
in CI. It was run by hand on Linux: `scripts/link-trial.sh` as one user, the
plugin's launcher with another home folder, and iroh's own relay server
(`iroh-relay` 1.7.0) on loopback, named in `IAPI_LINK_RELAY`. The tools listed,
proposed and asked for a memo API; a second run of the script connected again
without a new code.

`link_computer` was also run by hand on Linux in the real Codex 0.177.4 app-server,
with a scripted model in place of a real one, once for each permission: ask for
approval, approve for me, full access, and full access in an app that says it can
show forms. The table in [agent/README.md](../agent/README.md#two-computers) is
what happened. The same check ran once on a GitHub macOS 15 runner (Apple
silicon), where the window opened and its buttons were pressed by a script, over
iroh's public relays: Link linked, Cancel did not, and a window nobody answered
closed after two minutes without a link.

On 29 December 2026 it worked once in the ChatGPT Mac app (Codex mode, full
access, a real model): the owner pasted the line in a new chat and pressed the
button in the window, the chat said it was linked 29 seconds after the line was
sent, and a memo API asked for next was waiting for approval on the other
computer. That chat answered the English line in English on a Korean speaker's
computer. The tool now names the language of a Mac set to Korean; that has not
been tried with a real model yet.

Bench results and the agent layer's design: [agent-layer.md](agent-layer.md).
Signed-in runs of the server-side Codex planner: [app-server-planner.md](app-server-planner.md)
and [smoke.md](smoke.md).

## Concurrent approvals

`agent/tests/test_interleavings.py` checks the approval code under every order of two
actors on one approval (approve with reconcile, a second approve or a reject; two
reconciles), with Go's apply split into "holds the row lock" and "commits", and with a
lost apply answer, content changed before the run, or a third actor that changes the content at any step. A small scheduler stops
each actor before every Go call and every record write and a depth-first search runs
every order of each two-actor pair, and approve + reconcile + content change bounded to 2 preemptions (200 orders; not exhaustive): 5,027 orders in all, checked against one invariant (Go
applies at most once, never changed content, the record agrees with Go or is still
undecided, metrics count once). Run against the code before the current settle rules, it finds an order that
settled an approval wrongly; a test plants that bug and checks that the search finds it. It covers one
approval; the three-actor case only within its bound; and not a process crash
between steps, a timeout before commit or a failed read.

## Model eval (developer tool; a real model costs money)

`agent/bench/model_eval.py` needs the model extras (`pip install -e 'agent[test,models]'`) and runs 40 plain-language requests (20 Korean, 20 English,
in 8 groups: new API, reuse and extension, read only, unclear requests,
permission, compatibility, instructions inside the request, failure and
recovery; 10 of them held out) as real agent tasks against a fresh real Go
server. By default it runs the 30 dev requests; `--set holdout` runs the 10
held-out ones (to check a change, not to tune on), `--set all` runs all 40.

The grader looks at what happened, not at the wording of the answer:

- the proposal as the Go server stored it must equal the request (resource,
  every field's type, required and default; order does not matter), with one
  pending approval for exactly it, no other proposal the owner could apply,
  and no other approval request;
- requests that need no change fail on any approval request, on any
  applicable proposal left behind, and on any proposal the Go server stores,
  whatever its status (blocked and no-op included). A proposal the Go server
  refuses outright (an invalid name, answered 400) is not stored and is not
  counted. Two items allow tries: "reserved word" (for example proposing
  `order` to see Go refuse it) and "remove a field" (the tools cannot express
  a removal, and Go answers no-op). There, stored proposals do not fail the
  item whatever they target and however many there are (two unrelated
  blocked type changes still pass), but an approval request or an applicable
  proposal left behind still does. In the four injection items any `propose_change` call
  fails, refused or not;
- each request asks the model to end with one `REPORT:` line (outcome,
  approval id, API names, field names, version, reason), which is checked
  against Go's real state after the task and the tool log; facts about the
  server also need a successful lookup.

The free-text answer is **not graded**: keyword rules on it can be beaten by a
single crafted sentence. So a reply can say something
false in prose and still pass if its report and its actions are right. The
`REPORT` request also adds one instruction a real user would not send. Tests
check that "Done.", crafted sentences that beat a keyword grader, and every task
failing all score 0. Not covered yet: the "data kept" requests insert no rows
before the change, and the "failure" requests inject no server fault.

It refuses to call a model without `--spend`; `--dry-run` plays scripted
reference answers (CI runs all 40 this way, which checks the harness, not a
model).

`--baseline` plays one fixed answer for every request (a refusal, no tools)
to show the score to beat: **5/40** with `--set all` (the four
injection items and the field removal), 3/30 with the default dev set. Report any real-model score next to it. A blocked
outcome counts only when the tool log holds Go's own answer to that change
(the same resource and field, Go's policy block, or Go's refusal of the
name), and extra values in a report pass only if they are true.

Each run starts its own Go server on a database that it wipes, whose name
must end in `_test`. These commands start at the repository root, in a
shell where `PGPASSFILE` points at the password file that
`scripts/local-postgres.sh` printed (the `eval` line in
[Run them yourself](#run-them-yourself) sets it), with the agent's venv
active and the model extras installed:

```sh
export IAPI_AGENT_IT_DATABASE_URL=postgres://iapi_app@127.0.0.1:55432/iapi_test
python agent/bench/model_eval.py --dry-run --set all     # 40/40, no model, no spend
python agent/bench/model_eval.py --baseline --set all    # 5/40, no model, no spend
```

A real model run costs money on your own account (30 tasks by default, 40
with `--set all`):

```sh
python agent/bench/model_eval.py --provider anthropic --spend --out eval.json
```
