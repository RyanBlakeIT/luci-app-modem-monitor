# Changelog

## 1.11.7
- **Fixed shifted SB8200 channel columns** on firmware AB01.02.053.06 (hardware 7): channel IDs were blank, power showed as frequency, SNR as power, and upstream power was missing. This firmware's page puts each table's title and column headings in one row; the headings are now lined up with the data.
- The CI test modem uses this firmware's page layout as well as the older one.

## 1.11.6
- **Fixed SB8200 still showing 0 channels.** After a login the modem can show a one-time "Product Registration" page instead of the page that was asked for. The monitor read it as an empty status page. It now recognizes that page and asks again.
- The CI test modem shows the registration page once, like the real modem.

## 1.11.5
- **Fixed SB8200 showing 0 channels after logging in.** On this firmware a login token works for one page only, so the second page came back as the login page. That login page builds its form in script, so it wasn't recognized as a login page and was read as an empty status page. Login pages are now recognized by their title, and the monitor logs in again when a token stops working.
- SB8200 event log messages no longer show quote marks around them.
- The CI test modem now uses single-use tokens and a script-built login page, like the real firmware.

## 1.11.4
- **Fixed the SB8200 login on newer firmware.** The modem answered the password with a login token, but then showed its login page again, so the monitor saw no channels. The modem also hands out a session cookie at login and expects it back with the token; the monitor now sends both, the same way the modem's own web page does.
- If the modem accepts the password but still shows its login page, Test connection now says so instead of reporting 0 channels.
- The test modem used in CI now behaves like this firmware, so this can't come back unnoticed.
- `test/sb8200_login_diag.py`: a login diagnostic to run on the router. It never prints the password or login token.

## 1.11.3
- **Fixed SB8200 (and other SURFboard) modems that only work over HTTPS.** The modem's web server uses old TLS that current OpenSSL refuses, so the HTTPS connection failed with a handshake error and the monitor fell back to HTTP, which the modem redirects back to HTTPS. Connections to the modem now allow its old TLS settings (only on the router-to-modem link), and an HTTP page that redirects to HTTPS is followed with the same settings.
- **New setting: Connect with** (Modem tab): Auto (HTTPS, then HTTP), HTTPS, or HTTP. Auto no longer gets stuck on HTTP after one failed HTTPS attempt.
- **Better modem type detection.** If the front page doesn't name the model, auto looks for the SB8200 status page instead of assuming an S33. If the remembered modem type stops working (for example after swapping an S33 for an SB8200), auto checks the modem's front page again (at most every 10 minutes) and switches drivers. **Test connection** always detects from scratch.
- Connection errors now say why each of HTTPS and HTTP failed, and TLS failures show the router's TLS library version.

## 1.11.2
- **Fixed "XHR request timed out"** on the report page's **Take a sample now** and **Rebuild report** buttons. A sample can take longer than LuCI waits for a command (about 20 seconds): it includes a path trace when packets are being lost, then rebuilds a month of report. Both now run in the background on the router, and the page checks on them every 2 seconds until they finish. Clicking twice doesn't start a second copy.

## 1.11.1
- SQM drops never count ACKs that cake's ack-filter removes: that's deliberate thinning, not congestion. Checked against real `tc` output from a cake setup with ack-filter on upload.

## 1.11.0
- **WAN traffic and SQM logging** (Settings → Line quality, on by default):
  - A background reader samples the WAN byte counters and cake's queue statistics every 5 seconds (15 on Lite).
  - Each sample logs average and peak download and upload, plus, for each SQM direction, drops, ECN marks, largest backlog, highest peak delay and mean average delay.
  - It reads `tc -s -j qdisc` where available and falls back to the plain text output.
- **Report:** new WAN upload, WAN download, SQM queue delay, and SQM drops and ECN marks charts, placed with packet loss, latency, jitter and the game server charts, so contention from the house can be told apart from congestion at the ISP.

