# The dashboard

> **Applies to: CPersona {{ version_line }}.**

`cpersona dashboard` opens a read-only page of a store in the browser: an
overview of what it holds and when it was written, with the five memories stored
last and the five recalled most (a memory never recalled is not listed there),
the logical directory as a
tree (agent, project, channel, year, month), a list you can narrow by folder,
month and text, and each memory in full with how it is split into nodes and
blocks.

```bash
cpersona dashboard                                 # the database a CPersona server opened last
cpersona dashboard --db ~/.claude/cpersona.db      # or: uvx cpersona dashboard --db …
cpersona dashboard --list                          # the databases CPersona servers have opened
cpersona dashboard --stop                          # stop the dashboard of that database
cpersona dashboard --install-shortcut              # a desktop shortcut that opens it
```

- **From a terminal or a shortcut**: `cpersona dashboard` opens the database
  `--db` or `CPERSONA_DB_PATH` names, else the one a CPersona server opened last:
  each server notes the database it opens in `~/.cpersona/stores.json` when it
  starts (owner-only; `CPERSONA_DASHBOARD_STORES_PATH` moves it). It listens on
  port 48700 and runs until `cpersona dashboard --stop`. Run
  again for the same database, it starts nothing and opens the running one; a
  port held by another database or program is reported, and `--port` picks
  another. The browser signs in with a one-time code for a session cookie, so a
  bookmark or the installed app opens the page again while the dashboard runs.
  The session ends when the dashboard stops; after a restart, open it from the
  shortcut or `cpersona dashboard`, which signs the browser in again. A browser
  sends the cookie to every program on 127.0.0.1, whatever its port, so on a
  machine other people log in to, stop the dashboard when you are not using it.
  `CPERSONA_DASHBOARD_STORES=false` stops the servers' notes.
