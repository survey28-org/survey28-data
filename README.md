# Survey 28 Data

[Dataset catalog](https://survey28.org/data/catalog) · [API guide](https://survey28.org/data/api) · [OpenAPI](https://api.survey28.org/openapi.json) · [Agent guide](https://survey28.org/data/api.txt)

Search public natural resource datasets and compare regional observations across sources. No account, key or paid tier. The [research archive](https://github.com/survey28-org/survey28) is a separate collection of investigations and their evidence.

```sh
curl -fsS 'https://api.survey28.org/v1/datasets?indexed=true'
curl -fsS 'https://api.survey28.org/v1/datasets?q=copper&limit=5'
curl -fsS 'https://api.survey28.org/v1/observations?bbox=130,-22,135,-18&limit=3'
```

`indexed=true` selects datasets with observations and a GeoParquet download. Other records are citations: follow `source` to check access and terms. Their `region` is the publishing jurisdiction, not a surveyed footprint. Topics are assigned from titles. A catalog match is not evidence of mineralization.

For reproducible analysis, save the dataset ID and release. Request `/v1/datasets/{id}?release={release}` and `/v1/observations?dataset={id}&release={release}`. Follow `next` verbatim until null. Unpinned searches follow current data and may change between requests. Check `bytes` before downloading and `sha256` afterward. Read the field definitions, units, coverage and suppression rules in the pinned metadata. Cite the original publisher, source, publication and retrieval dates, license and Survey 28 release. The MIT license covers this code, **not** third-party data.

To [find copper assays in a region](https://survey28.org/data/catalog?bbox=-120,35,-115,40&assay=Cu), query `/v1/datasets?bbox=-120,35,-115,40&symbol=Cu`. `matched` counts regional records with that element touching or overlapping the box, not mentions in a title. Use either record filter or both. `count` and the GeoParquet file describe the whole release. Pass the same filters with `dataset` and `release` to `/v1/observations` to inspect the matching records.

## Open a map layer

[Download regional drilling coverage as GeoJSON](https://api.survey28.org/v1/observations?dataset=nt-drilling&release=58507515731c17fa&format=geojson&download=true) for QGIS or ArcGIS Pro. Use **Add Vector Layer** in QGIS or **JSON To Features** with polygon geometry in ArcGIS Pro. Features are whole WGS84 cells, not sites. `s28_metadata` links to field definitions and units. Two elements in a cell or a drillhole need not come from the same sample.

Set `format=geojson` on one dataset’s observation query. Follow `next` until null or add `download=true` for one complete file of up to 1,000 matches. A download cannot include `limit` or `cursor`. Narrow larger selections or use GeoParquet. See the [API guide](https://survey28.org/data/api) for Python and DuckDB examples.

## Export several layers for one region

[Plan a soil chemistry and magnetic field export](https://api.survey28.org/v1/exports?datasets=us-soil-geochemistry,emag2&bbox=-124,38,-122,40&relation=interior). Supply a WGS84 `bbox` and 1–12 distinct indexed IDs in layer order. Mix `id` for current data with `id@release` for an exact edition. Save the manifest and its `pinned` URL to reproduce the selection.

```sh
curl -fsS 'https://api.survey28.org/v1/exports?datasets=us-soil-geochemistry@37106c572f7cbd44,emag2&bbox=-124,38,-122,40&relation=interior' > layers.json
jq -r '.layers[] | [.dataset.id, .matched, .dataset.bytes, .dataset.sha256, .dataset.download] | @tsv' layers.json
```

- **QGIS:** For each layer with matches, save `geojson.download` and add it as a vector layer. Above 1,000 matches this link is null. Narrow the box, follow `geojson.page` and each `next` until null, or use GeoParquet. A GIS may otherwise load only the first page. `observations` starts the same selection in ordinary JSON.
- **Bulk analysis:** `dataset.download` accepts HTTP byte ranges and always serves the **full** GeoParquet release. Verify the full file against `dataset.bytes` and `dataset.sha256`, not a range or the GeoJSON. `totals.bytes` and `totals.count` include every full release, even those with zero matches. `matched` counts filtered records, not unique locations.
- **Scope:** `bbox=west,south,east,north` can cross the antimeridian (west greater than east). On exports, datasets, observations and timelines, `relation=interior` excludes edge and corner contacts; the default `intersects` includes them. Both keep whole cells. Comparisons always require positive area. Use `-180,-90,180,90` for all regions.

Each export layer retains its own publisher, source, dates, licence, method and units. Optional `symbol`, `reference` and `through` apply to every layer independently, as on observations. A companion map without a requested element gets zero matches, not a spatial join. Missing or metadata-only releases fail the request rather than silently dropping a layer.

## Trace evidence through time

[Québec GM 62155](https://survey28.org/data/catalog?reference=sigeom%3AGM+62155) connects a disclosure cohort to rock assays by full document number. Follow any observation’s `references` with `reference` on datasets or observations. Keys distinguish SIGÉOM documents, BCGS and Yukon sample histories, Gard studies and local map legends. Group membership does not attribute every method to every document, and a local map code is not a global formation ID. Follow each release separately for citation.

```sh
curl -fsSG 'https://api.survey28.org/v1/observations' --data-urlencode 'reference=sigeom:GM 62155' --data 'symbol=Cu'
curl -fsS 'https://api.survey28.org/v1/timeline?dataset=quebec-examine-history&through=1980'
```

[Explore annual disclosures](https://survey28.org/data/catalog?dataset=quebec-examine-history). Save `pinned` to replay a timeline. `reports` counts additions, not running totals. Use the same `dataset`, `release`, `bbox` and `through` on observations to retrieve the cohorts. The cutoff includes its final year and excludes records without explicit `available_year`. Archive dissemination is not discovery, publication or the availability of later interpretations. Suppressed cells are missing, not zero.

## Compare a region

[Try Glengarry, Western Australia](https://survey28.org/data/catalog?bbox=118,-27.25,120,-25.75&signals=au-mineral-occurrences:records,doi-10-4225-25-589c621eabc29:median_nt,ga-gravity-201063:bouguer_median). Pick one field from each of two to four datasets in a box up to 10° wide and high.

```sh
curl -fsS 'https://api.survey28.org/v1/compare?bbox=118.5,-26.5,119,-26&signals=au-mineral-occurrences:records,ga-gravity-201063:bouguer_median'
```

Save `pinned` to repeat the same comparison. Each row in `overlaps` is a list of original cell IDs in signal order; `signals[i].cells[row[i]]` gives its value and whole bounds. The cells must share positive area inside the box. Coarse cells can recur across rows without becoming new samples. A null is not zero, and overlap does not establish independence, correlation or mineral potential.

Filter [assays by element](https://api.survey28.org/v1/observations?dataset=global-whole-rock-assays&symbol=Cu&limit=5) with `symbol=Cu` or another symbol from `/v1/facets`. On `/v1/compare` the filter keeps companion maps and only pairs assays for the same element. Read each cell’s `context` for methods, periods, studies or sheet names. Dates and sample materials are not matched. If an intermediate join exceeds 5,000 matches, choose a smaller area or one element.

[Compare Québec reports, drilling and bedrock](https://survey28.org/data/catalog?bbox=-79,47,-78,48&signals=ckan-7dcb80a6-eb36-47fd-88d7-5f61562cc48a:reports,ckan-2f367972-7a55-47f9-aaa6-6d3939b7136f:holes,ckan-d4f80bd3-17e3-a7e8-4bfe-d22a430678d5:mafic_volcanic_km2). `first_publication_year` describes the documents, `first_dissemination_year` their first recorded dissemination and `first_drill_year` the holes. A spatial match does not identify the report for a particular hole. Report counts refer to catalogue numbers, not PDFs, discoveries or independent campaigns.

## Sources

| Adapter | What it provides |
| --- | --- |
| `catalog` | DataCite publisher deposits and government CKAN catalogs in Australia, Canada, Ireland and the United States. Registry metadata only. |
| `boreal` | Natural Resources Canada national models of magmatic nickel, flake graphite and Mississippi Valley-type lead-zinc prospectivity. Quartiles of relative scores, not discoveries or measurements. Contains information licensed under the Open Government Licence – Canada. |
| `seismicity` | USGS regional earthquake counts, magnitude families and focal depths. Only USGS-reviewed locations and magnitudes. |
| `latitudes` | [Skaergaard, East Greenland](https://doi.org/10.5066/p91ovg7g). USGS airborne total and ground vertical magnetic fields and four gravity reductions, with separate spatial support. |
| `porphyry` | USGS Arizona whole-rock ICP-OES analyses by field season, unit age and element. Reporting limits and quartile bounds, not paired samples. |
| `nordic` | [Swedish rock chemistry](https://api.sgu.se/oppnadata/bergartskemi/ogc/features/v1/collections/bergartskemi), Geological Survey of Sweden (SGU), CC0. Analytical methods, laboratory and grinding vessel labels, sample context and reporting bounds. |
| `minerals` | Geoscience Australia metal inventories, USGS Alaska Resource Data File and a global porphyry copper compilation. Record counts, not reserves. |
| `mrds` | [Global USGS mineral reports](https://survey28.org/data/catalog?dataset=global-mrds). Compare reported commodities, combinations, development status and record quality. Historical reports are not an inventory of operating mines. |
| `canada` | [Canadian mineral inventories](https://survey28.org/data/catalog?topic=Mining&region=Canada) from Yukon, Québec, Nova Scotia, New Brunswick and Natural Resources Canada. Regional deposit models, selected grades and tonnage medians, work history and project stages. |
| `bedrock` | Western Australia 1:100,000 geological maps. Surface units, area by rock descriptions and mapped fault and shear traces. Legend categories overlap. |
| `frontiers` | GÜK200 © Bundesanstalt für Geowissenschaften und Rohstoffe (BGR), Hannover; DTK200, BKG, Frankfurt a.M. Modified by Survey 28 under GeoNutzV. German geological units, superposed layers and structural line lengths by sheet. |
| `gravity` | Geoscience Australia land surveys. Regional distributions of paired Bouguer and free-air gravity anomalies at stations selected for gridding, including support and limited-control counts. |
| `transects` | Geoscience Australia Mardat ship surveys. Levelled magnetic and gravity anomalies and signed bathymetry by source profile, with separate position support for each channel. Day indices are not dates. Not for navigation. |
| `airborne` | Geoscience Australia total magnetic intensity survey grids. Percentiles, variability and valid-node support. Sampled grid nodes are not independent flight measurements. |
| `tellus` | [Ireland, Merge2022](https://gsi.ie/data-and-maps/geophysics/): magnetic anomaly, vertical and tilt derivatives and two modelled resistivity channels. Contains Irish Public Sector Data (Geological Survey Ireland) licensed under a [Creative Commons Attribution 4.0 International (CC BY 4.0) licence](https://creativecommons.org/licenses/by/4.0/). Contains UK public sector information (Geological Survey of Northern Ireland) licensed under the [UK Open Government Licence v3.0](https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/). |
| `alberta` | Lake bathymetry from Alberta's published contours. Depths describe surveyed lines rather than the lake floor between them. |
| `nt` | Regional drilling evidence from the Northern Territory Geological Survey. |
| `reports` | Canadian exploration archives: Québec SIGÉOM EXAMINE, Yukon assessment and YMEP reports and New Brunswick Reports of Work. Publication, filing and release dates have different meanings. The index licence does not cover report attachments. |
| `chronology` | Annual first dissemination of Québec GM documents, with archive identifiers and E6R08 work categories. Do not sum this series with the all-years inventory. |
| `pages` | [USGS Mineral Commodity Summaries](https://www.usgs.gov/centers/national-minerals-information-center/mineral-commodity-summaries), 2000–2026 editions. Country mine production and U.S. state production values with PDF pages, correction markers and earlier vintages. National envelopes are not mine locations. |
| `filings` | Western Australian WAMEX, Queensland GSQ, TasExplor and three NZP&M series. Report periods, archive tags and document counts, not work locations. Crown Copyright: New Zealand Petroleum and Minerals, Ministry of Business, Innovation and Employment 2019. Pass on the [source metadata](https://gis.nzpam.govt.nz/server/rest/services/Public/GeodataCatalogue_Layers/MapServer/info/iteminfo?f=pjson); information may be out of date. |
| `flights` | USGS [digital aeromagnetic profiles](https://pubs.usgs.gov/of/2002/ofr-02-361/mag_home.html) and [Alaska profiles](https://pubs.usgs.gov/of/1999/ofr-99-0503/REPORT.HTM). Compare like channels and magnetic datums. Acquisition dates and line coverage are provided per component. |
| `conductors` | Québec [airborne electromagnetic anomalies](https://www.donneesquebec.ca/recherche/dataset/geophysique) by EXAMINE publication. Follow a [DP number](https://api.survey28.org/v1/datasets?reference=sigeom%3ADP%20042) to find its regional picks. Cultural and doubtful symbols are not drilling outcomes. |
| `socle` | Québec [bedrock structures](https://www.donneesquebec.ca/recherche/dataset/geologie-du-socle) by map symbol, and [density and magnetic susceptibility](https://www.donneesquebec.ca/recherche/dataset/proprietes-physiques) by sample coverage. Geophysically inferred faults are not independent confirmation of an anomaly. |
| `waterchem` | [British Columbia regional water chemistry](https://open.canada.ca/data/en/dataset/c3dbb093-da74-43ce-af2b-7aeb10bd6aa9) linked to published hydro records. Compare detection bounds by report, method and water type. |
| `ozarks` | [USGS southeast Missouri igneous rocks](https://doi.org/10.5066/f7w0955d) by collection phase, core or outcrop and method. Read quantified quartiles alongside censored counts. |
| `laboratory` | British Columbia and Yukon regional sediment chemistry and Québec SIGÉOM outcrop and erratic assays linked to EXAMINE assessments. Separate analytical methods, source reports and manual versus automated compilation. Bounds reflect reporting limits, not statistical uncertainty. |
| `sediments` | [Southeast Ireland lithium and Tellus sediment chemistry](https://data.gov.ie/dataset/66ba24fb-46c4-4246-a9c4-b4a4d2649a94) and [shallow topsoil](https://data.gov.ie/dataset/7520bfe1-d548-4ffb-bdd8-18cc534df855). Uses published values, including substitutions. Contains Irish Public Sector Data (Geological Survey Ireland) licensed under a [Creative Commons Attribution 4.0 International (CC BY 4.0) licence](https://creativecommons.org/licenses/by/4.0/). |
| `cordillera` | Geological units, ages and structural traces from SEGEMAR (Argentina), Servicio Geológico Colombiano and USGS maps of the Caribbean and Greater Antilles. Map codes belong to individual legends. |
| `tethys` | Geological units, structures and subsurface contours across South and Central Asia, Northeast China, Myanmar and Japan. Includes the [Seamless Digital Geological Map of Japan V2](https://gbank.gsj.jp/seamless/) from the Geological Survey of Japan, AIST. Cells can contain several mapped units or trace types. |
| `geochemistry` | USGS soil chemistry at matched depths, with bounds for censored results. |
| `chemistry` | [USGS stream sediment and sedimentary outcrop chemistry](https://doi.org/10.5066/p1fxe9gk) by analytical method, material and submission decade. Samples can recur across elements. |
| `australianchem` | Geoscience Australia [lithium series](https://doi.org/10.26186/149233), [paired mercury](https://doi.org/10.26186/150328), [northern](https://doi.org/10.26186/150832) and [national](https://doi.org/10.26186/150833) outlet sediment mineralogy and cation exchange capacity. Samples can recur across products. |
| `intervals` | [Geoscience Australia IGC pilot](https://doi.org/10.26186/150804), screened against WAMEX releases and state collars. Support and censored values by along-hole interval midpoint, not vertical depth or ore thickness. |
| `water` | USGS groundwater depths and changes at matched wells and months. |
| `aquifers` | [Danish groundwater bodies](https://doi.org/10.22008/FK2/HHGESF), Lars Troldborg, GEUS Dataverse V9. Polygon areas by geological horizon and links to surface water and ecosystems. Adaptation under [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/). Horizons can overlap. |
| `magnetics` | NOAA EMAG2v3 magnetic anomaly levels, variability and coverage at 4 km altitude. |
| `laurentia` | Canadian national bedrock, surface geology and lithology, plus British Columbia and Yukon faults. Map scale and interpretation vary; overlapping compilations are not independent surveys. |
| `africa` | USGS African surface geology and provinces, Reclus tectonic interpretations of East Africa and the Afar Depression geological map. Distinguish gross mapped areas from exposure. |
| `assays` | Global whole-rock distributions by study, rock origin and element, and two USGS ore collections. Positive-only literature data and censored laboratory bounds have different meanings. |
| `corelogs` | Historical drillhole inventories in Québec, Yukon, New Brunswick, Nova Scotia and Western Australia. Report years are not necessarily drilling dates. |
| `spectra` | Western US ASTER and Landsat 8 mineral classifications and four Australian ASTER indices. Counts and relative surface responses are not ore grades. |
| `orbital` | Survey 28 analysis of University of Maryland GLAD Landsat products under CC BY 4.0. Matched positions across twelve years of water observations in Inner Asia and five land-cover epochs in central and southern Africa. Changes are not mineral identifications or attributed causes. |

These grids describe areas, not individual sites or legal access. A blank area can mean missing data or suppression. Do not infer site coordinates or add overlapping inventories. A change in a source is not necessarily a change on the ground.

## Review publisher changes

[Publisher watch](https://github.com/survey28-org/survey28-data/actions/workflows/watch.yml) runs Wednesdays at 14:37 UTC and on demand. Read the run summary or download `publisher-watch/watch.json` within 28 days. This is a review queue, not an ingest manifest. It checks 21 calendar days of registry edits against current Survey 28 IDs, with a maximum of 125 matches and 40 comparisons per feed. Failed or incomplete checks are recorded as gaps and fail the run. Proposals can recur while in the window.

```sh
uv run --no-project --with requests==2.34.2 python -B -m ops.watch > watch.json
```

A new ID can describe existing data, and an edited citation need not imply new measurements. Verify the original edition, rights, sensitivity, units and geographic support before building a release. The monitor does not download source files or have permission to publish.

## Continuous research

[Scheduler status](https://research.survey28.org/status) reports the latest tick, licensed citations screened, candidates, retries and agent activity. Every five minutes the research Worker checks up to six citations against official CKAN and DataCite records. It adds new catalog editions daily, skips retired or promoted records, and rechecks after 30 days. These are **leads**, not measured datasets. A file format or mention of a measurement does not establish access, rights or quality.

Apply `research/schema.sql` once after `schema.sql`. Use a separate uncached Hyperdrive role with only `USAGE` on schema `research`, `SELECT` on `research.current`, `SELECT, UPDATE` on `research.control` and `SELECT, INSERT, UPDATE` on `research.jobs`. Use `npm run deploy:research` for that Worker. `npm run test:research` needs a direct short-lived research login in `RESEARCH_DATABASE_URL` and two eligible citations. It rolls back all changes.

For local agent review on a Mac, sign into your personal Codex subscription in `omp`, deploy the research Worker, then run `node research/install.mjs` from this directory. It installs `org.survey28.research` at login and stores a private claim key under `~/Library/Application Support/Survey28/Research` and as the Worker's `RESEARCH_KEY` secret. Reinstall after changing the local reviewer. No Cloudroom credits, GitHub access or data downloads are required for review.

The Mac checks for work every 15 minutes while awake. At most two candidates every six hours go to separate tool-free GPT-6.3 Astra xhigh sessions. When both queues have work, one reviews chemistry and the other reviews geographic coverage. The director rechecks the citation and licence and records a `shortlist` or `hold` with the next verification step. A shortlist is a lead for a remote sample audit, not permission to publish. No machine or database credentials go to the models. Check `reviews.log` in the installation folder and `SELECT dataset,release,result FROM research.jobs WHERE received IS NOT NULL ORDER BY received DESC LIMIT 20`. Never log the private token column.

`agent_dispatch` indicates whether assignments are enabled, not whether the Mac is online. Check `last_dispatch`, `in_review` and `reviewed` for activity. An expired assignment gets one more attempt. After three batches with no receipts, fix the local problem and reset `research.control.dispatch_errors` to zero. Remove the Worker secret to stop new assignments, or use `UPDATE research.control SET enabled=false` to pause screening too. Restore `enabled=true` to resume. Pause does not cancel work already sent.

## Refresh on remote compute

Use Node 24, `uv`, `zip` and a signed-in Google Colab account. Run from this directory. The first command builds and validates on a disposable CPU runtime **without** publishing. No datasets are copied back. The second also publishes; run it only as an authorized maintainer with a reviewed checkout. It uses the signed-in PlanetScale and Cloudflare CLIs, `psql` 17+ and `npm ci`.

```sh
node ops/refresh.mjs geochemistry
node ops/refresh.mjs --publish --org "$PLANETSCALE_ORG" canada mrds
node ops/refresh.mjs --publish --org "$PLANETSCALE_ORG" gravity
node ops/refresh.mjs --publish --org "$PLANETSCALE_ORG" bedrock
node ops/refresh.mjs --publish --org "$PLANETSCALE_ORG" airborne
```

Run one publishing command at a time. Each invocation rotates the upload token and obtains a short-lived database role, with no account credentials in the compute job. It streams approved originals to private R2 blocks and records their order in a private manifest. Source files with unsuitable redistribution terms or sensitive content need not be retained. The manifest includes the recipe hash, source attribution, release IDs, file checksums and observation counts. Record the manifest key printed by each run.

Manual refreshes are **complete snapshots**. The loader stages records, uploads immutable artifacts, then commits the index and current pointers together. Missing IDs leave current search; pinned history remains readable. An incomplete catalog harvest fails rather than retiring missing publishers. A later run can restore an older release without duplicating its rows. CI checks availability; it does not publish data.

To promote an already reviewed remote build without re-fetching the publisher, use a **trusted, operator-controlled** Colab runtime with this checkout and the pinned requirements installed in `/content`. Run `python -m ingest.release tellus tellus` there. After inspecting the results, use `node ops/refresh.mjs --session "$SESSION" "tellus@$MANIFEST_SHA256"` locally with the full manifest hash printed by the build. Supply multiple `source@hash` pairs for multiple workspaces. The command checks the manifests, adapter, release writer, requirements and derived files without publishing. Attached workspaces cannot contain `raw/`. Add `--publish --org "$PLANETSCALE_ORG"` only after all writers have stopped and you have reviewed the code, rights and outputs. A digest identifies a build, not a trustworthy runtime. The attached session remains yours to stop.

### Scheduled public intake

On a signed-in Mac with the prerequisites above and the research schema installed, run `node ops/install.mjs --org "$PLANETSCALE_ORG"` from a reviewed checkout. This installs `org.survey28.ingestion` at login. It checks every 30 minutes while awake and catches up after sleep. Reinstall to change the approved code. The scheduler never pulls code from a branch, takes publication instructions from a model or runs a full catalog refresh.

- Weekly: add new USGS CC0 dataset citations from a rolling 14-day DataCite window, subject to the catalog screens. No observations are inferred. A truncated search or excess comparisons stop the batch.
- Weekly, on a separate CPU without publisher credentials: discover new Norwegian and New Zealand survey products within `ops/surveys.json`. Check public IDs, screen rights, build the regional datasets and retain only compact `review-<source>.json` reports in the intake directory. Review the source, terms, fields, method, coverage and digest before placing a new batch in `ops/approved.json` and reinstalling. A report is not an approval.
- Monthly: rebuild regional USGS seismicity through the last month with a full additional month for review. Exclude other networks and suppress sparse cells. Only changed results are published.
- Once per approved edition: each entry in `ops/approved.json` pairs the exact eligible citation release (or `null` for a new ID, never a retired one) with the SHA-256 of a reviewed GeoParquet build. A shortlist alone cannot authorize publication. Changes to source permissions, coverage or approved bytes require review.

Scheduled runs cannot retire other IDs. Each run checks the expected prior versions again at commit and verifies the public API and measured files afterward. A saved receipt lets the next run verify a committed release after interruption. Up to four sources share a disposable CPU runtime, each with its own publication transaction and verification receipt. A rejected source does not stop the others. The scheduler permits at most six allocation attempts per rolling day, with no start below ten compute units. A source stops after two unsuccessful runs. Unavailable CPU capacity counts toward the daily limit, not against the source.

Check `status.json` and `intake.log` under `~/Library/Application Support/Survey28/Ingestion`. Create `STOP` there to pause new work; remove it to resume. Pausing does not cancel an authorized upload. After investigating a held job, with the agent idle, reset only that source’s `failures` in `status.json` to zero. Keep its receipt. Unload with `launchctl bootout gui/$(id -u)/org.survey28.ingestion` and remove its plist from `~/Library/LaunchAgents` to disable future logins.

### Add a publisher

Implement `build(work)` in `ingest/sources/<name>.py`. Follow the release contract in `ingest/release.py` and an existing adapter. Use a distinct, stable ID per dataset. To upgrade a registry citation, use that exact ID and source URL with newer measured data. Its previous releases remain citable; future registry refreshes cannot downgrade it. Never reuse another measured adapter’s IDs.

Record license, attribution, method, limits and field units; do not label a registry update as a publication date. Use `work/raw/` only for authorized private retention. Read inputs as data, never as code. Before promotion, independently review permission, coordinates, units, nulls and missingness. Exclude sensitive subjects and access details. Suppress sparse exploration bins; do not publish raw sites. Uranium requires separate manual review.

## Operate and verify

`schema.sql` initializes a fresh PostgreSQL database with PostGIS and pg_trgm. Bind Hyperdrive to a role with SELECT only on `datasets`, `releases` and `observations`. Keep the two R2 buckets private. Only the separate, expiring upload service receives both bindings. The public Worker can access only the release bucket, and only `data.survey28.org` serves files. Custom domains and bindings are in the Wrangler configurations. Use a different account's own identifiers and domains for an independent deployment.

```sh
npm ci
npm run check
npm run deploy
npm test
```

`npm test` exercises the public service, including pagination, geospatial boundaries and HTTP ranges. It reads only a Parquet header and footer. For full checksum, GeoPandas filtering and API-to-file comparisons, run **remotely**, not on a storage-constrained computer:

```sh
uvx --from google-colab-cli==0.8.1 colab run --timeout 900 test/verify.py
```
