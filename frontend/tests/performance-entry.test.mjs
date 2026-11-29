import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

test('the standalone performance entry preserves the dashboard bootstrap CSP hash', () => {
  const source = name => readFileSync(new URL(`../${name}.html`, import.meta.url), 'utf8');
  const script = html => html.match(/<script>([\s\S]*?)<\/script>/)?.[1];
  const performance = source('performance');
  assert.ok(script(performance));
  assert.equal(script(performance), script(source('index')));
  assert.match(performance, /rel="preload" as="fetch" href="\/api\/performance"/);
  assert.match(performance, /src="\/src\/performance\.tsx"/);
});