- **Where the page's data comes from** (2.7): the dashboard asks the store's
  [local service](LOCAL_SERVICE_DESIGN.md#the-read-api) for every answer rather
  than opening the database file, so its status page shows the service's own
  check. It joins the service running for the store, whatever its settings. When
  none runs, it starts one with the settings the store's last service ran with,
  which each local service notes in `stores.json` beside the path: a terminal has
  none of the settings an MCP client gives its server, and a service started
  without them would refuse the clients that come after it until it stops. With
  no settings noted (no AI app has used the store through its service yet), it
  starts no service and reads the file itself, read-only. The settings include API keys, so the
  list is used only when it is your own private file; otherwise the dashboard
  stops and says how to fix it (`chmod 600`). Left open past the service's idle
  stop, the page starts the service again on its next read, with the settings
  noted by then. With
  `CPERSONA_LOCAL_SERVICE=off` the dashboard reads the file itself.
- **A shortcut, and an app**: `cpersona dashboard --install-shortcut` makes a
  shortcut that opens that database's dashboard with a double-click: on Windows
  on the desktop and in the Start menu (pin it to the taskbar from there), on
  macOS an app in `~/Applications` with a link on the desktop (drag it to the
  Dock), on Linux an entry among the applications and on the desktop.
  `--remove-shortcut` removes it. The shortcut runs the Python CPersona is
  installed in, so install CPersona with `uv tool install` or `pip` for it:
  `uvx` runs from a cache that can be cleared. The page can also be installed
  from the browser as an app (Chrome and Edge; Safari's Add to Dock); its service
  worker passes every request through and keeps nothing in the browser.
- **From your agent** (deprecated; `open_dashboard` is removed in 2.7, and
  `cpersona dashboard` above opens the dashboard without an agent): ask it to open the dashboard. Under the stdio transport the
  server registers `open_dashboard`, which opens the page for the database the
  server already uses and returns the address, so nobody has to look the path up.
  Opened this way the store's status page also shows the server's check, the
  same checks as `check_health` without repairs. The page runs until the server stops.
  `CPERSONA_DASHBOARD=false` removes the tool. Over HTTP it is registered only with
  the remote dashboard on (next item). With the agent plugin, `/cpersona:dashboard`
  asks the agent to open it in your browser: on this machine through the tool's
  `open_browser`, and from a remote server at once, through a file only you can
  read that forwards to the link it returns, so nobody copies a link by hand. The
  link is never passed to a command, whose arguments other accounts can read.
- **On a server people reach remotely** (off by default): with
  `CPERSONA_DASHBOARD_REMOTE=true` and `CPERSONA_DASHBOARD_PUBLIC_URL` set to the
  address people reach the server at, the HTTP transport serves the page under
  `/dashboard/` and registers `open_dashboard` too. Asked by an authenticated
  client, the tool returns a new link each time, which opens once within ten
  minutes; the tool tells the agent to give it to the person, or to open it in
  their browser through a file only they can read, and never to pass it to a
  command. The link's code is after `#`, so no request line, access log or Referer
  carries it: the page sends it once in a header and gets a session cookie for it
  (HttpOnly, Secure, SameSite=Strict, sent only to `/dashboard/`). The session lasts
  30 days and is renewed once half of it has passed, so a bookmark of the page
  keeps working for as long as it is used.
  The address must be https, or plain http on localhost; a browser drops a Secure
  cookie from any other http address, so the tool refuses one. Over HTTP the
  deprecated `open_dashboard` is, for now, the only way to sign in; a way that
  does not need it comes before 2.7.0, which removes the tool.
  - **Who sees what**: only the agents the client's grants let it read. Memories,
    episodes, entities and blocks of any other agent are left out, and so is a
    mention, relation, alias or node that names one of them, so no id of a hidden
    record reaches the page. The server's check, the store's files and the
    calibration values for every agent are shown only to a client that reads
    every agent; an agent's own calibration values to a client that reads it. Without an ACL the holder of the one token sees everything. A
    per-subject connection cannot open it yet.
  - **What it answers**: GET and HEAD only. Everything outside `/dashboard/`,
    the bare `/dashboard` included, still needs the bearer token. The server's
    check runs one at a time: one asked meanwhile is answered `429`, and one that
    fails is reported without its reason, which goes to the server's log.
  - **The read API**: the same switch serves the dashboard's reads under
    `/api/v1/` to a caller with the bearer token, for a program rather than a
    browser, with the same reach as the page
    ([the read API](LOCAL_SERVICE_DESIGN.md#the-read-api)).
  - **The session is the cookie**, signed by the server: it names the client and
    when it ends, and its signature covers the client's current bearer token
    (the server's token without an ACL). A restart keeps it. Replacing the
    client's token, or removing the client from the ACL, ends every session it
    opened; the grants are read from the ACL on every request. The settings'
    *Sign out* drops the cookie in that browser. The signing key is
    `CPERSONA_DASHBOARD_SESSION_KEY` when set, else a file beside the store
    (`<name>-dashboard.key`, owner-only) made on first use; deleting it ends
    every session. Unused links live in the server process, so a restart ends
    them; each client holds at most 20, and past that its own oldest goes first,
    never another client's.
  - **Memory**: pictures computed for the page are cached per set of grants, so a
    server whose clients hold many different grants holds a cache for each.

- **Which database**: the one `--db` names, else `CPERSONA_DB_PATH`, else the
  one a CPersona server opened last, as `~/.cpersona/stores.json` records it.
  There is no fallback to the server's relative default, which would resolve against the
  terminal's directory. If CPersona runs from an MCP client, the path is the
  `CPERSONA_DB_PATH` in that client's server configuration.
- **It writes nothing.** The file is opened with SQLite's `mode=ro`, so a write
  is refused by SQLite itself, and it can stay open beside a running server:
  each page load reads the last committed state. A database whose schema this
  release does not know (newer, or older than schema 19) is refused with a
  message instead of being read.
- **Who can see it**: it listens on 127.0.0.1 only: on port 48700 from the
  command line, on a free port when an agent opens it. The address it prints
  carries a token made for this start after `#`, which the browser never sends in
  a request; the data is answered only to requests carrying it (or, from the
  command line, the session cookie its one-time code opened), only for a Host
  header naming the loopback address, and only to GET. Asking a running dashboard
  for a code, or to stop, takes a proof made with the store's key file, which only
  its owner can read. Another user of the same machine can reach the port but not
  the data. `--no-browser` prints the address without opening it. From the
  command line, the address with the token and the one with the sign-in code are
  printed only to a terminal, or with `--no-browser`: a shortcut starts the
  dashboard without a terminal, and its output may go to a system log other
  accounts can read, so there the address is printed without them. The browser is
  not started with that address on its command line, which other accounts can
  read: it is given a page only its owner can read, which sends it on. A browser
  installed as a snap or flatpak on Linux keeps its own temporary folder and may
  not find that page; open the printed address instead.
- **How it is laid out**: two layouts, chosen in the settings (the gear at the
  foot of the side panel) and kept in the browser. *Standard*, the default, is
  one side panel of the views, grouped under headings (the overview; records:
  memories, episodes and profiles; connections: entities and the network; and
  manage: the store's status and the recall log), over the logical directory; a memory opens in a drawer beside the
  list, so the list does not move. The list behind the drawer is dimmed, and a
  click on it closes the drawer. Under the views, a line names the key that opens
  the command palette: ⌘K on a Mac, Ctrl+K elsewhere. *Tabbed* puts a
  column of icons on the left (the same views in the same groups), a side panel that browses the logical directory or
  searches, and tabs: each memory opens in a tab of its own, and each tab has its
  own back and forward (Alt+← / Alt+→). Switching keeps the memory that is open.
  In both, Ctrl or ⌘ with K, O or P opens the command palette, and a record opens
  with its text first: a line of when and where it was stored sits above the text,
  and its other attributes follow it.
- **Times** are shown in the viewer's time zone, which the settings name at
  their foot. A stored time is read as the moment it names, with its own offset;
  one stored without an offset is read as UTC. *Today* and *Yesterday* over the
  list are the viewer's days.
- **Search**, in the tabbed layout's side panel, finds memories whose text holds every word typed,
  and shows the lines that matched. `"a phrase"` matches as written and `-word`
  leaves out memories holding the word. `path:` matches agent/project/channel,
  `agent:` the agent, `tag:` an entity's name or alias that the memory mentions,
  `line:` words that must share a line, and `month:` the start of the record's
  time in UTC (`month:2026-10`). `[locked]`, `[recalled]` and `[vector]` keep memories that
  are locked, have been recalled, or hold a vector; `[project:x]` and
  `[channel:x]` keep that exact project or channel. Aa matches case, and the
  panel's own settings sort the results by newest, oldest or most recalled. A
  search holds up to 16 words, operator values and properties together, in up to
  500 characters, since each word is looked for in every memory; a longer one is
  not run, and the panel says so.
- **The network is of memories**: the newest 5,000 memories, each a point, as a
  notes app's graph view draws its notes (the next item but one), or the memories
  of a folder, a month, an entity or a group of similar memories when a link
  narrows it. Where there are more, it says how many of how many it draws.
- **How it looks**: on a ground that follows the theme (graphite marks on light
  grey, or light marks on a dark background), memories are small plain dots and each
  agent is a flat dot carrying a figure (stripes, a crescent, a ring, dots or
  quarters) chosen from its id, so the same agent looks the same on every load.
  Colour marks only the point pointed at and its lines, or every agent when
  *Colour by agent* is on. Agents are always named; other names appear as the
  view comes closer. In a picture of
  more than 1,000 points the dots are drawn stronger over the lines. The setting
  *Avoid clusters of dots* draws them small and faint instead, with the lines as
  the subject, for people who find dense fields of dots unpleasant to look at.
- **The memories** are drawn as points joined by three kinds of line, each
  of which can be hidden: relations an agent declared (entities a memory
  mentions, and relations between entities and memories); similar content, each
  memory to its 3 nearest memories by stored embedding at cosine 0.55 or more,
  which the server computes and no agent declared; and each agent to its
  memories. A folder's view draws the folder's memories up to the newest 5,000,
  since each one drawn is compared with every other; the nearest neighbours are
  found 1,024 rows at a time, so the
  similarities held at once grow with the folder rather than with its square, and
  the page carries no memory text (a selected point fetches its own). Past 1,000
  points the page sums the push between points by Barnes–Hut and starts with the
  lines from agents to their memories hidden. Nothing is settled before the first
  frame: a picture seen before is drawn where it was left, its new points find
  their place on screen while the rest hold still, and a first view settles on
  screen and is framed as it goes. The server keeps the last picture of each
  folder for each viewer. When the store has changed since, it answers with the
  kept picture at once and computes a new one in the background for the next
  request, so a memory stored a moment ago can be missing from one opening; a
  kept picture is computed again at least every ten minutes. Reading the
  overview starts the whole store's picture in the background, so the network is
  usually ready when it is opened. The page in turn fetches the whole store's
  network as soon as it has opened and keeps the last few networks it fetched:
  opening one draws the kept one at once and fetches it again behind the drawing,
  for the next opening. "See it in the network" on a memory draws that memory and the
  memories reached from it in two nearest-neighbour steps across the whole
  store. Vectors are compared only with vectors of the same width, are held in
  the process serving the dashboard for up to five minutes while the store keeps the same
  rows, and are never sent to the page. A store whose vectors exceed 128 MB is
  read in chunks on each step instead of being held.
- **Points stay where they were left.** A point's first place is derived from
  its id, so the same data is laid out the same way on every load. Where the
  points settled is then kept in the browser, for the 20 pictures opened most
  recently: on the next load they start there, a point added since starts beside
  the points it is tied to, and only the new points move while they settle. The
  positions are kept per database file name and picture, in that browser only.
- **Episodes and entities** are listed and opened as memories are: in the drawer
  in the standard layout, in a tab of their own in the tabbed one. Episodes come
  the latest conversation first, searched in their summaries and keywords; an
  episode shows when the conversation took place, whether its topic was
  concluded, and the entities declared as mentioned in it. Entities come the most
  mentioned first, searched in their names and aliases; an entity shows the
  memories and episodes that mention it and the relations it takes part in, and
  each of those opens from there. A record a relation names that cannot be read
  (outside what the viewer may see, or gone) is named as not found rather than
  shown.
- **Profiles**: each agent's profile, the summary it keeps of its user, in full
  with when it was written and its length against the cap a write is cut to. A
  recall sends an agent's own profile with every answer; one written for a named
  user is marked as not sent. Choosing an agent in the memory list shows that
  agent's profile above its memories.
- **Store status**: what the store's own files say, read without the server: how
  many memories and episodes have no embedding (a vector search cannot reach
  them), the schema, the file's size and last write, whether each index file is
  there, and the calibration file's values (the threshold and gates for every
  agent and for each; a gate stored without a value is marked). Opened by an
  agent, it adds the server's check, notes included.
- **Recall log**: the recalls and reconstructs a server recorded with
  `CPERSONA_RECALL_LOG=true` (off by default; see [Configuration](configuration.md)),
  newest first. One opens on what it returned and how that was formed: the
  candidates each search found, the merged order, which the quality gate dropped
  and why, and what was cut at a score drop or by count, each with the start of
  the record it names. The page reads the log as recorded and never re-runs a
  recall, so it shows what the agent received. A memory opened in the drawer
  offers the recalls whose trace names it, and the filter takes a reference
  (`mem:12`) as well as query text. A viewer of a shared server sees only the
  rows of the agents they read.
- Nothing is edited from the page. The server's check appears only when an agent
  opened the page: started from a terminal, the dashboard cannot judge it from
  the file alone.
