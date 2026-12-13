#!/usr/bin/env node
/**
 * Every image on the site's directory pages loads: each <img> src and srcset
 * entry on the same origin answers 200 with an image/* type. The pages are
 * the universities and faculties the catalogue sitemap names, and the
 * faculties each university page links. Run after a deploy, against the
 * live origin (deploy.yml), or against a local server:
 *
 *   node scripts/check-images.mjs https://konnekt.cz
 *
 * Their photos were once named by Astro's /_image/ endpoint, which the site
 * cannot serve, and every one of them was broken on the live site while the
 * pages themselves answered 200 (uiux 17539).
 */

const origin = new URL(process.argv[2] ?? 'https://konnekt.cz').origin;
const PAGE = /^\/(?:(?:uk|cs|en)\/)?universities\/[a-z0-9-]+\/(?:[a-z0-9-]+\/)?$/;

// A network error or a 5xx, as a server just started may answer, is tried again.
async function get(url, accept) {
  for (let attempt = 1; ; attempt++) {
    try {
      const response = await fetch(url, { redirect: 'manual', headers: { accept } });
      if (response.status < 500 || attempt === 3) return response;
      await response.arrayBuffer();
    } catch (error) {
      if (attempt === 3) throw error;
    }
    await new Promise((r) => setTimeout(r, 2000 * attempt));
  }
}

const decode = (s) => s.replaceAll('&amp;', '&').replaceAll('&#38;', '&');

const sitemap = await (
  await get(`${origin}/sitemap-catalog.xml`, 'application/xml')
).text();
const queue = [...sitemap.matchAll(/<loc>([^<]+)<\/loc>/g)]
  .map((m) => new URL(m[1]).pathname)
  .filter((path) => PAGE.test(path));
const stamp = Date.now().toString(36);
const pages = new Set();
let photoPages = 0;
const images = new Map();
const failures = [];

while (queue.length > 0) {
  const path = queue.shift();
  if (pages.has(path)) continue;
  pages.add(path);
  // A query of its own: Cloudflare keeps a page ten minutes, and a deploy's
  // check must read the page the new release renders.
  const response = await get(`${origin}${path}?images=${stamp}`, 'text/html');
  if (response.status !== 200) {
    failures.push(`${path}: page ${response.status}`);
    continue;
  }
  const html = await response.text();
  // A page with a photo across its first screen must show it as a file of the
  // build's: an image that is not there at all fails no request.
  if (
    html.includes('class="fhero"') &&
    !/<div class="fhero-frame">\s*<img [^>]*src="\/_astro\//.test(html)
  )
    failures.push(`${path}: its first screen has no photo from /_astro/`);
  if (html.includes('class="photo"')) photoPages++;
  for (const [, href] of html.matchAll(/<a [^>]*href="([^"#?]+)"/g)) {
    const next = href.startsWith('http')
      ? new URL(href)
      : new URL(href, `${origin}${path}`);
    if (next.origin === origin && PAGE.test(next.pathname) && !pages.has(next.pathname))
      queue.push(next.pathname);
  }
  for (const [, tag] of html.matchAll(/<img\b([^>]*)>/g)) {
    const sources = [];
    const src = tag.match(/\ssrc="([^"]+)"/);
    if (src) sources.push(src[1]);
    const srcset = tag.match(/\ssrcset="([^"]+)"/);
    if (srcset)
      for (const part of srcset[1].split(',')) sources.push(part.trim().split(/\s+/)[0]);
    for (const source of sources) {
      const url = new URL(decode(source), `${origin}${path}`);
      if (url.origin !== origin) continue;
      if (!images.has(url.href)) images.set(url.href, path);
    }
  }
}

for (const [url, page] of images) {
  const response = await get(url, 'image/*');
  const type = response.headers.get('content-type') ?? '';
  await response.arrayBuffer();
  if (response.status !== 200 || !type.startsWith('image/'))
    failures.push(
      `${page}: ${url.slice(origin.length)} answers ${response.status} ${type}`,
    );
}

console.log(`${pages.size} directory pages, ${images.size} images on ${origin}`);
if (pages.size === 0) failures.push('no directory pages found in the catalogue sitemap');
const files = [...images.keys()].filter((url) =>
  new URL(url).pathname.startsWith('/_astro/'),
);
if (files.length === 0) failures.push('no photo from /_astro/ on any directory page');
console.log(
  `${files.length} of them the build's files, ${photoPages} pages with photos in their text`,
);
if (failures.length > 0) {
  for (const failure of failures) console.error(failure);
  process.exit(1);
}
