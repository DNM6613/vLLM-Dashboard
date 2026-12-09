import { memo } from 'react';
import { useAnimatedNumber } from '../../hooks/useAnimatedNumber';

interface AnimatedNumberProps {
  value: number;
  format?: (v: number) => string;
  className?: string;
  duration?: number;
}

// Module-level default so callers that omit `format` keep a stable prop
// reference (an inline arrow default would defeat the memo below).
function defaultFormat(v: number): string {
  return String(Math.round(v));
}

// Audit 2026-11-04 P-04: memoized so a parent re-render with unchanged
// props (primitive value, stable format) does not re-render this span.
// Callers must pass stable `format` references for this to hold —
// module-level functions or useCallback in the memoized card components.
export const AnimatedNumber = memo(function AnimatedNumber({
  value,
  format = defaultFormat,
  className,
  duration,
}: AnimatedNumberProps) {
  const display = useAnimatedNumber(value, duration);
  return <span className={className}>{format(display)}</span>;
});
