# Working with issues

- [File an issue](#file-an-issue)
- [Issue commands](#issue-commands)
- [Decide whether it is worth doing](#decide-whether-it-is-worth-doing)
- [While an agent works](#while-an-agent-works)
- [Review and merge](#review-and-merge)
- [Feedback and self-improvement](#feedback-and-self-improvement)

The states an issue moves through are shown in the
[issue lifecycle](../README.md#issue-lifecycle). Which buttons you see depends on
your [permissions](users.md#roles-and-permissions).

## File an issue

Use the **New issue** form in the web UI, or the command line:

```bash
factory issue create --target project --title "Login button ignores Enter key" --body "Pressing Enter on the login form does nothing."
```

`--target` is a `[targets.<name>]` from the configuration. Issues created from
the command line always start as `proposed`. In the web UI, a user who may accept
issues can also create one as `accepted`.

Agents act on what the issue says, so write what is wrong or wanted, and how you
would tell that it is fixed.

## Issue commands

```bash
factory issue list
```

```bash
factory issue list --target project
```

```bash
factory issue show --target project --id 0001
```

```bash
factory issue comment --target project --id 0001 --body "Only in Firefox."
```

```bash
factory issue edit --target project --id 0001 --title "Login button ignores the Enter key in Firefox"
```

`factory issue edit` takes `--title`, `--body` or both, and works only while an
issue waits for a human (`proposed`, `needs_info` or `blocked`). The title is
fixed once the issue has a branch. Accepting, rejecting and merging are done in
the web UI only.

## Decide whether it is worth doing

A `proposed` issue gets an advisory note from the Triage agent: whether it looks
like a duplicate, whether it can be reproduced, and how large and risky it is.
Triage does not decide.

On the issue page, **Accept** it or **Reject** it with a reason. Acceptance is the
first human gate, and the orchestrator then picks the issue up. If the title,
description or comments by people changed after you opened the page, accepting is
refused, so that you accept what you read.

Accepted work that has not started yet can be withdrawn with **Cancel issue**.

## While an agent works

The agent is asked to post its plan as a comment first. It works on a branch
named `agent/<id>-<slug>` and runs the target's tests. Follow it on the **Runs** page,
which shows the transcript, tokens and cost.

| The issue is | What happened | What you do |
|---|---|---|
| `in_review` | The tests passed and the branch was pushed | [Review it](#review-and-merge) |
| `needs_info` | The agent has a question | Type the answer and press **Answer and re-queue** |
| `blocked` | The run failed or was stopped | Read the failure on the issue, fix the cause, press **Re-queue** |

To stop a run, press **Stop run** on its page. It ends after its current step. To
stop all new work, press **Pause** on the **Controls** page.

## Review and merge

**Review the change** opens the diff against the main branch, the test output,
the advisory agent review, any artifacts, and a warning for each change to a
protected path. Then:

- **Approve & merge** merges exactly the commit you looked at. If the branch has
  moved since, you are asked to review again. The factory merges onto the current
  main branch, runs `test_cmd` again, and only then updates main.
- **Request changes** sends your comment back to an agent, which continues on the
  same branch.
- **Reject** closes the issue, with a reason.

A failed merge leaves the issue in review and shows why. If the branch conflicts
with main, use **Request changes** to have an agent resolve it.

A merge into the `factory` target can be [deployed](deployment.md)
automatically.

## Feedback and self-improvement

Agents can report friction as they work, such as a confusing tool or missing
context. It is listed on the **Feedback** page, where you can also add your own
with **Add feedback** or dismiss items.

The Retro agent reads that feedback and the runs since its last pass, and files
improvement issues as `proposed`. They wait for your decision like any other
issue. To get a feature the factory lacks, file an issue against the `factory`
target.
