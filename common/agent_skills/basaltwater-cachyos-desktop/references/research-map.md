# Keep local research separate from private runs

A [single brief](research-workspace.md) works on its own. For multiple
games, apps or case families, put an optional `research.json` at the root
of your own folder. Pick a stable workspace ID. Give each subject a brief
and optional ordered references with your own procedures and settings.
A plain directory and a Git checkout work the same way.

```json
{
  "schema_version": 1,
  "workspace_id": "personal-lab",
  "subjects": {
    "editor": {"brief": "editor/PLAN.md", "references": ["cases/export.md"]},
    "puzzle": {"brief": "puzzle/PLAN.md"}
  }
}
```

Use 1–64 ASCII letters, digits, dots, underscores or hyphens for IDs.
Start with a letter or digit. The map allows 128 subjects in 64 KiB.
Use up to 15 references per subject. Each selected file must be a regular
nonempty UTF-8 `.md` or `.txt` file up to 1 MiB under the map directory.
Use canonical relative paths without links or parent components.

## Select and review

```fish
basaltw desktop evidence workspace ./research.json --subject editor --json
```

Only the selected documents are read. Basaltwater runs no project code,
searches no ancestor directories for instructions and starts no application.
Review the returned paths in order. Use `desktop instructions` with each
digest and follow the paging instructions. Reading bytes for a digest
does not establish what a controller has seen. Keep role-specific and
withheld material separate. A map grants no permissions.

`selection_sha256` binds the workspace and subject IDs, relative names,
order and exact bytes. It captures local edits between commits and works
without Git. An edit to an unselected subject does not change it.

## Bind private storage once on this host

Choose a new directory in a private parent you own (mode 0700) outside
the project and Git. Use the same store for all subjects in the map.

```fish
basaltw desktop evidence workspace ./research.json --subject editor \
  --bind-store /absolute/private/lab --json
basaltw desktop evidence workspace ./research.json --subject editor \
  --store /absolute/private/lab --json
```

Only the first command creates the store. It keeps a private marker for
the workspace ID, directory locations and identities. Supply the store
explicitly. Copying or moving either directory requires a fresh binding.
Preserve old stores. Their ledgers remain readable by exact path.
A missing store leaves local research readable and says nothing about a
previous attempt's outcome.

## Start or find a specific attempt

Substitute the reviewed selection digest. Use the returned `artifact`
for all [run checkpoints](research-workspace.md#close-the-review).

```fish
basaltw desktop evidence run start --research-map ./research.json --subject editor \
  --store /absolute/private/lab --selection-sha256 DIGEST \
  --run-id export --attempt-id width-1 --phase review --json
basaltw desktop evidence workspace ./research.json --subject editor \
  --store /absolute/private/lab --run-id export --attempt-id width-1 --json
```

Start rechecks the selection, then snapshots the exact files and ledger
together. The store reserves one directory per subject, run and attempt.
An existing directory prevents another start with those IDs. Never use a
different ID to bypass an unresolved attempt or reset a time limit.

Lookup only locates the directory. For `present`, open its `run.json`
with `desktop evidence run show`. Inspect `workspace.verified` and each
file state. The check uses fixed private copies even if working files have
changed or disappeared. A missing or changed copy leaves the clock intact.
For `incomplete`, preserve the directory and reconcile the interruption.
For `absent`, check other stores and handoffs before concluding that no
attempt was made. No lookup resumes an application or transfers control.
