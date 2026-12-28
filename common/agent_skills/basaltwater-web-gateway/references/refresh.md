# Refresh an existing development route

For an authorized checkout change, refresh the existing site yourself.
A review alone leaves it untouched.

```bash
basaltwater-web routes --project . --json
basaltwater-web routes --json
```

`routes --project .` lists owned copied sites, supervised previews and linked
forwards recorded for this exact checkout. In a worktree, or when checking
older routes published without checkout provenance, inspect the unfiltered
`routes --json` output and private project notes (`basaltw agent memory list --project . --json`).
Names can repeat across kinds; match checkout, owner and upstream or
publication record. Absence on this VM does not rule out a separate LAN host;
report clearly what was checked. Preserve configuration and runtime data.

| Route | Action |
| --- | --- |
| Hot reload | Verify a changed resource through the existing HTTPS URL. |
| [Supervised preview](previews.md) | Build first if the command runs a compiled binary. `basaltwater-web preview restart NAME --wait 60 --json` reruns the saved command. |
| [Forward](forwards.md) | Check `routes[].user_unit` (or link one with `basaltwater-web forward link NAME --project . --user-unit app.service --json`). Confirm `systemctl --user show UNIT -p WorkingDirectory`, rebuild if needed and restart only the matching user service. |
| [Copied site](static-sites.md) | Check freshness with `basaltwater-web site status NAME --json`. If an older receipted site lacks checkout provenance, bind it once with `basaltwater-web site link NAME --project . --json` (no rebuild). When `refresh_ready` is true, run `basaltwater-web site refresh NAME --json` to rebuild (when recorded), republish with the original profile/options and verify served HTTPS bytes. For `--no-build` sites, run the project's packaging step first. |

Check activity and the changed behavior. Inspect scoped logs if needed.
Read `routes[].client_url` for another device. Verify that exact address.
The `site url`, `preview url` and `forward url` commands print text only.
Use [the client resolver](forwards.md#share-a-client-link) on forwards.
Report failures or missing access. Leave the site running.
