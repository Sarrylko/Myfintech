/** Drop this inside any Recharts chart that needs gradient area fills. */
export function ChartGradients() {
  return (
    <defs>
      <linearGradient id="gradNavy" x1="0" y1="0" x2="0" y2="1">
        <stop offset="5%"  stopColor="#2D4A8E" stopOpacity={0.18} />
        <stop offset="95%" stopColor="#2D4A8E" stopOpacity={0} />
      </linearGradient>
      <linearGradient id="gradGreen" x1="0" y1="0" x2="0" y2="1">
        <stop offset="5%"  stopColor="#2B7D4F" stopOpacity={0.18} />
        <stop offset="95%" stopColor="#2B7D4F" stopOpacity={0} />
      </linearGradient>
      <linearGradient id="gradSky" x1="0" y1="0" x2="0" y2="1">
        <stop offset="5%"  stopColor="#4C93AE" stopOpacity={0.18} />
        <stop offset="95%" stopColor="#4C93AE" stopOpacity={0} />
      </linearGradient>
      <linearGradient id="gradCoral" x1="0" y1="0" x2="0" y2="1">
        <stop offset="5%"  stopColor="#B5443A" stopOpacity={0.18} />
        <stop offset="95%" stopColor="#B5443A" stopOpacity={0} />
      </linearGradient>
      <linearGradient id="gradViolet" x1="0" y1="0" x2="0" y2="1">
        <stop offset="5%"  stopColor="#7A5BA6" stopOpacity={0.18} />
        <stop offset="95%" stopColor="#7A5BA6" stopOpacity={0} />
      </linearGradient>
      <linearGradient id="gradTeal" x1="0" y1="0" x2="0" y2="1">
        <stop offset="5%"  stopColor="#3B8C83" stopOpacity={0.18} />
        <stop offset="95%" stopColor="#3B8C83" stopOpacity={0} />
      </linearGradient>
      <linearGradient id="gradAmber" x1="0" y1="0" x2="0" y2="1">
        <stop offset="5%"  stopColor="#C8902A" stopOpacity={0.18} />
        <stop offset="95%" stopColor="#C8902A" stopOpacity={0} />
      </linearGradient>
      <linearGradient id="gradSlate" x1="0" y1="0" x2="0" y2="1">
        <stop offset="5%"  stopColor="#959E93" stopOpacity={0.12} />
        <stop offset="95%" stopColor="#959E93" stopOpacity={0} />
      </linearGradient>
    </defs>
  );
}
