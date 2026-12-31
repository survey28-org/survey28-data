export const methods = 'GET, HEAD, OPTIONS';

const common = {
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Expose-Headers': 'Accept-Ranges, Content-Disposition, Content-Length, Content-Range, ETag, Last-Modified, Link, Repr-Digest, Retry-After',
  'X-Content-Type-Options': 'nosniff',
};

export function respond(request, status, body, headers) {
  return new Response(request.method === 'HEAD' ? null : body, {
    status,
    headers: { ...common, ...headers },
  });
}

export function preflight(request) {
  return respond(request, 204, null, {
    Allow: methods,
    'Access-Control-Allow-Methods': methods,
    'Access-Control-Allow-Headers': 'Accept, Content-Type, Range, If-Range, If-Match, If-None-Match, If-Modified-Since, If-Unmodified-Since, Cache-Control, Pragma',
    'Access-Control-Max-Age': '86400',
  });
}

export function json(request, value, cacheControl, status = 200, headers) {
  return respond(request, status, request.method === 'HEAD' ? null : JSON.stringify(value), {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': cacheControl,
    ...headers,
  });
}

export class HttpError extends Error {
  constructor(status, code, message, headers) {
    super(message);
    this.status = status;
    this.code = code;
    this.headers = headers;
  }
}

export function invalid(message) {
  throw new HttpError(400, 'invalid_request', message);
}

export function notFound(message) {
  throw new HttpError(404, 'not_found', message);
}

export function errorResponse(request, error) {
  if (!(error instanceof HttpError)) {
    // Never include a driver message, statement, connection string or user filters.
    console.error('Survey 28 request failed', error.code ?? error.name);
    error = new HttpError(503, 'unavailable', 'Data is temporarily unavailable. Try again shortly.', {
      'Retry-After': '30',
    });
  }
  const { status, code, message, headers } = error;
  return json(request, { error: { code, message } }, 'no-store', status, headers);
}
