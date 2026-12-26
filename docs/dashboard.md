# The dashboard

> **Applies to: CPersona {{ version_line }}.**

> **Maintenance only.** The dashboard gets security fixes and follows the read
> API, and gains no new pages or features. A desktop app will replace it. Once
> the app can be installed and does what this dashboard does, remote servers
> included, `cpersona dashboard`, `cpersona dashboard --remote` and the
> `open_dashboard` tool open the app instead, or say where to get it, and this
> web dashboard is removed with its browser sign-in
> ([Upgrading to 2.7](upgrading-to-2.7.md)).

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
cpersona dashboard --install-shortcut              # a desktop shortcut that opens it
```

- **From a terminal or a shortcut**: `cpersona dashboard` opens the database
  `--db` or `CPERSONA_DB_PATH` names, else the one a CPersona server opened last:
  each server notes the database it opens in `~/.cpersona/stores.json` when it
  starts (owner-only; `CPERSONA_DASHBOARD_STORES_PATH` moves it). The store's
  [local service](LOCAL_SERVICE_DESIGN.md#the-dashboard) serves the page (from
  2.7.0a2): the command finds the service, or starts it, asks it for a one-time
  link, opens the browser on the link and exits. The page is at
  `http://<label>.localhost:<port>/dashboard/`, where the port is the service's
  and the label is made at random each time the service starts, so the address
  changes with each start: a bookmark stops working once the service stops (after
  30 minutes unused, by default), and `cpersona dashboard` or the shortcut opens
  the page again. The browser exchanges the link's code for a session the tab
  keeps (8 hours, renewed while the page is used) and sends with each request.
  There is no cookie, which a browser would send to every program on 127.0.0.1;
  closing the tab or *Sign out* ends the session in that tab, and it ends for
  every browser when the service stops. A tab left open after that sends nothing
  to a program that took the port since: before each request the page asks the
  service to prove a key it gave the page at sign-in, and with no proof it says
  that it sent nothing and asks to be opened again. Where a tab is (its folders,
  searches and open records) is kept sealed with that key, and not in the
  address. What the page keeps in the browser (the layout, where the network's
  points were left) is kept per address, so it starts afresh with each start of
  the service. `--port`, which the fixed-port dashboard
  of 2.6 took, is accepted and does nothing; `--stop` stops the dashboard process
  an earlier version (2.6.16 to 2.7.0a1) left running for the store.
  `CPERSONA_DASHBOARD_STORES=false` stops the servers' notes.
- **Where the page's data comes from** (2.7): the page reads through the store's
  local service rather than the database file, so its status page shows the
  service's own check. `cpersona dashboard` joins the service running for the
  store, whatever its settings. When none runs, it starts one with the settings
  the store's last service ran with, which each local service notes in
  `stores.json` beside the path: a terminal has none of the settings an MCP client
  gives its server, and a service started without them would refuse the clients
  that come after it until it stops. The settings include API keys, so the list is
  used only when it is your own private file; otherwise the dashboard stops and
  says how to fix it (`chmod 600`). With no settings noted (no AI app has used the
  store through its service yet), it starts no service: `cpersona dashboard`
  serves the page itself, reading the file
  read-only, until Ctrl-C, at an address that carries a token made for that start
  after `#t=` in place of the sign-in.
