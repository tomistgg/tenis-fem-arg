/**
 * Anonymous aggregate analytics receiver for WTARG.
 *
 * Copy this file into the spreadsheet-bound Apps Script project. Run
 * configureVisitSpreadsheet once in the editor, then update the existing
 * web-app deployment to a new version. The receiver creates the
 * "Anonymous Page Views" sheet as needed.
 *
 * The browser sends the country returned by a country-only IP lookup. It does
 * not send the IP, city, region, full URL, referrer, UTM value, cookie or a
 * session identifier.
 */

const ANALYTICS_SCHEMA_VERSION_ = 2;

const PAGE_VIEW_HEADERS_ = [
  'Day (UTC)',
  'Country',
  'Page Type',
  'Content ID',
  'Views',
  '_Aggregate Key'
];

const LEGACY_PAGE_VIEW_HEADERS_ = [
  'Day (UTC)',
  'Page Type',
  'Content ID',
  'Views',
  'Updated At (UTC)',
  '_Aggregate Key'
];

const LEGACY_COUNTRY_PAGE_VIEW_HEADERS_ = [
  'Day (UTC)',
  'Country',
  'Page Type',
  'Content ID',
  'Views',
  'Updated At (UTC)',
  '_Aggregate Key'
];

const PAGE_VIEWS_SHEET_NAME_ = 'Anonymous Page Views';
const VISIT_SPREADSHEET_PROPERTY_ = 'WTARG_VISITS_SPREADSHEET_ID';
const ANALYTICS_EVENT_FIELDS_ = new Set([
  'country',
  'page_type',
  'content_id'
]);

const TOURNAMENT_FILTER_PARAMS_ = [
  'view', 'archive', 't', 'type', 'round', 'wtn', 'year', 'level', 'surface', 'region', 'sort', 'page'
];
const ANALYTICS_FILTER_PARAMS_ = {
  home: [],
  player: ['player', 'id', 'view', 'cutoff', 'metric', 'surface', 'round', 'result', 'year',
    't', 'category', 'opp', 'oppcountry', 'entry', 'seed', 'asrank', 'asmode', 'vsrank', 'vsmode'],
  entrylists: ['t', 'prio', 'view', 'wtn'],
  tournaments: TOURNAMENT_FILTER_PARAMS_,
  calendar: ['view', 'level', 'continent', 'surface', 'changes', 'q', 'scope', 'page',
    'player', 'starting', 'ending', 'compare', 'schedule', 'target', 'results'],
  rankings: ['q', 'scope', 'mode', 'date'],
  fedbcup: ['view', 'player', 'captain', 'oppcountry', 'surface'],
  // Cached clients may still post the old page names during a rollout.
  information: [],
  planner: ['player', 'starting', 'ending', 'compare', 'schedule', 'target', 'results'],
  upcoming: ['q'],
  draws: TOURNAMENT_FILTER_PARAMS_,
  roadtogs: ['player', 'cutoff'],
  history: [
    'page', 'mcat', 'qualy', 'player', 'surface', 'round', 'result',
    'year', 't', 'category', 'opp', 'oppcountry', 'entry', 'seed',
    'type', 'asrank', 'asmode', 'vsrank', 'vsmode'
  ]
};
const ALLOWED_ANALYTICS_PAGES_ = new Set(Object.keys(ANALYTICS_FILTER_PARAMS_));

const SAFE_CONTENT_PART_RE_ = /^([a-z][a-z0-9]*)=([a-z0-9][a-z0-9,.~:-]{0,159})$/;
const SAFE_LEGACY_PLAYER_SLUG_RE_ = /^[a-z0-9](?:[a-z0-9-]{0,79})?$/;
const MAX_CONTENT_ID_LENGTH_ = 1024;
const UNSAFE_COUNTRY_RE_ = /[\u0000-\u001f<>|]/;

function analyticsJsonResponse_(payload) {
  return ContentService
    .createTextOutput(JSON.stringify(payload))
    .setMimeType(ContentService.MimeType.JSON);
}

// Only the editor has the bound spreadsheet context. Web app requests need its saved ID.
function configureVisitSpreadsheet() {
  const spreadsheet = SpreadsheetApp.getActiveSpreadsheet();
  if (!spreadsheet) throw new Error('Run this function from the spreadsheet-bound Apps Script editor');
  PropertiesService.getScriptProperties().setProperty(VISIT_SPREADSHEET_PROPERTY_, spreadsheet.getId());
}

/**
 * Read-only deployment check. Open the web-app URL in a browser after
 * deploying and check that page_types includes "tournaments".
 */
function doGet() {
  return analyticsJsonResponse_({
    ok: true,
    schema_version: ANALYTICS_SCHEMA_VERSION_,
    accepts_filter_content_ids: true,
    page_types: Array.from(ALLOWED_ANALYTICS_PAGES_)
  });
}