## 1.10.0
- Game server pings: relays are switched, and Valve's list re-fetched, only while the connection itself is working. Before, only the internet pings were checked; now the ISP gateway's pings count too. If either shows the line is down, or the internet pings couldn't be measured, the monitor keeps the current relay and records the loss as real.

## 1.9.9
- Game server pings: the report labels a Valve relay with its location code too, e.g. "Valve relay Sterling (Virginia) (iad)", matching the Settings list.

## 1.9.8
- **Game server pings** (optional, Settings → Line quality): one ping per second to a game server, kept separate from the internet and gateway pings.
  - Logs average, worst 5% (p95), maximum, jitter and loss every sample.
  - Target: any address, or a Valve Steam Datagram Relay location for a chosen game (Counter-Strike 2, Dota 2, Deadlock, Team Fortress 2, Rust, or any Steam app ID).
  - Valve's relay list is saved on the router. When a relay stops answering, the next is used, and the list is fetched again only once none of them answer.
- **Report:** game server latency and loss charts, and a **latency by hour of day** chart to compare evenings with late nights.
- `modem-monitor sdr-pops [--json] [--refresh] [--appid N]` lists Valve's relay locations.

## 1.9.7
- **More outage maps:**
  - **Cox**, by service address (experimental: its answers were checked, but not yet during a real outage).
  - **Custom status page:** any page that shows its status as plain text, given the text it shows when there is no outage.
- Brightspeed isn't supported: its outage check is protected by a CAPTCHA, which this tool won't try to get around.

## 1.9.6
- **More outage maps:** AT&T (internet, by ZIP code) and Xfinity/Comcast (by service address). Both were checked against outages they were listing at the time.
- **Outage maps are now modules,** one small file per ISP, loaded only when selected. The Settings list shows whichever modules are installed.
- **Look up now tests what you've typed,** before it is saved. If it works and the settings aren't saved yet, it offers **Save & Apply**.
- The ZIP code and address boxes tell the browser what they hold, so autofill no longer offers unrelated saved data, such as a license number.
- `modem-monitor outage-check` accepts `--provider`, `--zip`, `--address`, `--url` and `--phrase`, and reports a missing setting as an error instead of crashing.

## 1.9.5
- **ISP outage map during packet loss** (optional, Settings → Network & weather):
  - While packets are being lost, the monitor looks up the ISP's public outage map for your ZIP code(s), at most every 15 minutes.
  - It records whether an outage was listed for your area, with its reason, declared time and estimated restoration.
  - If the internet is down when the loss starts, it retries every 5 minutes once the connection is back, for up to 3 hours.
  - The report shows the lookups, and the complaint summary states how often an outage was or wasn't acknowledged.
  - Breezeline is supported. **Look up now** in Settings, or `modem-monitor outage-check`, tests a lookup by hand.

## 1.9.4
- **Simplified Chinese (简体中文)**, contributed by @ntbowen: the LuCI pages, the report and the complaint summary are fully translated. Choose 简体中文 under System → Language (the report follows, or set Report language).
- LuCI pages: more sentences that were built from fragments are now whole sentences. The quick-log buttons fill in a complete sentence, and path trace titles use the structured fields.
- Settings: path trace titles and hop names are escaped before they're shown.

## 1.9.3
- **Translations, follow-up to 1.9.2:**
  - The string scanner no longer picks up Home Assistant's `{{ value_json.… }}` templates as text to translate. It only reads `{{…}}` inside the page templates.
  - "below 80% of the plan speed" now writes its literal percent sign as `%%`, so gettext's format check passes for the translated catalogs.
  - The 1-second probe's reason (for example "ISP gateway") is shown translated in the report.
  - Path traces now carry their tool, rounds and target as separate fields, so pages can word "mtr (10 rounds) to …" in any language without parsing English.
  - Tests load the monitor with `exec_module` instead of the deprecated `load_module`.
- **New build check:** it fails if a LuCI view has code above its `'require …'` lines. LuCI silently ignores requires after the first piece of code, which breaks the page.