- **A shortcut, and an app**: `cpersona dashboard --install-shortcut` makes a
  shortcut that opens that database's dashboard with a double-click: on Windows
  on the desktop and in the Start menu (pin it to the taskbar from there), on
  macOS an app in `~/Applications` with a link on the desktop (drag it to the
  Dock), on Linux an entry among the applications and on the desktop.
  `--remove-shortcut` removes it. The shortcut runs the Python CPersona is
  installed in, so install CPersona with `uv tool install` or `pip` for it:
  `uvx` runs from a cache that can be cleared. A remote dashboard on an https
  address (below) can also be installed from the browser as an app (Chrome and
  Edge; Safari's Add to Dock); its service worker passes every request through
  and keeps nothing in the browser. The page on this machine cannot: its address
  changes with each start of the service, and an installed app would reopen an
  address another program may hold by then.
- **From your agent** (`cpersona dashboard` above opens the dashboard without
  one): ask it to open the dashboard. Under the stdio transport the
  server registers `open_dashboard`, which returns an address of the page for the
  database the server already uses, so nobody has to look the path up: in the
  local service (2.7's default) a one-time link to the service's own page.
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
  `/dashboard/` and registers `open_dashboard` too. Without a usable address (one
  `open_dashboard` would make a link for, below) it serves no page and lets nothing
  under `/dashboard/` past its bearer check, and says why in its log when it
  starts; it still starts (2.7.0b1). Asked by an authenticated
  client, the tool returns a new link each time, which opens once within ten
  minutes; the tool tells the agent to give it to the person, or to open it in
  their browser through a file only they can read, and never to pass it to a
  command. The link's code is after `#`, so no request line, access log or Referer
  carries it: the page sends it once, in a header of a POST from its own page, and
  gets a session for it. On an https address the session is a cookie (HttpOnly,
  Secure, SameSite=Strict, sent only to `/dashboard/`) that lasts 30 days and is
  renewed once half of it has passed, so a bookmark of the page keeps working for
  as long as it is used. The address must be https, or plain http at the loopback
  address and port the server listens on, written as such:
  `http://127.0.0.1:<port>` by default, `http://[::1]:<port>` when
  `CPERSONA_HTTP_HOST` is `::1`. The tool refuses `localhost`, the other loopback
  address and another port: a browser looks `localhost` up on both ::1 and
  127.0.0.1, and a program of another account could listen at an address or port
  the server does not hold, relay to it, and read the link and the session. Plain
  http works only when the browser reaches the server's own socket: behind a
  container's published port or a forward to another port, use https. On plain http a browser would send a cookie
  to every program on the machine, so there the session is a token the tab keeps,
  for 8 hours, renewed while the page is used, and signed with a key the server
  makes when it starts, so a restart ends it; the page proves the server before
  each request, as the local one does, with a key of its own for each client of
  the server. A browser drops a Secure cookie from any other http address, so the
  tool refuses one. Two ways sign a browser in without an agent, before 2.7.0
  removes the tool: `cpersona dashboard --remote`, and signing in on the page
  through an identity provider (both below).
  - **From the command line**: `cpersona dashboard --remote` asks the server at
    `CPERSONA_REMOTE_URL` (the stdio proxy's setting) for a link, with
    `CPERSONA_AUTH_TOKEN`, through `POST /api/v1/dashboard/link`, and opens the
    browser on it as the local one does. It sends the token only to an https
    address and follows no redirect. The link is the one `open_dashboard` returns
    to the same client.
  - **Signing in on the page**: a client an identity provider signs in has no
    static token on the person's machine, and a session a link opened for it would
    be bound to nothing that ends when the provider stops letting the person in.
    So a link opens no session for such a client. Instead, with a
    `dashboard_sign_in` section in the access table
    ([the ACL configuration](ACL_DESIGN.md#4-configuration)), the page offers
    *Sign in*. The server is a confidential client of the provider, with a client
    id and secret of its own, and runs the authorization code flow with PKCE (the
    backend-for-frontend shape of RFC 10017). The person sees what the sign-in
    client's row grants. The tokens stay on the server: the browser holds only an
    opaque session id, in a cookie (HttpOnly, Secure, SameSite=Strict). When the
    access token ends, the server asks the provider for another with the refresh
    token, and a refusal ends the session, so a person the provider no longer lets
    in loses the dashboard within the life of one access token. If the provider
    cannot be reached then, the request is answered `503` and the session is kept.
    A session also ends 8 hours after it was last used and 7 days after it began,
    whatever the provider says, and *Sign out* ends it. Whatever ends a session
    (these limits, signing out, a change to the client's row, or a person's 21st
    session pushing out their oldest), the server revokes its refresh token at the
    provider. The sessions are kept beside the store (`<db>.dashboard-sessions.db`,
    owner-only, with SQLite's secure delete on, so an ended session's refresh token
    does not stay in the file), as a hash of each session id. The sign-in needs an https
    `CPERSONA_DASHBOARD_PUBLIC_URL` and OAuth token verification
    (`CPERSONA_OAUTH_RESOURCE`, `CPERSONA_OAUTH_AUTHORIZATION_SERVERS`, with the
    section's issuer among the servers); a section that cannot work is said in the
    log at startup, and the page then offers no sign-in. Asked by such a client,
    `open_dashboard` returns the address of the sign-in. To stop a person, remove
    them, or their authorization of the client, at the provider in a way that
    refuses their refresh token: with some providers, ending the person's session
    there does not.
  - **Who sees what**: only the agents the client's grants let it read. Memories,
    episodes, entities and blocks of any other agent are left out, and so is a
    mention, relation, alias or node that names one of them, so no id of a hidden
    record reaches the page. The server's check, the store's files, the state of
    its index files and the calibration values for every agent are shown only to a client that reads
    every agent; an agent's own calibration values to a client that reads it. Without an ACL the holder of the one token sees everything. A
    per-subject connection cannot open it yet.
  - **What it answers**: GET and HEAD only, the POST that opens a session, and
    the sign-in's `/dashboard/login` and `/dashboard/callback` (GET); a request to
    open a session that another site's page makes is refused. Everything outside `/dashboard/`,
    the bare `/dashboard` included, still needs the bearer token. The server's
    check runs one at a time: one asked meanwhile is answered `429`, and one that
    fails is reported without its reason, which goes to the server's log.
  - **The read API**: the same switch serves the dashboard's reads under
    `/api/v1/` to a caller with the bearer token, for a program rather than a
    browser, with the same reach as the page
    ([the read API](LOCAL_SERVICE_DESIGN.md#the-read-api)). The
    [write route](LOCAL_SERVICE_DESIGN.md#the-write-route) beside it has its own
    setting, `CPERSONA_HTTP_WRITE_ROUTE`, off by default; the dashboard's session
    does not reach it.
  - **On https the session is the cookie**, signed by the server: it names the client and
    when it ends, and its signature covers the client's current bearer token
    (the server's token without an ACL). A restart keeps it. Replacing the
    client's token, or removing the client from the ACL, ends every session it
    opened; the grants are read from the ACL on every request. A client with no
    static token gets no such session (it signs in on the page, above). The settings'
    *Sign out* drops the cookie in that browser. The signing key is
    `CPERSONA_DASHBOARD_SESSION_KEY` when set, else a file beside the store
    (`<name>-dashboard.key`, owner-only) made on first use; deleting it ends
    every session. Unused links live in the server process, so a restart ends
    them; each client holds at most 20, and past that its own oldest goes first,
    never another client's.
  - **Memory**: pictures computed for the page are cached per set of grants, so a
    server whose clients hold many different grants holds a cache for each.
  - **Load** (2.7.0b1): the requests that read or draw the whole of what a viewer
    sees (the overview, a search, a network picture, a map) are computed at most
    two at a time in the server, for every viewer together, as on the dashboard a
    machine opens for itself. One that finds no turn within 15 seconds is answered
    `429`; one asked again while the same viewer's identical request is being
    answered waits for that answer instead of computing its own. The server keeps
    up to 16 network pictures, and a picture pushes out only one that took no
    longer to draw. After 2.7.0b1, the store's state is one of these requests too:
    it reads every vector's label.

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
- **Who can see it**: it listens on the loopback addresses only (127.0.0.1, and
  ::1 at the same port, where a browser looks first for the page's name). Served by the local service,
  the page is answered only at the host name made for that start, and its data
  only to the session a one-time link opened; a link is given only for the
  service's token, which only the store's owner can read. Served by
  `cpersona dashboard` itself, or by an agent outside the local service, the
  address it prints carries a token made for that start after `#`, which the
  browser never sends in a request; the data is answered only to requests
  carrying it, only for a Host header naming the page's address or the loopback
  address, and only to GET. Another user of the same machine can reach the port
  but not the data. `--no-browser` prints the address without opening it. The
  address with the token or the sign-in code is
  printed only to a terminal, or with `--no-browser`: a shortcut starts the
  dashboard without a terminal, and its output may go to a system log other
  accounts can read, so there the address is printed without it. The browser is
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
  positions are kept per picture, in that browser only and for the page's
  address, under digests that name neither the store nor its folders, agents or
  memories.
- **Episodes and entities** are listed and opened as memories are: in the drawer
  in the standard layout, in a tab of their own in the tabbed one. Episodes come
  the latest conversation first, searched in their summaries and keywords; an
  episode shows when the conversation took place, whether its topic was
  concluded, and the entities declared as mentioned in it. Entities come the most
  mentioned first, searched in their names and aliases; an entity shows the
  memories and episodes that mention it and the relations it takes part in, and
  each of those opens from there. Each of these lists, and an episode's entities,
  shows its newest 500 with how many there are, and *Show more* reads the next
  500 (2.7.0b1). A network picture draws at most 2,000 of the lines agents
  declared, and says how many there are when it draws fewer. A record a relation names that cannot be read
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
- **Recall log**: the recalls and reconstructs a server recorded, newest first. It
  records them with `CPERSONA_RECALL_LOG=true`, or where that is not set by the
  choice of the store's owner (off by default; see [Configuration](configuration.md)).
  The owner can delete the ones kept through the local service
  ([Recording recalls](LOCAL_SERVICE_DESIGN.md#recording-recalls)), not from this page. One opens on what it returned and how that was formed: the
  candidates each search found, the merged order, which the quality gate dropped
  and why, and what was cut at a score drop or by count, each with the start of
  the record it names. The page reads the log as recorded and never re-runs a
  recall, so it shows what the agent received. A memory opened in the drawer
  offers the recalls whose trace names it, and the filter takes a reference
  (`mem:12`) as well as query text. A viewer of a shared server sees only the
  rows of the agents they read.
- Nothing is edited from the page. The server's check appears when a server or
  the local service serves the page: served by `cpersona dashboard` itself, the
  dashboard cannot judge it from the file alone.
