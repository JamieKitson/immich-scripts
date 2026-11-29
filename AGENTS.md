# AGENTS.md

Guidance for AI agents (and humans) writing scripts in this repository.

## Persist work to disk as the script runs

Scripts here often run for a long time against large Immich libraries and may be interrupted at any point (Ctrl+C, crash, network failure, machine sleep, closed terminal). **Never hold results only in memory and write them out at the end.** If the script is stopped, all of that work is lost and has to be redone.

### Rules

- **Write incrementally.** Save each result (or small batch of results) to disk as soon as it is produced, not after the whole run completes.
- **Flush every write.** Flush (and where it matters, `fsync`) after writing so data survives an abrupt kill, not just a clean exit.
- **Append-friendly formats.** Prefer formats that can be appended safely, such as JSON Lines (`.jsonl`), CSV rows, or one file per item, over a single JSON document that must be rewritten in full.
- **Make runs resumable.** On startup, read any existing output and skip work that is already done, so re-running the script continues where it left off rather than starting over.
- **Write atomically when rewriting a file.** If a file must be replaced as a whole (for example a state or checkpoint file), write to a temporary file in the same directory and rename it over the original, so a crash never leaves a half-written file.
- **Handle interruption.** Catch `KeyboardInterrupt`/`SIGINT` (or equivalent) and make sure buffers are flushed and files closed before exiting. Use `try/finally` or context managers so this happens on errors too.
- **Don't discard partial output on failure.** If an item fails, record the error and carry on (or stop cleanly) while keeping everything already saved.

### Example pattern (Python)

```python
import json
import os

def load_done(path):
    done = set()
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                done.add(json.loads(line)["id"])
    return done

done = load_done("results.jsonl")

with open("results.jsonl", "a", encoding="utf-8") as out:
    for asset in assets:
        if asset["id"] in done:
            continue
        result = process(asset)
        out.write(json.dumps(result) + "\n")
        out.flush()
        os.fsync(out.fileno())
```

### Checklist before finishing a script

- [ ] Results are written as they are produced, not at the end.
- [ ] Output is flushed after each write.
- [ ] Re-running the script after an interruption resumes instead of restarting.
- [ ] Stopping the script mid-run leaves valid, usable output on disk.
