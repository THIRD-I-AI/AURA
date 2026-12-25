---
name: determinism
description: Turn a mistake an agent made into a check that fails the next time (a type, a lint rule or a test). Use it when the user corrects you on something the code can show, or when a kind of bug comes back.
argument-hint: "[the mistake; without it, the last correction]"
---

# Make the mistake impossible

A sentence in CLAUDE.md costs tokens in every session and can be overlooked. A check costs nothing until it fails, and
then it says what to do. So do not only fix the mistake: build the check.

The mistake: $ARGUMENTS (if empty, the last thing the user corrected in this conversation).

1. **Name it** in one sentence, as something that can be seen in the code. `grep` `docs/BUG_REGISTRY.md` for earlier
   cases and name them in the check: they tell the next reader why it exists.
2. **Pick the first of these that can see it:**
   1. A type. TypeScript: a union, a required field, `T | null`. Python: a Pydantic model where the data comes in.
   2. A rule that exists already: `frontend/eslint.config.js`, `[tool.ruff.lint]` in `aurabackend/pyproject.toml`.
      List single rules, not a whole family.
   3. A pattern in the source. Frontend: `no-restricted-syntax` in the ESLint config. Backend: a function in
      `aurabackend/tests/test_code_rules.py`, which reads every module's syntax tree.
   4. A test of behaviour, when only running the code shows it.
   5. Something the code cannot show, such as a command or a git habit: the script, CI job or hook where it happens.
3. **Write it and see it fail** on the code with the mistake in it. The message names the place and says what to write
   instead. A check that never failed proves nothing.
4. **Run it on the whole tree.** Every other place it finds is the same mistake: fix it, or stop and ask when that is
   more than a few lines each. A place that has to differ goes into an allow-list with its reason. If the check reports
   correct code, make it narrower.
5. **Delete the sentence it replaces** in `CLAUDE.md`, `.claude/rules/` or your memory.
6. **Tell the user** which check it became, what it found, and what it cannot see.

Do not build a check for taste, for something that happened once and cannot do harm, or when it would need exceptions
all over the tree. Say so instead.