## 1.9.2
- **Translations: groundwork for other languages.**
  - One gettext catalog per language (`po/<lang>/modem-monitor.po`) now covers the LuCI pages and the report and complaint summary the monitor builds itself. The package build compiles each catalog for LuCI and for the generated pages, and includes them.
  - Every piece of text in the report and the complaint summary, and the incident and weather messages written by the monitor, is marked for translation (about 700 strings in total). Sentences that used to be glued together from fragments are now whole sentences with placeholders, so they can be translated properly, including plural forms and changes to word order.
  - New **Report language** setting (Settings → Modem): Auto follows LuCI's language. The credit letter stays in English.
  - `tools/i18n.py` extracts strings and checks coverage. CI fails if the template is out of date, and tests a translated build end to end.
- With no translation installed, the pages read exactly as before. This was checked by comparing the rendered text of the old and new report and summary for every time range. The one intended difference is grammar: "Median (1 tests)" now reads "Median (1 test)".

## 1.9.1
- **Fixed: false level dips when the modem loses signal.** While the modem is losing or reacquiring signal (coax unplugged, a tech at work, an outage), it reports placeholder values for channels that aren't locked. An S33 shows -52 dBmV and 0 dB SNR. These went straight into the samples, so the charts showed huge downstream dips, and the level-shift detection and level alerts could react to them. Levels are now taken from locked channels only, and a sample with nothing locked records no levels.
- **Older samples are cleaned up in the report too.** Samples from earlier versions whose downstream levels are clearly placeholders (SNR 0 or power below -25 dBmV) are shown with no levels instead of as dips. Only the levels are dropped: errors, reboots and re-registrations in those samples still count, and the data files are not changed.

## 1.9.0
- **Much faster report rebuilds, less memory.** With 30+ days of data, a rebuild used to re-read every data file and peak at about 200 MB of memory. Now:
  - Downstream channel rows (most of the data) are reduced to their error counts as they are read, instead of being kept whole.
  - On routers with plenty of memory, this month's and last month's data stay in memory between rebuilds, so a rebuild only reads the samples added since the last one: about 6–8× faster in testing (1.9 s → 0.25 s on 43 days of data), with peak memory down from about 200 MB to about 90 MB.
  - Reports, summaries and alerts are unchanged: the new code was checked against the old on the same data, byte for byte.
- **Resource profile (Settings → Storage & pings):** the monitor checks the router's RAM and CPU cores and picks **Full** (512 MB+ RAM, 2+ cores) or **Lite**. Lite builds the report in a short-lived helper process so the always-running service stays at about 20 MB, at the cost of slower rebuilds. Every feature works in both. You can override the choice; `modem-monitor resources` shows what was detected.
- **Smaller install:** needs only `python3-light`, `python3-urllib` and `python3-openssl` instead of the full `python3`, which pulls in every Python add-on (databases, XML, curses and more). Every feature was tested with only those three installed. Note: when you update, the package manager may remove the full `python3` if nothing else on the router needs it. If you use Python for anything else, run `apk add python3` to keep it.
- **Fixed:** data files are now always read oldest month first. Before, two months could be read out of order, which could add a false burst of uncorrectable errors at the start of a month in the report or the daily summary.

## 1.8.2
- **Easier timing settings (Modem tab):** *Sample every* and *Rebuild report* are now drop-downs (1 minute to 1 hour) that still accept a typed number of seconds.
- **Rebuild report → After every sample:** the report is rebuilt right after each sample and keeps following the sample rate if you change it later. The report is never rebuilt more often than samples are taken: Settings refuses a shorter interval, and the service treats one set by hand as after every sample.

## 1.8.1
- **Release notes always show in the update dialog:** if a release page has no notes, the updater now reads that version's section of the changelog instead of showing "(no notes)", and releases can no longer be published without notes. The 1.8.0 release page went out without its notes; they are below.

