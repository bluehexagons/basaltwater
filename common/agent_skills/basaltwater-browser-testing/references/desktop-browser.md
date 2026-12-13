# Desktop browser

Follow session rules and check the installed desktop skill. On XRDP check
`basaltw desktop status` and `basaltw desktop doctor`. Honor human pause.
Use managed display access and preserve unrelated windows. Native KDE
requires its own grant.

1. Find the application with `basaltw agent manifest . --application firefox-esr --json`.
   For an isolated XRDP profile use the command below. Other options include
   `chromium` and `librewolf`. Use an existing profile only within scope.
2. Get the launch PID with `basaltw desktop develop status TASK_ID`.
   Inspect that window. Reacquire a separate file picker's window receipt.
   Check extensions for blocked requests, even on fresh profiles.
3. Verify the page. Pixel evidence leaves DOM and network behavior open.
   Collect downloads, close the owned browser and run
   `basaltw desktop develop cleanup-browser TASK_ID` after exit.
   Use `--include-downloads` only for disposable files. Keep the session running.

```bash
basaltw desktop develop browser --browser firefox-esr --project REPOSITORY --url URL --json
```
