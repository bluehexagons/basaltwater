# T3 visual replies

[Topic index](t3-workflows.md)

## Visual replies

For a chart, comparison, diagram, or interactive explanation that communicates
the result better, build self-contained HTML with inline styles and scripts.
Call `html_preview`, inspect the screenshot and console output, fix relevant
errors, then publish with `html_render` using the measured content height and
the live tool's theme/layout rules. Check a narrow viewport when relevant.
Follow the session's instruction for the accompanying final reply.

In 0.1.14 both tools require Full access to read an absolute `.html` path or
embed an image from a local path. In other modes, pass inline `html` and
include authorized images as `data:` URLs. Follow the live schema and retain
the file when an export is useful. A file on disk alone does not publish an
inline result.

An image linked in a reply loads from its original path each time the thread is
viewed. If the file is gone, the thread shows **Image unavailable**. Save images
for the user in a lasting private folder, not in scratch or a temporary
directory, and leave them out of your cleanup. `basaltw desktop screenshot`
without `--output` already saves to `~/Pictures/basaltwater/`. Copy images from
other tools there before you link them.

Remote URLs remain remote dependencies. Exclude private material from the
page. The sandboxed page is a thread artifact: it does not deploy a site,
provide a backend, or verify a real application's behavior. For requested
product changes, implement and test the actual project. For exportable or
publication-quality plots, retain the normal standalone artifact too.

`html_preview` uses T3's own headless Chrome, shared with its server browser.
An initial browser download is preparation, not an unavailable viewing client;
follow the returned retry guidance. Missing host libraries, fonts, or sandbox
support need the browser skill's host-setup route. Do not install another
automation stack or disable the sandbox to repair an HTML preview. If preview
is unavailable, report that validation gap; publishing itself does not require
Chrome. Independent terminal tasks do not inherit these tools or rendered pages.

[Visual replies](https://github.com/pingdotgg/t3code/blob/v0.1.14/docs/user/html-renders.md)
· [HTML tool permissions](https://github.com/pingdotgg/t3code/blob/v0.1.14/apps/server/src/mcp/toolkits/html/handlers.ts)
