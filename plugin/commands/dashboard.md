---
description: Open the read-only CPersona dashboard for this memory store in the browser
---

Open the CPersona dashboard for me now, in my browser:

1. Call CPersona's `open_dashboard` tool with `open_browser: true`.
2. If the result says `"opened": true`, the page is already open: tell me so in one line.
3. Otherwise, open it in my browser yourself, right away, without putting the `url` on a command line: other accounts on this machine can read a command's arguments. Make a folder only I can read with `mktemp -d`, write a file `open.html` in it with your file-writing tool, not through the shell, holding `<meta http-equiv="refresh" content="0;url=URL">` with the returned `url` in place of URL, and open that file with this machine's command: `open "<folder>/open.html"` on macOS, `xdg-open "<folder>/open.html"` on Linux, `start "" "<folder>/open.html"` on Windows. A link from a remote server opens once and only for ten minutes, so do not wait for me to click it. Then tell me in one line that it is open.
4. Only if you cannot do that here, give me the `url` as a link I can open, and do not pass it to a command.

Do not check the page by looking at my screen or my browser, or by fetching the `url` yourself: a remote link opens once, so loading it to check uses it up, and what is on my screen is mine to look at. Opening it is the whole task.

If the tool is not available, tell me why: the server registers it when CPersona runs on this machine (the stdio transport) with `CPERSONA_DASHBOARD` on, or on an HTTP server with `CPERSONA_DASHBOARD_REMOTE` on and `CPERSONA_DASHBOARD_PUBLIC_URL` set.

The tool is deprecated and goes in CPersona 2.7. Tell me in one line that I can open the dashboard myself, without you: `cpersona dashboard` in a terminal opens the database CPersona used last, and `cpersona dashboard --install-shortcut` makes a desktop shortcut for it.
