/**
 * Google Apps Script to scaffold the volleyball video library.
 * Safe to re-run: rebuilds headers/dropdowns/protections without wiping
 * existing video rows, and drops list values no longer present below.
 *
 * Setup:
 *   1. Create a new Google Sheet (or open the one you want to use).
 *   2. Extensions > Apps Script, delete the boilerplate, paste this file in.
 *   3. Get a free YouTube Data API v3 key (Google Cloud Console > APIs & Services
 *      > Credentials, with the YouTube Data API v3 enabled on that project).
 *   4. Run setupVideoLibrary() once (authorize when prompted; this also
 *      registers the installable trigger that auto-fills video info).
 *      Edit trainer names directly in the Lists tab (Trainers column) —
 *      reruns never touch it. Edit CATEGORIES/SKILL_LEVELS/AGE_LEVELS/
 *      LANGUAGES below instead; those columns ARE rebuilt on every rerun.
 *   5. Use the "Video Library" menu > "Set YouTube API key…" to store your key.
 *   6. Paste a YouTube URL directly into the Title column of the Videos tab;
 *      it's auto-replaced with the video's title (linked to the video) and
 *      auto-fills Category/Skill level/Age level (best-effort guesses),
 *      Tags/Language/Duration/Notes/Added by/Date added — only blank cells
 *      are filled, existing manual entries are never overwritten. A
 *      multi-row paste only auto-processes the first row; run
 *      relinkAllTitles() once afterward to process the rest in one go.
 *   7. Use Ctrl+F to search/filter the Videos tab directly.
 */

const CATEGORIES = ['Opslag', 'Aanval', 'Receptie', 'Pas', 'Blok', 'Vrije bal', 'Verdedigen', 'Fout', 'Tactiek', 'Voetenwerk', 'Conditie', 'Warming-up', 'Overig'];
const SKILL_LEVELS = ['Beginner', 'Intermediate', 'Advanced', 'All levels'];
const AGE_LEVELS = ['U13', 'U15', 'U17', 'Senior', 'All'];
const LANGUAGES = ['NL', 'EN', 'Other'];
// Only used to seed a brand-new sheet; edit trainer names in the Lists tab afterward.
const TRAINERS = ['Trainer 1', 'Trainer 2'];

const VIDEO_HEADERS = [
  'Title', 'Category', 'Skill level', 'Age/team level',
  'Tags', 'Language', 'Duration', 'Added by', 'Date added', 'Notes', 'Recommended',
];
// Title doubles as the paste-a-YouTube-URL-here column; it's replaced with the
// fetched video title (linked to the video) once resolved.
const TITLE_COL = 1;
const CATEGORY_COL = 2;
const SKILL_COL = 3;
const AGE_COL = 4;
const TAGS_COL = 5;
const LANGUAGE_COL = 6;
const DURATION_COL = 7;
const ADDED_BY_COL = 8;
const DATE_ADDED_COL = 9;
const NOTES_COL = 10;
const RECOMMENDED_COL = 11;

// Pre-provision dropdown/checkbox validation for this many data rows.
const PROVISIONED_ROWS = 500;

// First keyword match wins (checked in array order); keep values in sync with CATEGORIES/SKILL_LEVELS/AGE_LEVELS.
const CATEGORY_KEYWORDS = {
  'Opslag': ['serve', 'service', 'opslag'],
  'Aanval': ['attack', 'spike', 'smash', 'aanval'],
  'Receptie': ['reception', 'receive', 'receptie'],
  'Pas': ['pas', 'passen', 'set', 'setting', 'setter'],
  'Blok': ['block', 'blocking', 'blok'],
  'Vrije bal': ['free ball', 'vrije bal'],
  'Verdedigen': ['libero', 'dig', 'defense', 'defence', 'verdedigen'],
  'Fout': ['fault', 'error', 'fout'],
  'Tactiek': ['tactic', 'tactiek', 'strategy', 'rotation', 'systeem'],
  'Voetenwerk': ['footwork', 'voetenwerk'],
  'Conditie': ['conditioning', 'fitness', 'conditie', 'strength', 'agility'],
  'Warming-up': ['warm up', 'warmup', 'warming-up', 'warming up', 'stretch'],
};
const SKILL_KEYWORDS = {
  'Beginner': ['beginner', 'beginners', 'basics', 'basis'],
  'Intermediate': ['intermediate', 'gevorderd'],
  'Advanced': ['advanced', 'pro', 'professional', 'elite'],
  'All levels': ['all levels', 'alle niveaus'],
};
const AGE_KEYWORDS = {
  'U13': ['u13', 'u-13'],
  'U15': ['u15', 'u-15'],
  'U17': ['u17', 'u-17'],
  'Senior': ['senior', 'seniors'],
  'All': ['all ages', 'alle leeftijden'],
};

