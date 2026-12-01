# DoDa agent: week-03 handoff

Group 22 · 1 December 2026 · **This is the only document to read.** First deadline: **tonight, Tuesday 23:59.**

## 1. What our four course docs declare

Sources: [Assessment](course-docs/ASSIGNMENT_ASSESSMENT.md), [Agent Contract](course-docs/AGENT_CONTRACT.md), [Tools](course-docs/TOOLS.md), [Trace Schema](course-docs/TRACE_SCHEMA.md).

- **We submit an image, not code.** It must be the root image of our GitLab project's container registry, tagged `week-NN`, built for `linux/amd64` with `--provenance=false --sbom=false`, and run as a numeric non-root user.
- **Staff supply everything else at runtime:** `task.json`, a read-only checkout, the tool server URL and token, and the model URL, key and name. Our image only needs our code and its dependencies. No keys go in it.
- **One run of our image is one turn:**
  1. Read the task.
  2. Call the model.
  3. Act only through the tool server.
  4. Publish a PR, a review, a comment or an issue.
  5. Exit 0 on success.

  A trace record is appended as each step happens, so a crash still leaves a trace. Only `/tmp` and `/trace` are writable. Default limits: 600 s per turn, including container start-up, and $1 of model spend for the whole run.
- **The smoke test decides whether we take part in a run.** It has five steps: implement an issue, reject a bad PR, repair it, approve a good PR, and answer a question with a comment. When discovery is on, there's a sixth: report a bug. Each step needs at least one model call and a complete trace, and every tool must be used at least once.
- **Graded separately from the agent:** our Git history (MRs and reviews), `ACTIVITY.md`, and reports we write without AI. Each of us individually needs 8 commits on different days, 3 merged MRs, 6 reviews of teammates' MRs and the week-5 Buddycheck. Missing any one fails the course.

## 2. What the messages add

Group chat:
> two groups told me that we upload the structure ourselves from scratch
> and that all the information of that is found in the four markDown files in brightspace!

Course staff, Mattermost ([link](https://mattermost.tudelft.nl/cs4295-2627q2/pl/infu77ij4igwxpbw36adjbpomc)), answering whether tonight's tag is week-03 or week-04:
> For tomorrow it should be week-03, end of week week-04

Announcement:
> Hi everyone, there was a mistake in the documentation regarding the model available through the endpoint. It's not gpt-6.1-luna but gemini-4-hydrogen, but this changes nothing in the assignment

**So:** we have no starter code, and the four docs prescribe no framework or layout, which matches the chat (hearsay, but consistent). We built from scratch. The tag is **`week-03` tonight** and **`week-04` for Friday's run**. The model is `gemini-4-hydrogen`, but our code never names a model: it sends whatever `MODEL_NAME` the platform supplies.

## 3. What we built

| Requirement | Where |
| --- | --- |
| The turn loop: give the model its role's tools, run its calls, stop on a confirmed result | [harness/agent.py](harness/agent.py) |
| Tool server and model clients: exact request fields, timeouts, safe retries, trace records, no secrets in logs | [harness/transport.py](harness/transport.py) |
| Run tests against the PR's code inside the container, without credentials | [harness/verification.py](harness/verification.py) |
| Image: Python 3.12, user `10001:10001`, entrypoint `python -m harness`, pytest baked in | [Dockerfile](Dockerfile) |
| A fake tool server plus 7 scenarios (the 6 smoke steps and a merge-conflict repair) | [devtools/](devtools/), [tests/](tests/) |
| Build and check one image; publish it and verify the registry copy | [scripts/check.sh](scripts/check.sh), [scripts/release.sh](scripts/release.sh) |

## 4. What is proven, and what isn't

**Proven locally** by `sh scripts/check.sh`. Anyone can rerun it; it writes its results to `.artifacts/release-check/`.
- 95 tests pass inside the image.
- The 7 scenarios pass with valid traces.
- The image runs with a read-only root, read-only `/work` and `/task` mounts, no network, no capabilities, 1 CPU and 2 GiB.
- It is one `linux/amd64` manifest with no attestations, and the bytes inside the image match our source.

**Not proven yet:**
- **The real model.** There's no development key yet. The scenarios use a scripted model, so they prove the wiring, not the model's decisions.
- **Staff's tool server.** We tested against our own fake built from the docs.
- **The registry push.** Nothing has been pushed.
- **The official smoke result.**

**Guesses the docs don't settle:**
- The question step probably arrives as a repair task, since only repair may comment. Our agent answers with one comment and ends without opening a PR.
- We assume tool calling works for `gemini-4-hydrogen` through the OpenAI-compatible gateway. Only a live run can confirm it.

## 5. Tonight

1. **Publish.** One person with GitLab registry access does this before 23:59:
   ```sh
   docker login <registry host>
   sh scripts/release.sh '<root image path>' week-03
   ```
   Copy the root image path from GitLab: Deploy → Container registry. Use the root image, with no `/agent` suffix. The script rebuilds, reruns every check and pushes. It then confirms the registry copy is `linux/amd64` with a numeric user and no attestation manifests. **Post the printed `Digest` in the group chat.**
2. **Optional check first** (about 1 minute with Docker running): `sh scripts/check.sh`.
3. **If anyone gets the development model key:** run `python3 -m devtools.smoke --live-model --scenario implement`. It needs `MODEL_BASE_URL`, `MODEL_API_KEY` and `MODEL_NAME` set in your shell, and spends real budget from that key. Never commit the key.
4. **Friday:** run the same release command with `week-04`.

## 6. Questions for staff

1. What does the smoke test's question step look like: a repair task whose review asks a question? Is a single comment the expected answer?
2. Does a `claim_issue` call that returns 409 count toward "every tool at least once"?
3. Is discovery enabled in tonight's smoke test?
4. Where is the promised development key, and which gateway URL and model name do we test with?

## 7. Getting the code into GitLab

The course grades MRs and reviews per person, so don't push everything to `main` in one commit. Split it into MRs by area (agent loop, transport, verification, container and scripts, tests). Each of us should own an area we can explain, and review each other's MRs. Add your own `ACTIVITY.md` entry each week.