function parseAnalyticsRequest_(e) {
  const contents = e && e.postData ? String(e.postData.contents || '') : '';
  if (contents === '' || contents.length > 2048) {
    throw new Error('Analytics request body is missing or too large');
  }

  const data = JSON.parse(contents);
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw new Error('Analytics request body must be a JSON object');
  }
  const unexpectedFields = Object.keys(data).filter(
    (field) => !ANALYTICS_EVENT_FIELDS_.has(field)
  );
  if (unexpectedFields.length) throw new Error('Unexpected analytics fields');
  return data;
}

function doPost(e) {
  try {
    const data = parseAnalyticsRequest_(e);
    const event = normalizeAggregateEvent_(data);
    const id = PropertiesService.getScriptProperties().getProperty(VISIT_SPREADSHEET_PROPERTY_);
    if (!id) throw new Error('Run configureVisitSpreadsheet in the Apps Script editor before deploying');
    const spreadsheet = SpreadsheetApp.openById(id);
    const result = recordAggregateEvent_(spreadsheet, event);
    return analyticsJsonResponse_({
      ok: true,
      schema_version: ANALYTICS_SCHEMA_VERSION_,
      views: result.views
    });
  } catch (error) {
    console.error('Anonymous analytics request failed', error);
    return analyticsJsonResponse_({
      ok: false,
      schema_version: ANALYTICS_SCHEMA_VERSION_,
      error: String(error.message || error)
    });
  }
}

function normalizeAnalyticsPageType_(value, allowEmpty) {
  const pageType = value == null ? '' : String(value).trim().toLowerCase();
  if (allowEmpty && pageType === '') return '';
  if (!ALLOWED_ANALYTICS_PAGES_.has(pageType)) {
    throw new Error('Invalid analytics page_type');
  }
  return pageType;
}

function normalizeAnalyticsContentId_(value, pageType) {
  const contentId = value == null ? '' : String(value).trim().toLowerCase();
  if (contentId === '') return '';
  // Older Road-to-GS clients sent a bare player slug.
  if (pageType === 'roadtogs' && SAFE_LEGACY_PLAYER_SLUG_RE_.test(contentId)) {
    return contentId;
  }

  if (contentId.length > MAX_CONTENT_ID_LENGTH_) {
    throw new Error('Analytics content_id is too long');
  }
  const allowedKeys = ANALYTICS_FILTER_PARAMS_[pageType] || [];
  const parts = contentId.split('&');
  let previousKeyIndex = -1;
  const normalizedParts = parts.map((part) => {
    const match = part.match(SAFE_CONTENT_PART_RE_);
    if (!match) throw new Error('Invalid analytics content_id');
    const keyIndex = allowedKeys.indexOf(match[1]);
    if (keyIndex === -1 || keyIndex <= previousKeyIndex) {
      throw new Error('Unexpected or unordered analytics filter');
    }
    previousKeyIndex = keyIndex;
    return match[1] + '=' + match[2];
  });
  return normalizedParts.join('&');
}

function normalizeAnalyticsCountry_(value) {
  const country = value == null ? '' : String(value).trim();
  if (country === '') return 'Unknown';
  if (
    country.length > 64
    || /^[=+\-@]/.test(country)
    || UNSAFE_COUNTRY_RE_.test(country)
  ) {
    throw new Error('Invalid analytics country');
  }
  return country;
}

function normalizeAggregateEvent_(data) {
  let pageType = normalizeAnalyticsPageType_(data.page_type, false);
  let contentId = normalizeAnalyticsContentId_(data.content_id, pageType);
  if (pageType === 'upcoming' || pageType === 'planner') {
    const view = pageType === 'upcoming' ? 'schedule' : 'planner';
    pageType = 'calendar';
    contentId = 'view=' + view + (contentId ? '&' + contentId : '');
  } else if (pageType === 'draws') {
    pageType = 'tournaments';
  } else if (pageType === 'information') {
    pageType = 'player';
    contentId = 'player=all-argentine-players&id=all&view=firsts';
  } else if (pageType === 'history' || pageType === 'roadtogs') {
    const points = pageType === 'roadtogs';
    const fields = Object.fromEntries(contentId.split('&').map(part => part.split('=')));
    const player = fields.player || (points && SAFE_LEGACY_PLAYER_SLUG_RE_.test(contentId) ? contentId : '');
    const all = !points && (!player || player === 'all');
    const profile = [];
    if (all) profile.push('player=all-argentine-players', 'id=all');
    else if (player) profile.push('player=' + player);
    const view = points ? 'points' : 'history';
    profile.push('view=' + (player || all ? view : 'select'));
    for (const key of ANALYTICS_FILTER_PARAMS_.player.slice(3)) {
      if (fields[key]) profile.push(key + '=' + fields[key]);
    }
    pageType = 'player';
    contentId = profile.join('&');
  }
  if (pageType === 'calendar' && !contentId.startsWith('view=')) {
    contentId = 'view=calendar' + (contentId ? '&' + contentId : '');
  }
  if (pageType === 'tournaments' && !contentId.startsWith('view=')) {
    contentId = 'view=current' + (contentId ? '&' + contentId : '');
  }
  if (pageType === 'player' && !contentId.includes('view=')) {
    contentId = contentId ? contentId + '&view=history' : 'view=select';
  }
  return {
    day: Utilities.formatDate(new Date(), 'UTC', 'yyyy-MM-dd'),
    country: normalizeAnalyticsCountry_(data.country),
    pageType: pageType,
    contentId: normalizeAnalyticsContentId_(contentId, pageType)
  };
}

