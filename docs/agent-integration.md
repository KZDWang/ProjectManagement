# Agent integration

DevStatus answers a host's request on demand. The host chooses when to refresh, what to show the model and when to ask the user for a decision. No background process observes chat sessions.

## One request

After [setting up the examples](getting-started.md), send one JSON object on standard input.

```sh
printf '%s\n' '{"request":"resume reports T-01 [spec]"}' | ./project-work ask
```

Use an explicit project, change ID and, when necessary, an object in square brackets. Supported English read intents include `resume`, `status`, `next step`, `inspect`, `check` and `review`. Mentioning adoption or deployment cannot grant permission.

Check the returned project, change, object and status. Stop on a mismatch, error, `NEEDS_CLARIFICATION` or `REVIEW_REQUIRED`. Respect the owner's decision, limits, pending attempts and strict result even if the request was answered successfully.

## Poll without appending a growing transcript

Run this Python example from the checkout root after setup. The child accepts one JSON line per request. Keep one slot per serial consumer.

```python
import json
import subprocess
from task_context import AgentSlot

slot = AgentSlot(current=True)
with subprocess.Popen(
    ["./project-work", "ask-loop"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    text=True, encoding="utf-8",
) as child:
    def exchange(line):
        child.stdin.write(line)
        child.stdin.flush()
        reply = child.stdout.readline()
        if not reply:
            raise RuntimeError("DevStatus closed the stream")
        return reply

    for _ in range(2):
        changed = slot.refresh("resume reports T-01 [spec]", exchange)
        answer = json.loads(slot.context)
        scope = answer.get("scope", {})
        if (answer.get("status") != "ANSWERED"
                or (scope.get("project"), scope.get("change")) != ("reports", "T-01")
                or answer.get("object") != "spec"):
            raise RuntimeError("Review the requested scope")
        print(changed, answer["strict"], answer["next_step"])
```

On unchanged input, the second refresh can return `False`. The slot holds the previous verified JSON string. Put its current value in one place in each new model request. Discard the selection on an exchange error. A new process starts cold.

The client sends a request digest and a fresh poll ID. The server acknowledges an unchanged answer only when the prior digest, current digest and consumer's digest agree. A different request or lost state requires a replacement. The server recomputes the answer before acknowledging it.

## Evidence that exceeds a reply

Normal task replies have a 32 KiB budget. The reader prioritizes controls and current evidence. `omitted` includes filtered history, while `context.dropped` refers to rows omitted for space. `FETCH_EVENT` marks a pointer. Use the full view when necessary.

- **Single event** — send `{"id":"s1","head":"<source.head>"}` to `./project-work PROJECT CHANGE event`. Substitute a visible ID and the current journal head. Reopen the task if the head changed.
- **Segmented read** — start a separate read-only `ask-loop` stream with `{"request":"resume reports T-01 [spec]","segments":true}`. For a current eligible pointer, send `{"fetch":"s1","cursor":"<segments.cursor>"}` on the same stream. Use the latest cursor each time.
- **Validation** — check the scope, opening, source, head, byte ranges, total length and digest. Concatenate UTF-8 chunks only for the same event. A partial event, expired cursor, revoked permission or changed version requires another review. Never present an incomplete event as complete.

A segment sequence includes the first reply and allows at most eight calls, 32 KiB input, 128 KiB output and 120 seconds. Full journal views use a separate interface and can be much larger.

## Retention

Default requests forbid capture. The loop accepts only read-only requests. A single `ask` call can include `"retention":"ALLOW_CHECKS"` when the owner has allowed recording a recognized check. It records computed observations, with no authority to adopt a document or execute an action. A free-form prompt is never sufficient authority for a write. Use the [explicit journal commands](cli.md) for deliberate changes.
