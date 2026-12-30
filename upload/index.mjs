// The importer never receives a Cloudflare account token or permission to read,
// delete or overwrite objects. Deploy a fresh, expiring token for each run.
const parquet = /^v1\/[a-z0-9][a-z0-9-]{0,95}\/[0-9a-f]{16}\.parquet$/
const archive = /^(blocks|manifests)\/([0-9a-f]{64})$/
const utf8 = new TextEncoder()

export default {
  async fetch(request, env) {
    // Parallel connections can land on different versions during propagation.
    // Only an out-of-date deployment is retryable; invalid credentials are not.
    const run = request.headers.get('x-upload-run')
    if (run && run !== env.RUN) return new Response(null, { status: 503, headers: { 'Retry-After': '5' } })
    const auth = request.headers.get('authorization') || ''
    const expected = `Bearer ${env.TOKEN}`
    if (!env.TOKEN || !(Number(env.EXPIRES) > Date.now()) || auth.length !== expected.length ||
        !/^[\x20-\x7e]+$/.test(auth) || !crypto.subtle.timingSafeEqual(utf8.encode(auth), utf8.encode(expected))) {
      return new Response(null, { status: 403 })
    }
    const path = new URL(request.url).pathname.slice(1)
    if (!path && request.method === 'HEAD') return new Response(null, { status: 204 })
    if (request.method !== 'PUT') return new Response(null, { status: 405, headers: { Allow: path ? 'PUT' : 'PUT, HEAD' } })
    const sha256 = request.headers.get('x-content-sha256')
    const isRelease = parquet.test(path)
    const key = isRelease ? `published/${path}` : path
    if (!request.body || !/^[a-f0-9]{64}$/.test(sha256) || (!isRelease && archive.exec(path)?.[2] !== sha256)) {
      return new Response(null, { status: 400 })
    }
    const bucket = isRelease ? env.RELEASES : env.ARCHIVE
    const stored = await bucket.put(key, request.body, {
      sha256, onlyIf: { etagDoesNotMatch: '*' },
      httpMetadata: { contentType: isRelease ? 'application/vnd.apache.parquet' : 'application/octet-stream' }
    })
    if (stored) return new Response(null, { status: 201 })
    const previous = await bucket.head(key)
    const matches = previous?.checksums.toJSON().sha256 === sha256
    return new Response(null, { status: matches ? 204 : 409 })
  }
}
