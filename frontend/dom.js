// Page elements and the shared front-end state.

export const els = {
  form: document.getElementById("search-form"),
  input: document.getElementById("search-input"),
  button: document.getElementById("search-button"),
  message: document.getElementById("message"),
  hint: document.getElementById("hint"),
  coords: document.getElementById("coords"),
  coordsValue: document.getElementById("coords-value"),
  location: document.getElementById("location"),
  placeName: document.getElementById("place-name"),
  swap: document.getElementById("swap"),
  swapButton: document.getElementById("swap-button"),
  candidates: document.getElementById("candidates"),
  suggestNote: document.getElementById("suggest-note"),
  imageryDate: document.getElementById("imagery-date"),
  orbitToggle: document.getElementById("orbit-toggle"),
  terrainCard: document.getElementById("terrain-card"),
  terrainStatus: document.getElementById("terrain-status"),
  terrainBody: document.getElementById("terrain-body"),
  terrainSource: document.getElementById("terrain-source"),
  compass: document.getElementById("compass"),
  terrainCells: {
    elevPoint: document.getElementById("t-elev-point"),
    elevArea: document.getElementById("t-elev-area"),
    slopePoint: document.getElementById("t-slope-point"),
    slopeArea: document.getElementById("t-slope-area"),
    aspectPoint: document.getElementById("t-aspect-point"),
    aspectArea: document.getElementById("t-aspect-area"),
  },
  // V2-5: suitability card
  suit: {
    card: document.getElementById("suit-card"),
    status: document.getElementById("suit-status"),
    body: document.getElementById("suit-body"),
    scope: document.getElementById("suit-scope"),
    score: document.getElementById("suit-score"),
    barFill: document.getElementById("suit-bar-fill"),
    level: document.getElementById("suit-level"),
    missing: document.getElementById("suit-missing"),
    reasons: document.getElementById("suit-reasons"),
    components: document.getElementById("suit-components"),
    form: document.getElementById("suit-weights"),
    inputs: {
      slope: document.getElementById("suit-w-slope"),
      aspect: document.getElementById("suit-w-aspect"),
      energy: document.getElementById("suit-w-energy"),
    },
    sum: document.getElementById("suit-w-sum"),
    help: document.getElementById("suit-w-help"),
    error: document.getElementById("suit-w-error"),
    reset: document.getElementById("suit-w-reset"),
    weightStatus: document.getElementById("suit-w-status"),
    stats: document.getElementById("suit-stats"),
    method: document.getElementById("suit-method-body"),
    record: document.getElementById("suit-record"),
  },
  horizonCard: document.getElementById("horizon-card"),
  horizonStatus: document.getElementById("horizon-status"),
  horizonBody: document.getElementById("horizon-body"),
  horizonMax: document.getElementById("h-max"),
  horizonBlocked: document.getElementById("h-blocked"),
  horizonSummary: document.getElementById("h-summary"),
  horizonChartWrap: document.getElementById("horizon-chart-wrap"),
  horizonChart: document.getElementById("horizon-chart"),
  horizonTable: document.getElementById("horizon-table"),
  horizonTableBody: document.getElementById("horizon-table-body"),
  horizonWarnings: document.getElementById("horizon-warnings"),
  horizonPvgis: document.getElementById("h-pvgis"),
  horizonSource: document.getElementById("h-source"),
  pvCard: document.getElementById("pv-card"),
  pvStatus: document.getElementById("pv-status"),
  pvBody: document.getElementById("pv-body"),
  pvFixedLabel: document.getElementById("pv-fixed-label"),
  pvFixed: document.getElementById("pv-fixed"),
  pvFixedLoss: document.getElementById("pv-fixed-loss"),
  pvParallelLabel: document.getElementById("pv-parallel-label"),
  pvParallel: document.getElementById("pv-parallel"),
  pvParallelLoss: document.getElementById("pv-parallel-loss"),
  pvFixedSvf: document.getElementById("pv-fixed-svf"),
  pvParallelSvf: document.getElementById("pv-parallel-svf"),
  pvChartWrap: document.getElementById("pv-chart-wrap"),
  pvChart: document.getElementById("pv-chart"),
  pvTable: document.getElementById("pv-table"),
  pvTableBody: document.getElementById("pv-table-body"),
  pvWarnings: document.getElementById("pv-warnings"),
  pvQuality: document.getElementById("pv-quality"),
  pvCsvLink: document.getElementById("pv-csv-link"),
  pvCsvExcelLink: document.getElementById("pv-csv-excel-link"),
  pvCsvError: document.getElementById("pv-csv-error"),
  pvModel: document.getElementById("pv-model"),
  solarCard: document.getElementById("solar-card"),
  solarStatus: document.getElementById("solar-status"),
  solarBody: document.getElementById("solar-body"),
  solarAnnual: document.getElementById("s-annual"),
  solarDaily: document.getElementById("s-daily"),
  solarPeriod: document.getElementById("s-period"),
  solarChartWrap: document.getElementById("solar-chart-wrap"),
  solarChart: document.getElementById("solar-chart"),
  solarTable: document.getElementById("solar-table"),
  solarTableBody: document.getElementById("solar-table-body"),
  solarWarnings: document.getElementById("solar-warnings"),
  solarSource: document.getElementById("s-source"),
  solarCompleteness: document.getElementById("s-completeness"),
  solarC3s: document.getElementById("s-c3s"),
  csvLink: document.getElementById("csv-link"),
  csvExcelLink: document.getElementById("csv-excel-link"),
  csvError: document.getElementById("csv-error"),
  basemapToggle: document.getElementById("basemap-toggle"),
  viewToggle: document.getElementById("view-toggle"),
  mapError: document.getElementById("map-error"),
  // V2-4b: projects, sites and drawing
  projectSelect: document.getElementById("project-select"),
  projectName: document.getElementById("project-name"),
  siteSelect: document.getElementById("site-select"),
  deleteProject: document.getElementById("delete-project"),
  saveButton: document.getElementById("save-button"),
  saveStatus: document.getElementById("save-status"),
  paste: document.getElementById("paste"),
  pasteInput: document.getElementById("paste-input"),
  pasteButton: document.getElementById("paste-button"),
  siteSection: document.getElementById("site-section"),
  siteUnsaved: document.getElementById("site-unsaved"),
  siteSaved: document.getElementById("site-saved"),
  siteName: document.getElementById("site-name"),
  siteStatus: document.getElementById("site-status"),
  siteSwap: document.getElementById("site-swap"),
  siteSwapButton: document.getElementById("site-swap-button"),
  siteFigures: document.getElementById("site-figures"),
  siteArea: document.getElementById("site-area"),
  sitePerimeter: document.getElementById("site-perimeter"),
  siteVertices: document.getElementById("site-vertices"),
  siteLocation: document.getElementById("site-location"),
  siteWarnings: document.getElementById("site-warnings"),
  siteNote: document.getElementById("site-note"),
  cardsNote: document.getElementById("cards-note"),
  tabs: document.getElementById("tabs"),
  tabButtons: [...document.querySelectorAll('#tabs [role="tab"]')],
  toolPoint: document.getElementById("tool-point"),
  toolDraw: document.getElementById("tool-draw"),
  toolEdit: document.getElementById("tool-edit"),
  toolDelete: document.getElementById("tool-delete"),
  toolFit: document.getElementById("tool-fit"),
  drawHint: document.getElementById("draw-hint"),
};

