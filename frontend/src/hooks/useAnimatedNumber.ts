import { useEffect, useRef, useState } from 'react';

// Audit 2026-11-04 P-04 (render storm): the hardware feed pushes a frame
// every ~500 ms and every card value fed ~20 AnimatedNumbers each through a
// 600 ms rAF loop — the animations never finished between frames, so dozens
// of rAF chains stayed alive permanently. Two fixes: the animation now
// finishes well inside one feed interval (200 ms default), and deltas too
// small to be visible (<= 1% of the magnitude, floor of 1) snap straight to
// the value without starting any rAF.
const DEFAULT_DURATION_MS = 200;
const SNAP_RELATIVE = 0.01;
const SNAP_FLOOR = 1;

function snapThreshold(from: number, value: number): number {
  return Math.max(SNAP_FLOOR, Math.max(Math.abs(from), Math.abs(value)) * SNAP_RELATIVE);
}

export function useAnimatedNumber(value: number, duration = DEFAULT_DURATION_MS): number {
  const [display, setDisplay] = useState(value);
  const displayRef = useRef(value);
  const rafRef = useRef(0);

  useEffect(() => {
    const from = displayRef.current;
    if (from === value) {
      return;
    }
    // Small deltas jump without animation (no rAF churn for sub-visible
    // drift like temperature wobble or idle PCIe traffic).
    if (Math.abs(value - from) <= snapThreshold(from, value)) {
      cancelAnimationFrame(rafRef.current);
      displayRef.current = value;
      setDisplay(value);
      return;
    }
    const start = performance.now();
    const tick = (now: number) => {
      const p = Math.min(1, (now - start) / duration);
      const eased = 1 - (1 - p) * (1 - p);
      const next = from + (value - from) * eased;
      displayRef.current = next;
      setDisplay(next);
      if (p < 1) {
        rafRef.current = requestAnimationFrame(tick);
      }
    };
    cancelAnimationFrame(rafRef.current);
    rafRef.current = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(rafRef.current);
  }, [value, duration]);

  return display;
}
