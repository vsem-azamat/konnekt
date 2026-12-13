import assert from 'node:assert/strict';
import { test } from 'node:test';

import { staticImage, staticImages } from '../site/src/catalog/staticImages.ts';

test('a photo named by /_image/ is named by its file under /_astro/', () => {
  assert.equal(
    staticImage('/_image/?href=%2F_astro%2Ffit-campus.Cjexxvo1.jpg&w=1920&h=1082&f=webp'),
    '/_astro/fit-campus.Cjexxvo1.jpg',
  );
  // Anything else is left as it is, a file elsewhere too.
  assert.equal(staticImage('/_astro/a.webp'), '/_astro/a.webp');
  assert.equal(
    staticImage('https://app.konnekt.cz/a.png'),
    'https://app.konnekt.cz/a.png',
  );
  assert.equal(
    staticImage('/_image/?href=https%3A%2F%2Fevil.example%2Fa.jpg'),
    '/_image/?href=https%3A%2F%2Fevil.example%2Fa.jpg',
  );
});

test('rendered html loses its /_image/ addresses and their srcset', () => {
  const html =
    '<img src="/_image/?href=%2F_astro%2Fa.jpg&amp;w=1920&amp;h=1082&amp;f=webp" srcset="/_image/?href=%2F_astro%2Fa.jpg&amp;w=720 720w" alt="A" sizes="100vw" width="1920"><img src="https://app.konnekt.cz/x.png" sizes="10px">';
  assert.equal(
    staticImages(html),
    '<img src="/_astro/a.jpg" alt="A" width="1920"><img src="https://app.konnekt.cz/x.png" sizes="10px">',
  );
});