// Paste your Sheet ID here (from its URL) if running this as a standalone script
// instead of one opened via the Sheet's Extensions > Apps Script menu.
const SHEET_ID = '1VJ6ghWHZfp10DImcLt1BbNldDzVfRi6OIt6-R_XpGkY';

// Falls back to the bound spreadsheet when SHEET_ID is left blank.
function getSpreadsheet_() {
  if (SHEET_ID) return SpreadsheetApp.openById(SHEET_ID);
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  if (!ss) {
    throw new Error('No active spreadsheet. Open this script via the Sheet\'s Extensions > Apps Script menu, or set SHEET_ID at the top of Code.gs.');
  }
  return ss;
}

function setupVideoLibrary() {
  const ss = getSpreadsheet_();
  const listsSheet = getOrCreateSheet_(ss, 'Lists');
  const videosSheet = getOrCreateSheet_(ss, 'Videos');

  buildListsTab_(listsSheet);
  buildVideosTab_(videosSheet, listsSheet);
  registerTriggersOnce_(ss);

  ss.setActiveSheet(videosSheet);
  Logger.log('Video library set up. Fill in trainer names on the Lists tab, then share the sheet.');
}

// Installable triggers work for standalone script projects too (simple onOpen/onEdit only
// fire when the script is container-bound), and are required to call UrlFetchApp.
function registerTriggersOnce_(ss) {
  const handlers = ScriptApp.getProjectTriggers().map((t) => t.getHandlerFunction());
  if (handlers.indexOf('onEditInstallable') === -1) {
    ScriptApp.newTrigger('onEditInstallable').forSpreadsheet(ss).onEdit().create();
  }
  if (handlers.indexOf('onOpenInstallable') === -1) {
    ScriptApp.newTrigger('onOpenInstallable').forSpreadsheet(ss).onOpen().create();
  }
}

function getOrCreateSheet_(ss, name) {
  return ss.getSheetByName(name) || ss.insertSheet(name);
}

// Categories/Skill levels/Age levels/Languages are rebuilt from the arrays above on
// every run (added/removed values sync automatically). Trainers is deliberately left
// out here: it's edited by hand in the sheet and never overwritten by a rerun.
const CODE_MANAGED_LISTS = {
  'Categories': CATEGORIES,
  'Skill levels': SKILL_LEVELS,
  'Age/team levels': AGE_LEVELS,
  'Languages': LANGUAGES,
};

function buildListsTab_(sheet) {
  removeProtectionsByDescription_(sheet, 'Video library dropdown lists'); // clean up pre-existing whole-sheet protection from older runs
  const headers = ['Categories', 'Skill levels', 'Age/team levels', 'Languages', 'Trainers'];
  headers.forEach((header, i) => {
    const col = i + 1;
    sheet.getRange(1, col).setValue(header).setFontWeight('bold');
    if (CODE_MANAGED_LISTS[header]) {
      writeManagedColumn_(sheet, col, CODE_MANAGED_LISTS[header]);
    } else {
      seedIfEmpty_(sheet, col, TRAINERS);
    }
  });
  sheet.autoResizeColumns(1, headers.length);
  protectOnce_(sheet, sheet.getRange(1, 1, 1, headers.length), 'Video library list headers');
}

function writeManagedColumn_(sheet, col, values) {
  sheet.getRange(2, col, sheet.getMaxRows() - 1, 1).clearContent();
  if (values.length) sheet.getRange(2, col, values.length, 1).setValues(values.map((v) => [v]));
}

// Only seeds default values the first time the column is empty; leaves manual edits alone otherwise.
function seedIfEmpty_(sheet, col, defaults) {
  const hasValues = sheet.getRange(2, col, sheet.getMaxRows() - 1, 1).getValues().some((r) => r[0] !== '');
  if (hasValues || !defaults.length) return;
  sheet.getRange(2, col, defaults.length, 1).setValues(defaults.map((v) => [v]));
}

