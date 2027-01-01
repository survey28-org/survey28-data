import postgres from 'postgres';

function metadata(sql) {
  // R2 sizes fit exactly in a JavaScript number. Return arrays as JSON so a
  // fresh Worker connection doesn't need a PostgreSQL type-catalog round trip.
  return sql`r.dataset as id, r.release, r.title, r.description, r.publisher,
    r.region, r.topic, r.source, r.license, r.license_url, r.retrieved,
    to_char(r.published, 'YYYY-MM-DD') as published, r.methodology, r.fields,
    r.count, to_json(r.bbox) as bbox, 'https://data.survey28.org/' || r.file as download,
    r.bytes::float8 as bytes, r.sha256`;
}

function facets(sql) {
  // Seek the next element in observation_symbol. Check the pointer with a
  // scalar lookup: a join can scan and sort every dataset on each iteration.
  const next = after => sql`select o.properties->>'symbol' as symbol
    from observations o
    where o.properties ? 'symbol' ${after ? sql`and o.properties->>'symbol' > a.symbol` : sql``}
      and o.release = (select c.release from datasets c where c.id = o.dataset)
    order by o.properties->>'symbol' limit 1`;
  return sql`with recursive assays as (
      (${next(false)})
      union all
      select n.symbol from assays a cross join lateral (${next(true)}) n
    )
    select
      coalesce(json_agg(distinct r.topic order by r.topic), '[]'::json) as topics,
      coalesce(json_agg(distinct r.region order by r.region), '[]'::json) as regions,
      (select coalesce(json_agg(symbol order by symbol), '[]'::json) from assays) as symbols,
      (count(*) filter (where r.count > 0))::int as indexed,
      count(*)::int as total
    from datasets d join releases r on (r.dataset, r.release) = (d.id, d.release)`;
}

function search(sql, q) {
  const text = sql`lower(r.title || ' ' || r.description || ' ' || r.publisher)`;
  // Short literals can't supply a trigram. Don't scan the entire GIN index.
  if (q.length < 3) return sql`and strpos(${text}, lower(${q})) > 0`;
  const pattern = '%' + q.replace(/[!%_]/g, '!$&') + '%';
  return sql`and ${text} like lower(${pattern}) escape '!'`;
}

// Regional records are rectangles. Both predicates are exact using only the
// covering index; strict inequalities exclude edge and corner contacts.
function inBounds(sql, bbox, relation) {
  const [west, south, east, north] = wrap(bbox);
  const join = west < east ? sql`and` : sql`or`;
  if (relation === 'interior') {
    return sql`o.south < ${north} and o.north > ${south} and (o.west < ${east} ${join} o.east > ${west})`;
  }
  return sql`o.south <= ${north} and o.north >= ${south} and (o.west <= ${east} ${join} o.east >= ${west})`;
}

function assay(sql, symbol) {
  return sql`o.properties ? 'symbol' and o.properties->>'symbol' = ${symbol}`;
}

function evidence(sql, { reference, through }) {
  return sql`${reference ? sql`and evidence_keys(o.dataset, o.properties) @> array[${reference}::text]` : sql``}
    ${through ? sql`and o.properties ? 'available_year' and (o.properties->>'available_year')::integer <= ${through}` : sql``}`;
}

function datasets(sql, { filters, after, limit }) {
  const { q, topic, region, indexed, bbox, symbol, reference, through } = filters;
  const filtered = bbox || symbol || reference || through;
  return sql`select ${metadata(sql)} ${filtered ? sql`, hits.matched` : sql``}
    from datasets d join releases r on (r.dataset, r.release) = (d.id, d.release)
    ${filtered ? sql`join (
      select o.dataset, o.release, count(*)::int as matched from observations o
      where true
        ${after ? sql`and o.dataset > ${after[0]}` : sql``}
        ${bbox ? sql`and ${inBounds(sql, bbox, filters.relation)}` : sql``}
        ${symbol ? sql`and ${assay(sql, symbol)}` : sql``}
        ${evidence(sql, filters)}
      group by o.dataset, o.release
    ) hits on (hits.dataset, hits.release) = (d.id, d.release)` : sql``}
    where true
      ${after ? sql`and d.id > ${after[0]}` : sql``}
      ${q ? search(sql, q) : sql``}
      ${topic ? sql`and lower(r.topic) = lower(${topic})` : sql``}
      ${region ? sql`and lower(r.region) = lower(${region})` : sql``}
      ${indexed || filtered ? sql`and r.count > 0` : indexed === false ? sql`and r.count = 0` : sql``}
    order by d.id limit ${limit + 1}`;
}