function migrateLegacyPageViews_(sheet) {
  if (!sheet || sheet.getLastRow() === 0) return;
  let actualHeaders = sheet
    .getRange(1, 1, 1, LEGACY_PAGE_VIEW_HEADERS_.length)
    .getDisplayValues()[0];
  const lastRow = sheet.getLastRow();
  if (actualHeaders.join('\u001f') === LEGACY_PAGE_VIEW_HEADERS_.join('\u001f')) {
    sheet.insertColumnAfter(1);
    sheet.getRange(1, 2).setValue('Country');
    if (lastRow > 1) sheet.getRange(2, 2, lastRow - 1, 1).setValue('Unknown');
  }

  actualHeaders = sheet
    .getRange(1, 1, 1, LEGACY_COUNTRY_PAGE_VIEW_HEADERS_.length)
    .getDisplayValues()[0];
  if (
    actualHeaders.join('\u001f')
    !== LEGACY_COUNTRY_PAGE_VIEW_HEADERS_.join('\u001f')
  ) return;

  sheet.deleteColumn(6);
  if (lastRow > 1) {
    const dimensions = sheet.getRange(2, 1, lastRow - 1, 4).getDisplayValues();
    const keys = dimensions.map((row) => [row.join('|')]);
    sheet.getRange(2, PAGE_VIEW_HEADERS_.length, keys.length, 1).setValues(keys);
  }
  sheet.getRange(1, 1, sheet.getMaxRows(), 4).setNumberFormat('@');
  sheet.hideColumns(PAGE_VIEW_HEADERS_.length);
}

function ensureAggregateSheet_(sheet, headers, textColumnCount) {
  if (!sheet) throw new Error('Analytics destination sheet is required');
  if (sheet.getLastRow() === 0) {
    sheet.getRange(1, 1, 1, headers.length).setValues([headers]);
    sheet.getRange(1, 1, sheet.getMaxRows(), textColumnCount).setNumberFormat('@');
    sheet.hideColumns(headers.length);
    sheet.setFrozenRows(1);
    return;
  }

  const actualHeaders = sheet.getRange(1, 1, 1, headers.length).getDisplayValues()[0];
  if (actualHeaders.join('\u001f') !== headers.join('\u001f')) {
    throw new Error(
      'Analytics sheet has the wrong schema. Do not mix raw visits with aggregates.'
    );
  }
}

function incrementAggregate_(sheet, headers, keyParts) {
  ensureAggregateSheet_(sheet, headers, keyParts.length);
  const lastRow = sheet.getLastRow();
  const key = keyParts.join('|');
  const viewsColumn = keyParts.length + 1;
  const keyColumn = headers.length;
  const match = lastRow > 1
    ? sheet
      .getRange(2, keyColumn, lastRow - 1, 1)
      .createTextFinder(key)
      .matchEntireCell(true)
      .findNext()
    : null;

  if (match) {
    const rowNumber = match.getRow();
    const views = (Number(sheet.getRange(rowNumber, viewsColumn).getValue()) || 0) + 1;
    sheet.getRange(rowNumber, viewsColumn).setValue(views);
    return views;
  }

  const nextRow = lastRow + 1;
  if (nextRow > sheet.getMaxRows()) sheet.insertRowsAfter(sheet.getMaxRows(), 100);
  sheet.getRange(nextRow, 1, 1, headers.length).setValues([[
    ...keyParts,
    1,
    key
  ]]);
  return 1;
}

function recordAggregateEvent_(spreadsheet, event) {
  const lock = LockService.getScriptLock();
  lock.waitLock(10000);

  try {
    const pageViewsSheet = spreadsheet.getSheetByName(PAGE_VIEWS_SHEET_NAME_)
      || spreadsheet.insertSheet(PAGE_VIEWS_SHEET_NAME_);
    migrateLegacyPageViews_(pageViewsSheet);
    const views = incrementAggregate_(pageViewsSheet, PAGE_VIEW_HEADERS_, [
      event.day,
      event.country,
      event.pageType,
      event.contentId
    ]);

    return { views: views };
  } finally {
    lock.releaseLock();
  }
}
