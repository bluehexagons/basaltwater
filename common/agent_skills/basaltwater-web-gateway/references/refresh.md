# Refresh an existing development route

For an authorized checkout change, refresh the existing site yourself.
A review alone leaves it untouched.

```bash
basaltwater-web routes --json
```

Match checkout, owner and upstream or publication record. Names can repeat.
`routes --project .` shows only supervised previews for this checkout,
omitting forwards and copied sites. Preserve configuration and runtime data.

| Route | Action |
| --- | --- |
| Hot reload | Verify a changed resource through the existing HTTPS URL. |
| [Supervised preview](previews.md) | Build first if the command runs a compiled binary. `basaltwater-web preview restart NAME --wait 60 --json` reruns the saved command. |
| [Forward](forwards.md) | Confirm the upstream with `systemctl --user show UNIT -p WorkingDirectory` and inspect its command privately. Rebuild if needed and restart only the matching user service. |
| [Copied site](static-sites.md) | Rebuild and republish the same site with the original profile, build mode and export settings. Compare the served bytes with the intended output. |

Check activity and the changed behavior. Inspect scoped logs if needed.
Use `basaltwater-web preview url NAME` or `basaltwater-web forward url NAME`
for the live address. For another device verify the exact `client_url`.
Use [the client resolver](forwards.md#share-a-client-link) on forwards.
Report failures or missing access. Leave the site running.
