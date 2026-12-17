# optimize_my_pasta_RO

Where should you drive to buy everything for a spaghetti bolognese, and is it worth visiting more than one supermarket?

Given a start point anywhere in Romania, this tool finds three shopping plans for a recipe's ingredient list:

- **Cheapest**: the lowest total cost, groceries plus fuel, across any number of stores.
- **Fastest**: the shortest total time: driving, parking and time spent in each store.
- **Balanced**: the best trade-off between the two, with a slider for what your time is worth.

It also tracks which chains put these ingredients on sale most often, using its own daily price history.

Prices come from [Monitorul Prețurilor](https://monitorulpreturilor.info), the price-comparison service of the Romanian Competition Council (Consiliul Concurenței). Retailers report their shelf prices to it. v1 covers Lidl, Profi, Kaufland, Auchan, Penny, Mega Image and Carrefour.

> **Status:** early development, a university project.
> Done: project setup (Phase 0), the price-service client (Phase 1), product matching with a review page (Phase 2), the daily price collector (Phase 3), store types, opening hours and driving times (Phase 4), the optimizer with the three answers (Phase 5), and a MILP model plus a browser GUI (`bolo gui`).
> Next: sales analytics.

---

## How to run

### 1. Requirements

- Windows, macOS or Linux.
- [Git](https://git-scm.com/downloads).
- [uv](https://docs.astral.sh/uv/), the Python package manager. You don't need to install Python yourself: uv downloads the right version (3.12).

Install uv with one of these:

```powershell
# Windows (PowerShell)
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

```bash
# macOS / Linux
curl -LsSf https://astral.sh/uv/install.sh | sh
```

If you already have Python, `pip install uv` works too.

### 2. Get the code and install

```bash
git clone https://github.com/Vladquq4/optimize_my_pasta_RO.git
cd optimize_my_pasta_RO
uv sync
```

`uv sync` creates a `.venv` folder with Python 3.12 and every dependency. Run commands with `uv run <command>`; you never need to activate the environment yourself.

### 3. Set your start point (optional)

By default, plans start from Piața Victoriei in central Timișoara. To start from your own address, create a private config file:

```bash
cp config.local.example.yaml config.local.yaml     # works in PowerShell too
```

Then edit `start` in `config.local.yaml` with your coordinates. To get them, right-click a spot in Google Maps and click the numbers at the top of the menu. Git ignores `config.local.yaml`, so your address is never committed. Any setting from `config.yaml` can be overridden the same way.

### 4. Driving times: set up a router

Plans need real driving times between your start point and the stores. There are two options; the default is your own router.

**Option A: your own OSRM router in Docker (default).** No account and no limits, and your coordinates never leave your computer. You need [Docker Desktop](https://www.docker.com/products/docker-desktop/), running, and about 4 GB of disk.

```bash
uv run bolo osrm setup     # one time: downloads the Romania map (~350 MB), prepares it (~10 min), starts the router
uv run bolo osrm status    # is it running?
uv run bolo route check    # compare with your seed stores' measured times (±20%)
```

The router runs as the container `bolo-osrm` on `127.0.0.1:5000`, and starts again by itself whenever Docker Desktop starts. `bolo osrm stop` / `bolo osrm start` stop and start it; to update the map, run `bolo osrm setup --force` (once a month or two is plenty).

**Option B: OpenRouteService.** Hosted, so no Docker, but it needs a free [account and key](https://openrouteservice.org/dev/#/signup) (500 requests a day) and sends your coordinates to their servers.

```bash
cp .env.example .env       # then put your key in .env: BOLO_ORS_API_KEY=...
```

Then set `routing: {provider: ors}` in `config.local.yaml`.

Either way, driving times are cached in the database (`data/bolo.db`), so each pair of points is routed once. Start points closer than about 50 m share the cache.

### 5. Commands

Check that the configuration and the recipe load:

```bash
uv run bolo config
```

Ask the price service what it sees around a point. It lists the chains and every supermarket within the radius, the local petrol price, and saves the raw responses:

```bash
uv run bolo probe                                   # around your configured start point
uv run bolo probe --from 44.4268,26.1025 --uat Bucuresti --buffer 2000   # anywhere in Romania
```

| Option | Meaning | Default |
|---|---|---|
| `--from LAT,LON` | the point to search around | `start` in your config |
| `--uat NAME` | city or commune to look up | `Timisoara` |
| `--buffer M` | search radius in metres (max 5000) | `3000` |
| `--term WORD` | catalog search word for the probe products | `zahar` |

> **Note:** `bolo probe` writes its raw responses into `tests/fixtures/monitorul/`, which the tests use. Only commit them if they were probed from a public place, not from your home.

> **Run it from a home connection.** The price service refuses connections from cloud servers, datacenters and many VPNs. The price collector (Phase 3) is meant to run on your own laptop or a Raspberry Pi at home. If you see `TLS handshake refused`, switch off the VPN or run it from home.

### 6. Match products to the recipe

The price service doesn't know that "Bod Zahar Cristal 1kg" counts as *sugar*. Matching links each shopping-list item to real catalog products, in three steps:

```bash
uv run bolo match        # search the catalog, apply the recipe rules, check which nearby chains sell each product
uv run bolo review       # opens a page in your browser to approve or reject candidates
uv run bolo coverage     # shows which item/chain pairs still need a decision
```

- **`bolo match`** takes about 3 minutes at 1 request per second. It writes `data/candidates.json`, which git ignores and you can regenerate any time. `--from LAT,LON` checks offers near another point.
- **`bolo review`** serves a local page at http://127.0.0.1:8765, on your computer only, and saves every click to `data/matches.csv`. Stop it with Ctrl+C.
- **`data/matches.csv`** is committed: it's the approved product list that everything later relies on.
- **`bolo match --rejudge`** re-applies the rules offline after you tighten them in `recipes/bolognese.yaml`. After loosening rules or changing search terms, run a full `bolo match`.

Matching is done when `bolo coverage` shows no `REVIEW` cells: every chain that sells an item near you has at least one approved product.

### 7. Collect prices every day

The price service keeps no history, so the tool keeps its own: every run stores a snapshot of today's prices for all approved products, plus the local petrol price.

```bash
uv run bolo collect            # one collection around your start point (about 2 minutes)
uv run bolo status             # recent runs, database totals, stale prices
uv run bolo schedule install   # run it automatically every day at 07:30 and 18:30
```

- **Where the data goes:** `data/bolo.db`, a SQLite file that git ignores. It holds stores around your start point, so it stays on your machine.
- **Repeated prices aren't duplicated.** A product, store and price date seen before is not stored again; a changed price is a new snapshot.
- **The 50-store cap is handled:** when a chain has more than 50 stores in the area, the collector splits the circle into four smaller ones until each reply fits.
- **Stale prices:** a price whose date is more than 7 days old counts as stale; `bolo status` reports them.
- **Failures:** if one chain fails, the run continues with the others (status `partial`). If the whole run fails, it waits 10 minutes and tries again, up to 3 times. Everything is logged to `logs/collect.log`.
- **Options:** `--from LAT,LON --label NAME` collects somewhere else, `--radius KM` changes the area, `--quiet` logs only to the file.

**The schedule on Windows** is a Task Scheduler task called *bolo collect prices*. It runs under your account while you're logged in, with no console window, and catches up after the laptop was asleep or off. Check it with `uv run bolo schedule show`; remove it with `uv run bolo schedule remove`. On Linux or a Raspberry Pi, `bolo schedule install` prints the crontab lines to add instead.

Collecting is done when `bolo status` reports successful runs on two consecutive days. For the sales analysis, keep it running for 4–6 weeks.

### 8. Stores: type, opening hours, driving time

```bash
uv run bolo stores                           # the 30 nearest stores: format, hours today, open now?, drive time
uv run bolo stores --at "2026-12-24 19:00"   # open at that time? (holidays included)
uv run bolo stores --chain profi --why       # only one chain, and which rule set each format
uv run bolo route to --to 45.7489,21.2087    # drive time from your start point to any point
```

- **Store format** decides how long a visit takes (`store_formats` in `config.yaml`): a hypermarket, a supermarket or a small proximity store (Profi City/Go, Shop&Go, Carrefour Express). It comes from the store's name and type in the price service and from OpenStreetMap, by the rules in `config.yaml`.
- **Opening hours** come from OpenStreetMap when it has them, otherwise from the price service, otherwise from the chain's typical hours. `bolo stores` shows which, per store.
- **Holidays:** Romania's public holidays are worked out for every year, Orthodox Easter included. Stores close on 25 December, 1 January and Easter Sunday, and at 18:00 on 24 and 31 December, as set under `special_days` in `config.yaml`.
- **Wrong format or hours?** Correct a store in `config.local.yaml` with its id from `bolo stores`:

  ```yaml
  store_overrides:
    "12345": {format: proximity, opening_hours: "Mo-Su 07:00-23:00", note: checked in person}
  ```

- **Where OpenStreetMap data comes from:** the same Romania map file the router uses, in `data/osrm/`. Every `bolo collect` refreshes store details from it automatically. Without Docker, `bolo stores --download` fetches just the map file (~350 MB).

### 9. Plan the shopping trip

```bash
uv run bolo plan                                   # from your start point, leaving now
uv run bolo plan --at "2026-12-12 09:30" --vot 0.25
uv run bolo plan --from 45.7489,21.2087 --skip sugar,bay_leaves --front
```

It prints three plans: **Cheapest** (least money), **Fastest** (least time) and **Balanced** (least money + value of time × minutes). For each stop you get the arrival time and what to buy there, with the product and its price.

| Option | Meaning | Default |
|---|---|---|
| `--from LAT,LON` | start point (and end: plans are round trips) | `start` in your config |
| `--at 'YYYY-MM-DD HH:MM'` | departure time; stores must be open on arrival | now |
| `--vot LEI` | what a minute of your time is worth, for Balanced | `0.5` (30 lei/hour) |
| `--max-stops N` | most stores in one plan | `4` |
| `--skip ITEM,...` | items you already have (or set `plan.pantry` in config) | none |
| `--front` | also list every plan no other plan beats on both money and time | off |
| `--brief` | hide the item lines | off |

How it works:

- **Price per item and store:** the cheapest approved product whose price is under 7 days old. Loose produce costs its price per kg × a typical weight (one onion = 0.15 kg). Products sold per piece or per bunch cost their price. Packaged items cost the whole package. The minced meat is the cheapest combination of packs that reaches 1 kg, or the counter price for 1 kg. A row where the retailer's name has nothing in common with the product is dropped: retailers sometimes report a price under the wrong product.
- **Fewer stores first:** a store is dropped when another is no farther, sells everything it sells at no higher price, takes no longer inside and is open at least as long. This keeps the nearest store of each chain and price group.
- **Every plan:** every set of 1 to 4 of the remaining stores, in every visiting order. Each item is bought where it is cheapest among the plan's stores. Money = groceries + fuel for the round trip, at the local petrol price and your car's consumption. Time = driving + parking + time in each store (by store type; `store_formats` in `config.yaml`). A plan counts only if every store is open from arrival until you're done there.
- **The answers are exact:** the search skips a store set only when an already-found plan is provably at least as cheap and as fast. It takes about half a second for 60 stores; a cold start of the command adds about a second for Python itself.

Shopping more than once at different chains saves money, but costs time: the last line of the output says how many lei per extra hour the cheapest plan saves over the fastest.

**The MILP check.** `uv run bolo plan --milp` also states the problem as a mixed-integer linear program (`optimizer/milp.py`: a Traveling Purchaser Problem with time windows) and solves it with the HiGHS solver from SciPy. It prints the model's size and whether the optimum values agree with the search. On 53 stores the model has about 3,800 variables and 9,500 constraints, and HiGHS needs a few seconds where the search needs half a second.

### 10. The planner in your browser

```bash
uv run bolo gui          # opens http://127.0.0.1:8766
```

The same planner with a map: click the map to move the start point, pick a departure time, the most stores per trip and what you already have, then **Find the three plans**. The right panel shows Cheapest, Fastest and Balanced with every stop and item; the left shows the Pareto front. The *time is worth* slider moves the Balanced plan along the front instantly, and **Solve the MILP** runs the check above on the current search. The page runs on your computer only; the map tiles come from OpenStreetMap, so it needs internet. If the OSRM router is not running, drive times for new points fall back to straight-line estimates, with a notice.

### 11. Tests and code checks

```bash
uv run pytest            # unit tests; offline, they use saved responses
uv run ruff check .      # lint
uv run ruff format .     # auto-format
```

---

## Configuration

| File | Committed? | What it holds |
|---|---|---|
| `config.yaml` | yes | defaults: search radius, max stops, car consumption, fallback fuel price, in-store time per store type, value of time, pantry items, chains with their format rules and typical hours, routing, holidays, data-source settings |
| `config.local.yaml` | **no** | your private overrides: start point, reference stores, store corrections |
| `recipes/bolognese.yaml` | yes | the shopping list: 14 items, Romanian search terms, which products count, and how each is priced |
| `.env` | **no** | API keys |

Recipes are plain YAML, so another dish needs a new file in `recipes/`, not new code.

## How the data source behaves

Learned from real responses, and handled by the code:

- A single store query returns **at most 50 stores**. In a city, one chain can fill that alone (Profi has more than 50 stores within 3 km of central Timișoara). The client queries one chain at a time and warns when a reply hits the cap.
- Product names have **no diacritics** ("Zahar", not "Zahăr"), so all matching normalizes text first.
- The service keeps **no price history**. The collector takes daily snapshots, and the sales analysis runs on them.
- The server sends an **incomplete TLS certificate chain**. The missing public intermediate certificate ships in `src/bolo/sources/certs/`, and verification stays on.
- The store **type** is only "Hypermarket", "Supermarket" or "Supermarket & Discounter", and **opening hours** are empty for most stores. OpenStreetMap fills both gaps: store names there say "Profi City", "Profi Go", "Carrefour Express". Profi's franchise stores (Go, Loco) are typed "Supermarket & Discounter" and named after their street.

## Project layout

```
src/bolo/
  config.py            typed config and recipe models (pydantic)
  cli.py               the `bolo` command
  text.py              text normalization (diacritics, case)
  sources/
    http.py            rate-limited HTTP client with retries
    monitorul.py       Monitorul Prețurilor client and XML parsers
    probe.py           `bolo probe`
  matching/            product matching: sizes, rules, candidates, review page
  collector.py         daily price snapshots (`bolo collect`, `bolo status`)
  db.py                SQLite schema
  schedule.py          Task Scheduler / cron setup
  geo.py               distances, splitting search circles
  hours.py             opening hours: OSM syntax, the service's Romanian text, holidays
  stores.py            store format and hours per store (`bolo stores`)
  sources/osm.py       OpenStreetMap shops: local map file or Overpass, matched to stores
  routing/             drive-time matrices: OSRM, OpenRouteService, estimate; cache;
                       `bolo route`, `bolo osrm` (Docker setup)
  optimizer/
    prices.py          cost of each item at each store (pack, loose, weight target)
    engine.py          pruning, the search, Pareto front, Cheapest/Fastest/Balanced
    planner.py         database + router -> plans (`bolo plan`)
    report.py          the printed plans
    milp.py            the same problem as a MILP, solved with HiGHS (`bolo plan --milp`)
  web/                 `bolo gui`: local server and the Leaflet map page
recipes/bolognese.yaml
config.yaml
tests/                 pytest; tests/fixtures/ holds real saved responses
```

## License

GPL-3.0. See [LICENSE](LICENSE).
