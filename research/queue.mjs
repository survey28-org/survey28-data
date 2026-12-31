// Caller wraps each claim/assignment in a short transaction. Never hold a
// transaction open across requests to a registry, an agent or a publisher.
export async function claim(sql) {
  const [control] = await sql`update research.control set last_tick=now(),next_scan=now()+interval '4 minutes'
    where enabled and next_scan<=now() returning next_seed<=now() as seed`;
  if (!control) return [];
  if (control.seed) {
    // Interleave registries, prioritising measured data over reference maps.
    await sql`insert into research.jobs(dataset,release,priority)
      select id,release,row_number() over(partition by split_part(source,'/',3) order by
        case topic when 'Geochemistry' then 1 when 'Geophysics' then 2 when 'Mining' then 3
          when 'Groundwater' then 4 else 5 end, published desc nulls last,id)
      from research.current on conflict do nothing`;
    await sql`update research.control set next_seed=now()+interval '1 day'`;
  }
  return sql`with batch as (
    select c.* from research.jobs j join research.current c on (c.id,c.release)=(j.dataset,j.release)
    where j.due<=now() order by j.due,j.priority,j.dataset limit 6 for update of j skip locked
  ) update research.jobs j set lease=gen_random_uuid(),due=now()+interval '10 minutes'
    from batch b where (j.dataset,j.release)=(b.id,b.release) returning b.*,j.lease`;
}

export async function finish(sql, job, finding) {
  const rows = finding
    ? await sql`update research.jobs set checked=now(),due=now()+interval '30 days',
        lease=null,failures=0,verdict=${finding.decision},evidence=${sql.json(finding)}
        where lease=${job.lease} and (dataset,release)=(${job.id},${job.release}) and due>now()`
    : await sql`update research.jobs set lease=null,failures=failures+1,
        due=now()+case failures when 0 then interval '1 hour' when 1 then interval '6 hours' else interval '1 day' end
        where lease=${job.lease} and (dataset,release)=(${job.id},${job.release}) and due>now()`;
  return rows.count === 1;
}

export async function assign(sql) {
  // Judge a handoff only after its whole receipt window has expired. A sleeping
  // laptop makes no claims and consumes neither attempts nor the failure budget.
  const [control] = await sql`select case when (select bool_and(received is null)
      from research.jobs where sent=last_dispatch) then dispatch_errors+1 else 0 end as misses
    from research.control where enabled and next_dispatch<=now() and dispatch_errors<3 for update`;
  if (!control) return [];
  if (control.misses >= 3) {
    await sql`update research.control set dispatch_errors=3`;
    return [];
  }
  // Reserve one seat for each discipline. A long series of similar surveys
  // must not crowd out a smaller country's measurements or the assay queue.
  const jobs = await sql`with candidates as (
      select c.id,c.release,j.priority,j.checked,
        case when c.topic in ('Geochemistry','Environmental chemistry') then 'chemistry'
          else 'coverage' end as track,
        case when c.title ~* '\\m(africa|greenland|brazil|peru|chile|argentina|colombia|andes|salvador|kazakhstan|mongolia|sweden|finland|norway|yukon|nunavut|northwest territories|qu.bec|labrador|manitoba|saskatchewan)\\M' then 0
          when c.region not in ('United States','Canada','Australia') then 1 else 2 end as gap
      from research.jobs j join research.current c on (c.id,c.release)=(j.dataset,j.release)
      where j.verdict='candidate' and j.failures=0 and j.lease is null and j.due>now()
        and j.received is null and j.attempts<2 and (j.sent is null or j.sent<=now()-interval '6 hours')
        and c.source not like 'https://catalogue.data.wa.gov.au/%'
        and c.publisher not ilike '%British Columbia%' and c.license not like '%British Columbia%'
    ), ranked as (
      select *,row_number() over (partition by track order by gap,priority,checked,id) as seat from candidates
    ), batch as (
      select b.* from ranked b join research.jobs j on (j.dataset,j.release)=(b.id,b.release)
      order by b.seat,b.priority,b.id limit 2 for update of j skip locked
    ) update research.jobs j set attempts=attempts+1,token=gen_random_uuid(),sent=now()
      from batch b where (j.dataset,j.release)=(b.id,b.release)
      returning b.id,b.release,j.token,b.track`;
  if (jobs.length) await sql`update research.control set next_dispatch=now()+interval '6 hours',
    last_dispatch=now(),dispatch_errors=${control.misses}`;
  return jobs;
}

export async function report(sql, token, result) {
  const rows = await sql`update research.jobs j set token=null,received=now(),result=${sql.json(result)}
    from research.current c where j.token=${token} and (j.dataset,j.release)=(c.id,c.release)
      and j.sent>now()-interval '6 hours' and j.received is null and j.verdict='candidate'`;
  return rows.count === 1;
}

export async function status(sql) {
  const [record] = await sql`select enabled,last_tick,last_scan,last_dispatch,dispatch_errors,
      (select json_build_object('eligible',count(*),'screened',count(j.checked),
        'retrying',count(*) filter(where j.failures>0),
        'candidates',count(*) filter(where j.verdict='candidate' and j.failures=0),
        'reviewed',count(j.received),
        'shortlisted',count(*) filter(where j.result->>'decision'='shortlist'),
        'in_review',count(*) filter(where j.received is null and j.sent>now()-interval '6 hours'),
        'awaiting_recovery',count(*) filter(where j.attempts=2 and j.received is null
          and j.sent<=now()-interval '6 hours'))
       from research.current c left join research.jobs j on (c.id,c.release)=(j.dataset,j.release)) as queue
      from research.control`;
  return record;
}