// Header/validation/protection are rebuilt every run; existing data rows are left untouched.
function buildVideosTab_(sheet, listsSheet) {
  sheet.getRange(1, 1, 1, VIDEO_HEADERS.length).setValues([VIDEO_HEADERS]).setFontWeight('bold');
  sheet.setFrozenRows(1);
  sheet.setFrozenColumns(1);

  // Clears any validation left behind by an older/wider column layout before reapplying at current positions.
  sheet.getRange(2, 1, PROVISIONED_ROWS - 1, Math.max(VIDEO_HEADERS.length, sheet.getMaxColumns())).clearDataValidations();

  applyValidation_(sheet.getRange(2, CATEGORY_COL, PROVISIONED_ROWS - 1, 1), listsSheet, 'Categories');
  applyValidation_(sheet.getRange(2, SKILL_COL, PROVISIONED_ROWS - 1, 1), listsSheet, 'Skill levels');
  applyValidation_(sheet.getRange(2, AGE_COL, PROVISIONED_ROWS - 1, 1), listsSheet, 'Age/team levels');
  applyValidation_(sheet.getRange(2, LANGUAGE_COL, PROVISIONED_ROWS - 1, 1), listsSheet, 'Languages');
  applyValidation_(sheet.getRange(2, ADDED_BY_COL, PROVISIONED_ROWS - 1, 1), listsSheet, 'Trainers');

  // Plain-text format prevents Sheets from auto-parsing "3:22"/"2026-09-29" strings as time/date serials.
  sheet.getRange(2, DURATION_COL, PROVISIONED_ROWS - 1, 1).setNumberFormat('@');
  sheet.getRange(2, DATE_ADDED_COL, PROVISIONED_ROWS - 1, 1).setNumberFormat('@');

  coerceStaleBooleans_(sheet, RECOMMENDED_COL);
  sheet.getRange(2, RECOMMENDED_COL, PROVISIONED_ROWS - 1, 1).insertCheckboxes();
  sheet.autoResizeColumns(1, VIDEO_HEADERS.length);

  protectOnce_(sheet, sheet.getRange(1, 1, 1, VIDEO_HEADERS.length), 'Video library header');
}

// Older schema iterations can leave literal text "TRUE"/"FALSE" behind instead of real booleans,
// which insertCheckboxes() doesn't render as an actual checkbox; convert those cells in place first.
function coerceStaleBooleans_(sheet, col) {
  const range = sheet.getRange(2, col, PROVISIONED_ROWS - 1, 1);
  const values = range.getValues();
  let changed = false;
  const coerced = values.map((row) => {
    const v = row[0];
    if (v === 'TRUE' || v === 'true') { changed = true; return [true]; }
    if (v === 'FALSE' || v === 'false') { changed = true; return [false]; }
    return [v];
  });
  if (changed) range.setValues(coerced);
}

// Free-text search plus dropdown filters, driven by a FILTER() formula over the Videos tab.
function applyValidation_(targetRange, listsSheet, listHeader) {
  const listColIndex = findListColumn_(listsSheet, listHeader);
  const columnValues = listsSheet.getRange(2, listColIndex, listsSheet.getMaxRows() - 1, 1).getValues();
  let lastNonBlankRow = 1; // fallback so the range is never zero-height
  columnValues.forEach((r, i) => { if (r[0] !== '') lastNonBlankRow = i + 1; });
  const sourceRange = listsSheet.getRange(2, listColIndex, lastNonBlankRow, 1);
  const rule = SpreadsheetApp.newDataValidation()
    .requireValueInRange(sourceRange, true)
    .setAllowInvalid(false)
    .build();
  targetRange.setDataValidation(rule);
}

function findListColumn_(listsSheet, header) {
  const headers = listsSheet.getRange(1, 1, 1, listsSheet.getLastColumn()).getValues()[0];
  const idx = headers.indexOf(header);
  if (idx === -1) throw new Error('List column not found: ' + header);
  return idx + 1;
}

// setWarningOnly keeps edits possible (with a warning) instead of hard-locking the sheet.
function protectOnce_(sheet, range, description) {
  removeProtectionsByDescription_(sheet, description);
  const protection = range ? range.protect() : sheet.protect();
  protection.setDescription(description);
  protection.setWarningOnly(true);
}