## 1.8.0
- **Speed tests, redesigned:**
  - A summary row: latest result, median down/up (and % of plan), median latency idle → under load, and how many tests were below 80% of plan.
  - One bar pair per test instead of dots on a time line, at least the last 14 tests.
  - With plan speeds set, each test is shown as a % of plan, so download and upload share one honest scale, with plan, 80% and SQM reference lines. Without them, separate download and upload charts in Mb/s.
- **Speed tests are judged against your own traffic shaping:** the monitor reads enabled SQM limits and counts a test as low only below 80% of whichever is lower, the plan or the SQM rate. This applies on the report and in the complaint summary, so a router shaped below its plan no longer flags normal results.
- **Path traces on Settings → Network & weather:** shows whether MTR is installed and used (or traceroute), plus **Run a path trace now**, which shows the per-hop table right away and saves it with the others. CLI: `modem-monitor trace [--status] [--json]`.
- **Latest speed test on the Overview tile and in the daily summary.**
- **Quick-log buttons on the Maintenance tab:** Outage now, Power outage (home) now, Call with ISP now, Wiring change now. Each fills in the form with the type and the current time.

## 1.7.4
- **Fixed: Save & Apply now restarts the monitor.** The background service reads its settings when it starts, but changing them didn't restart it (OpenWrt saw an unchanged start command). Settings used by the service could wait until the next reboot: alert channels, the 1-second probe, sample interval, daily summary, backups and speed-test schedule. The service now restarts whenever its config file changes. The report and buttons always read fresh settings and were not affected.
- **Low CPU priority by default** (Settings → Storage & pings → CPU priority, `nice` 10): the monitor and everything it starts (pings, MTR, speed tests) yield to routing and anything else on the router.
- **Optional CPU pinning** (`cpu_affinity`, e.g. `2 3`): keep the monitor off the cores that handle network traffic. Child processes inherit it. Core numbers that don't exist are ignored, with a log message.

## 1.7.3
- **Fixed: a report interval equal to the sample interval rebuilt only every other sample.** For example, 300 s / 300 s gave a new report every 10 minutes, not 5. The rebuild timer now counts from the start of each cycle with a little slack, so the report is rebuilt right after each sample when the intervals match. Each cycle still takes the sample first, then rebuilds the report.

## 1.7.2
- **New entry type: Power outage (home)** (`power`). A modem that restarted because the house lost power isn't the ISP's fault. Like planned work, confirmed power outages are left out of the complaint summary and credit letter, which list them under "Left out of the counts" and mention power failures at home.
- **Power cuts are detected automatically.** When the router and the modem both restart within 15 minutes, the Maintenance Log gets a suggested **Power outage at home?** entry to confirm. The router's reboot is held for a few minutes first, because the modem comes back after the router.
- **Fixed: an unexplained modem reboot was suggested as "Modem reboot",** the type for reboots you started, which counts as planned work once confirmed. It's now suggested as **Outage** ("Modem rebooted on its own"), so it counts against the ISP, with a hint to change it to Power outage (home) if the power went out. A router reboot with no modem reboot after it is still suggested as "Router rebooted".

## 1.7.1
- **Fixed: the outdoor temperature chart showed no line in the 24-hour view.** Weather readings are 30 minutes apart, but the chart broke lines at gaps over 15 minutes, so no two points connected. Each series now carries its own spacing. Charts also draw a dot for any point with no neighbor close enough to join, so a chart with data can't look empty.

## 1.7.0
- **"What's new" covers every version you're skipping.** When an update spans several releases (say 1.6.7 to 1.6.9), the updater shows the notes for each of them, newest first, instead of only the latest. Also in `update-check --json` (`releases`, `notes`). You'll see this starting with the update after this one, because the dialog comes from the installed version.
- **MTR for path traces during packet loss.** With the `mtr` package installed (`apk add mtr-json` or `mtr-nojson`), the trace saved during packet loss is an MTR report: 10 rounds by default, adjustable under Settings → Network & weather. It shows loss, average, best and worst latency per hop. The report shows each trace as a table with the hop where the loss starts highlighted. Loss at one middle hop with clean hops after it is treated as that router deprioritizing pings, not real loss. The complaint summary says where the loss began across all traces, e.g. "began at hop 1, inside your ISP's network, right after the modem". Without mtr, traceroute is used as before.