function selectedRelease(sql, { dataset, release }) {
  return sql`r.dataset = ${dataset}
    and r.release = ${release ?? sql`(select release from datasets where id = ${dataset})`}`;
}

function dataset(sql, { filters }) {
  return sql`select ${metadata(sql)} from releases r where ${selectedRelease(sql, filters)}`;
}

function releases(sql, { filters: { dataset }, after, limit }) {
  // Resolve the immutable seek key in SQL to preserve timestamp microseconds.
  return sql`select ${metadata(sql)} from releases r where r.dataset = ${dataset}
    ${after ? sql`and (r.retrieved, r.release) < (
      select retrieved, release from releases where dataset = ${dataset} and release = ${after[0]}
    )` : sql``}
    order by r.retrieved desc, r.release desc limit ${limit + 1}`;
}

// A box ending exactly at the dateline also touches the other side.
function wrap([west, south, east, north]) {
  if (west === -180 && east !== 180) west = 180;
  else if (east === 180 && west !== -180) east = -180;
  return [west, south, east, north];
}

function intersects(sql, bbox, relation) {
  const [west, south, east, north] = wrap(bbox);
  // Use a line at the seam rather than a degenerate polygon.
  function part(left, right) {
    const shape = left === right
      ? sql`ST_MakeLine(ST_Point(${left}, ${south}, 4326), ST_Point(${left}, ${north}, 4326))`
      : sql`ST_MakeEnvelope(${left}, ${south}, ${right}, ${north}, 4326)`;
    return relation === 'interior' ? sql`o.geom && ${shape}` : sql`ST_Intersects(o.geom, ${shape})`;
  }
  const candidates = west < east ? part(west, east) : sql`(${part(west, 180)} or ${part(-180, east)})`;
  // For interior searches GiST supplies candidates, not the precise edge test.
  return relation === 'interior' ? sql`${candidates} and ${inBounds(sql, bbox, relation)}` : candidates;
}

function nearby(sql, [lon, lat], radius) {
  const point = sql`ST_Point(${lon}, ${lat}, 4326)::geography`;
  const metres = radius * 1000;
  // A geography polygon bows along parallels. Its meridians are exact, so
  // supplement the indexed candidates with a strip for cells spanning lon.
  // One degree of latitude anywhere on WGS84 is longer than 110 km.
  const strip = sql`ST_MakeLine(ST_Point(${lon}, ${Math.max(-90, lat - radius / 110)}, 4326),
                                  ST_Point(${lon}, ${Math.min(90, lat + radius / 110)}, 4326))`;
  // Choose the nearest meridian of the rectangle, wrapping at the dateline.
  // The minimum over that segment is the distance to the advertised bounds.
  const x = sql`greatest(o.west, least(o.east,
    ${lon}::float8 + 360 * round(((o.west + o.east) / 2 - ${lon}) / 360)))`;
  return sql`(ST_DWithin(o.geom::geography, ${point}, ${metres}) OR ST_Intersects(o.geom, ${strip}))
    and ST_DWithin(ST_MakeLine(ST_Point(${x}, o.south, 4326), ST_Point(${x}, o.north, 4326))::geography,
                   ${point}, ${metres})`;
}

