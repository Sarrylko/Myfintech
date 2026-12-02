export const CHART_COLORS = {
  navy:   "#2D4A8E",
  green:  "#2B7D4F",
  sky:    "#4C93AE",
  amber:  "#C8902A",
  violet: "#7A5BA6",
  coral:  "#B5443A",
  teal:   "#3B8C83",
  slate:  "#959E93",

  navyFade:   "rgba(45, 74, 142, 0)",
  greenFade:  "rgba(43, 125, 79, 0)",
  skyFade:    "rgba(76, 147, 174, 0)",
  coralFade:  "rgba(181, 68, 58, 0)",
  violetFade: "rgba(122, 91, 166, 0)",
  tealFade:   "rgba(59, 140, 131, 0)",
  amberFade:  "rgba(200, 144, 42, 0)",
};

/** Ordered palette for cycling through multi-series charts */
export const CHART_PALETTE = [
  CHART_COLORS.navy,
  CHART_COLORS.green,
  CHART_COLORS.sky,
  CHART_COLORS.amber,
  CHART_COLORS.violet,
  CHART_COLORS.coral,
  CHART_COLORS.teal,
  CHART_COLORS.slate,
];

export const CHART_AXIS_STYLE = {
  fontSize: 11,
  fill: "#636D64",
  fontFamily: "var(--font-archivo, ui-sans-serif)",
};

export const CHART_GRID_PROPS = {
  horizontal: true,
  vertical: false,
  stroke: "#E1E6DE",
  strokeOpacity: 0.5,
  strokeDasharray: "2 3",
};