## 1.6.9
- The Status → Overview tile's script is also installed under a versioned file name, so the browser shows the new tile right after an update instead of a cached old one.

## 1.6.8
- **Redesigned Status → Overview tile:**
  - a status pill: green **Online**, amber **problems today** or **channels missing**, red **unreachable**
  - the age of the last sample and your ISP
  - a grid of metric cards, each marked green or red against your guideline ranges: downstream power, SNR, upstream power, timeouts today, uncorrectables today, packet loss with the ISP gateway, jitter/dropouts
  - a button to the report

  It follows the theme's light and dark modes (tested with Argon). Hovering a card shows details.

## 1.6.7
- Speed tests recorded before 1.6.5 with a refused download now count as failed downloads ("no data moved"), not 0 Mb/s results, on the report, the Settings list and in the complaint summary, so they no longer pull down medians or count as "below plan".

## 1.6.6
- **Speed test downloads work with Cloudflare's request limits.** Cloudflare refuses single requests near 100 MB, and from some connections much smaller ones (HTTP 403). Each stream now makes repeated 25 MB requests and halves the size on a refusal, down to 1 MB, so the test fills its time window at any speed.
- **Data limit is exact:** parallel streams reserve their share before requesting, so a 150 MB limit transfers 150 MB, not up to 4x that.
- **Unlimited data option** (time limit only), plus presets of 100, 250, 500, 1000 and 2000 MB, or any number you type.
- **Recent results on Settings → Speed tests:** last run and next scheduled time, plus the last five results (down/up speed, latency idle/loaded, data used, any error). **Run a speed test now** shows progress and updates the list when the test finishes.
- CLI: `modem-monitor speedtest --last --json`.

## 1.6.5
- **Speed test fixes:** the server's answer is now checked. A refused or empty download used to be recorded as "0 Mb/s"; now its reason (HTTP status) appears on the report, and the other direction still runs. Requests identify themselves with a browser-style User-Agent, and a direction that moves under 1 MB counts as failed rather than as a speed.
- The plan-speed fields only accept 1-10,000 Mb/s, and the report ignores larger values, so a number in the wrong unit (e.g. 50000) no longer flattens the chart.

## 1.6.4
- **Settings → Network & weather shows the latest weather reading:** temperature, precipitation, when it was fetched, and Open-Meteo's observation time. A failed fetch shows its reason. **Fetch now** gets a fresh reading for the saved location.
- The same tab shows what's **in use now**: the detected ISP gateway, and the 1-second probe's target with the reason it was chosen and the hops it tried.
- CLI: `modem-monitor weather [--fetch] [--json]`.

## 1.6.3
- **No more stale pages after an update.** LuCI's page scripts are installed in a folder named after the release (`view/modem-monitor/v1_6_3/`), and the menu points there. The browser can't keep running an old cached script after an upgrade; previously this could take a cache-clearing reload, as with the 1.6.2 Settings tabs.

## 1.6.2
- **Settings in tabs:** one tab per area (Modem, Alerts, Line quality, Network & weather, Outage credits, Speed tests, Backup, Integrations, Storage & pings, Guideline ranges, Updates) instead of one long page. The page reopens on the tab you last used, and Save & Apply covers all tabs.
- The installed version and update status are shown at the top of the page on every tab. **Test connection** moved into the Modem tab.

## 1.6.1
- **Latency probe target falls back automatically.** With the target set to `gateway` (the default), the probe checks that the ISP gateway answers pings. If it doesn't, the probe uses the next hop along the path that does, found by traceroute, and only then the first ping target. The report shows which target is in use and why.
- **The probe re-checks its target while running.** If the target stops answering while ordinary pings to the internet get through, that window is discarded rather than counted as dropouts, and a new target is chosen. A target that keeps dropping 20% or more for three samples while the internet is clean is replaced too. Every 6 hours the probe checks whether the gateway itself answers again.
- **Settings → Alerts is split into tabs:** General (on/off, what to alert on, thresholds, test), ntfy, Pushover, Telegram, Webhook, Email and Daily summary, each with setup notes.

