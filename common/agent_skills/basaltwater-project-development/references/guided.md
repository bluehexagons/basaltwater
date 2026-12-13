# Regression examples

## Retrying a write

After a timeout, compare stored records with rendered rows. Simulate a lost
acknowledgement after commit. A retry should return the accepted job's ID.
An intentional second submission with identical content should create a new
job. For duplicate writes, bind the request key to caller and intent. Store
the result atomically with the write. Test overlap and changed input. For a
display-only duplicate, check replay and list merging.

## Testing a boundary

Choose inputs that force two plausible implementations to disagree. For a
threshold alert, try just below, at and just above the cutoff through the
public caller. Distinguish a valid zero from missing data. A full disk with
zero free bytes should alert even when an unknown capacity would not.
For a calculation, try a large input with a small, valid final result.
Check that the test fails with the suspected bug and passes after the fix.