function observations(sql, { filters, after, limit }) {
  const { dataset, release, bbox, near, radius, symbol } = filters;
  const columns = sql`o.id, json_build_array(o.west, o.south, o.east, o.north) as bbox, o.properties,
    to_json(evidence_keys(o.dataset, o.properties)) as "references"`;
  const matches = sql`
    ${bbox ? sql`and ${intersects(sql, bbox, filters.relation)}` : sql``}
    ${near ? sql`and ${nearby(sql, near, radius)}` : sql``}
    ${evidence(sql, filters)}
    ${symbol ? sql`and ${assay(sql, symbol)}` : sql``}
    ${!after ? sql`` : dataset ? sql`and o.id > ${after[1]}`
      : sql`and (o.dataset, o.id) > (${after[0]}, ${after[1]})`}`;

  // Resolve the pointer and the page in one snapshot. The outer row retains
  // the actual release even if no cells match the filters.
  if (filters.format === 'geojson') {
    return sql`select r.dataset, r.release, r.count, cells.*
      from releases r left join lateral (
        select ${columns} from observations o
        where (o.dataset, o.release) = (r.dataset, r.release) ${matches}
        order by o.id limit ${limit + 1}
      ) cells on true
      where ${selectedRelease(sql, filters)}
      order by cells.id`;
  }
  return sql`select o.dataset, o.release, ${columns}
    from observations o
    ${release ? sql`` : sql`join datasets d on (d.id, d.release) = (o.dataset, o.release)`}
    where true
      ${dataset ? sql`and o.dataset = ${dataset}` : sql``}
      ${release ? sql`and o.release = ${release}` : sql``}
      ${matches}
    order by o.dataset, o.id limit ${limit + 1}`;
}

function timeline(sql, { filters }) {
  const { bbox } = filters;
  return sql`select r.dataset, r.release,
      case when r.fields ? 'available_year' and r.fields ? 'reports' then coalesce((
        select json_agg(by_year order by year) from (
          select (o.properties->>'available_year')::integer as year,
            sum((o.properties->>'reports')::integer) as reports, count(*) as cells
          from observations o
          where (o.dataset, o.release) = (r.dataset, r.release)
            ${bbox ? sql`and ${inBounds(sql, bbox, filters.relation)}` : sql``}
            ${evidence(sql, filters)}
          group by 1
        ) by_year
      ), '[]'::json) end as years
    from releases r where ${selectedRelease(sql, filters)}`;
}

function selectedReleases(sql, picks) {
  return sql`from jsonb_array_elements(${sql.json(picks)}) with ordinality as selection(pick, pos)
    join releases r on r.dataset = pick->>'dataset'
      and r.release = coalesce(pick->>'release', (select release from datasets where id = pick->>'dataset'))`;
}

function exportLayers(sql, { filters }) {
  const { datasets, bbox, relation, symbol, reference, through } = filters;
  const [w, s, e, n] = bbox;
  // One snapshot, at most twelve release-scoped counts. Avoid reading even
  // the bounds index when a box contains the entire unfiltered release.
  const hits = sql`(select count(*)::int from observations o
    where (o.dataset, o.release) = (r.dataset, r.release)
      and ${inBounds(sql, bbox, relation)}
      ${symbol ? sql`and ${assay(sql, symbol)}` : sql``}
      ${evidence(sql, filters)})`;
  const matched = symbol || reference || through || w > e ? hits
    : sql`case when r.bbox[1] >= ${w} and r.bbox[2] >= ${s} and r.bbox[3] <= ${e} and r.bbox[4] <= ${n}
        then r.count else ${hits} end`;
  return sql`select ${metadata(sql)}, ${matched} as matched
    ${selectedReleases(sql, datasets)} order by pos`;
}

