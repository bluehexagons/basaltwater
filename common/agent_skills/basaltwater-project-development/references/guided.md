# Guided project change

Use a single failing case to learn the path through the system. For example,
a job appears twice when someone retries after a timeout.

1. **Locate the first wrong result.** Reproduce with a disposable fixture.
   Check whether two records exist or one appears twice. Trace the user
   action through its handler, storage and renderer. Read the nearest tests.
2. **Name the invariant.** Retrying one accepted request should retrieve the
   same job. A deliberate second submission with the same content should
   create another job. These two checks rule out deduplicating by content.
3. **Prove the gap.** Simulate a lost acknowledgement after the write.
   Check the resulting count and returned identity. If the test passes,
   check queue replay and rendering before touching storage.
4. **Fix at the owner.** For a duplicate write, carry the same request key
   across retries. Bind it to caller and intent and store the result atomically
   with the mutation. Test overlapping requests and changed input for the
   same key. For a display bug, fix the list merge and leave storage alone.
5. **Verify from the outside.** Run the focused regression, affected caller
   tests and normal project checks. Confirm retry and deliberate resubmission
   through the user workflow. Report what was simulated and any gap.

For regression tests, try to break your own suite. Pick a plausible faulty
implementation that passes the obvious example. Vary a contract boundary
(empty or distinct but similar values), interleave unrelated work and
choose data where accidental sorting would change the result. Check public
types, order and later behavior after failure. Test only promised behavior.
