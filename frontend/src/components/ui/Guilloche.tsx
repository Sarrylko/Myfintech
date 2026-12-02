/**
 * Security-print linework, generated rather than drawn so it stays crisp at
 * any size and picks up the theme's ink colour (var(--guilloche)).
 *
 * Used in exactly two places: the rosette in the rail's wordmark and the
 * net-worth note face on the dashboard. Keep it that way — it is the one
 * decorative device in the system.
 */

function round(n: number) {
  return Math.round(n * 100) / 100;
}

/** Concentric wavy rings that interfere into a rosette. */
function rosettePaths(size: number, rings: number, lobes: number, depth: number) {
  const c = size / 2;
  const paths: string[] = [];
  const steps = 180;
  for (let i = 0; i < rings; i++) {
    const base = c * (0.42 + (0.5 * i) / rings);
    const phase = (i * Math.PI) / rings;
    let d = "";
    for (let s = 0; s <= steps; s++) {
      const t = (s / steps) * Math.PI * 2;
      const r = base + depth * Math.sin(lobes * t + phase);
      const x = c + r * Math.cos(t);
      const y = c + r * Math.sin(t);
      d += `${s === 0 ? "M" : "L"}${round(x)} ${round(y)}`;
    }
    paths.push(d + "Z");
  }
  return paths;
}

export function RosetteMark({ className = "" }: { className?: string }) {
  const paths = rosettePaths(32, 5, 7, 2.4);
  return (
    <svg
      viewBox="0 0 32 32"
      className={className}
      aria-hidden="true"
      fill="none"
      stroke="currentColor"
      strokeWidth={0.9}
    >
      {paths.map((d, i) => (
        <path key={i} d={d} />
      ))}
    </svg>
  );
}

/** A band of phase-shifted waves, like the border work on a printed note. */
function wavePaths(width: number, height: number, lines: number) {
  const paths: string[] = [];
  const steps = 160;
  for (let i = 0; i < lines; i++) {
    const p = i / (lines - 1);
    const mid = height * (0.18 + 0.64 * p);
    const amp = height * (0.1 + 0.08 * Math.sin(p * Math.PI));
    const k = (Math.PI * 2 * 2.5) / width;
    const phase = p * Math.PI * 1.6;
    let d = "";
    for (let s = 0; s <= steps; s++) {
      const x = (s / steps) * width;
      // two harmonics so neighbouring lines cross and form the moiré
      const y =
        mid +
        amp * Math.sin(k * x + phase) +
        amp * 0.35 * Math.sin(k * 3.1 * x - phase * 1.7);
      d += `${s === 0 ? "M" : "L"}${round(x)} ${round(y)}`;
    }
    paths.push(d);
  }
  return paths;
}

export function GuillocheBand({ className = "" }: { className?: string }) {
  const W = 640;
  const H = 220;
  const paths = wavePaths(W, H, 22);
  return (
    <svg
      viewBox={`0 0 ${W} ${H}`}
      preserveAspectRatio="none"
      className={`note-draw ${className}`}
      aria-hidden="true"
      fill="none"
      stroke="var(--guilloche)"
      strokeWidth={0.7}
      vectorEffect="non-scaling-stroke"
    >
      {paths.map((d, i) => (
        <path key={i} d={d} vectorEffect="non-scaling-stroke" />
      ))}
    </svg>
  );
}