## 1.6.0
Each of these can be turned on or off under Settings.
- **Outage credits** (on by default): an **Outages by month** card on the report shows outages, minutes, re-registrations, short dropouts, days affected and an estimated credit (prorated, and per affected day, if you enter your monthly price). The new **Credit letter** button drafts a request letter for a month from your name, account and address under Settings → Outage credits. You can edit the letter before printing or copying it. Planned work is left out, and outages you logged for times before monitoring began are listed as your own notes, not added to the measured total.
- **Off-router backup** (off by default): a nightly copy of all data files to a mounted folder (NAS/USB) or `user@host:/path` over SSH (rsync, else scp). It only copies changed files, never deletes at the destination and never copies the session state. **Back up now** button, `modem-monitor backup`, failure alerts, and the last result shown on the report.
- **Speed tests** (off by default): a daily test at a random minute in the chosen hour, against Cloudflare by default or any server with the same endpoints. It uses 4 streams per direction with a time and data limit (10 s / 250 MB), and measures latency idle and under load. Results go to a report chart, with dashed lines for your plan speeds, and the complaint summary notes tests below 80% of the plan. **Run a speed test now** button, `modem-monitor speedtest`.
- **More accurate outages:** a sample counts as an outage only when pings failed too. A modem status page that times out while the internet works (seen most mornings around 08:47 on the S33) is listed as information, not an outage, in the report, complaint summary and credit letter.

## 1.5.1
- New maintenance type **Wiring / attenuation change** (`wiring`) for splitters, pads, cables and connectors. Like tech visits and planned reboots, these count as planned work, so the complaint summary leaves out the disruption they cause.
- The Maintenance Log tab numbers entries by time, matching the numbers on the report's chart markers. A back-dated entry no longer shows up out of sequence. The stored ID that the `maint-*` commands use is shown on hover.

## 1.5.0
Each of these can be turned on or off under Settings.
- **1-second latency probe** (Settings → Line quality; off by default): one small ping per second to the ISP gateway, or an address you choose, run inside the monitor. Each sample records jitter, p95 and worst latency, the share of pings lost, **short dropouts** (2+ seconds without a reply, adjustable) and the longest one. It shows up in:
  - report tiles and charts, plus incidents
  - alerts (new **Short dropouts** type)
  - the daily summary and the complaint summary
  - Prometheus metrics and Home Assistant sensors
- **Channel watch** (on by default): flags samples where the modem holds fewer bonded channels than its most in the last 24 hours (partial service). Shown as a report tile and incidents, alerted as **Modem lost channels** (and when they come back), and counted in the complaint summary.
- **Daily summary** (Settings → Alerts; off by default): one notification each morning at a time you choose, summarizing yesterday as a "Clean day" or "Problems" line. It's also published to MQTT. **Send yesterday's summary now** button, and `modem-monitor digest [--day] [--send]`.
- **Status → Overview tile** (on by default): modem state, levels, channel counts, today's T3/T4 and uncorrectables, packet loss, jitter and dropouts, and the age of the last sample, with a link to the report.

## 1.4.1
- The install-update dialog leads with a plain result ("Version X is installed", and whether the package signature was required) in normal-size text. The raw log is in a collapsible section in larger type, opened automatically if something failed.
- Upgrades no longer leave `/etc/config/modem_monitor.apk-new` behind. Your settings are kept as before; new options take their defaults from the program.

