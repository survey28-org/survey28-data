import { HttpError, notFound, respond } from './http.mjs';
import { idPattern, releasePattern } from './query.mjs';

const immutable = 'public, max-age=31536000, immutable, no-transform';

function byteRange(value) {
  const match = /^bytes=(\d*)-(\d*)$/i.exec(value);
  if (!match) return null;
  const [, first, last] = match;
  if (!first) {
    const suffix = Math.min(Number(last), Number.MAX_SAFE_INTEGER);
    return suffix ? { suffix } : null;
  }
  const offset = Number(first);
  if (!Number.isSafeInteger(offset)) return null;
  // An end beyond the largest possible object is equivalent to an open end.
  if (!last || Number(last) >= Number.MAX_SAFE_INTEGER) return { offset };
  const length = Number(last) - offset + 1;
  return length > 0 ? { offset, length } : null;
}

function validators(object) {
  return {
    'Accept-Ranges': 'bytes',
    ETag: object.httpEtag,
    'Last-Modified': object.uploaded.toUTCString(),
  };
}

function representation(object) {
  const headers = { ...validators(object), 'Cache-Control': immutable };
  const sha256 = object.checksums.sha256;
  if (sha256) {
    // This identifies the complete representation even on a partial response.
    headers['Repr-Digest'] = `sha-256=:${btoa(String.fromCharCode(...new Uint8Array(sha256)))}:`;
  }
  return headers;
}

function matches(list, etag, weak) {
  return list === '*' || list.split(',').some(value => {
    const tag = value.trim();
    return (weak ? tag.replace(/^W\//, '') : tag) === etag;
  });
}

function notModified(headers, object) {
  // RFC 9110 preconditions take precedence over Range and compare HTTP dates
  // at whole-second resolution. ETag conditions supersede their date forms.
  const modified = Math.floor(object.uploaded.getTime() / 1000) * 1000;
  const match = headers.get('If-Match');
  const failed = match !== null ? !matches(match, object.httpEtag, false)
    : modified > Date.parse(headers.get('If-Unmodified-Since'));
  if (failed) {
    throw new HttpError(412, 'precondition_failed', 'File precondition failed.', validators(object));
  }
  const none = headers.get('If-None-Match');
  return none !== null ? matches(none, object.httpEtag, true)
    : modified <= Date.parse(headers.get('If-Modified-Since'));
}

function unsatisfied(object) {
  throw new HttpError(416, 'range_not_satisfiable', 'Request one valid byte range.', {
    ...validators(object), 'Content-Range': `bytes */${object.size}`,
  });
}

async function head(bucket, key) {
  return (await bucket.head(key)) ?? notFound('File not found.');
}

export async function download(request, url, bucket) {
  const path = /^\/v1\/([^/]+)\/([^/]+)\.parquet$/.exec(url.pathname);
  if (!path || !idPattern.test(path[1]) || !releasePattern.test(path[2])) {
    notFound('Use a dataset download URL from https://api.survey28.org/v1/datasets.');
  }
  const key = `published${url.pathname}`;
  const { headers, method } = request;
  let requested = method === 'GET' ? headers.get('Range') : null;
  const ifRange = headers.get('If-Range');
  let object;
  if (method === 'HEAD' || (requested !== null && ifRange !== null) ||
      headers.has('If-Match') || headers.has('If-None-Match') ||
      headers.has('If-Modified-Since') || headers.has('If-Unmodified-Since')) {
    object = await head(bucket, key);
    if (notModified(headers, object)) return respond(request, 304, null, representation(object));
    if (ifRange !== null && ifRange !== object.httpEtag && ifRange !== object.uploaded.toUTCString()) {
      requested = null;
    }
  }

  if (method === 'GET') {
    // Ordinary GETs, including Parquet footer and column reads, need one R2
    // operation. Fetch metadata separately only for conditions or a 416.
    const range = requested === null ? undefined : byteRange(requested);
    if (range === null) unsatisfied(object ?? await head(bucket, key));
    try {
      object = await bucket.get(key, range ? { range } : undefined);
    } catch (error) {
      if (!range || !error.message.endsWith('(10039)')) throw error;
      unsatisfied(object ?? await head(bucket, key));
    }
    if (!object) notFound('File not found.');
  }

  const result = {
    ...representation(object),
    'Content-Type': 'application/vnd.apache.parquet',
    'Content-Disposition': `attachment; filename="${path[1]}-${path[2]}.parquet"`,
    'Content-Length': String(object.size),
  };
  if (requested !== null) {
    const { offset, length } = object.range;
    result['Content-Range'] = `bytes ${offset}-${offset + length - 1}/${object.size}`;
    result['Content-Length'] = String(length);
    return respond(request, 206, object.body, result);
  }
  return respond(request, 200, object.body, result);
}
