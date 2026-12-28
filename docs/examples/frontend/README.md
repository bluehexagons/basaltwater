# Lowwater field log

Copy this directory, including its dotfiles and lockfile, to start a small
static site. Choose Node 24 with the project's version manager. The app uses
browser modules and relative asset URLs so it also works below a path prefix.

```bash
npm ci --ignore-scripts
npm run check:ci
npm run build
basaltw manifest rehearse --component site --mount /guide/
```

The CI script runs oxfmt in check mode, oxlint, strict TypeScript and
`node --test`. Use `npm run format` to apply edits. Tests import erasable
TypeScript directly with Node. The build compiles modules to `dist/` and
copies the HTML and CSS there. Build from a clean checkout for release.
Rehearsal requires local nginx. `basaltw manifest ci` runs the same install,
build and checks in a trusted checkout.

With the built site running in your authorized preview, substitute the actual
URL and exercise the filter with the keyboard and pointer.

```bash
basaltw agent browser check-page http://127.0.0.1:4173/ --plan web-checks.json
```

Change the case names, ready selectors and outcomes alongside your UI. Review
the manifest's domain, paths and build hooks before deploying. See the
[web development guide](../../agents/web-development.md) for release checks.
