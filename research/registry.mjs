const registries = new Set(['open.canada.ca', 'data.gov.ie', 'catalogue.data.wa.gov.au', 'api.datacite.org']);

export async function json(message, limit) {
  if (!message.headers.get('content-type')?.toLowerCase().includes('application/json') || !message.body) {
    throw new Error('Expected JSON');
  }
  const decoder = new TextDecoder('utf-8', { fatal: true });
  let size = 0;
  let text = '';
  for await (const chunk of message.body) {
    size += chunk.byteLength;
    if (size > limit) throw new Error('Oversize response');
    text += decoder.decode(chunk, { stream: true });
  }
  return JSON.parse(text + decoder.decode());
}

export async function get(url) {
  const target = new URL(url);
  if (target.protocol !== 'https:' || !registries.has(target.host)) throw new Error('Unknown registry');
  const response = await fetch(target, {
    headers: { Accept: 'application/json', 'User-Agent': 'Survey28/1.0 (+https://survey28.org)' },
    redirect: 'manual', signal: AbortSignal.timeout(12000),
  });
  if (!response.ok) {
    await response.body?.cancel();
    if (response.status === 404 && target.host === 'api.datacite.org') return null;
    throw new Error(`Registry HTTP ${response.status}`);
  }
  return json(response, 2 * 1024 * 1024);
}
