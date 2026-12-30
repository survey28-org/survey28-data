BEGIN;
CREATE SCHEMA research;
REVOKE ALL ON SCHEMA research FROM PUBLIC;

-- The scheduler sees existing licensed citations only. Promoting a citation
-- or retiring an edition immediately removes it from all pending work.
CREATE VIEW research.current AS
    SELECT d.id, d.release, r.source, r.license, r.license_url, r.title,
           r.publisher, r.region, r.topic, to_char(r.published,'YYYY-MM-DD') AS published
    FROM public.datasets d JOIN public.releases r ON (d.id,d.release)=(r.dataset,r.release)
    WHERE r.count=0 AND r.license_url LIKE 'https://%';

CREATE TABLE research.control (
    singleton boolean PRIMARY KEY CHECK (singleton),
    enabled boolean NOT NULL DEFAULT true,
    next_scan timestamptz NOT NULL DEFAULT now(),
    next_seed timestamptz NOT NULL DEFAULT now(),
    next_dispatch timestamptz NOT NULL DEFAULT now(),
    last_tick timestamptz,
    last_scan timestamptz,
    last_dispatch timestamptz,
    dispatch_errors integer NOT NULL DEFAULT 0
);
INSERT INTO research.control (singleton) VALUES (true);

CREATE TABLE research.jobs (
    dataset text COLLATE "C" NOT NULL,
    release text COLLATE "C" NOT NULL,
    PRIMARY KEY (dataset,release),
    FOREIGN KEY (dataset,release) REFERENCES public.releases,
    priority integer NOT NULL,
    due timestamptz NOT NULL DEFAULT now(),
    lease uuid,
    failures integer NOT NULL DEFAULT 0,
    checked timestamptz,
    verdict text CHECK (verdict IN ('candidate','hold')),
    evidence jsonb,
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 2),
    token uuid UNIQUE,
    sent timestamptz,
    received timestamptz,
    result jsonb
);
CREATE INDEX due_jobs ON research.jobs(due,priority);
COMMIT;
