# Moving the riddle threads to the manager (draft, not applied)

Nothing here has been applied. The skills, MCP config and `answers.md` are the owner's files. Do each step only after the owner says yes.

## Order

1. Run the import and `verify`. Keep using `answers.md` as today.
2. Run `serve`, open the UI, and check a few riddles against what you know.
3. Generate `answers.md` from the manager: `python3 -m riddles export-answers-md` writes `<home>/exports/answers.md`. Compare it with the real file. Copy it over only when you are happy (the old file is the backup).
4. Turn on the vault, start `serve`, create a video-thread token and add the MCP entry (see `docs/riddle-manager.md`) to the thread's config. The thread talks to `serve` over HTTP and never gets the passphrase.
5. Update the skills (below) one at a time.
6. Optional: export the cast JSON with `export-cast-json --series t|e` and point `scripts/riddle_variety.py` at the export.

## Skill changes (proposal)

| Skill | Today | After |
|---|---|---|
| `horror-riddle-video`, workflow step 2 | "Save the answer to `~/riddle-videos/answers.md`" | "Create the riddle in the manager (UI or `create_riddle`). The answer stays in the manager." |
| `riddle-video-t3-runbook`, pick a riddle | read `answers.md` | `next_riddle`, then `get_prompt_safe_riddle` for the line and cast |
| Checklist "answer in any prompt" | read the answer and compare by eye | `check_text_for_leaks` on every prompt and caption (positions only, never the term) |
| After a render or post | edit `status.md` by hand | `record_episode`, then `mark_posted` |

The thread never needs the answer. If a thread asks for `get_answer`, that is a sign the process drifted.

## Rollback

Stop `serve`, remove the MCP entry, restore the old `answers.md`. The manager folder can stay or be deleted. Nothing in `~/riddle-videos/` is changed by the manager unless you copy an export over it.
