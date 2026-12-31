# Google Sheets API: What We Use and What We Can Use

Everything Oryxie needs to know about the **Google Sheets API v4**: the endpoints the bot calls today, the ones it doesn't use yet, and what features they make possible.

- Checked against Google's own API description (revision `20261216`) and guides on 2026-12-31.
- **✅ In use** means the code calls it today. **⬜ Available** means nobody has built it yet. Almost everything available works with our current access.

**Contents**

1. [Summary](#1-summary)
2. [How Oryxie connects](#2-how-oryxie-connects)
3. [Endpoints we use](#3-endpoints-we-use)
4. [Endpoints we don't use yet](#4-endpoints-we-dont-use-yet)
5. [All 74 `batchUpdate` actions](#5-all-74-batchupdate-actions)
6. [Rules for ranges, values and dates](#6-rules-for-ranges-values-and-dates)
7. [Limits and quotas](#7-limits-and-quotas)
8. [Errors and retries](#8-errors-and-retries)
9. [What the Sheets API can't do](#9-what-the-sheets-api-cant-do)
10. [Google Drive API extras](#10-google-drive-api-extras)
11. [Feature ideas for Oryxie](#11-feature-ideas-for-oryxie)
12. [Recipes](#12-recipes)
13. [Rules for new sheet features](#13-rules-for-new-sheet-features)
14. [Reference: fields of every action](#14-reference-fields-of-every-action)
15. [Reference: every data type](#15-reference-every-data-type)
16. [Sources](#16-sources)

---

## 1. Summary

| | In use | Available |
| :--- | :--- | :--- |
| **Endpoints** (17) | 4 | 13 |
| **`batchUpdate` actions** (74) | 1 (`findReplace`) | 73 |

**What the bot does today:** reads the event schedule, writes the lead and time of claimed events, reads POTW/LOTW topics, and ticks a topic as announced.

**The biggest things we could add with our current access:**

- Create next month's tab by itself (`duplicateSheet`)
- Add rows to a log or report (`values.append`)
- Colour, lock or add dropdowns to cells (`repeatCell`, `addProtectedRange`, `setDataValidation`)
- Leave notes and comments for staff (`updateCells`, `insertComment`)
- Find a row again after staff insert or move rows (`createDeveloperMetadata`)

---

## 2. How Oryxie connects

### Files

| File | Job |
| :--- | :--- |
| `api/google_sheets_events.py` | `GoogleSheetsEventsClient`: sign-in, all basic requests, and the event schedule |
| `api/google_sheets_topics.py` | `GoogleSheetsTopicsClient`: POTW/LOTW topics. Built on the events client |
| `services/events/parser.py` | Turns sheet rows into events. Finds month tabs and columns |
| `services/events/event_service.py` | Decides when events are read and written |
| `services/photo_topics_service.py` | Finds the topic row of a week |

The bot sends plain `aiohttp` requests. It doesn't use `gspread` or `google-api-python-client`. The `google-auth` package is only for signing in.

### Settings

| Setting | Where | Meaning |
| :--- | :--- | :--- |
| `EVENTS_GOOGLE_SERVICE_ACCOUNT_FILE` | `.env` | Path to the service account key. Used for **both** sheets |
| `EVENTS_GOOGLE_SHEET_ID` | `.env` | The event schedule |
| `EVENTS_COLUMN_DATE`, `_NAME`, `_ROUTE`, `_AIRCRAFT`, `_LEAD`, `_TIME`, `_DESCRIPTION` | `.env` | Column letters, if the bot shouldn't find them by their headings |
| `potw_lotw.topics_sheet_id` | `assets/live_dispatch_center_config.json` | The POTW/LOTW topics |

> The key file is a password. Never commit it or post it anywhere.

### Sign-in

A **service account** is a Google account for a program. It has its own email address (`client_email` in the key file) and can only open sheets that are shared with that address.

1. `google-auth` uses the key file to get an access token. The bot gets a new one when the old one expires.
2. Every request sends it: `Authorization: Bearer <token>`.
3. Getting a token is a blocking call, so it runs in `asyncio.to_thread(...)`.

To connect a new sheet, share it with the service account's email address: **Editor** if the bot has to write, **Viewer** if it only reads.

### Access levels (scopes)

| Scope (after `https://www.googleapis.com/auth/`) | Allows | Status |
| :--- | :--- | :--- |
| `spreadsheets` | Read and write sheets. Works for all 17 endpoints. Only BigQuery actions and writing Drive file chips need more | ✅ In use |
| `spreadsheets.readonly` | Read only. Works for `get`, `values.get` and `values.batchGet` | ⬜ |
| `drive.file` | Only files made with or opened by the app | ⬜ |
| `drive.readonly` | Read all Drive files the account can open | ⬜ Needed for some [Drive extras](#10-google-drive-api-extras) |
| `drive` | Full access to those Drive files | ⬜ Avoid, far more than we need |

A scope applies to whole spreadsheets, never to one tab. To keep the bot or people out of some cells, use a protected range.

---

## 3. Endpoints we use

Base address: `https://sheets.googleapis.com/v4/spreadsheets`

| # | Endpoint | Request | Used for |
| :--- | :--- | :--- | :--- |
| 1 | `spreadsheets.get` | `GET /{spreadsheetId}` | List the tabs, find a tab's ID |
| 2 | `spreadsheets.values.get` | `GET /{spreadsheetId}/values/{range}` | Read a month tab |
| 3 | `spreadsheets.values.update` | `PUT /{spreadsheetId}/values/{range}` | Tick a topic as announced |
| 4 | `spreadsheets.batchUpdate` | `POST /{spreadsheetId}:batchUpdate` | Write an event's lead and time |

### 3.1 `spreadsheets.get`: information about the spreadsheet

Returns tabs, formatting, charts, comments and more. **Without a `fields` filter the answer can be huge**, so always send one.

| Option | Meaning | We send |
| :--- | :--- | :--- |
| `fields` | Which parts to return | `sheets.properties.title` or `sheets.properties(sheetId,title)` |
| `ranges` | Only these ranges. Can be repeated | – |
| `includeGridData` | Also return cells. Ignored if `fields` is set | – |
| `commentsViewMode` | `COMMENTS_VIEW_MODE_INCLUDED` also returns comments | – |
| `excludeTablesInBandedRanges` | Leave tables out of the banded ranges | – |

**In our code:** `_get_sheet_titles()` and `_get_sheet_id()`.

**Not used yet, but possible with this endpoint:** reading cell colours, notes, formulas, dropdown rules, links, charts, protected ranges, tables, smart chips and comments. `values.get` can't return those.

### 3.2 `spreadsheets.values.get`: read cells

| Option | Values | We send |
| :--- | :--- | :--- |
| `range` (in the address) | A1 notation | `'<tab name>'!A:Z`, URL-encoded |
| `majorDimension` | `ROWS` (default), `COLUMNS` | `ROWS` |
| `valueRenderOption` | `FORMATTED_VALUE` (default), `UNFORMATTED_VALUE`, `FORMULA` | Events: `FORMATTED_VALUE`. Topics: `UNFORMATTED_VALUE` |
| `dateTimeRenderOption` | `SERIAL_NUMBER` (default), `FORMATTED_STRING` | – |

Returns `{"range": ..., "majorDimension": ..., "values": [[...], ...]}`.

- **Empty cells at the end of a row are left out**, so rows have different lengths. Always check the length first, like `_cell()` does. Empty rows at the end are left out too, and an empty range has no `values` at all.
- **Only columns A to Z are read.** A column after Z is invisible to the bot.

**In our code:** `_get_tab_values()`.

### 3.3 `spreadsheets.values.update`: write one range

| Option | Values | We send |
| :--- | :--- | :--- |
| `valueInputOption` (required) | `RAW`, `USER_ENTERED` | `RAW` |
| `includeValuesInResponse` | `true` returns the new values | – |
| `responseValueRenderOption`, `responseDateTimeRenderOption` | Like when reading | – |

Body: `{"values": [[true]]}`. It overwrites whatever is there, without checking first.

**In our code:** `GoogleSheetsTopicsClient.tick()`.

### 3.4 `spreadsheets.batchUpdate`: everything except plain values

One request with a list of actions. We use only `findReplace`. All 74 are in [section 5](#5-all-74-batchupdate-actions).

- **All or nothing:** if one action is wrong, none are applied. Comments are the exception, see [section 8](#8-errors-and-retries).
- **Counts as one request** for the quota, however many actions it has.
- `replies` has one entry per action, in the same order. Actions without an answer give `{}`.

| Body field | Meaning | We send |
| :--- | :--- | :--- |
| `requests` | The list of actions | One or two `findReplace` |
| `includeSpreadsheetInResponse` | Return the spreadsheet afterwards | – |
| `responseRanges`, `responseIncludeGridData`, `commentsViewMode` | What to return then | – |

**Why `findReplace` and not `values.update`?** Staff edit the sheet at the same time as the bot. The API has no "only write if nobody changed it" option. `findReplace` on a single cell comes close: it only writes if the cell still has the old text.

**In our code:** `update_event_cells()`:

1. Reads the tab and checks that the row is still the same event.
2. Stops with `GoogleSheetsSyncConflictError` if someone else changed the lead or time.
3. Replaces the old text with the new text.
4. Reads the tab again to check that it worked.

### 3.5 How many requests we send

| When | Reads | Writes |
| :--- | :--- | :--- |
| Read a week of events (weekly post, republish, reminders, `/event_status`) | 2, or 3 if the week is in two months | 0 |
| Claim, cancel or change a time | 3, or 2 if the sheet is already right | 1, or 0 |
| Look for this week's topics | 2 | 0 |
| Tick a week as announced | 2 | 1 |

- While a topic is missing, the bot looks again every 10 minutes.
- If a claim can't be written, it tries again after 1, 2, 4, 8 and then every 15 minutes.
- This is far below the limit of 60 reads and 60 writes a minute.

---

## 4. Endpoints we don't use yet

All 13 work with our current scope. The bot must be an **Editor** of the sheet for those that write.

### 4.1 Reading

| Endpoint | Request | What it does | Good for |
| :--- | :--- | :--- | :--- |
| `values.batchGet` | `GET /{id}/values:batchGet?ranges=…&ranges=…` | Reads several ranges in one request | Two month tabs at once, year reports |
| `values.batchGetByDataFilter` | `POST /{id}/values:batchGetByDataFilter` | The same, but finds the ranges by metadata, A1 or grid numbers | Reading a tagged row, wherever it is now |
| `getByDataFilter` | `POST /{id}:getByDataFilter` | `spreadsheets.get`, but only for matching parts | Colours or notes of one tagged row |
| `developerMetadata.get` | `GET /{id}/developerMetadata/{metadataId}` | One hidden tag | Checking a saved tag |
| `developerMetadata.search` | `POST /{id}/developerMetadata:search` | All tags that match | Finding all rows the bot tagged |

### 4.2 Writing

| Endpoint | Request | What it does | Good for |
| :--- | :--- | :--- | :--- |
| `values.append` | `POST /{id}/values/{range}:append` | Adds rows after the last row of a table | Logs, reports, sign-up lists |
| `values.batchUpdate` | `POST /{id}/values:batchUpdate` | Writes several ranges at once | Updating many cells |
| `values.batchUpdateByDataFilter` | `POST /{id}/values:batchUpdateByDataFilter` | The same, with ranges found by metadata | Writing to a tagged row |
| `values.clear` | `POST /{id}/values/{range}:clear` | Empties a range. Formatting and dropdowns stay | Resetting a tab |
| `values.batchClear` | `POST /{id}/values:batchClear` | Empties several ranges | Cleaning a copied month tab |
| `values.batchClearByDataFilter` | `POST /{id}/values:batchClearByDataFilter` | The same, with ranges found by metadata | Emptying a tagged row |

**`values.append` options:**

| Option | Values |
| :--- | :--- |
| `valueInputOption` (required) | `RAW`, `USER_ENTERED` |
| `insertDataOption` | `OVERWRITE` (default) writes into the cells after the table. `INSERT_ROWS` adds new rows |
| `includeValuesInResponse`, `responseValueRenderOption`, `responseDateTimeRenderOption` | Like `values.update` |

The `range` is only where Google **looks for a table**. The rows are added below that table, starting at its first column. If a request times out, check whether the row is there before trying again, or it may be added twice.

**`values.batchUpdate` body:** `valueInputOption`, `data` (list of `{range, majorDimension, values}`), and the same three response options.

### 4.3 Spreadsheets and tabs

| Endpoint | Request | What it does | Good for |
| :--- | :--- | :--- | :--- |
| `spreadsheets.create` | `POST /` | Makes a new spreadsheet | ⚠️ Not with our sign-in: Google says a service account can't own files. Create the file by hand and share it with the bot |
| `sheets.copyTo` | `POST /{id}/sheets/{sheetId}:copyTo` | Copies a tab to **another** spreadsheet. Body: `{"destinationSpreadsheetId": ...}` | Moving old months to an archive. The bot needs access to both |

To copy a tab **within** the same spreadsheet, use the `duplicateSheet` action.

### 4.4 Data filters

The "by data filter" endpoints use one or more of these to find cells:

| Filter | Example |
| :--- | :--- |
| `a1Range` | `{"a1Range": "'March 2027'!A1:H40"}` |
| `gridRange` | `{"gridRange": {"sheetId": 0, "startRowIndex": 4, "endRowIndex": 5}}` |
| `developerMetadataLookup` | `{"developerMetadataLookup": {"metadataKey": "event_id", "metadataValue": "123"}}` |

---

## 5. All 74 `batchUpdate` actions

Sent as `{"requests": [{"<action>": {...}}, ...]}`. The fields of each one are in [section 14](#14-reference-fields-of-every-action). ↩ means it returns something in `replies`.

### 5.1 Cells and values

| Action | What it does |
| :--- | :--- |
| `findReplace` ↩ | Find and replace text in a range, a tab or everywhere. Can use regex. **✅ In use** |
| `updateCells` | Write values, notes, formatting, dropdowns or chips, different for each cell |
| `repeatCell` | Give a whole range the same value or formatting |
| `appendCells` | Add rows after the last row with data, or to a table (`tableId`) |
| `pasteData` | Paste text such as CSV, or HTML |
| `copyPaste` | Copy a range, or only its values, formatting or rules |
| `cutPaste` | Move a range |
| `autoFill` | Continue a series, like dragging the corner of a cell |
| `textToColumns` | Split one column into several |
| `trimWhitespace` ↩ | Remove extra spaces |
| `deleteDuplicates` ↩ | ⚠️ Delete rows that are double |
| `sortRange` | Sort rows |
| `randomizeRange` | Shuffle rows |
| `insertRange` | Insert empty cells and shift the others |
| `deleteRange` | ⚠️ Delete cells and shift the others |

### 5.2 Tabs and spreadsheet

| Action | What it does |
| :--- | :--- |
| `addSheet` ↩ | New tab |
| `duplicateSheet` ↩ | Copy a tab in the same spreadsheet |
| `updateSheetProperties` | Rename, move, hide or colour a tab, freeze rows, change its size |
| `deleteSheet` | ⚠️ Delete a tab with everything in it |
| `updateSpreadsheetProperties` | Title, time zone, locale, theme |

### 5.3 Rows and columns

| Action | What it does |
| :--- | :--- |
| `appendDimension` | Add empty rows or columns at the end |
| `insertDimension` | Insert empty rows or columns |
| `moveDimension` | Move rows or columns |
| `deleteDimension` | ⚠️ Delete rows or columns |
| `updateDimensionProperties` | Width, height, hide or show |
| `autoResizeDimensions` | Fit the size to the text |
| `addDimensionGroup` ↩ | Group rows or columns so they can be folded |
| `updateDimensionGroup` | Fold or unfold a group |
| `deleteDimensionGroup` ↩ | Remove a group |

### 5.4 Looks

| Action | What it does |
| :--- | :--- |
| `updateBorders` | Borders |
| `mergeCells` | Merge cells |
| `unmergeCells` | Undo a merge |
| `addConditionalFormatRule` | Colour cells by a rule |
| `updateConditionalFormatRule` ↩ | Change or reorder a rule |
| `deleteConditionalFormatRule` ↩ | Remove a rule |
| `addBanding` ↩ | Alternating row colours |
| `updateBanding` | Change those colours |
| `deleteBanding` | Remove those colours |

### 5.5 Rules, names and protection

| Action | What it does |
| :--- | :--- |
| `setDataValidation` | Dropdown, tick box or other input rule. Without a rule, it removes the old one |
| `addProtectedRange` ↩ | Lock a range or tab, or warn before editing |
| `updateProtectedRange` | Change who can edit it |
| `deleteProtectedRange` | Unlock it |
| `addNamedRange` ↩ | Give a range a name |
| `updateNamedRange` | Change it |
| `deleteNamedRange` | Remove the name |

### 5.6 Filters

| Action | What it does |
| :--- | :--- |
| `setBasicFilter` | The normal filter of a tab, seen by everyone |
| `clearBasicFilter` | Remove it |
| `addFilterView` ↩ | A saved filter that people can choose |
| `duplicateFilterView` ↩ | Copy one |
| `updateFilterView` | Change one |
| `deleteFilterView` | Delete one |
| `addSlicer` ↩ | A filter box on the sheet |
| `updateSlicerSpec` | Change it |

### 5.7 Tables

| Action | What it does |
| :--- | :--- |
| `addTable` ↩ | Turn a range into a table with column types |
| `updateTable` | Change its size, name or columns |
| `deleteTable` | ⚠️ Delete the table **and its contents** |

### 5.8 Charts and objects

| Action | What it does |
| :--- | :--- |
| `addChart` ↩ | New chart |
| `updateChartSpec` | Change a chart |
| `updateEmbeddedObjectPosition` ↩ | Move or resize a chart, image or slicer |
| `updateEmbeddedObjectBorder` | Change its border |
| `deleteEmbeddedObject` | Delete a chart, image or slicer |

### 5.9 Comments

New in the API since 30 September 2026.

| Action | What it does |
| :--- | :--- |
| `insertComment` ↩ | Comment on a cell. Can be assigned to an email address |
| `addCommentReply` ↩ | Reply, resolve or reopen |
| `updateCommentPost` | Edit the bot's own comment or reply |
| `deleteComment` | Delete the bot's own comment |
| `deleteCommentReply` | Delete the bot's own reply |

### 5.10 Hidden tags (developer metadata)

| Action | What it does |
| :--- | :--- |
| `createDeveloperMetadata` ↩ | Tag a row, column, tab or the spreadsheet |
| `updateDeveloperMetadata` ↩ | Change a tag |
| `deleteDeveloperMetadata` ↩ | Remove a tag |

### 5.11 BigQuery and other data sources

These need an extra BigQuery scope for BigQuery data. We have no use for them.

| Action | What it does |
| :--- | :--- |
| `addDataSource` ↩ | Connect a data source |
| `updateDataSource` ↩ | Change it |
| `deleteDataSource` | Disconnect it |
| `refreshDataSource` ↩ | Load new data |
| `cancelDataSourceRefresh` ↩ | Stop loading |

**The `fields` option:** every `update…` action (and `repeatCell`, `appendCells`) that has `fields` changes only what is listed there. If a listed field isn't in the body, it is **reset**. Avoid `"fields": "*"`, because it resets everything you left out.

---

## 6. Rules for ranges, values and dates

### Ranges

| Text | Means |
| :--- | :--- |
| `'March 2027'!A1:B2` | Those 4 cells |
| `'March 2027'!A:A` | All of column A |
| `'March 2027'!1:2` | The first two rows |
| `'March 2027'!A5:A` | Column A, from row 5 down |
| `'March 2027'` | The whole tab |
| `A1:B2` | The first visible tab. Avoid this |

- Put **single quotes** around tab names with spaces, like all our month tabs. Write a quote inside a name twice: `'Jon''s tab'`.
- **URL-encode** the range if it is part of the address: `quote("'March 2027'!A:Z", safe="")`.
- Without quotes, a named range with the same name wins over the tab.
- `values.get`, `batchGet` and `clear` also accept R1C1 notation, such as `R1C1:R2C2`.

**`batchUpdate` uses numbers instead (`GridRange`).** They start at **0** and the end is **not included**. A missing number means no limit on that side.

| Cell or range | GridRange |
| :--- | :--- |
| `F7` | rows 6–7, columns 5–6 |
| `A1:C10` | rows 0–10, columns 0–3 |
| Whole column F | only columns 5–6 |

`sheetId` is the tab's number (`gid` in the address bar), not its name. It stays the same if the tab is renamed. The first tab often has ID `0`, so check with `is None` and not with `if not sheet_id`.

### Reading values

| Cell shows | `FORMATTED_VALUE` | `UNFORMATTED_VALUE` | `FORMULA` |
| :--- | :--- | :--- | :--- |
| `1,234.50` | `"1,234.50"` | `1234.5` | `1234.5` |
| `04/01/27` (a date) | `"04/01/27"` | `46391` | `46391` |
| A ticked box | `"TRUE"` | `true` | `true` |
| `3`, from `=1+2` | `"3"` | `3` | `"=1+2"` |

`FORMATTED_VALUE` changes if someone changes the date format. That is why the topics client uses `UNFORMATTED_VALUE`.

### Writing values

| Option | `"=1+2"` | `"4/1/2027"` | Use it for |
| :--- | :--- | :--- | :--- |
| `RAW` | Stays text | Stays text | **Anything a Discord user typed** |
| `USER_ENTERED` | Becomes a formula | Becomes a date | Our own formulas and dates |

> Never write text from Discord with `USER_ENTERED`. Someone could type a formula, and the sheet would run it.

- A cell can be text, a number or true/false.
- `null` skips a cell. `""` empties it.

### Dates and times

- Google counts days from **30 December 1899**. The part after the decimal point is the time: `.5` is noon.
- Python: `date(1899, 12, 30) + timedelta(days=int(value))`. In our code: `SHEET_EPOCH`.
- There is **no time zone** in the number. It uses the spreadsheet's own `timeZone` setting. Discord times are UTC, so set the sheet to UTC or convert.
- `04/01/27` is 4 January or 1 April, depending on the spreadsheet's `locale`.

---

## 7. Limits and quotas

| Limit | Value |
| :--- | :--- |
| Reads | 300 a minute per Google Cloud project, **60 a minute per account** |
| Writes | 300 a minute per Google Cloud project, **60 a minute per account** |
| Per day | No limit |
| Price | Free. Going over the limit doesn't cost anything |
| One request | At most 180 seconds. Google recommends at most 2 MB |
| One spreadsheet | 20 million cells or 100 MB |
| Requests at the same time | Google suggests at most 1 a second per spreadsheet |

- **The service account counts as one account.** Everything that uses the same key shares the 60 reads and 60 writes: events, topics, and a test bot.
- A batch request counts as **one**.
- Metadata searches count as reads. `clear` and `copyTo` count as writes.
- A higher limit can be requested in the Google Cloud console, under *Quotas & System Limits*.

**Keeping it fast:**

- Always send `fields` with `spreadsheets.get`.
- Use `batchGet` or `batchUpdate` instead of several requests.
- Read `A1:H40` instead of `A:Z` if you know the size.
- Sheets with many `IMPORTRANGE` or `QUERY` formulas are slower and fail more often.

---

## 8. Errors and retries

Errors are JSON: `{"error": {"code": 403, "message": "...", "status": "PERMISSION_DENIED"}}`

| Code | Usual reason | Try again? |
| :--- | :--- | :--- |
| 400 | Wrong range, tab name or body, or a protected cell | No, fix the request |
| 401 | Token missing or expired | Once, with a new token |
| 403 | Sheet not shared with the service account, only Viewer access, or the API is switched off | No, fix the access |
| 404 | Wrong spreadsheet ID | No |
| 429 | Over the quota | Yes, wait first. The quota refills every minute |
| 500 | Problem at Google | Yes, wait first |
| 503 | Google is busy, or the sheet is too big or complex | Yes, wait first |

**How to wait:** 1, 2, 4, 8… seconds, plus a random part of a second, up to about 60 seconds. Then stop after a few tries.

**Comments are not all-or-nothing:** cells can be saved while the comments in the same request fail. Check `commentUpdateState` in the answer. It should be `ALL_SAVED`.

**In our code:** `_raise_for_google_error()` turns every error into a `RuntimeError` with the code in its text. There is no separate exception for 429 or 503 yet, and no quick retry. The services try again later (see [3.5](#35-how-many-requests-we-send)).

---

## 9. What the Sheets API can't do

| Can't do | Instead |
| :--- | :--- |
| Tell the bot that a sheet changed | Look regularly, or use the [Drive API](#10-google-drive-api-extras) |
| Write only if nobody else changed the cell | `findReplace`, like the event sync |
| Search for text and return the row | Read the values and search in Python, or tag rows with metadata |
| Undo, or show who changed a cell | Version history in Google Sheets |
| Share a sheet or change who can open it | By hand, or the Drive API |
| Export to PDF or Excel | Drive API |
| Put images over cells | `=IMAGE("https://...")` in a cell, written with `USER_ENTERED` |
| Run Apps Script | A separate Apps Script API |

---

## 10. Google Drive API extras

A different API (`https://www.googleapis.com/drive/v3`). **We don't use it.** It needs to be switched on in the Google Cloud project, and the bot needs an extra scope. It has its own quotas.

| Endpoint | What it does | Smallest useful scope |
| :--- | :--- | :--- |
| `files.get` with `fields=modifiedTime,version` | Shows if a file changed, without reading it | `drive.metadata.readonly` |
| `files.watch` | Google calls our address when a file changes | `drive.metadata.readonly` |
| `changes.watch`, `changes.list` | The same for all files the bot can open | `drive.metadata.readonly` |
| `channels.stop` | Stops those calls | `drive.metadata.readonly` |
| `files.export` | The spreadsheet as PDF, XLSX, ODS, or CSV of the first tab only. At most 10 MB | `drive.readonly` |
| `revisions.list` | List of versions | `drive.metadata.readonly` |
| `permissions.list` | Who can open the file | `drive.metadata.readonly` |
| `permissions.create`, `.update`, `.delete` | Change who can open it | `drive` or `drive.file` |
| `files.copy`, `files.create` | ⚠️ A service account can't own files. Only works in a shared drive or with a person's sign-in | `drive` or `drive.file` |

**About `files.watch`:** it needs a public HTTPS address with a valid certificate. A watch on a file lasts at most 1 day and one on `changes` at most 1 week, then it must be renewed. The call only says *that* something changed, not *what*. For two small sheets, looking regularly is simpler.

---

## 11. Feature ideas for Oryxie

These work with our current access. Nothing here is planned yet. It only shows what is possible.

| Idea | How |
| :--- | :--- |
| Make next month's event and topic tabs, with dates filled in | `duplicateSheet` → `values.batchClear` → `values.batchUpdate` |
| Colour events: green if claimed, red if still free | `addConditionalFormatRule` once, then Sheets does it by itself |
| Show in the sheet who claimed an event and when | A cell note, with `updateCells` and `note` |
| Find an event again after staff insert or move rows | Tag the row with `createDeveloperMetadata`, find it with a data filter |
| Dropdowns for aircraft, status or lead | `setDataValidation` |
| Stop people from breaking headings and dates | `addProtectedRange` |
| Ask a question at the exact cell, such as "Route is missing" | `insertComment`, and `addCommentReply` with `RESOLVE` when it's fixed |
| Monthly report tab: hosts, streaks, activity, POTW winners | `addSheet` + `values.update` + `addChart` |
| Log of shop purchases or riddle winners for staff | `values.append` |
| Move old months to an archive file | `sheets.copyTo`, check the copy, then `deleteSheet` |
| Hide past months | `updateSheetProperties` with `hidden` |
| Year overview | `values.batchGet` with 12 ranges, one request |
| Tidy up what staff typed | `trimWhitespace`, `deleteDuplicates`, `sortRange` |

### Small improvements to what we have

- **One request less for weeks in two months:** `fetch_week_tabs()` reads each tab separately. `values.batchGet` can do it at once.
- **Clear errors:** separate exceptions for 403, 404 and 429 would fit our [API rules](./api/overview.md) and give staff better messages.
- **Shared base:** the topics client is built on the events client. With a third sheet, a small shared base class would be cleaner.

---

## 12. Recipes

`batchUpdate` examples are the request body. The `sheetId` values are examples.

### Read several tabs in one request

A method for a class based on `GoogleSheetsEventsClient`. `_get_headers()` is in the topics client.

```python
async def read_ranges(self, ranges: list[str]) -> list[list]:
    """Read several A1 ranges with one request, in the same order."""
    async with self._get_session().get(
        f"{_SHEETS_API}/{self.spreadsheet_id}/values:batchGet",
        headers=await self._get_headers(),
        params=[("ranges", item) for item in ranges],
    ) as response:
        await self._raise_for_google_error(response)
        payload = await response.json()
    return [item.get("values", []) for item in payload.get("valueRanges", [])]
```

`aiohttp` encodes `params` by itself, so don't use `quote()` here.

### Add a row to a log

```python
async def add_row(self, tab_name: str, row: list) -> None:
    cell_range = quote(f"'{tab_name}'!A1", safe="")
    async with self._get_session().post(
        f"{_SHEETS_API}/{self.spreadsheet_id}/values/{cell_range}:append",
        headers=await self._get_headers(),
        params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
        json={"values": [row]},
    ) as response:
        await self._raise_for_google_error(response)
```

### Send any `batchUpdate` actions

```python
async def apply(self, requests: list[dict]) -> list[dict]:
    """Apply all actions or none. Returns one reply per action."""
    async with self._get_session().post(
        f"{_SHEETS_API}/{self.spreadsheet_id}:batchUpdate",
        headers=await self._get_headers(),
        json={"requests": requests},
    ) as response:
        await self._raise_for_google_error(response)
        return (await response.json()).get("replies", [])
```

### Copy a tab for the next month

```json
{"requests": [{"duplicateSheet": {
  "sourceSheetId": 0,
  "insertSheetIndex": 0,
  "newSheetName": "February 2027"
}}]}
```

The copy keeps formatting, dropdowns and **all values**, so clear the old events afterwards. The reply has the new tab's `sheetId`.

### Colour a cell and add a note

```json
{"requests": [{"updateCells": {
  "range": {"sheetId": 0, "startRowIndex": 6, "endRowIndex": 7, "startColumnIndex": 5, "endColumnIndex": 6},
  "rows": [{"values": [{
    "note": "Claimed in Discord",
    "userEnteredFormat": {"backgroundColorStyle": {"rgbColor": {"red": 0.8, "green": 0.94, "blue": 0.8}}}
  }]}],
  "fields": "note,userEnteredFormat.backgroundColorStyle"
}}]}
```

The value in the cell stays, because `userEnteredValue` isn't in `fields`. Colours go from 0 to 1, not 0 to 255.

### Colour rows by themselves if the lead is empty

```json
{"requests": [{"addConditionalFormatRule": {
  "index": 0,
  "rule": {
    "ranges": [{"sheetId": 0, "startRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": 7}],
    "booleanRule": {
      "condition": {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": "=AND($C2<>\"\",$F2=\"\")"}]},
      "format": {"backgroundColorStyle": {"rgbColor": {"red": 0.98, "green": 0.85, "blue": 0.85}}}
    }
  }
}}]}
```

### Dropdown list

```json
{"requests": [{"setDataValidation": {
  "range": {"sheetId": 0, "startRowIndex": 1, "startColumnIndex": 7, "endColumnIndex": 8},
  "rule": {
    "condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": "Planned"}, {"userEnteredValue": "Ready"}]},
    "strict": true,
    "showCustomUi": true
  }
}}]}
```

For tick boxes, use `{"condition": {"type": "BOOLEAN"}}` as the rule.

### Lock the heading row

```json
{"requests": [{"addProtectedRange": {"protectedRange": {
  "range": {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 1},
  "description": "Headings used by Oryxie",
  "warningOnly": true
}}}]}
```

`warningOnly` shows a warning but still lets people edit. To really lock it, set `editors` instead.

### Tag a row, and find it again later

```json
{"requests": [{"createDeveloperMetadata": {"developerMetadata": {
  "metadataKey": "event_id",
  "metadataValue": "123",
  "visibility": "DOCUMENT",
  "location": {"dimensionRange": {"sheetId": 0, "dimension": "ROWS", "startIndex": 6, "endIndex": 7}}
}}}]}
```

Then read it with `POST /{id}/values:batchGetByDataFilter`:

```json
{"dataFilters": [{"developerMetadataLookup": {"metadataKey": "event_id", "metadataValue": "123"}}],
 "valueRenderOption": "UNFORMATTED_VALUE"}
```

People don't see tags in the sheet, but they are **not secret**. Never store private data in them. Still check that the row is the right one, because a tag belongs to the row and not to its text. Test sorting on a copy before relying on this.

### Comment on a cell, and resolve it

```json
{"requests": [{"insertComment": {
  "content": "The route is missing for this event.",
  "coordinate": {"sheetId": 0, "rowIndex": 6, "columnIndex": 3}
}}]}
```

```json
{"requests": [{"addCommentReply": {
  "commentId": "COMMENT_ID",
  "post": {"commentAction": "RESOLVE"}
}}]}
```

The bot can only edit or delete comments it wrote itself.

---

## 13. Rules for new sheet features

1. **Put requests in `api/`.** Reading rules go in `services/`, Discord messages in `cogs/`. See [API rules](./api/overview.md).
2. **MySQL stays our database.** Use Sheets for plans that staff edit by hand and for reports. A sheet can be changed or deleted by accident, so it shouldn't decide what already happened.
3. **People edit the sheet too.** Read the row again right before writing, and check that it is still the same one.
4. **Find columns by heading and rows by date or tag**, never by a fixed position.
5. **Use `RAW`** for text from Discord.
6. **Reuse the session and token** of the client. Never use `requests`.
7. **If Sheets is down, the bot keeps running.** Log it, try again later, and tell staff only if it lasts.
8. **Ask before anything that deletes:** `deleteSheet`, `deleteDimension`, `deleteRange`, `deleteTable`, `deleteDuplicates` and `values.clear`.
9. **Test on a copy** of the sheet, never on the real one.

---

## 14. Reference: fields of every action

Made from Google's API description. The type of each field is in brackets, and types that start with a capital letter are in [section 15](#15-reference-every-data-type).

**Cells and values**

- **`findReplace`**: `allSheets` (boolean), `find` (string), `includeFormulas` (boolean), `matchCase` (boolean), `matchEntireCell` (boolean), `range` (GridRange), `replacement` (string), `searchByRegex` (boolean), `sheetId` (integer)
- **`updateCells`**: `fields` (string), `range` (GridRange), `rows` (list of RowData), `start` (GridCoordinate)
- **`repeatCell`**: `cell` (CellData), `fields` (string), `range` (GridRange)
- **`appendCells`**: `fields` (string), `rows` (list of RowData), `sheetId` (integer), `tableId` (string)
- **`pasteData`**: `coordinate` (GridCoordinate), `data` (string), `delimiter` (string), `html` (boolean), `type` (PASTE_NORMAL / PASTE_VALUES / PASTE_FORMAT / PASTE_NO_BORDERS / PASTE_FORMULA / PASTE_DATA_VALIDATION / PASTE_CONDITIONAL_FORMATTING)
- **`copyPaste`**: `destination` (GridRange), `pasteOrientation` (NORMAL / TRANSPOSE), `pasteType` (PASTE_NORMAL / PASTE_VALUES / PASTE_FORMAT / PASTE_NO_BORDERS / PASTE_FORMULA / PASTE_DATA_VALIDATION / PASTE_CONDITIONAL_FORMATTING), `source` (GridRange)
- **`cutPaste`**: `destination` (GridCoordinate), `pasteType` (PASTE_NORMAL / PASTE_VALUES / PASTE_FORMAT / PASTE_NO_BORDERS / PASTE_FORMULA / PASTE_DATA_VALIDATION / PASTE_CONDITIONAL_FORMATTING), `source` (GridRange)
- **`autoFill`**: `range` (GridRange), `sourceAndDestination` (SourceAndDestination), `useAlternateSeries` (boolean)
- **`textToColumns`**: `delimiter` (string), `delimiterType` (COMMA / SEMICOLON / PERIOD / SPACE / CUSTOM / AUTODETECT), `source` (GridRange)
- **`trimWhitespace`**: `range` (GridRange)
- **`deleteDuplicates`**: `comparisonColumns` (list of DimensionRange), `range` (GridRange)
- **`sortRange`**: `range` (GridRange), `sortSpecs` (list of SortSpec)
- **`randomizeRange`**: `range` (GridRange)
- **`insertRange`**: `range` (GridRange), `shiftDimension` (ROWS / COLUMNS)
- **`deleteRange`**: `range` (GridRange), `shiftDimension` (ROWS / COLUMNS)

**Tabs and spreadsheet**

- **`addSheet`**: `properties` (SheetProperties)
- **`duplicateSheet`**: `insertSheetIndex` (integer), `newSheetId` (integer), `newSheetName` (string), `sourceSheetId` (integer)
- **`updateSheetProperties`**: `fields` (string), `properties` (SheetProperties)
- **`deleteSheet`**: `sheetId` (integer)
- **`updateSpreadsheetProperties`**: `fields` (string), `properties` (SpreadsheetProperties)

**Rows and columns**

- **`appendDimension`**: `dimension` (ROWS / COLUMNS), `length` (integer), `sheetId` (integer)
- **`insertDimension`**: `inheritFromBefore` (boolean), `range` (DimensionRange)
- **`moveDimension`**: `destinationIndex` (integer), `source` (DimensionRange)
- **`deleteDimension`**: `range` (DimensionRange)
- **`updateDimensionProperties`**: `dataSourceSheetRange` (DataSourceSheetDimensionRange), `fields` (string), `properties` (DimensionProperties), `range` (DimensionRange)
- **`autoResizeDimensions`**: `dataSourceSheetDimensions` (DataSourceSheetDimensionRange), `dimensions` (DimensionRange)
- **`addDimensionGroup`**: `range` (DimensionRange)
- **`updateDimensionGroup`**: `dimensionGroup` (DimensionGroup), `fields` (string)
- **`deleteDimensionGroup`**: `range` (DimensionRange)

**Looks**

- **`updateBorders`**: `bottom` (Border), `innerHorizontal` (Border), `innerVertical` (Border), `left` (Border), `range` (GridRange), `right` (Border), `top` (Border)
- **`mergeCells`**: `mergeType` (MERGE_ALL / MERGE_COLUMNS / MERGE_ROWS), `range` (GridRange)
- **`unmergeCells`**: `range` (GridRange)
- **`addConditionalFormatRule`**: `index` (integer), `rule` (ConditionalFormatRule)
- **`updateConditionalFormatRule`**: `index` (integer), `newIndex` (integer), `rule` (ConditionalFormatRule), `sheetId` (integer)
- **`deleteConditionalFormatRule`**: `index` (integer), `sheetId` (integer)
- **`addBanding`**: `bandedRange` (BandedRange)
- **`updateBanding`**: `bandedRange` (BandedRange), `fields` (string)
- **`deleteBanding`**: `bandedRangeId` (integer)

**Rules, names and protection**

- **`setDataValidation`**: `filteredRowsIncluded` (boolean), `range` (GridRange), `rule` (DataValidationRule)
- **`addProtectedRange`**: `protectedRange` (ProtectedRange)
- **`updateProtectedRange`**: `fields` (string), `protectedRange` (ProtectedRange)
- **`deleteProtectedRange`**: `protectedRangeId` (integer)
- **`addNamedRange`**: `namedRange` (NamedRange)
- **`updateNamedRange`**: `fields` (string), `namedRange` (NamedRange)
- **`deleteNamedRange`**: `namedRangeId` (string)

**Filters**

- **`setBasicFilter`**: `filter` (BasicFilter)
- **`clearBasicFilter`**: `sheetId` (integer)
- **`addFilterView`**: `filter` (FilterView)
- **`duplicateFilterView`**: `filterId` (integer)
- **`updateFilterView`**: `fields` (string), `filter` (FilterView)
- **`deleteFilterView`**: `filterId` (integer)
- **`addSlicer`**: `slicer` (Slicer)
- **`updateSlicerSpec`**: `fields` (string), `slicerId` (integer), `spec` (SlicerSpec)

**Tables**

- **`addTable`**: `table` (Table)
- **`updateTable`**: `fields` (string), `table` (Table)
- **`deleteTable`**: `tableId` (string)

**Charts and objects**

- **`addChart`**: `chart` (EmbeddedChart)
- **`updateChartSpec`**: `chartId` (integer), `spec` (ChartSpec)
- **`updateEmbeddedObjectPosition`**: `fields` (string), `newPosition` (EmbeddedObjectPosition), `objectId` (integer)
- **`updateEmbeddedObjectBorder`**: `border` (EmbeddedObjectBorder), `fields` (string), `objectId` (integer)
- **`deleteEmbeddedObject`**: `objectId` (integer)

**Comments**

- **`insertComment`**: `assigneeEmailAddress` (string), `content` (string), `coordinate` (GridCoordinate)
- **`addCommentReply`**: `commentId` (string), `post` (Post)
- **`updateCommentPost`**: `commentId` (string), `content` (string), `postId` (string)
- **`deleteComment`**: `commentId` (string)
- **`deleteCommentReply`**: `commentId` (string), `postId` (string)

**Hidden tags (developer metadata)**

- **`createDeveloperMetadata`**: `developerMetadata` (DeveloperMetadata)
- **`updateDeveloperMetadata`**: `dataFilters` (list of DataFilter), `developerMetadata` (DeveloperMetadata), `fields` (string)
- **`deleteDeveloperMetadata`**: `dataFilter` (DataFilter)

**BigQuery and other data sources**

- **`addDataSource`**: `dataSource` (DataSource)
- **`updateDataSource`**: `dataSource` (DataSource), `fields` (string)
- **`deleteDataSource`**: `dataSourceId` (string)
- **`refreshDataSource`**: `dataSourceId` (string), `force` (boolean), `isAll` (boolean), `references` (DataSourceObjectReferences)
- **`cancelDataSourceRefresh`**: `dataSourceId` (string), `isAll` (boolean), `references` (DataSourceObjectReferences)

---

## 15. Reference: every data type

All 200 other types of the API. Click a group to open it.

<details>
<summary><b>Most useful</b> (54)</summary>

- **`BooleanCondition`**: `allowMultipleSelections` (boolean), `type` (NUMBER_GREATER / NUMBER_GREATER_THAN_EQ / NUMBER_LESS / NUMBER_LESS_THAN_EQ / NUMBER_EQ / NUMBER_NOT_EQ / NUMBER_BETWEEN / NUMBER_NOT_BETWEEN / TEXT_CONTAINS / TEXT_NOT_CONTAINS / TEXT_STARTS_WITH / TEXT_ENDS_WITH / TEXT_EQ / TEXT_IS_EMAIL / TEXT_IS_URL / DATE_EQ / DATE_BEFORE / DATE_AFTER / DATE_ON_OR_BEFORE / DATE_ON_OR_AFTER / DATE_BETWEEN / DATE_NOT_BETWEEN / DATE_IS_VALID / ONE_OF_RANGE / ONE_OF_LIST / BLANK / NOT_BLANK / CUSTOM_FORMULA / BOOLEAN / TEXT_NOT_EQ / DATE_NOT_EQ / FILTER_EXPRESSION), `values` (list of ConditionValue)
- **`BooleanRule`**: `condition` (BooleanCondition), `format` (CellFormat)
- **`Border`**: `color` (Color), `colorStyle` (ColorStyle), `style` (DOTTED / DASHED / SOLID / SOLID_MEDIUM / SOLID_THICK / NONE / DOUBLE), `width` (integer)
- **`Borders`**: `bottom` (Border), `left` (Border), `right` (Border), `top` (Border)
- **`CellData`**: `chipRuns` (list of ChipRun), `dataSourceFormula` (DataSourceFormula), `dataSourceTable` (DataSourceTable), `dataValidation` (DataValidationRule), `effectiveFormat` (CellFormat), `effectiveValue` (ExtendedValue), `formattedValue` (string), `hyperlink` (string), `note` (string), `pivotTable` (PivotTable), `textFormatRuns` (list of TextFormatRun), `userEnteredFormat` (CellFormat), `userEnteredValue` (ExtendedValue)
- **`CellFormat`**: `backgroundColor` (Color), `backgroundColorStyle` (ColorStyle), `borders` (Borders), `horizontalAlignment` (LEFT / CENTER / RIGHT), `hyperlinkDisplayType` (LINKED / PLAIN_TEXT), `numberFormat` (NumberFormat), `padding` (Padding), `textDirection` (LEFT_TO_RIGHT / RIGHT_TO_LEFT), `textFormat` (TextFormat), `textRotation` (TextRotation), `verticalAlignment` (TOP / MIDDLE / BOTTOM), `wrapStrategy` (OVERFLOW_CELL / LEGACY_WRAP / CLIP / WRAP)
- **`Chip`**: `personProperties` (PersonProperties), `richLinkProperties` (RichLinkProperties)
- **`ChipRun`**: `chip` (Chip), `startIndex` (integer)
- **`Color`**: `alpha` (number), `blue` (number), `green` (number), `red` (number)
- **`ColorStyle`**: `rgbColor` (Color), `themeColor` (TEXT / BACKGROUND / ACCENT1 / ACCENT2 / ACCENT3 / ACCENT4 / ACCENT5 / ACCENT6 / LINK)
- **`CommentAnchor`**: `anchorId` (string), `range` (GridRange)
- **`CommentThread`**: `anchorId` (string), `commentId` (string), `headPost` (Post), `plainTextQuote` (string), `replies` (list of Post), `status` (OPEN / RESOLVED)
- **`ConditionValue`**: `dropdownStyle` (DropdownStyle), `relativeDate` (PAST_YEAR / PAST_MONTH / PAST_WEEK / YESTERDAY / TODAY / TOMORROW), `userEnteredValue` (string)
- **`ConditionalFormatRule`**: `booleanRule` (BooleanRule), `gradientRule` (GradientRule), `ranges` (list of GridRange)
- **`DataFilter`**: `a1Range` (string), `developerMetadataLookup` (DeveloperMetadataLookup), `gridRange` (GridRange)
- **`DataFilterValueRange`**: `dataFilter` (DataFilter), `majorDimension` (ROWS / COLUMNS), `values` (list of list of any)
- **`DataValidationRule`**: `condition` (BooleanCondition), `customUiMode` (ARROW / CHIP), `inputMessage` (string), `showCustomUi` (boolean), `strict` (boolean)
- **`DeveloperMetadata`**: `location` (DeveloperMetadataLocation), `metadataId` (integer), `metadataKey` (string), `metadataValue` (string), `visibility` (DOCUMENT / PROJECT)
- **`DeveloperMetadataLocation`**: `dimensionRange` (DimensionRange), `locationType` (ROW / COLUMN / SHEET / SPREADSHEET), `sheetId` (integer), `spreadsheet` (boolean)
- **`DeveloperMetadataLookup`**: `locationMatchingStrategy` (EXACT_LOCATION / INTERSECTING_LOCATION), `locationType` (ROW / COLUMN / SHEET / SPREADSHEET), `metadataId` (integer), `metadataKey` (string), `metadataLocation` (DeveloperMetadataLocation), `metadataValue` (string), `visibility` (DOCUMENT / PROJECT)
- **`DimensionProperties`**: `dataSourceColumnReference` (DataSourceColumnReference), `developerMetadata` (list of DeveloperMetadata), `hiddenByFilter` (boolean), `hiddenByUser` (boolean), `pixelSize` (integer)
- **`DimensionRange`**: `dimension` (ROWS / COLUMNS), `endIndex` (integer), `sheetId` (integer), `startIndex` (integer)
- **`Editors`**: `domainUsersCanEdit` (boolean), `groups` (list of string), `users` (list of string)
- **`ErrorValue`**: `message` (string), `type` (ERROR / NULL_VALUE / DIVIDE_BY_ZERO / VALUE / REF / NAME / NUM / N_A / LOADING)
- **`ExtendedValue`**: `boolValue` (boolean), `errorValue` (ErrorValue), `formulaValue` (string), `numberValue` (number), `stringValue` (string)
- **`GradientRule`**: `maxpoint` (InterpolationPoint), `midpoint` (InterpolationPoint), `minpoint` (InterpolationPoint)
- **`GridCoordinate`**: `columnIndex` (integer), `rowIndex` (integer), `sheetId` (integer)
- **`GridData`**: `columnMetadata` (list of DimensionProperties), `rowData` (list of RowData), `rowMetadata` (list of DimensionProperties), `startColumn` (integer), `startRow` (integer)
- **`GridProperties`**: `columnCount` (integer), `columnGroupControlAfter` (boolean), `frozenColumnCount` (integer), `frozenRowCount` (integer), `hideGridlines` (boolean), `rowCount` (integer), `rowGroupControlAfter` (boolean)
- **`GridRange`**: `endColumnIndex` (integer), `endRowIndex` (integer), `sheetId` (integer), `startColumnIndex` (integer), `startRowIndex` (integer)
- **`InterpolationPoint`**: `color` (Color), `colorStyle` (ColorStyle), `type` (MIN / MAX / NUMBER / PERCENT / PERCENTILE), `value` (string)
- **`Link`**: `uri` (string)
- **`NamedRange`**: `name` (string), `namedRangeId` (string), `range` (GridRange)
- **`NumberFormat`**: `pattern` (string), `type` (TEXT / NUMBER / PERCENT / CURRENCY / DATE / TIME / DATE_TIME / SCIENTIFIC)
- **`Padding`**: `bottom` (integer), `left` (integer), `right` (integer), `top` (integer)
- **`PersonProperties`**: `displayFormat` (DEFAULT / LAST_NAME_COMMA_FIRST_NAME / EMAIL), `email` (string)
- **`Post`**: `assigneeEmail` (string), `author` (PostAuthor), `commentAction` (NO_COMMENT_ACTION_CHANGE / RESOLVE / REOPEN), `content` (string), `contentHtml` (string), `createTime` (string), `deleted` (boolean), `fromCopiedSpreadsheet` (boolean), `fromImportedSpreadsheet` (boolean), `postId` (string), `updateTime` (string)
- **`PostAuthor`**: `anonymous` (boolean), `displayName` (string), `me` (boolean), `user` (string)
- **`ProtectedRange`**: `description` (string), `editors` (Editors), `namedRangeId` (string), `protectedRangeId` (integer), `range` (GridRange), `requestingUserCanEdit` (boolean), `tableId` (string), `unprotectedRanges` (list of GridRange), `warningOnly` (boolean)
- **`RichLinkProperties`**: `mimeType` (string), `uri` (string)
- **`RowData`**: `values` (list of CellData)
- **`Sheet`**: `bandedRanges` (list of BandedRange), `basicFilter` (BasicFilter), `charts` (list of EmbeddedChart), `columnGroups` (list of DimensionGroup), `commentAnchors` (list of CommentAnchor), `conditionalFormats` (list of ConditionalFormatRule), `data` (list of GridData), `developerMetadata` (list of DeveloperMetadata), `drawings` (list of Drawing), `embeddedImages` (list of EmbeddedImage), `filterViews` (list of FilterView), `merges` (list of GridRange), `properties` (SheetProperties), `protectedRanges` (list of ProtectedRange), `rowGroups` (list of DimensionGroup), `slicers` (list of Slicer), `tables` (list of Table)
- **`SheetProperties`**: `dataSourceSheetProperties` (DataSourceSheetProperties), `gridProperties` (GridProperties), `hidden` (boolean), `index` (integer), `rightToLeft` (boolean), `sheetId` (integer), `sheetType` (GRID / OBJECT / DATA_SOURCE), `tabColor` (Color), `tabColorStyle` (ColorStyle), `title` (string)
- **`SortSpec`**: `backgroundColor` (Color), `backgroundColorStyle` (ColorStyle), `dataSourceColumnReference` (DataSourceColumnReference), `dimensionIndex` (integer), `foregroundColor` (Color), `foregroundColorStyle` (ColorStyle), `sortOrder` (ASCENDING / DESCENDING)
- **`Spreadsheet`**: `comments` (list of CommentThread), `commentsViewMode` (COMMENTS_VIEW_MODE_DEFAULT_FOR_CURRENT_ACCESS / COMMENTS_VIEW_MODE_OMITTED / COMMENTS_VIEW_MODE_INCLUDED), `dataSourceSchedules` (list of DataSourceRefreshSchedule), `dataSources` (list of DataSource), `developerMetadata` (list of DeveloperMetadata), `namedRanges` (list of NamedRange), `properties` (SpreadsheetProperties), `sheets` (list of Sheet), `spreadsheetId` (string), `spreadsheetUrl` (string)
- **`SpreadsheetProperties`**: `autoRecalc` (ON_CHANGE / MINUTE / HOUR), `defaultFormat` (CellFormat), `importFunctionsExternalUrlAccessAllowed` (boolean), `iterativeCalculationSettings` (IterativeCalculationSettings), `locale` (string), `spreadsheetTheme` (SpreadsheetTheme), `timeZone` (string), `title` (string)
- **`Table`**: `columnProperties` (list of TableColumnProperties), `name` (string), `range` (GridRange), `rowsProperties` (TableRowsProperties), `tableId` (string)
- **`TableColumnDataValidationRule`**: `condition` (BooleanCondition)
- **`TableColumnProperties`**: `columnIndex` (integer), `columnName` (string), `columnType` (DOUBLE / CURRENCY / PERCENT / DATE / TIME / DATE_TIME / TEXT / BOOLEAN / DROPDOWN / FILES_CHIP / PEOPLE_CHIP / FINANCE_CHIP / PLACE_CHIP / RATINGS_CHIP), `dataValidationRule` (TableColumnDataValidationRule)
- **`TableRowsProperties`**: `firstBandColorStyle` (ColorStyle), `footerColorStyle` (ColorStyle), `headerColorStyle` (ColorStyle), `secondBandColorStyle` (ColorStyle)
- **`TextFormat`**: `bold` (boolean), `fontFamily` (string), `fontSize` (integer), `foregroundColor` (Color), `foregroundColorStyle` (ColorStyle), `italic` (boolean), `link` (Link), `strikethrough` (boolean), `underline` (boolean)
- **`TextFormatRun`**: `format` (TextFormat), `startIndex` (integer)
- **`TextRotation`**: `angle` (integer), `vertical` (boolean)
- **`ValueRange`**: `majorDimension` (ROWS / COLUMNS), `range` (string), `values` (list of list of any)

</details>

<details>
<summary><b>Request bodies</b> (10)</summary>

- **`BatchClearValuesByDataFilterRequest`**: `dataFilters` (list of DataFilter)
- **`BatchClearValuesRequest`**: `ranges` (list of string)
- **`BatchGetValuesByDataFilterRequest`**: `dataFilters` (list of DataFilter), `dateTimeRenderOption` (SERIAL_NUMBER / FORMATTED_STRING), `majorDimension` (ROWS / COLUMNS), `valueRenderOption` (FORMATTED_VALUE / UNFORMATTED_VALUE / FORMULA)
- **`BatchUpdateSpreadsheetRequest`**: `commentsViewMode` (COMMENTS_VIEW_MODE_DEFAULT_FOR_CURRENT_ACCESS / COMMENTS_VIEW_MODE_OMITTED / COMMENTS_VIEW_MODE_INCLUDED), `includeSpreadsheetInResponse` (boolean), `requests` (list of Request), `responseIncludeGridData` (boolean), `responseRanges` (list of string)
- **`BatchUpdateValuesByDataFilterRequest`**: `data` (list of DataFilterValueRange), `includeValuesInResponse` (boolean), `responseDateTimeRenderOption` (SERIAL_NUMBER / FORMATTED_STRING), `responseValueRenderOption` (FORMATTED_VALUE / UNFORMATTED_VALUE / FORMULA), `valueInputOption` (RAW / USER_ENTERED)
- **`BatchUpdateValuesRequest`**: `data` (list of ValueRange), `includeValuesInResponse` (boolean), `responseDateTimeRenderOption` (SERIAL_NUMBER / FORMATTED_STRING), `responseValueRenderOption` (FORMATTED_VALUE / UNFORMATTED_VALUE / FORMULA), `valueInputOption` (RAW / USER_ENTERED)
- **`ClearValuesRequest`**: no fields
- **`CopySheetToAnotherSpreadsheetRequest`**: `destinationSpreadsheetId` (string)
- **`GetSpreadsheetByDataFilterRequest`**: `commentsViewMode` (COMMENTS_VIEW_MODE_DEFAULT_FOR_CURRENT_ACCESS / COMMENTS_VIEW_MODE_OMITTED / COMMENTS_VIEW_MODE_INCLUDED), `dataFilters` (list of DataFilter), `excludeTablesInBandedRanges` (boolean), `includeGridData` (boolean)
- **`SearchDeveloperMetadataRequest`**: `dataFilters` (list of DataFilter)

</details>

<details>
<summary><b>Answers</b> (41)</summary>

- **`AddBandingResponse`**: `bandedRange` (BandedRange)
- **`AddChartResponse`**: `chart` (EmbeddedChart)
- **`AddCommentReplyResponse`**: `post` (Post)
- **`AddDataSourceResponse`**: `dataExecutionStatus` (DataExecutionStatus), `dataSource` (DataSource)
- **`AddDimensionGroupResponse`**: `dimensionGroups` (list of DimensionGroup)
- **`AddFilterViewResponse`**: `filter` (FilterView)
- **`AddNamedRangeResponse`**: `namedRange` (NamedRange)
- **`AddProtectedRangeResponse`**: `protectedRange` (ProtectedRange)
- **`AddSheetResponse`**: `properties` (SheetProperties)
- **`AddSlicerResponse`**: `slicer` (Slicer)
- **`AddTableResponse`**: `table` (Table)
- **`AppendValuesResponse`**: `spreadsheetId` (string), `tableRange` (string), `updates` (UpdateValuesResponse)
- **`BatchClearValuesByDataFilterResponse`**: `clearedRanges` (list of string), `spreadsheetId` (string)
- **`BatchClearValuesResponse`**: `clearedRanges` (list of string), `spreadsheetId` (string)
- **`BatchGetValuesByDataFilterResponse`**: `spreadsheetId` (string), `valueRanges` (list of MatchedValueRange)
- **`BatchGetValuesResponse`**: `spreadsheetId` (string), `valueRanges` (list of ValueRange)
- **`BatchUpdateSpreadsheetResponse`**: `commentUpdateState` (NO_UPDATES_REQUESTED / ALL_SAVED / ALL_FAILED_UNKNOWN_REASON), `replies` (list of Response), `spreadsheetId` (string), `updatedSpreadsheet` (Spreadsheet)
- **`BatchUpdateValuesByDataFilterResponse`**: `responses` (list of UpdateValuesByDataFilterResponse), `spreadsheetId` (string), `totalUpdatedCells` (integer), `totalUpdatedColumns` (integer), `totalUpdatedRows` (integer), `totalUpdatedSheets` (integer)
- **`BatchUpdateValuesResponse`**: `responses` (list of UpdateValuesResponse), `spreadsheetId` (string), `totalUpdatedCells` (integer), `totalUpdatedColumns` (integer), `totalUpdatedRows` (integer), `totalUpdatedSheets` (integer)
- **`CancelDataSourceRefreshResponse`**: `statuses` (list of CancelDataSourceRefreshStatus)
- **`ClearValuesResponse`**: `clearedRange` (string), `spreadsheetId` (string)
- **`CreateDeveloperMetadataResponse`**: `developerMetadata` (DeveloperMetadata)
- **`DeleteConditionalFormatRuleResponse`**: `rule` (ConditionalFormatRule)
- **`DeleteDeveloperMetadataResponse`**: `deletedDeveloperMetadata` (list of DeveloperMetadata)
- **`DeleteDimensionGroupResponse`**: `dimensionGroups` (list of DimensionGroup)
- **`DeleteDuplicatesResponse`**: `duplicatesRemovedCount` (integer)
- **`DuplicateFilterViewResponse`**: `filter` (FilterView)
- **`DuplicateSheetResponse`**: `properties` (SheetProperties)
- **`FindReplaceResponse`**: `formulasChanged` (integer), `occurrencesChanged` (integer), `rowsChanged` (integer), `sheetsChanged` (integer), `valuesChanged` (integer)
- **`InsertCommentResponse`**: `commentThread` (CommentThread)
- **`MatchedDeveloperMetadata`**: `dataFilters` (list of DataFilter), `developerMetadata` (DeveloperMetadata)
- **`MatchedValueRange`**: `dataFilters` (list of DataFilter), `valueRange` (ValueRange)
- **`RefreshDataSourceResponse`**: `statuses` (list of RefreshDataSourceObjectExecutionStatus)
- **`SearchDeveloperMetadataResponse`**: `matchedDeveloperMetadata` (list of MatchedDeveloperMetadata)
- **`TrimWhitespaceResponse`**: `cellsChangedCount` (integer)
- **`UpdateConditionalFormatRuleResponse`**: `newIndex` (integer), `newRule` (ConditionalFormatRule), `oldIndex` (integer), `oldRule` (ConditionalFormatRule)
- **`UpdateDataSourceResponse`**: `dataExecutionStatus` (DataExecutionStatus), `dataSource` (DataSource)
- **`UpdateDeveloperMetadataResponse`**: `developerMetadata` (list of DeveloperMetadata)
- **`UpdateEmbeddedObjectPositionResponse`**: `position` (EmbeddedObjectPosition)
- **`UpdateValuesByDataFilterResponse`**: `dataFilter` (DataFilter), `updatedCells` (integer), `updatedColumns` (integer), `updatedData` (ValueRange), `updatedRange` (string), `updatedRows` (integer)
- **`UpdateValuesResponse`**: `spreadsheetId` (string), `updatedCells` (integer), `updatedColumns` (integer), `updatedData` (ValueRange), `updatedRange` (string), `updatedRows` (integer)

</details>

<details>
<summary><b>Data sources and BigQuery</b> (24)</summary>

- **`BigQueryDataSourceSpec`**: `projectId` (string), `querySpec` (BigQueryQuerySpec), `tableSpec` (BigQueryTableSpec)
- **`BigQueryQuerySpec`**: `rawQuery` (string)
- **`BigQueryTableSpec`**: `datasetId` (string), `tableId` (string), `tableProjectId` (string)
- **`CancelDataSourceRefreshStatus`**: `reference` (DataSourceObjectReference), `refreshCancellationStatus` (RefreshCancellationStatus)
- **`DataExecutionStatus`**: `errorCode` (TIMED_OUT / TOO_MANY_ROWS / TOO_MANY_COLUMNS / TOO_MANY_CELLS / ENGINE / PARAMETER_INVALID / UNSUPPORTED_DATA_TYPE / DUPLICATE_COLUMN_NAMES / INTERRUPTED / CONCURRENT_QUERY / OTHER / TOO_MANY_CHARS_PER_CELL / DATA_NOT_FOUND / PERMISSION_DENIED / MISSING_COLUMN_ALIAS / OBJECT_NOT_FOUND / OBJECT_IN_ERROR_STATE / OBJECT_SPEC_INVALID / DATA_EXECUTION_CANCELLED), `errorMessage` (string), `lastRefreshTime` (string), `state` (NOT_STARTED / RUNNING / CANCELLING / SUCCEEDED / FAILED)
- **`DataSource`**: `calculatedColumns` (list of DataSourceColumn), `dataSourceId` (string), `sheetId` (integer), `spec` (DataSourceSpec)
- **`DataSourceChartProperties`**: `dataExecutionStatus` (DataExecutionStatus), `dataSourceId` (string)
- **`DataSourceColumn`**: `formula` (string), `reference` (DataSourceColumnReference)
- **`DataSourceColumnReference`**: `name` (string)
- **`DataSourceFormula`**: `dataExecutionStatus` (DataExecutionStatus), `dataSourceId` (string)
- **`DataSourceObjectReference`**: `chartId` (integer), `dataSourceFormulaCell` (GridCoordinate), `dataSourcePivotTableAnchorCell` (GridCoordinate), `dataSourceTableAnchorCell` (GridCoordinate), `sheetId` (string)
- **`DataSourceObjectReferences`**: `references` (list of DataSourceObjectReference)
- **`DataSourceParameter`**: `name` (string), `namedRangeId` (string), `range` (GridRange)
- **`DataSourceRefreshDailySchedule`**: `startTime` (TimeOfDay)
- **`DataSourceRefreshMonthlySchedule`**: `daysOfMonth` (list of integer), `startTime` (TimeOfDay)
- **`DataSourceRefreshSchedule`**: `dailySchedule` (DataSourceRefreshDailySchedule), `enabled` (boolean), `monthlySchedule` (DataSourceRefreshMonthlySchedule), `nextRun` (Interval), `refreshScope` (ALL_DATA_SOURCES), `weeklySchedule` (DataSourceRefreshWeeklySchedule)
- **`DataSourceRefreshWeeklySchedule`**: `daysOfWeek` (list of MONDAY / TUESDAY / WEDNESDAY / THURSDAY / FRIDAY / SATURDAY / SUNDAY), `startTime` (TimeOfDay)
- **`DataSourceSheetDimensionRange`**: `columnReferences` (list of DataSourceColumnReference), `sheetId` (integer)
- **`DataSourceSheetProperties`**: `columns` (list of DataSourceColumn), `dataExecutionStatus` (DataExecutionStatus), `dataSourceId` (string)
- **`DataSourceSpec`**: `bigQuery` (BigQueryDataSourceSpec), `looker` (LookerDataSourceSpec), `parameters` (list of DataSourceParameter)
- **`DataSourceTable`**: `columnSelectionType` (SELECTED / SYNC_ALL), `columns` (list of DataSourceColumnReference), `dataExecutionStatus` (DataExecutionStatus), `dataSourceId` (string), `filterSpecs` (list of FilterSpec), `rowLimit` (integer), `sortSpecs` (list of SortSpec)
- **`Interval`**: `endTime` (string), `startTime` (string)
- **`LookerDataSourceSpec`**: `explore` (string), `instanceUri` (string), `model` (string)
- **`RefreshDataSourceObjectExecutionStatus`**: `dataExecutionStatus` (DataExecutionStatus), `reference` (DataSourceObjectReference)

</details>

<details>
<summary><b>Pivot tables</b> (13)</summary>

- **`DateTimeRule`**: `type` (SECOND / MINUTE / HOUR / HOUR_MINUTE / HOUR_MINUTE_AMPM / DAY_OF_WEEK / DAY_OF_YEAR / DAY_OF_MONTH / DAY_MONTH / MONTH / QUARTER / YEAR / YEAR_MONTH / YEAR_QUARTER / YEAR_MONTH_DAY)
- **`HistogramRule`**: `end` (number), `interval` (number), `start` (number)
- **`ManualRule`**: `groups` (list of ManualRuleGroup)
- **`ManualRuleGroup`**: `groupName` (ExtendedValue), `items` (list of ExtendedValue)
- **`PivotFilterCriteria`**: `condition` (BooleanCondition), `visibleByDefault` (boolean), `visibleValues` (list of string)
- **`PivotFilterSpec`**: `columnOffsetIndex` (integer), `dataSourceColumnReference` (DataSourceColumnReference), `filterCriteria` (PivotFilterCriteria)
- **`PivotGroup`**: `dataSourceColumnReference` (DataSourceColumnReference), `groupLimit` (PivotGroupLimit), `groupRule` (PivotGroupRule), `label` (string), `repeatHeadings` (boolean), `showTotals` (boolean), `sortOrder` (ASCENDING / DESCENDING), `sourceColumnOffset` (integer), `valueBucket` (PivotGroupSortValueBucket), `valueMetadata` (list of PivotGroupValueMetadata)
- **`PivotGroupLimit`**: `applyOrder` (integer), `countLimit` (integer)
- **`PivotGroupRule`**: `dateTimeRule` (DateTimeRule), `histogramRule` (HistogramRule), `manualRule` (ManualRule)
- **`PivotGroupSortValueBucket`**: `buckets` (list of ExtendedValue), `valuesIndex` (integer)
- **`PivotGroupValueMetadata`**: `collapsed` (boolean), `value` (ExtendedValue)
- **`PivotTable`**: `columns` (list of PivotGroup), `criteria` (map), `dataExecutionStatus` (DataExecutionStatus), `dataSourceId` (string), `filterSpecs` (list of PivotFilterSpec), `rows` (list of PivotGroup), `source` (GridRange), `valueLayout` (HORIZONTAL / VERTICAL), `values` (list of PivotValue)
- **`PivotValue`**: `calculatedDisplayType` (PERCENT_OF_ROW_TOTAL / PERCENT_OF_COLUMN_TOTAL / PERCENT_OF_GRAND_TOTAL), `dataSourceColumnReference` (DataSourceColumnReference), `formula` (string), `name` (string), `sourceColumnOffset` (integer), `summarizeFunction` (SUM / COUNTA / COUNT / COUNTUNIQUE / AVERAGE / MAX / MIN / MEDIAN / PRODUCT / STDEV / STDEVP / VAR / VARP / CUSTOM / NONE)

</details>

<details>
<summary><b>Charts</b> (41)</summary>

- **`BaselineValueFormat`**: `comparisonType` (COMPARISON_TYPE_UNDEFINED / ABSOLUTE_DIFFERENCE / PERCENTAGE_DIFFERENCE), `description` (string), `negativeColor` (Color), `negativeColorStyle` (ColorStyle), `position` (TextPosition), `positiveColor` (Color), `positiveColorStyle` (ColorStyle), `textFormat` (TextFormat)
- **`BasicChartAxis`**: `format` (TextFormat), `position` (BOTTOM_AXIS / LEFT_AXIS / RIGHT_AXIS), `title` (string), `titleTextPosition` (TextPosition), `viewWindowOptions` (ChartAxisViewWindowOptions)
- **`BasicChartDomain`**: `domain` (ChartData), `reversed` (boolean)
- **`BasicChartSeries`**: `color` (Color), `colorStyle` (ColorStyle), `dataLabel` (DataLabel), `lineStyle` (LineStyle), `pointStyle` (PointStyle), `series` (ChartData), `styleOverrides` (list of BasicSeriesDataPointStyleOverride), `targetAxis` (BOTTOM_AXIS / LEFT_AXIS / RIGHT_AXIS), `type` (BAR / LINE / AREA / COLUMN / SCATTER / COMBO / STEPPED_AREA)
- **`BasicChartSpec`**: `axis` (list of BasicChartAxis), `chartType` (BAR / LINE / AREA / COLUMN / SCATTER / COMBO / STEPPED_AREA), `compareMode` (DATUM / CATEGORY), `domains` (list of BasicChartDomain), `headerCount` (integer), `interpolateNulls` (boolean), `legendPosition` (BOTTOM_LEGEND / LEFT_LEGEND / RIGHT_LEGEND / TOP_LEGEND / NO_LEGEND), `lineSmoothing` (boolean), `series` (list of BasicChartSeries), `stackedType` (NOT_STACKED / STACKED / PERCENT_STACKED), `threeDimensional` (boolean), `totalDataLabel` (DataLabel)
- **`BasicSeriesDataPointStyleOverride`**: `color` (Color), `colorStyle` (ColorStyle), `index` (integer), `pointStyle` (PointStyle)
- **`BubbleChartSpec`**: `bubbleBorderColor` (Color), `bubbleBorderColorStyle` (ColorStyle), `bubbleLabels` (ChartData), `bubbleMaxRadiusSize` (integer), `bubbleMinRadiusSize` (integer), `bubbleOpacity` (number), `bubbleSizes` (ChartData), `bubbleTextStyle` (TextFormat), `domain` (ChartData), `groupIds` (ChartData), `legendPosition` (BOTTOM_LEGEND / LEFT_LEGEND / RIGHT_LEGEND / TOP_LEGEND / NO_LEGEND / INSIDE_LEGEND), `series` (ChartData)
- **`CandlestickChartSpec`**: `data` (list of CandlestickData), `domain` (CandlestickDomain)
- **`CandlestickData`**: `closeSeries` (CandlestickSeries), `highSeries` (CandlestickSeries), `lowSeries` (CandlestickSeries), `openSeries` (CandlestickSeries)
- **`CandlestickDomain`**: `data` (ChartData), `reversed` (boolean)
- **`CandlestickSeries`**: `data` (ChartData)
- **`ChartAxisViewWindowOptions`**: `viewWindowMax` (number), `viewWindowMin` (number), `viewWindowMode` (DEFAULT_VIEW_WINDOW_MODE / VIEW_WINDOW_MODE_UNSUPPORTED / EXPLICIT / PRETTY)
- **`ChartCustomNumberFormatOptions`**: `prefix` (string), `suffix` (string)
- **`ChartData`**: `aggregateType` (AVERAGE / COUNT / MAX / MEDIAN / MIN / SUM), `columnReference` (DataSourceColumnReference), `groupRule` (ChartGroupRule), `sourceRange` (ChartSourceRange)
- **`ChartDateTimeRule`**: `type` (SECOND / MINUTE / HOUR / HOUR_MINUTE / HOUR_MINUTE_AMPM / DAY_OF_WEEK / DAY_OF_YEAR / DAY_OF_MONTH / DAY_MONTH / MONTH / QUARTER / YEAR / YEAR_MONTH / YEAR_QUARTER / YEAR_MONTH_DAY)
- **`ChartGroupRule`**: `dateTimeRule` (ChartDateTimeRule), `histogramRule` (ChartHistogramRule)
- **`ChartHistogramRule`**: `intervalSize` (number), `maxValue` (number), `minValue` (number)
- **`ChartSourceRange`**: `sources` (list of GridRange)
- **`ChartSpec`**: `altText` (string), `backgroundColor` (Color), `backgroundColorStyle` (ColorStyle), `basicChart` (BasicChartSpec), `bubbleChart` (BubbleChartSpec), `candlestickChart` (CandlestickChartSpec), `dataSourceChartProperties` (DataSourceChartProperties), `filterSpecs` (list of FilterSpec), `fontName` (string), `hiddenDimensionStrategy` (SKIP_HIDDEN_ROWS_AND_COLUMNS / SKIP_HIDDEN_ROWS / SKIP_HIDDEN_COLUMNS / SHOW_ALL), `histogramChart` (HistogramChartSpec), `maximized` (boolean), `orgChart` (OrgChartSpec), `pieChart` (PieChartSpec), `scorecardChart` (ScorecardChartSpec), `sortSpecs` (list of SortSpec), `subtitle` (string), `subtitleTextFormat` (TextFormat), `subtitleTextPosition` (TextPosition), `title` (string), `titleTextFormat` (TextFormat), `titleTextPosition` (TextPosition), `treemapChart` (TreemapChartSpec), `waterfallChart` (WaterfallChartSpec)
- **`DataLabel`**: `customLabelData` (ChartData), `placement` (CENTER / LEFT / RIGHT / ABOVE / BELOW / INSIDE_END / INSIDE_BASE / OUTSIDE_END), `textFormat` (TextFormat), `type` (NONE / DATA / CUSTOM)
- **`EmbeddedChart`**: `border` (EmbeddedObjectBorder), `chartId` (integer), `position` (EmbeddedObjectPosition), `spec` (ChartSpec)
- **`EmbeddedImage`**: `embeddedImageId` (integer), `position` (EmbeddedObjectPosition)
- **`EmbeddedObjectBorder`**: `color` (Color), `colorStyle` (ColorStyle)
- **`EmbeddedObjectPosition`**: `newSheet` (boolean), `overlayPosition` (OverlayPosition), `sheetId` (integer)
- **`HistogramChartSpec`**: `bucketSize` (number), `legendPosition` (BOTTOM_LEGEND / LEFT_LEGEND / RIGHT_LEGEND / TOP_LEGEND / NO_LEGEND / INSIDE_LEGEND), `outlierPercentile` (number), `series` (list of HistogramSeries), `showItemDividers` (boolean)
- **`HistogramSeries`**: `barColor` (Color), `barColorStyle` (ColorStyle), `data` (ChartData)
- **`KeyValueFormat`**: `position` (TextPosition), `textFormat` (TextFormat)
- **`LineStyle`**: `type` (INVISIBLE / CUSTOM / SOLID / DOTTED / MEDIUM_DASHED / MEDIUM_DASHED_DOTTED / LONG_DASHED / LONG_DASHED_DOTTED), `width` (integer)
- **`OrgChartSpec`**: `labels` (ChartData), `nodeColor` (Color), `nodeColorStyle` (ColorStyle), `nodeSize` (SMALL / MEDIUM / LARGE), `parentLabels` (ChartData), `selectedNodeColor` (Color), `selectedNodeColorStyle` (ColorStyle), `tooltips` (ChartData)
- **`OverlayPosition`**: `anchorCell` (GridCoordinate), `heightPixels` (integer), `offsetXPixels` (integer), `offsetYPixels` (integer), `widthPixels` (integer)
- **`PieChartSpec`**: `domain` (ChartData), `legendPosition` (BOTTOM_LEGEND / LEFT_LEGEND / RIGHT_LEGEND / TOP_LEGEND / NO_LEGEND / LABELED_LEGEND), `pieHole` (number), `series` (ChartData), `threeDimensional` (boolean)
- **`PointStyle`**: `shape` (CIRCLE / DIAMOND / HEXAGON / PENTAGON / SQUARE / STAR / TRIANGLE / X_MARK), `size` (number)
- **`ScorecardChartSpec`**: `aggregateType` (AVERAGE / COUNT / MAX / MEDIAN / MIN / SUM), `baselineValueData` (ChartData), `baselineValueFormat` (BaselineValueFormat), `customFormatOptions` (ChartCustomNumberFormatOptions), `keyValueData` (ChartData), `keyValueFormat` (KeyValueFormat), `numberFormatSource` (CHART_NUMBER_FORMAT_SOURCE_UNDEFINED / FROM_DATA / CUSTOM), `scaleFactor` (number)
- **`TextPosition`**: `horizontalAlignment` (LEFT / CENTER / RIGHT)
- **`TreemapChartColorScale`**: `maxValueColor` (Color), `maxValueColorStyle` (ColorStyle), `midValueColor` (Color), `midValueColorStyle` (ColorStyle), `minValueColor` (Color), `minValueColorStyle` (ColorStyle), `noDataColor` (Color), `noDataColorStyle` (ColorStyle)
- **`TreemapChartSpec`**: `colorData` (ChartData), `colorScale` (TreemapChartColorScale), `headerColor` (Color), `headerColorStyle` (ColorStyle), `hideTooltips` (boolean), `hintedLevels` (integer), `labels` (ChartData), `levels` (integer), `maxValue` (number), `minValue` (number), `parentLabels` (ChartData), `sizeData` (ChartData), `textFormat` (TextFormat)
- **`WaterfallChartColumnStyle`**: `color` (Color), `colorStyle` (ColorStyle), `label` (string)
- **`WaterfallChartCustomSubtotal`**: `dataIsSubtotal` (boolean), `label` (string), `subtotalIndex` (integer)
- **`WaterfallChartDomain`**: `data` (ChartData), `reversed` (boolean)
- **`WaterfallChartSeries`**: `customSubtotals` (list of WaterfallChartCustomSubtotal), `data` (ChartData), `dataLabel` (DataLabel), `hideTrailingSubtotal` (boolean), `negativeColumnsStyle` (WaterfallChartColumnStyle), `positiveColumnsStyle` (WaterfallChartColumnStyle), `subtotalColumnsStyle` (WaterfallChartColumnStyle)
- **`WaterfallChartSpec`**: `connectorLineStyle` (LineStyle), `domain` (WaterfallChartDomain), `firstValueIsTotal` (boolean), `hideConnectorLines` (boolean), `series` (list of WaterfallChartSeries), `stackedType` (STACKED / SEQUENTIAL), `totalDataLabel` (DataLabel)

</details>

<details>
<summary><b>Everything else</b> (17)</summary>

- **`BandedRange`**: `bandedRangeId` (integer), `bandedRangeReference` (string), `columnProperties` (BandingProperties), `range` (GridRange), `rowProperties` (BandingProperties)
- **`BandingProperties`**: `firstBandColor` (Color), `firstBandColorStyle` (ColorStyle), `footerColor` (Color), `footerColorStyle` (ColorStyle), `headerColor` (Color), `headerColorStyle` (ColorStyle), `secondBandColor` (Color), `secondBandColorStyle` (ColorStyle)
- **`BasicFilter`**: `criteria` (map), `filterSpecs` (list of FilterSpec), `range` (GridRange), `sortSpecs` (list of SortSpec), `tableId` (string)
- **`DimensionGroup`**: `collapsed` (boolean), `depth` (integer), `range` (DimensionRange)
- **`Drawing`**: `drawingId` (integer), `position` (EmbeddedObjectPosition)
- **`DropdownStyle`**: `backgroundColorStyle` (ColorStyle), `foregroundColorStyle` (ColorStyle)
- **`FilterCriteria`**: `condition` (BooleanCondition), `hiddenValues` (list of string), `visibleBackgroundColor` (Color), `visibleBackgroundColorStyle` (ColorStyle), `visibleForegroundColor` (Color), `visibleForegroundColorStyle` (ColorStyle)
- **`FilterSpec`**: `columnIndex` (integer), `dataSourceColumnReference` (DataSourceColumnReference), `filterCriteria` (FilterCriteria)
- **`FilterView`**: `criteria` (map), `filterSpecs` (list of FilterSpec), `filterViewId` (integer), `namedRangeId` (string), `range` (GridRange), `sortSpecs` (list of SortSpec), `tableId` (string), `title` (string)
- **`IterativeCalculationSettings`**: `convergenceThreshold` (number), `maxIterations` (integer)
- **`RefreshCancellationStatus`**: `errorCode` (EXECUTION_NOT_FOUND / CANCEL_PERMISSION_DENIED / QUERY_EXECUTION_COMPLETED / CONCURRENT_CANCELLATION / CANCEL_OTHER_ERROR), `state` (CANCEL_SUCCEEDED / CANCEL_FAILED)
- **`Slicer`**: `position` (EmbeddedObjectPosition), `slicerId` (integer), `spec` (SlicerSpec)
- **`SlicerSpec`**: `applyToPivotTables` (boolean), `backgroundColor` (Color), `backgroundColorStyle` (ColorStyle), `columnIndex` (integer), `dataRange` (GridRange), `filterCriteria` (FilterCriteria), `horizontalAlignment` (LEFT / CENTER / RIGHT), `textFormat` (TextFormat), `title` (string)
- **`SourceAndDestination`**: `dimension` (ROWS / COLUMNS), `fillLength` (integer), `source` (GridRange)
- **`SpreadsheetTheme`**: `primaryFontFamily` (string), `themeColors` (list of ThemeColorPair)
- **`ThemeColorPair`**: `color` (ColorStyle), `colorType` (TEXT / BACKGROUND / ACCENT1 / ACCENT2 / ACCENT3 / ACCENT4 / ACCENT5 / ACCENT6 / LINK)
- **`TimeOfDay`**: `hours` (integer), `minutes` (integer), `nanos` (integer), `seconds` (integer)

</details>

---

## 16. Sources

- [Google's API description (JSON)](https://sheets.googleapis.com/$discovery/rest?version=v4), the exact list of endpoints, actions and fields
- [Endpoint reference](https://developers.google.com/workspace/sheets/api/reference/rest) and [release notes](https://developers.google.com/workspace/sheets/release-notes)
- [Limits](https://developers.google.com/workspace/sheets/api/limits), [errors](https://developers.google.com/workspace/sheets/api/troubleshoot-api-errors) and [scopes](https://developers.google.com/workspace/sheets/api/scopes)
- Guides: [values](https://developers.google.com/workspace/sheets/api/guides/values), [dates and formats](https://developers.google.com/workspace/sheets/api/guides/formats), [metadata](https://developers.google.com/workspace/sheets/api/guides/metadata), [tables](https://developers.google.com/workspace/sheets/api/guides/tables), [smart chips](https://developers.google.com/workspace/sheets/api/guides/chips), [comments](https://developers.google.com/workspace/sheets/api/guides/comments)
- Drive: [change notifications](https://developers.google.com/workspace/drive/api/guides/push), [service account storage](https://developers.google.com/workspace/drive/api/guides/handle-errors), [file size limits](https://support.google.com/drive/answer/37603)
