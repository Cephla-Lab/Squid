# Web workflows

Pages in a browser that each run one kind of workflow on the microscope, served by Squid itself. A page shows
what the workflow needs to show (a map, a curve, a list of issues), which Squid's acquisition tabs have no
room for. The acquisition itself is set up in Squid as always, and runs in Squid.

## Opening them

- In Squid: the **Use Workflow** switch, above Start Acquisition in the Wellplate Multipoint and the Flexible
  Multipoint tab. Turning it on hands that tab's acquisition over to the workflow (see below), turns the pages
  on if they are off, and opens the workflow in the browser of the microscope computer (the list of workflows,
  once there are several). While it is on, the tab's start button reads **Open Workflow** and opens the page
  again. A page that is already open in a browser is not opened a second time: the switch leaves it be, and
  the button asks first.
- Or **Settings > Enable Web Workflows**, which starts the pages and opens their list. **Settings > Open Web
  Workflows in Browser** opens it again later.
- Or start Squid with `--start-web`, and go to `http://127.0.0.1:5080/` in a browser on the microscope computer.

The first page lists the workflows; Cells on gel is at `http://127.0.0.1:5080/w/gel/`. The pages are there
while Squid runs, and are off again the next time Squid starts unless it is started with `--start-web`.

## Who defines what

A workflow's page and Squid's window each have their part, and neither repeats the other's:

| | Where |
|---|---|
| What is imaged: plate, wells or regions, channels and their exposures, z-stack, time points, laser AF on or off and its reference, the folder | Squid's acquisition tab. The page shows it and says what is missing |
| How the workflow runs: for Cells on gel, the channel and the range the cells are found in, and the survey | The page. Squid keeps these settings between sessions |
| Starting a run | The page. It starts the acquisition in Squid, whose window shows it running |
| Stopping a run | The page, or Squid's Stop Acquisition |

The **Use Workflow** switch in the acquisition tab is the handoff:

- **On:** the tab's acquisition is the page's to start. The tab's Start Acquisition button reads **Open
  Workflow**, opens the page and starts nothing; during a run it is Stop Acquisition as always. Turning the
  switch on also sets what the workflow needs of the tab, where the tab can: Laser AF on (when it has a
  reference) and the z-stack From Center. The page checks both, and does not start without them. The switch
  cannot be changed while an acquisition runs.
  A start from the page is checked once more in Squid, in the step that starts it: when the switch has been
  turned off by then, or Squid shows another acquisition tab than the page was set up from, nothing is
  started and the page says why.
- **Off:** the tab is as always, Start Acquisition is an acquisition that does not look for the cells, and the
  page starts nothing and says to turn the switch on.

The acquisition tabs have no control of their own for the search: it is on for the acquisitions the page
starts, and for the next one after an acquisition file that has it was loaded.

**Settings > Preferences > Acquisition > Enable Web Workflows** (`enable_web_workflows` in the machine's ini
file, on by default, applied when Squid starts) takes the pages out of Squid altogether when it is off: no
switch, no menu items, no server. The search then runs only from an acquisition file that has it.

### What Cells on gel needs of the acquisition

- **Laser AF on**, with its reference set on the top of the coverslip. Every FOV starts from the glass, so the
  heights mean the same at every FOV. (In simulation laser AF has nothing to lock on and is left off.)
- **A z-stack, if there is one, From Center**: centred on the plane where the cells are sharpest.

## Cells on gel

For cells at a height above the coverslip that differs across the sample. It runs an acquisition with
[the sample plane search](sample-plane-search.md) in three steps:

0. **Before the first run, the laser AF reference.** It is set once, with the top of the coverslip in focus.
   Over the gel nothing shows where that is: the cells are above it and out of focus, and the laser spot looks
   the same there as tens of um higher. So go where cells lie on the glass itself (next to the gel, such as at
   the rim of a well) and focus on them. Check the laser spot: in Squid's **Laser-Based Focus** tab press
   **Start Live**, and the focus camera shows it. Then press **Set Reference** in the **Laser AF** tab
   (**Initialize** first only if laser AF has not been initialized yet). Laser AF then puts every FOV on the
   glass, and every height on the page is the height of the cells above it. Over the gel the cells are out of
   focus at that plane: that is expected. A reference set inside the gel or on the cells gives heights that
   start from somewhere else at every sample.
1. **Set up in Squid.** The plate, the wells or regions, the channels, the z-stack and the folder are chosen in
   the Wellplate Multipoint or the Flexible Multipoint tab, whichever is open. The page shows what is set, and
   what is still missing. With **Use Workflow** on in that tab, the page is the one that
   starts its acquisition. Laser AF has to be on, and a z-stack From Center: it is shown as it will be placed
   around the cells.