// Avoids stacking duplicate protections every time setupVideoLibrary() reruns.
function removeProtectionsByDescription_(sheet, description) {
  [SpreadsheetApp.ProtectionType.RANGE, SpreadsheetApp.ProtectionType.SHEET].forEach((type) => {
    sheet.getProtections(type).forEach((p) => {
      if (p.getDescription() === description) p.remove();
    });
  });
}

// Run manually after pasting a batch of URLs, since a multi-row paste only auto-processes one row.
function relinkAllTitles() {
  const sheet = getSpreadsheet_().getSheetByName('Videos');
  const lastRow = sheet.getLastRow();
  for (let row = 2; row <= lastRow; row++) fetchVideoInfo_(sheet, row);
}

// Simple trigger: fires only for container-bound scripts; see onOpenInstallable for standalone projects.
function onOpen(e) {
  buildVideoLibraryMenu_();
}

// Installable trigger (registered by setupVideoLibrary): fires for standalone script projects too.
function onOpenInstallable(e) {
  buildVideoLibraryMenu_();
}

function buildVideoLibraryMenu_() {
  SpreadsheetApp.getUi().createMenu('Video Library')
    .addItem('Set YouTube API key\u2026', 'promptForYoutubeApiKey_')
    .addToUi();
}

function promptForYoutubeApiKey_() {
  const ui = SpreadsheetApp.getUi();
  const result = ui.prompt('YouTube Data API key', 'Paste your YouTube Data API v3 key:', ui.ButtonSet.OK_CANCEL);
  if (result.getSelectedButton() !== ui.Button.OK) return;
  const key = result.getResponseText().trim();
  if (!key) return;
  PropertiesService.getScriptProperties().setProperty('YOUTUBE_API_KEY', key);
  ui.alert('YouTube API key saved.');
}

function getYoutubeApiKey_() {
  const key = PropertiesService.getScriptProperties().getProperty('YOUTUBE_API_KEY');
  if (!key) throw new Error('No YouTube API key set. Use the "Video Library" menu > "Set YouTube API key\u2026".');
  return key;
}

// Installable trigger (registered by setupVideoLibrary): auto-fills video info when a URL is pasted into Title.
function onEditInstallable(e) {
  const sheet = e.range.getSheet();
  if (sheet.getName() !== 'Videos' || e.range.getRow() === 1 || e.range.getColumn() !== TITLE_COL) return;
  // Sheets' own Link/Chip conversion can re-edit the same cell, firing this trigger a second
  // time while the first run is still mid-flight; skip instead of racing on the same row.
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(10000)) return;
  try {
    fetchVideoInfo_(sheet, e.range.getRow());
  } finally {
    lock.releaseLock();
  }
}

// Resolves a pasted YouTube URL in the Title cell into the video's title (as a hyperlink) and
// populates only currently-blank cells in the row from YouTube metadata; never overwrites manual entries.
// No-ops silently if the Title cell doesn't contain a recognizable YouTube URL/link (e.g. a manually typed title).
function fetchVideoInfo_(sheet, row) {
  const titleCell = sheet.getRange(row, TITLE_COL);
  const found = extractVideoIdFromCell_(titleCell);
  if (!found) return;

  let info;
  try {
    info = fetchYoutubeMetadata_(found.id);
  } catch (err) {
    SpreadsheetApp.getActiveSpreadsheet().toast(err.message, 'Video Library', 5);
    return;
  }
  const searchText = [info.title, info.description, (info.tags || []).join(' ')].join(' ').toLowerCase();
  titleCell.setRichTextValue(SpreadsheetApp.newRichTextValue().setText(info.title).setLinkUrl(found.url).build());

  // Each field is computed/set independently so one field's failure can't block the others.
  trySet_(sheet, row, CATEGORY_COL, function () { return guessFromKeywords_(searchText, CATEGORY_KEYWORDS); });
  trySet_(sheet, row, SKILL_COL, function () { return guessFromKeywords_(searchText, SKILL_KEYWORDS); });
  trySet_(sheet, row, AGE_COL, function () { return guessFromKeywords_(searchText, AGE_KEYWORDS); });
  trySet_(sheet, row, TAGS_COL, function () { return (info.tags || []).slice(0, 8).join(', '); });
  trySet_(sheet, row, LANGUAGE_COL, function () { return guessLanguage_(info.language); });
  trySet_(sheet, row, DURATION_COL, function () { return parseIso8601Duration_(info.duration); });
  trySet_(sheet, row, NOTES_COL, function () { return truncate_(info.description, 500); });
  trySet_(sheet, row, DATE_ADDED_COL, function () {
    return Utilities.formatDate(new Date(), sheet.getParent().getSpreadsheetTimeZone(), 'yyyy-MM-dd');
  });
  // Some sharing/Workspace domain configurations block reading the active user's email.
  trySet_(sheet, row, ADDED_BY_COL, function () { return Session.getActiveUser().getEmail(); });
}