function compare(sql, { filters: { signals, bbox, symbol } }) {
  // One statement resolves the release pointers and their native cells in the
  // same snapshot. Preserve the dimensions that distinguish records sharing
  // a footprint without copying every measured field into the response.
  return sql`select ${metadata(sql)}, pick->>'field' as field,
    coalesce((select json_object_agg(o.id, json_build_object(
      'bbox', json_build_array(o.west, o.south, o.east, o.north),
      'value', o.properties->(pick->>'field'),
      'context', case
        when o.properties ? 'symbol' then jsonb_strip_nulls(jsonb_build_object(
          'symbol', o.properties->'symbol', 'method', o.properties->'method',
          'study', o.properties->'study', 'study_year', o.properties->'study_year', 'origin', o.properties->'origin',
          'medium', o.properties->'medium', 'country', o.properties->'country',
          'reports', o.properties->'reports', 'report_year', o.properties->'report_year',
          'capture', o.properties->'capture', 'method_code', o.properties->'method_code',
          'source_field', o.properties->'source_field', 'analyte', o.properties->'analyte', 'phase', o.properties->'phase',
          'first_year', o.properties->'first_year', 'last_year', o.properties->'last_year',
          'positions', o.properties->'positions', 'sites', o.properties->'sites',
          'submission_decade', o.properties->'submission_decade', 'collection', o.properties->'collection',
          'mesh', o.properties->'mesh', 'lithology', o.properties->'lithology', 'geologic_age', o.properties->'geologic_age',
          'drill_method', o.properties->'drill_method', 'digest_method', o.properties->'digest_method',
          'depth_from_m', o.properties->'depth_from_m', 'depth_to_m', o.properties->'depth_to_m',
          'release_year', o.properties->'release_year'))
        when r.topic = 'Mineral production' then jsonb_strip_nulls(jsonb_build_object(
          'country', o.properties->'country', 'state', o.properties->'state', 'commodity', o.properties->'commodity',
          'year', o.properties->'year', 'unit', o.properties->'unit', 'status', o.properties->'status',
          'reports', o.properties->'reports', 'page', o.properties->'page',
          'prior_reports', o.properties->'prior_reports', 'prior_page', o.properties->'prior_page'))
        when o.properties ? 'component' and not (o.properties ? 'flown') then jsonb_strip_nulls(jsonb_build_object(
          'component', o.properties->'component', 'day_low', o.properties->'day_low', 'day_high', o.properties->'day_high',
          'first_year', o.properties->'first_year', 'last_year', o.properties->'last_year',
          'positions', o.properties->(split_part(pick->>'field', '_', 1) || '_positions')))
        when o.properties ? 'formation' then jsonb_build_object(
          'unit_code', o.properties->'unit_code', 'formation', o.properties->'formation')
        when o.properties ? 'flown' then jsonb_build_object(
          'component', o.properties->'component', 'channel', o.properties->'channel',
          'flown', o.properties->'flown', 'positions', o.properties->'positions')
        when o.dataset like 'quebec-em-dp%' then jsonb_strip_nulls(jsonb_build_object(
          'report', o.properties->'report', 'publication_year', o.properties->'publication_year',
          'legend', o.properties->'legend', 'positions', o.properties->'positions',
          'conductance_positions', o.properties->'conductance_positions',
          'magnetic_positions', o.properties->'magnetic_positions'))
        when o.properties ? 'paired_positions' and o.properties ? 'susceptibility_positions' then jsonb_build_object(
          'first_year', o.properties->'first_year', 'last_year', o.properties->'last_year',
          'density_positions', o.properties->'density_positions', 'susceptibility_positions', o.properties->'susceptibility_positions',
          'paired_positions', o.properties->'paired_positions')
        when r.topic in ('Drilling', 'Exploration reports') then coalesce((
          select jsonb_object_agg(key, value) from jsonb_each(o.properties)
          where value <> 'null'::jsonb and (key in ('positions', 'sites', 'dated_holes', 'available_year')
            or key ~ '^(first|last|earliest|latest)_[a-z_]+_year$')), '{}'::jsonb)
        when r.topic = 'Geology' then coalesce((
          select jsonb_object_agg(key, value) from jsonb_each(o.properties)
          where jsonb_typeof(value) = 'string' or key in ('unit_number', 'level')), '{}'::jsonb)
        when o.properties ? 'sheet' then jsonb_build_object('sheet', o.properties->'sheet')
        when o.properties ? 'year' then jsonb_build_object('year', o.properties->'year')
        when o.properties ? 'start_year' then jsonb_build_object(
          'start_year', o.properties->'start_year', 'end_year', o.properties->'end_year')
        else '{}'::jsonb end) order by o.id)
      from observations o
      where (o.dataset, o.release) = (r.dataset, r.release)
        and ${intersects(sql, bbox, 'interior')}
        ${symbol ? sql`and (not (r.fields ? 'symbol') or o.properties->>'symbol' = ${symbol})` : sql``}),
      '{}'::json) as cells
    ${selectedReleases(sql, signals)} order by pos`;
}

const queries = { datasets, dataset, releases, observations, facets, compare, timeline, exports: exportLayers };

export async function readRows(env, ctx, query) {
  const sql = postgres(env.HYPERDRIVE.connectionString, {
    max: 1, prepare: true, fetch_types: false, connect_timeout: 5,
  });
  try {
    return await queries[query.kind](sql, query);
  } finally {
    ctx.waitUntil(sql.end());
  }
}
