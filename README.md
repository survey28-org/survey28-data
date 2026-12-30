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

## Compare a region

[Try Glengarry, Western Australia](https://survey28.org/data/catalog?bbox=118,-27.25,120,-25.75&signals=au-mineral-occurrences:records,doi-10-4225-25-589c621eabc29:median_nt,ga-gravity-201063:bouguer_median). Pick one field from each of two to four datasets in a box up to 10° wide and high.

```sh
curl -fsS 'https://api.survey28.org/v1/compare?bbox=118.5,-26.5,119,-26&signals=au-mineral-occurrences:records,ga-gravity-201063:bouguer_median'
```

Save `pinned` to repeat the same comparison. Each row in `overlaps` is a list of original cell IDs in signal order; `signals[i].cells[row[i]]` gives its value and whole bounds. The cells must share positive area inside the box. Coarse cells can recur across rows without becoming new samples. A null is not zero, and overlap does not establish independence, correlation or mineral potential.

Filter [assays by element](https://api.survey28.org/v1/observations?dataset=global-whole-rock-assays&symbol=Cu&limit=5) with `symbol=Cu` or another symbol from `/v1/facets`. On `/v1/compare` the filter keeps companion maps and only pairs assays for the same element. Read each cell’s `context` for methods, periods, studies or sheet names. Dates and sample materials are not matched. If an intermediate join exceeds 5,000 matches, choose a smaller area or one element.

## Sources

| Adapter | What it provides |
| --- | --- |
| `catalog` | DataCite publisher deposits and government CKAN catalogs in Australia, Canada, Ireland and the United States. Registry metadata only. |
| `minerals` | Geoscience Australia metal inventories, USGS Alaska Resource Data File and a global porphyry copper compilation. Record counts, not reserves. |
| `mrds` | [Global USGS mineral reports](https://survey28.org/data/catalog?dataset=global-mrds). Compare reported commodities, combinations, development status and record quality. Historical reports are not an inventory of operating mines. |
| `canada` | [Canadian mineral inventories](https://survey28.org/data/catalog?topic=Mining&region=Canada) from Yukon, Québec, Nova Scotia, New Brunswick and Natural Resources Canada. Regional deposit models, selected grades and tonnage medians, work history and project stages. |
| `bedrock` | Western Australia 1:100,000 geological maps. Surface units, area by rock descriptions and mapped fault and shear traces. Legend categories overlap. |
| `gravity` | Geoscience Australia land surveys. Regional distributions of paired Bouguer and free-air gravity anomalies at stations selected for gridding, including support and limited-control counts. |
| `airborne` | Geoscience Australia total magnetic intensity survey grids. Percentiles, variability and valid-node support. Sampled grid nodes are not independent flight measurements. |
| `alberta` | Lake bathymetry from Alberta's published contours. Depths describe surveyed lines rather than the lake floor between them. |
| `nt` | Regional drilling evidence from the Northern Territory Geological Survey. |
| `geochemistry` | USGS soil chemistry at matched depths, with bounds for censored results. |
| `water` | USGS groundwater depths and changes at matched wells and months. |
| `magnetics` | NOAA EMAG2v3 magnetic anomaly levels, variability and coverage at 4 km altitude. |
| `laurentia` | Canadian national bedrock, surface geology and lithology, plus British Columbia and Yukon faults. Map scale and interpretation vary; overlapping compilations are not independent surveys. |
| `africa` | USGS African surface geology and provinces, Reclus tectonic interpretations of East Africa and the Afar Depression geological map. Distinguish gross mapped areas from exposure. |
| `assays` | Global whole-rock distributions by study, rock origin and element, and two USGS ore collections. Positive-only literature data and censored laboratory bounds have different meanings. |
| `corelogs` | Historical drillhole inventories in Québec, Yukon, New Brunswick, Nova Scotia and Western Australia. Report years are not necessarily drilling dates. |
| `spectra` | Western US ASTER and Landsat 8 mineral classifications and four Australian ASTER indices. Counts and relative surface responses are not ore grades. |

These grids describe areas, not individual sites or legal access. A blank area can mean missing data or suppression. Do not infer site coordinates or add overlapping inventories. A change in a source is not necessarily a change on the ground.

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

Each adapter is a **complete snapshot**. The loader stages its records, uploads immutable artifacts, then commits the index and current pointers together. Missing IDs leave current search; pinned history remains readable. An incomplete catalog harvest fails rather than retiring missing publishers. A later run can restore an older release without duplicating its rows. There is no standing VM. Refreshes are operator-triggered; CI checks availability, it does not publish data.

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
