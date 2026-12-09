// Unit tests for architect/web/assets/rain.js (which strength a settings object asks for, and that a
// page that can't or shouldn't animate gets a quiet no-op).   node --test tests/web/
import test from 'node:test';
import assert from 'node:assert/strict';
import { RAIN_LEVELS, rainLevel, startRain } from '../../architect/web/assets/rain.js';

test('the level a settings object asks for', () => {
  assert.equal(rainLevel({ digitalRain: true, rainStrength: 'quiet' }), 'quiet');
  assert.equal(rainLevel({ digitalRain: true, rainStrength: 'full' }), 'full');
  assert.equal(rainLevel({ digitalRain: false, rainStrength: 'full' }), 'off'); // off wins
  assert.equal(rainLevel({ digitalRain: true }), 'quiet'); // a PC with Architect 2.0: no strength yet
  assert.equal(rainLevel({ digitalRain: true, rainStrength: 'storm' }), 'quiet');
  assert.equal(rainLevel({}), 'quiet');
  assert.equal(rainLevel(null), 'off'); // settings not loaded yet: nothing moves
  assert.equal(rainLevel(undefined), 'off');
});

test('full is the stronger of the two looks', () => {
  const { quiet, full } = RAIN_LEVELS;
  assert.deepEqual(Object.keys(RAIN_LEVELS), ['quiet', 'full']);
  assert.ok(full.density > quiet.density && full.head > quiet.head && full.trail > quiet.trail);
  assert.ok(full.speed[0] > quiet.speed[1]);
  for (const look of [quiet, full]) {
    assert.ok(look.speed[0] < look.speed[1] && look.length[0] < look.length[1]);
    assert.ok(look.head <= 1 && look.trail < look.head); // the head is the brightest glyph
  }
});

test('off, or no canvas: nothing is started and stop() is safe', () => {
  const canvas = { hidden: false, getContext() { throw new Error('must not draw'); } };
  const off = startRain(canvas, { level: 'off' });
  assert.equal(canvas.hidden, true);
  off.stop();
  const disabled = startRain(canvas, { enabled: false, level: 'full' });
  disabled.stop();
  startRain(null, { level: 'full' }).stop();
});
