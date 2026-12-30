BEGIN;
CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE releases (
    dataset text COLLATE "C" NOT NULL CHECK (dataset ~ '^[a-z0-9][a-z0-9-]{0,95}$'),
    release text COLLATE "C" NOT NULL CHECK (release ~ '^[0-9a-f]{16}$'),
    title text NOT NULL,
    description text NOT NULL,
    publisher text NOT NULL,
    region text NOT NULL,
    topic text NOT NULL,
    source text NOT NULL CHECK (source LIKE 'https://%'),
    license text NOT NULL,
    license_url text NOT NULL,
    retrieved timestamptz NOT NULL,
    published date,
    methodology text NOT NULL,
    fields jsonb NOT NULL CHECK (jsonb_typeof(fields) = 'object'),
    count integer NOT NULL CHECK (count >= 0),
    bbox float8[],
    file text,
    bytes bigint,
    sha256 text,
    PRIMARY KEY (dataset, release),
    CHECK (CASE WHEN count = 0 THEN
        bbox IS NULL AND file IS NULL AND bytes IS NULL AND sha256 IS NULL
    ELSE
        bbox IS NOT NULL AND cardinality(bbox) = 4 AND
        file IS NOT NULL AND file = 'v1/' || dataset || '/' || release || '.parquet' AND
        bytes IS NOT NULL AND bytes > 0 AND sha256 IS NOT NULL AND sha256 ~ '^[0-9a-f]{64}$' AND
        license_url LIKE 'https://%'
    END)
);

CREATE TABLE datasets (
    id text COLLATE "C" PRIMARY KEY,
    adapter text NOT NULL,
    release text COLLATE "C",
    refreshed timestamptz NOT NULL,
    FOREIGN KEY (id, release) REFERENCES releases
);

CREATE TABLE observations (
    dataset text COLLATE "C" NOT NULL,
    release text COLLATE "C" NOT NULL,
    id text COLLATE "C" NOT NULL CHECK (id ~ '^[a-z0-9][a-z0-9-]{0,95}$'),
    west float8 NOT NULL CHECK (west >= -180),
    south float8 NOT NULL CHECK (south >= -90),
    east float8 NOT NULL CHECK (east <= 180),
    north float8 NOT NULL CHECK (north <= 90),
    geom geometry(Polygon,4326) GENERATED ALWAYS AS (ST_MakeEnvelope(west,south,east,north,4326)) STORED,
    properties jsonb NOT NULL CHECK (jsonb_typeof(properties) = 'object'),
    PRIMARY KEY (dataset, release, id),
    FOREIGN KEY (dataset, release) REFERENCES releases,
    CHECK (east - west >= 0.249999 AND north - south >= 0.249999)
);

CREATE INDEX release_history ON releases (dataset, retrieved DESC, release DESC);
CREATE INDEX release_search ON releases USING gin (lower(title || ' ' || description || ' ' || publisher) gin_trgm_ops);
CREATE INDEX release_region ON releases (lower(region), dataset);
CREATE INDEX release_topic ON releases (lower(topic), dataset);
CREATE INDEX release_spatial ON releases (dataset) WHERE count > 0;
CREATE INDEX observation_symbol ON observations ((properties->>'symbol'), dataset, id) WHERE properties ? 'symbol';
-- Count intersecting records for one release without fetching measurement payloads.
CREATE INDEX observation_window ON observations (dataset, release, west, east, south, north);
CREATE INDEX observation_bounds ON observations USING gist (geom);
CREATE INDEX observation_near ON observations USING gist ((geom::geography));
COMMIT;
