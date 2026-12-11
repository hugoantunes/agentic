# Plan check

Run with `--plan <file>` only. It belongs to `local-review`, not to the shared
`pr-review/review-rules.md`, so `pr-review` and review-watch never read it.

The plan is the approved spec for the change, like the ticket. Read its `## Tests`,
`## Decisions` and `## Out of scope`, and the sections that describe the change. A decision that
names a planned test, or states the value it asserts, wins over `## Tests`. Any other
contradiction between `## Tests` and the rest of the plan means the plan looks wrong (step 4).

After `code-review` returns, check each planned test yourself:

1. List the items of `## Tests`: the test file, the test name when the plan gives one, what the
   test asserts, and its kind: new, changed, deleted, or unchanged on purpose. Line numbers in
   the plan are hints, because code moves.
2. Find each item in the `files:` root and read the test's body.
   - New or changed: it is in the named file, and the diff adds or changes it.
   - Deleted: it is gone.
   - Unchanged on purpose: the diff doesn't touch it.
3. A new or changed test asserts what the plan says:
   - it calls the planned code, not a mock or stub of it;
   - it checks the planned values (status code, message, arguments, call counts) exactly: an
     equality, not an inequality or a containment check; an exact-call assertion with its
     arguments, not "was called"; the error's type and message, not any error;
   - it checks every condition the item names: "raises Forbidden, and X is not called" needs
     both assertions;
   - it runs: it isn't skipped or marked to fail, and its file, class and name match the
     runner's discovery rules;
   - it exercises the change: when the outcome it asserts is new (the base produces something
     else), trace it against the code at the prep's base ref; it must fail there. A test that
     guards a boundary or behavior the base already has (no discount below the threshold, an
     unchanged pin) may pass on the base.
4. A planned test that is missing, weaker than the plan, never runs, or asserts a new outcome
   yet passes on the base is a **Must fix**, category `plan-tests`, citing the plan item as
   `<plan file>:<line>`. Anchor it at the test's line, or, for a missing test, at the changed
   line the test should cover. When the plan looks wrong, so the code can't meet both a planned
   test and the rest of the plan, it is **To confirm**, kind `intent`, asking whether to change
   the code or the plan. That holds even when the test already follows the rest of the plan:
   the user approved the plan, so only the user amends it.
5. In `## Checked and clean`, give the count: `planned tests: <n> of <m> as planned`.

## Tests outside the plan

The diff can add or change tests the plan doesn't list: the developer's extra tests, and tests
written for findings, CI failures or review comments. Check each one, and each test this run
adds for its own fixes:

1. It meets step 3 above, with "what the plan says" read as "the behavior its name and body
   claim".
2. It asserts something no other test asserts. Read the tests of the same code, in the diff and
   in the files it touches. A test is redundant when another test already makes the same
   assertion on the same inputs, or when removing it would let no wrong behavior pass.
3. A test that fails step 3 is a **Must fix**, category `test-coverage`: strengthen it until it
   fails against the broken or base code. A redundant test is **Optional**, category
   `test-coverage`: delete it, or merge its one new assertion into the test it repeats. Never
   delete or merge a test the plan lists.
4. In `## Checked and clean`, give the count: `other tests: <n> checked, <m> redundant`.