// Computes and sets one field in isolation; logs (Executions log) instead of throwing on failure.
function trySet_(sheet, row, col, compute) {
  try {
    setIfBlank_(sheet, row, col, compute());
  } catch (err) {
    console.error('fetchVideoInfo_ column ' + col + ' row ' + row + ': ' + err);
  }
}

function setIfBlank_(sheet, row, col, value) {
  if (!value) return;
  const cell = sheet.getRange(row, col);
  if (cell.getValue().toString() !== '') return;
  cell.setValue(value);
}

function truncate_(text, maxLen) {
  if (!text) return '';
  return text.length > maxLen ? text.slice(0, maxLen) + '\u2026' : text;
}

function extractVideoId_(url) {
  const match = url.match(/(?:youtu\.be\/|youtube\.com\/(?:watch\?v=|shorts\/|embed\/))([\w-]{11})/);
  return match ? match[1] : null;
}

// Google Sheets may render a pasted URL as a "smart chip" whose displayed text is the video
// title rather than the URL; check the cell's underlying link first, then fall back to its
// plain text (covers both the "Link" and "Chip" paste choices Sheets offers).
function extractVideoIdFromCell_(cell) {
  const rich = cell.getRichTextValue();
  const linkUrl = rich && rich.getLinkUrl();
  if (linkUrl) {
    const id = extractVideoId_(linkUrl);
    if (id) return { id: id, url: linkUrl };
  }
  const text = cell.getValue().toString().trim();
  const id = extractVideoId_(text);
  return id ? { id: id, url: text } : null;
}

function fetchYoutubeMetadata_(videoId) {
  const apiKey = getYoutubeApiKey_();
  const endpoint = 'https://www.googleapis.com/youtube/v3/videos?part=snippet,contentDetails&id='
    + encodeURIComponent(videoId) + '&key=' + encodeURIComponent(apiKey);
  const response = UrlFetchApp.fetch(endpoint, { muteHttpExceptions: true });
  if (response.getResponseCode() !== 200) throw new Error('YouTube API error: ' + response.getContentText());
  const data = JSON.parse(response.getContentText());
  if (!data.items || !data.items.length) throw new Error('Video not found (private, deleted, or invalid URL).');
  const item = data.items[0];
  return {
    title: item.snippet.title,
    description: item.snippet.description,
    tags: item.snippet.tags,
    language: item.snippet.defaultAudioLanguage || item.snippet.defaultLanguage,
    duration: item.contentDetails.duration,
  };
}

// ISO-8601 duration (e.g. PT4M13S) -> "4:13" / "1:02:03".
function parseIso8601Duration_(iso) {
  const match = (iso || '').match(/^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$/);
  if (!match) return '';
  const hours = Number(match[1] || 0);
  const minutes = Number(match[2] || 0);
  const seconds = Number(match[3] || 0);
  const mm = hours ? String(minutes).padStart(2, '0') : String(minutes);
  const ss = String(seconds).padStart(2, '0');
  return hours ? hours + ':' + mm + ':' + ss : mm + ':' + ss;
}

function guessLanguage_(code) {
  if (!code) return '';
  const lower = code.toLowerCase();
  if (lower.indexOf('nl') === 0) return 'NL';
  if (lower.indexOf('en') === 0) return 'EN';
  return 'Other';
}

// Returns the first CATEGORIES/SKILL_LEVELS/AGE_LEVELS value whose keywords appear in text, else "".
function guessFromKeywords_(text, keywordMap) {
  for (const value in keywordMap) {
    if (keywordMap[value].some((keyword) => text.indexOf(keyword) !== -1)) return value;
  }
  return '';
}