## 1.4.0
- **Signed releases:** packages are signed in CI with the project key, and the public key ships in the package (`/etc/apk/keys/luci-app-modem-monitor.pem`) and with each release. Once 1.4.0 is installed, in-browser updates install without `--allow-untrusted`, and apk refuses any update without a valid signature from that key, on top of the SHA-256 check.
- **More modems:** a driver layer with auto-detection, set under **Settings → Modem type**:
  - S33/S34 (HNAP)
  - Arris SB8200, SB6183 and SB6190 (HTML status pages, including the SB8200 login)
  - Netgear CM600 to CM3000

  The new drivers follow published page layouts and are tested against mock pages; reports from real hardware are welcome. Rebooting from the router remains S33/S34-only.
- **Compressed history:** monthly data files older than last month are gzip-compressed daily, about 10–17x smaller. Reports, summaries, downloads and exports read them as before. Turn this off under Settings → Storage, or run it now with `modem-monitor compress`.
- **Complaint summary leaves out planned work:** the time covered by confirmed tech-visit, modem-reboot and router-change entries is not counted, from the start of the work until the line settles (the first two clean samples within an hour, otherwise 15 minutes after it ends). A **Left out of the counts** section lists each window and what it contained. Turn this off with the checkbox in the dialog or `summary --all`.
- Traceroute logs are included in exports, with public IP addresses masked like everything else.
- ntfy alerts show proper icons (📡, ⚠️, ✅) instead of a text tag.

## 1.3.0
- **ISP gateway ping:** every sample also pings the first hop past the modem (the WAN default gateway). The packet loss and latency charts show the internet and the gateway side by side. The complaint summary notes when the loss starts on the local cable segment.
- **Traceroute during packet loss:** saved automatically, at most every 15 minutes, to `traces-YYYY-MM.log`. Shown on the report and counted in the complaint summary.
- **Weather:** optional outdoor temperature and precipitation from Open-Meteo, with a temperature chart. The report and complaint summary note when upstream or downstream power follow temperature (correlation ±0.5 or stronger), or when errors are much higher during rain.
- **Prometheus:** `metrics.txt` in the web directory: per-channel downstream power, SNR and codeword counters; upstream power; uptime; event log counts by type; ping and gateway loss and latency; temperature. Optional extra copy for a node-exporter textfile collector.
- **MQTT / Home Assistant:** state published to `<topic>/state` every sample, alerts to `<topic>/alert`, and Home Assistant discovery for 12 sensors and an online binary sensor. Needs `mosquitto-client-ssl` or `-nossl`.
- **Zabbix:** template `examples/zabbix/modem_monitor_by_http.yaml` (HTTP agent on `latest.json`; triggers for modem unreachable, reboot, upstream power, SNR, uncorrectables, gateway loss and stalled sampling).
- New Settings sections: **Network path & weather** and **Integrations**.

## 1.2.2
- Settings shows the installed version at the top, with the update status (up to date, or a newer version with a link to install it) and when GitHub was last checked. The Updates section moved to the top of the page.
- Updates are checked every 6 hours instead of once a day, so a new release shows up sooner. **Check now** refreshes the status in place.

## 1.2.1
- **What's new** dialog shows the release notes as formatted text (bullets, bold) at normal size, instead of a small fixed-width block.

## 1.2.0
- **Alerts:** ntfy (just enter a topic name), Pushover, Telegram, JSON webhook or email. They cover:
  - modem unreachable, and back online
  - reboots you didn't start
  - re-registrations
  - T3/T4 bursts
  - uncorrectable spikes, naming the affected channels when the errors are concentrated
  - upstream power above the guideline
  - packet loss
  Thresholds and a per-type cooldown are on the new Settings → Alerts section, along with **Send a test alert**. Alerts raised while the internet is down are kept and delivered once it is back.
