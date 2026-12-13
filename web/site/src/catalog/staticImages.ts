/**
 * A directory page's photos as the files the build already wrote to /_astro/,
 * never through Astro's /_image/ endpoint. The pages are rendered on request,
 * so Astro names each photo by that endpoint, which would resize it there and
 * then: the render server has no sharp to do it with, and the site's Caddy
 * sends /_image/ to the app (uiux 17539). The files are already cut to the
 * page's size when a text takes them in.
 */

/** The file an /_image/ address names by its `href`, or the address itself. */
export function staticImage(src: string): string {
  if (!src.startsWith('/_image/') && !src.startsWith('/_image?')) return src;
  const href = new URLSearchParams(src.slice(src.indexOf('?') + 1)).get('href');
  return href?.startsWith('/_astro/') ? href : src;
}

/** Rendered HTML with each img's /_image/ address its file's, and no srcset or sizes of them. */
export function staticImages(html: string): string {
  return html.replace(/<img\b[^>]*>/g, (tag) =>
    tag.includes('/_image')
      ? tag
          .replace(/\s(?:srcset|sizes)="[^"]*"/g, '')
          .replace(
            /\ssrc="([^"]*)"/,
            (_, src: string) => ` src="${staticImage(src.replaceAll('&amp;', '&'))}"`,
          )
      : tag,
  );
}