2. **Survey the sample.** Under **Find the cells in**, choose the channel the cells are found in: the first
   channel of the acquisition, or any other channel of the objective, also one that is not imaged (see
   [Choosing the channel](sample-plane-search.md#choosing-the-channel)). Laser AF needs no channel: it is
   turned on in Squid's tab, and the page shows whether it is.
   The cells are found at FOVs a few millimetres apart, over the whole search range: on
   a plate, in wells spread over it, and in a well evenly over its FOVs and centred on them. The page says in
   how many, and a dot on the map marks every FOV the next survey will look at: the dots follow the spacing and
   the limit per well as they are changed, also when a survey is already on the map. Nothing is imaged. The map fills with the heights found, and a range that is too short for the
   sample shows as red FOVs and an issue within a minute or two. Change the range and survey again until the
   map has no red.
3. **Image.** *Image from the heights on the map* starts the acquisition from the survey on show: each FOV is
   checked with three frames around the height its neighbours predict. *Survey and image in one go* does both
   without a stop in between.

While it runs:

- **The map** has one square per FOV, coloured by the height of the cells above the coverslip. A FOV not yet
  imaged is tinted with the height of the surface through the FOVs found in its well: straight between them,
  flat outwards from the outermost ones, and red next to a FOV whose cells are beyond the search range. A
  triangle on red is a FOV whose cells are beyond the search range, a slashed grey square one with nothing to
  focus on, an amber corner one where laser AF failed.
- **Contour lines**, a checkbox above the map, draws the lines of equal height of that surface, a round number
  of µm apart (the scale under the map says how many). After a survey they show the shape the survey found;
  after imaging they run through the height found at every FOV. Lines close together are a step, such as the
  edge of a gel.
- The surface is a picture of the sample, not what the acquisition goes by. Each FOV still starts from the
  FOVs found next to it (see [the sample plane search](sample-plane-search.md)): on a gel with an edge that is
  right more often than a surface through survey FOVs millimetres away.
- **On a plate** the map is the plate, of any format: every well in its place under its row letter and column
  number, the wells of the acquisition outlined stronger. A well is washed with the height of its cells and
  outlined in red when any of its FOVs is beyond the range, so the plate reads from across the room.
  Double-click a well, or choose it under Show, to enlarge it: its FOVs then carry their heights as numbers.
  Regions drawn by hand are shown under their names.
- **Issues** lists what is wrong in words that say what to do, as soon as the FOVs so far show it.
- **A FOV**, clicked on the map, shows the frame its search focused on, its height and its sharpness curve.
  Click the picture to enlarge it: scroll to zoom, drag to move, double-click or Fit to see all of it, the
  arrow keys go to the FOV next to it on the map. The picture is the search's own frame, in the channel the
  cells are found in, at about half the camera's resolution; the images of the acquisition are not shown here.
- **Brightness and contrast** of the enlarged picture: the histogram at its top shows the range of camera
  counts drawn from black to white. Drag its two lines, or type Black and White. By itself the range is each
  picture's own (its 1st to its 99.8th percentile); once set by hand it holds for every FOV, so that FOVs can
  be compared, until **Auto** is pressed. The pictures keep the camera's whole range, so a bright nucleus is
  not clipped and dim detail can be brought up; they are 8-bit JPEGs of the frame at half its size, so this is
  for looking, not for measuring.
- **A FOV that was not visited**, clicked after a survey and before imaging: the microscope goes there and takes
  one frame of it, in the channel the cells are found in, at the height the map gives there (laser AF first, as
  in an acquisition). The picture appears in a second or two and enlarges like any other. Nothing is searched
  and nothing is recorded: it shows what the map promises at that FOV, before hours of imaging rely on it.
  The checkbox above the picture turns this off. No picture is taken while an acquisition runs, while Squid's
  live view is on, while anything else moves the stage, of an earlier acquisition on show, or where the survey
  found no cells nearby; the page then says which. The pictures are kept until Squid closes (the last 48).
- **A FOV**, clicked on the map, shows the frame it focused on, its height, and the sharpness of every frame of
  its search, with the span of its z-stack shaded over it. Its address (`#A1:412`) can be sent to someone else
  looking at the same page; `#A1` is well A1 enlarged.
- **Stop** aborts the acquisition the page shows running. A Stop that arrives after that one has ended (a page
  that had lost its connection, say) does not stop one that was started since: the page says so.

What a page has on show is that page's own. An earlier acquisition opened in one browser is not opened in
another, which goes on showing the latest; **Back to the latest acquisition** leaves it again. *Image from
the heights on the map* starts from the survey that page shows, and is refused when another survey has been
made since the page last drew its map.

*Look at an earlier acquisition* opens the record of any acquisition made with the sample plane search, and an
acquisition can be started from its heights when the sample has not moved since.

The search settings on the page are those of Squid's tab: changing them in one changes the other.

## Who can reach the pages

By default only a browser on the microscope's computer. The server listens on `127.0.0.1`, refuses requests that
arrive under another site's name, and takes commands only from a page it served itself.

To use the pages from another computer, set the address to listen on in the machine's ini file:

```ini
[GENERAL]
web_server_host = 0.0.0.0
web_server_port = 5080
enable_web_workflows = True
```

With `0.0.0.0`, anyone on a network the computer is on can open the pages, and start and stop acquisitions.
There is no login. Do this only on a network where that is acceptable.

## An agent watching the run

The control server (Settings > Enable MCP Control Server) has `get_sample_plane_search_status`: the counts, the
cost per FOV and the issues of the running or the latest acquisition, the same as the page shows. An agent can
poll it during a run, and stop the acquisition with `abort_acquisition` or tell someone when a problem shows.
See [MCP Integration](mcp_integration.md).

## Adding a workflow

A workflow is a folder in `control/web/workflows/` with a class derived from `control.web.server.Workflow`
(a name, a title, and `get` / `post` for the questions and commands of its page) and a `static` folder with its
page: plain HTML, CSS and JavaScript, no build step. It is added to the list in
`control.web.squid_host.build_web_server`. What the workflow asks of Squid goes through a host object, as
`SquidGelHost` does for Cells on gel, so that the workflow can be tested without a microscope. Anything that
touches Squid's window runs on its thread, through `GuiCalls`.

The server sends pages with a content security policy that allows only the server's own files: no inline
scripts or styles, and nothing loaded from the internet, so the pages work on a microscope with no connection.