- **Downstream errors by channel:** a heatmap of uncorrectables per channel over time on the report, for each time range.
- **Ingress detection:** days with 1,000+ uncorrectables are classed as concentrated on 3 adjacent channels (typical of RF ingress, with the frequency range given) or spread across the band.
- **Complaint summary:** a printable page for any date range, opened from the new **Complaint summary** button or `modem-monitor summary --from --to`. It contains plain-language findings, key counts, daily charts and table, repairs and calls, outages, and the modem's timeout messages (with MAC addresses removed). Reboots covered by a planned-reboot or tech-visit entry are not counted as unexplained.
- CLI: `summary`, `alert-test [--json]`.
- UCI list options (such as `alert_on`) are read correctly.

## 1.1.4
- **Updates from GitHub:** checks the repository's latest release once a day, and when the Signal Report page opens if the last check is over a day old. When a newer version exists, the page shows a banner with **What's new** and **Install update**.
- Installing downloads the release `.apk` (or `.ipk` on opkg systems), verifies its size and SHA-256 against the checksum GitHub publishes, and installs it with the package manager in the background while the page shows progress. Nothing is installed without a click.
- Settings → Updates: turn the daily check on or off, set the repository (for forks), and **Check now**.
- CLI: `update-check [--json]`, `update-install`, `update-status`.
- New dependency: `ca-bundle` (certificates for HTTPS; normally already installed).

## 1.1.3
- Event log timestamps follow the modem's clock display. After a reboot the S33 can briefly show its log in UTC (startup entries as 1/1/1970 00:00 instead of 31/12/1969 19:00) before it gets its time zone. The monitor now reads `CustomerCurSystemTime` every sample to know which is in effect, and identifies log entries by their real time, so a re-rendered log is no longer stored a second time, hours late.
- One-time repair of `events.csv`: re-times startup entries and removes UTC copies of entries already stored.
- "Show data since" identifies entries by number, so two entries that settle at the same time no longer get mixed up in the dropdown.
- `system.txt` shows whether the modem clock displays local time or UTC.

## 1.1.2
- "Show data since" for entries without an end time now starts at the first two clean samples afterwards (modem reachable, no reboot or re-registration, no packet loss). For a modem reboot it starts after the sample that sees the reboot. The disruption of the work itself is no longer counted, and the banner shows the exact start time.
- Releases are created automatically by GitHub Actions when `VERSION` changes on `main`.

## 1.1.1
- First install picks the storage location and retention automatically (largest persistent mount with 512 MB or more free, else `/root`; 400, 180 or 90 days by free space). Existing configs and data are never changed.

## 1.1.0
- **Show data since** filter on the report: tiles, charts, daily summary, incidents and event log start after a chosen maintenance entry.
- **Maintenance Log** tab in LuCI with an inline form, plus confirm/edit/delete.
- Generic settings: `isp_name`, `report_title`, `report_note`; EEE/LED reboot fallbacks on the Settings page.

## 1.0.8
- Maintenance log (CLI), automatic suggestions, chart markers, 24 h before/after comparison.
- Reboot modem from the router (logged).
- Reboot vs re-registration told apart by modem uptime, including in older history.
- Host-route modem access by default; alias mode labelled `<dev>:mm`; DDNS conflict check.
- `rx_missed` (NIC overruns) separated from cable/port errors and flagged above 100 per sample.
- `system.txt`: IRQ affinity, RPS, netdev sysctls, modem model and firmware.

## 1.0.7
- Clearer report header (newest sample, build time, both schedules) and a stale-data warning.

## 1.0.6
- **Download all data**: one zip of CSVs, the report and diagnostics, with addresses masked.

## 1.0.5
- Router–modem Ethernet counters, link drops and speed changes; automatic re-login after a modem reboot.

## 1.0.4
- Setup errors (missing or wrong password) no longer counted as outages.

## 1.0.3
- Files are written world-readable when run from LuCI (uhttpd 403 fix).

## 1.0.2
- Event-log entries written before the modem's clock is set are placed at the real boot time; DRW warnings counted.

## 1.0.1
- Supports firmware that returns the event log without the `GetMultipleHNAPsResponse` wrapper.

## 1.0.0
- First release: S33 polling (HNAP login, SHA-256/MD5, HTTPS/HTTP), CSV history, LuCI report and settings.