export const state = {
  map: null,
  marker: null,
  is3d: false,
  street: false,
  satellite: null, // set from /api/basemap before the map opens (map.loadSatelliteInfo)
  satelliteFailed: false,
  selection: 0, // increases with every search or click; late answers for older ones are ignored
  swapTarget: null,
  confirmed: null, // last point that passed the check: { lat, lon, name }
  shownPoint: null, // the point under "Seçilen nokta": { lat, lon } (hidden while it is the site's location point)
  checking: false, // a location check is running; the tour waits for it
  terrainToken: 0, // increases with every terrain request; older answers are dropped
  solarToken: 0, // the same for the solar card
  horizonToken: 0, // the same for the horizon card
  horizonChart: null, // Chart.js instance of the horizon profile
  pvToken: 0, // the same for the production card
  pvChart: null, // Chart.js instance of the monthly production
  suitabilityToken: 0, // the same for the suitability card (also its weight requests)
  suitabilityKey: null, // what the card shows or waits for: "pt:lat,lon", "poly:<geometry>", "site:<id>:<geometry>", "pending"
  suitabilitySubject: null, // the request behind it: { kind, key, url, body, lat, lon }
  suitabilityWeights: null, // weights the user applied (null: the config defaults); kept across selections
  chart: null, // Chart.js instance of the monthly bars
  suggestToken: 0, // increases with every keystroke; older suggestion answers are dropped
  suggestTimer: 0,
  suggestAbort: null,
  imageryToken: 0,
  orbit: null, // running "Etrafında dön" tour: { frame, started, bearing }
  styleReady: false,
  pendingStyleWork: [],
  // V2-4b
  tool: "point", // "point" (V1: a click selects a point), "draw" or "edit"
  draw: null, // Terra Draw instance, once the map's style has loaded
  drawFailed: false,
  storeAvailable: true, // false when /api/projects answers 503 (drawing and validation still work)
  projects: [], // list from GET /api/projects
  project: null, // { id (null until saved), name, savedName, sites: [...] }
  site: null, // the site on the map: see sites.js (newSite)
  validateToken: 0,
  validateTimer: 0,
  saving: false,
  loadingProject: false, // a project is being opened: the tools wait
  deletingProject: false, // the open project is being deleted: the tools wait
  projectToken: 0, // increases with every project choice; older answers are dropped
};
