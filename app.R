library(shiny)
library(bslib)
library(tidyverse)
library(RSQLite)
library(DT)
library(shinyjs)
library(uuid) 

# --- CONFIGURATION ---
# NOTEINATOR_DB_PATH overrides the DB location (for headless runs where the repo
# checkout is not next to the live DB). Falls back to ./lab_notebook.db, then the
# canonical data dir under $HOME. Fails loudly if the DB is nowhere to be found.
if (nzchar(Sys.getenv("NOTES_DIR"))) {
  DB_PATH <- file.path(Sys.getenv("NOTES_DIR"), "lab_notebook.db")
} else if (file.exists("lab_notebook.db")) {
  DB_PATH <- "lab_notebook.db"
} else {
  DB_PATH <- file.path(Sys.getenv("HOME"), "noteinator-data", "lab_notebook.db")
}
if (!file.exists(DB_PATH)) stop("lab_notebook.db not found at ", DB_PATH, " - set NOTES_DIR to the noteinator data dir")

# Processed audio lives in <data dir>/processed_audio. Shiny serves it directly at
# the /audio/ path, so the <audio> tags below can use a RELATIVE url and keep working
# whatever host the browser came in on (localhost, Tailscale IP, or an ssh tunnel).
AUDIO_DIR <- file.path(dirname(DB_PATH), "processed_audio")
if (dir.exists(AUDIO_DIR)) addResourcePath("audio", AUDIO_DIR)

# --- REDO: hand the work to lit_worker.py ---
# The Redo button tags a recording's rows, then starts the worker the same way scribe
# does: through a login shell, detached, logging next to the database. The worker
# reads what it needs from ~/noteinator.env, so this app needs no secrets.
LIT_WORKER <- normalizePath("lit_worker.py", mustWork = FALSE)
start_lit_worker <- function(db = DB_PATH) {
  if (!file.exists(LIT_WORKER)) return(FALSE)
  db_path  <- normalizePath(db)
  log_path <- file.path(dirname(db_path), "lit_worker.log")
  cmd <- paste("python3", shQuote(LIT_WORKER), "--db", shQuote(db_path), "--limit 3",
               ">>", shQuote(log_path), "2>&1")
  system2("/bin/bash", c("-lc", shQuote(cmd)), wait = FALSE, stdout = FALSE, stderr = FALSE)
  TRUE
}

# --- DEMO MODE ---
# The demo is a second database of invented entries, built by demo.py, that this same
# notebook can show instead of yours. It's per browser tab: ?demo=1 in the address
# means this tab reads the demo notebook, so you can have your own open in another tab
# and switch back by closing it. Nothing about the real notebook changes.
DEMO_SCRIPT <- normalizePath("demo.py", mustWork = FALSE)
DEMO_DIR <- Sys.getenv("NOTEINATOR_DEMO_DIR", file.path(dirname(DEMO_SCRIPT), "demo-data"))
DEMO_DB <- file.path(DEMO_DIR, "lab_notebook.db")

# Which notebook this tab is looking at. Kept small and pure so it can be checked
# directly: tests/check_session_db.R runs it over the cases that matter.
session_db <- function(url_search, demo_db = DEMO_DB, real_db = DB_PATH) {
  wants_demo <- grepl("(^|[?&])demo=1($|&)", url_search %||% "")
  if (wants_demo && file.exists(demo_db)) demo_db else real_db
}
`%||%` <- function(a, b) if (is.null(a)) b else a

# Build the demo notebook if it isn't there yet. Pure Python and quick, so it's worth
# waiting for; returns "" or the reason it couldn't.
build_demo <- function() {
  if (file.exists(DEMO_DB)) return("")
  if (!file.exists(DEMO_SCRIPT)) return("demo.py isn't next to app.R.")
  out <- suppressWarnings(system2("/bin/bash",
    c("-lc", shQuote(paste("python3", shQuote(DEMO_SCRIPT), "--build", "--dir", shQuote(DEMO_DIR)))),
    stdout = TRUE, stderr = TRUE))
  if (!is.null(attr(out, "status")) || !file.exists(DEMO_DB))
    return(paste("Couldn't build the demo notebook:", paste(utils::tail(out, 2), collapse = " ")))
  ""
}

# Returns "" when the recording was started, or a sentence saying why it wasn't.
# demo.py --check answers that in an instant; the recording itself takes several
# seconds, so it runs detached and the card shows its progress.
start_demo_recording <- function(db) {
  if (!file.exists(DEMO_SCRIPT)) return("demo.py isn't next to app.R.")
  folder <- dirname(normalizePath(db))
  log_path <- file.path(folder, "demo.log")
  check <- suppressWarnings(system2("/bin/bash",
    c("-lc", shQuote(paste("python3", shQuote(DEMO_SCRIPT), "--check", "--dir", shQuote(folder)))),
    stdout = TRUE, stderr = TRUE))
  if (!identical(attr(check, "status"), NULL))
    return(paste(utils::tail(check, 2), collapse = " "))
  cmd <- paste("python3", shQuote(DEMO_SCRIPT), "--simulate", "--dir", shQuote(folder),
               ">>", shQuote(log_path), "2>&1")
  system2("/bin/bash", c("-lc", shQuote(cmd)), wait = FALSE, stdout = FALSE, stderr = FALSE)
  ""
}

# --- MARKDOWN FROM MODELS AND AGENTS ---
# Literature briefings come from an agent that reads web pages, and answers from a
# local model. Both arrive as markdown, and Shiny's renderer passes raw HTML straight
# through: a briefing carrying <img src=x onerror="..."> would run script inside this
# page, where every entry is in view. Images would also load from whatever site they
# name. So, before anything reaches the page:
#   1. every "<" in the source becomes text, which leaves no raw HTML at all;
#   2. markdown images become ordinary links, so nothing loads by itself;
#   3. links keep only http, https and mailto addresses -- anything else goes nowhere;
#   4. links open in a new tab and send no referrer.
# The agent ends a briefing with a line naming the terms it actually searched
# (see RULES in lit_worker.py). Split that off so the card can show it as
# provenance rather than leave it sitting in the prose. perl = TRUE for \\s and
# the lazy quantifiers; a briefing written before this existed has no such line
# and comes back unchanged.
LIT_SEARCHED_PAT <- "^\\s*[*_]{0,2}Searched:?[*_]{0,2}\\s*:?\\s*"
split_searched <- function(md) {
  if (is.null(md) || is.na(md) || !nzchar(md)) return(list(body = md, searched = NULL))
  lines <- strsplit(md, "\n", fixed = TRUE)[[1]]
  hits <- which(grepl(LIT_SEARCHED_PAT, lines, perl = TRUE, ignore.case = TRUE))
  if (!length(hits)) return(list(body = md, searched = NULL))
  i <- hits[length(hits)]            # the last one: the agent's closing line
  terms <- trimws(sub(LIT_SEARCHED_PAT, "", lines[i], perl = TRUE, ignore.case = TRUE))
  terms <- trimws(sub("[*_]+$", "", terms, perl = TRUE))
  list(body = paste(lines[-i], collapse = "\n"),
       searched = if (nzchar(terms)) terms else NULL)
}

# The categories the extraction pass can produce (extract.py CATEGORIES, plus the
# General it falls back to). A typed note is filed by hand, so it picks from the
# same list rather than a free-text box: the pills, the filter and the colours all
# work off these names.
NOTE_CATEGORIES <- c("Observation", "Data", "Idea", "Protocol", "ToDo",
                     "Maintenance", "Discussion", "General")

# Picked in the Write dialog to hand the decision to the model, the way a
# recording's category and literature query are decided by the extraction pass.
NOTE_AUTO <- "Decide for me"
CLASSIFY_SCRIPT <- normalizePath("classify_note.py", mustWork = FALSE)

# Read a typed note the way a recording is read: the same model decides its
# category and whether it is worth looking up, while the text stays as typed.
# Runs in the background and starts the literature worker itself when it is done,
# so saving a note never waits for a model to load.
classify_typed_note <- function(db, id, fill) {
  if (!file.exists(CLASSIFY_SCRIPT) || !length(fill)) return(FALSE)
  cmd <- paste("python3", shQuote(CLASSIFY_SCRIPT), "--db", shQuote(normalizePath(db)),
               "--id", as.integer(id), "--fill", shQuote(paste(fill, collapse = ",")),
               ">>", shQuote(file.path(dirname(normalizePath(db)), "lit_worker.log")), "2>&1")
  system2("/bin/bash", c("-lc", shQuote(cmd)), wait = FALSE, stdout = FALSE, stderr = FALSE)
  TRUE
}

# Save a note someone typed in the notebook. It becomes an ordinary entry: the
# text is both the entry and its transcript, so editing, Redo and Versions behave
# as they do for a recording. There is no audio, so no Play button.
#
# Returns the new entry's id, or NULL when there was nothing to save. The caller
# starts the literature worker, which embeds the entry (for Ask and Related) and,
# when a query was given, searches it.
insert_typed_note <- function(con, text, category, lit_query = NULL) {
  text <- trimws(if (is.null(text)) "" else as.character(text)[1])
  if (!nzchar(text)) return(NULL)
  if (!isTRUE(category %in% NOTE_CATEGORIES)) category <- "General"
  query <- trimws(if (is.null(lit_query)) "" else as.character(lit_query)[1])
  wants_lit <- nzchar(query)
  dbExecute(con,
    "INSERT INTO lab_notes (timestamp, category, content, raw_transcript, recorded_at,
                            audio_file, needs_lit_search, lit_query)
     VALUES (?, ?, ?, ?, ?, NULL, ?, ?)",
    params = list(format(Sys.time(), "%Y-%m-%d %H:%M:%S"), category, text, text,
                  format(Sys.time(), "%Y-%m-%dT%H:%M:%S%z"),
                  if (wants_lit) 1L else 0L,
                  if (wants_lit) query else NA_character_))
  dbGetQuery(con, "SELECT last_insert_rowid() AS id")$id[1]
}

safe_markdown <- function(md) {
  if (is.null(md) || length(md) == 0 || is.na(md[1])) return(HTML(""))
  md <- gsub("<", "&lt;", as.character(md[1]), fixed = TRUE)
  html <- as.character(shiny::markdown(md))
  html <- gsub('<img src="([^"]*)" alt="([^"]*)"[^>]*>', '<a href="\\1">\\2</a>', html, perl = TRUE)
  html <- gsub('href="(?!https?://|mailto:)[^"]*"', 'href="#"', html, perl = TRUE, ignore.case = TRUE)
  html <- gsub("<a href=", "<a target='_blank' rel='noopener noreferrer' href=", html, fixed = TRUE)
  HTML(html)
}

# --- MEMORY: ask a question, or find related entries ---
# notebook_query.py does the work (embeddings and the local model) and writes one
# JSON file, so this app holds no secrets and never blocks on a model. "related" is
# arithmetic over stored vectors and returns in about a second, so it's waited for;
# "ask" calls the LLM and can take a minute, so it's started and polled.
NOTEBOOK_QUERY <- normalizePath("notebook_query.py", mustWork = FALSE)

query_cmd <- function(args, out, db = DB_PATH) {
  paste("python3", shQuote(NOTEBOOK_QUERY), "--db", shQuote(normalizePath(db)),
        paste(args, collapse = " "), "--out", shQuote(out))
}

read_query_result <- function(path) {
  tryCatch(jsonlite::fromJSON(path, simplifyDataFrame = FALSE),
           error = function(e) NULL)
}

# Start one in the background; returns the file to watch for, or NULL.
start_query <- function(args, db = DB_PATH) {
  if (!file.exists(NOTEBOOK_QUERY)) return(NULL)
  out <- tempfile("noteinator-query-", fileext = ".json")
  system2("/bin/bash", c("-lc", shQuote(query_cmd(args, out, db))),
          wait = FALSE, stdout = FALSE, stderr = FALSE)
  out
}

# Run one and wait. For "related" only -- never for anything that calls the LLM.
run_query <- function(args, timeout = 45, db = DB_PATH) {
  if (!file.exists(NOTEBOOK_QUERY))
    return(list(ok = FALSE, error = "notebook_query.py isn't next to app.R"))
  out <- tempfile("noteinator-query-", fileext = ".json")
  on.exit(unlink(out), add = TRUE)
  system2("/bin/bash", c("-lc", shQuote(query_cmd(args, out, db))),
          wait = TRUE, stdout = FALSE, stderr = FALSE, timeout = timeout)
  if (!file.exists(out)) return(list(ok = FALSE, error = "the search didn't finish"))
  res <- read_query_result(out)
  if (is.null(res)) list(ok = FALSE, error = "couldn't read the result") else res
}

# --- WHEN TO REDRAW THE FEED ---
# The feed used to redraw whenever the database file changed at all. Plenty of writes
# change nothing on screen -- the worker storing embeddings after every note, for one --
# and each redraw rebuilt every row and threw away your scroll position and search.
# This asks the database for a fingerprint of exactly what the feed displays, and the
# feed redraws only when that changes. Every edit the notebook itself makes moves one
# of these numbers: a transcript edit adds a history row, a delete changes the count,
# Redo sets and clears its flag, tags are compared whole.
# A note's literature search is under way while the worker has it marked 'searching'
# (it marks every note of a pass when the pass starts). That stops counting after 30
# minutes, so a worker that died never leaves a spinner behind.
LIT_SEARCHING_SQL <- "
  EXISTS (SELECT 1 FROM note_literature s WHERE s.parent_id = l.id AND s.status = 'searching'
          AND s.ran_at > datetime('now', '-30 minutes'))"

FEED_SIGNATURE_SQL <- paste0("
  SELECT (SELECT COUNT(*) || '/' || COALESCE(MAX(id), 0) || '/' ||
                 COALESCE(SUM(LENGTH(content) + LENGTH(COALESCE(raw_transcript, ''))), 0) || '/' ||
                 COALESCE(SUM(redo_request IS NOT NULL
                              AND redo_requested_at > datetime('now', '-30 minutes')), 0) || '/' ||
                 COALESCE(GROUP_CONCAT(COALESCE(manual_note, ''), '~'), '')
          FROM lab_notes WHERE deleted_at IS NULL)
      || '|' || (SELECT COUNT(*) FROM note_literature WHERE status = 'ok')
      -- One row per category, so the feed notices an entry moving between them:
      -- a typed note being filed by the model, or a Redo changing its mind. Short,
      -- since there are only a handful of categories.
      || '|' || (SELECT COALESCE(GROUP_CONCAT(c || n, '~'), '') FROM
                   (SELECT category AS c, COUNT(*) AS n FROM lab_notes
                    WHERE deleted_at IS NULL GROUP BY category ORDER BY category))
      || '|' || (SELECT COUNT(*) FROM lab_notes l WHERE l.deleted_at IS NULL AND ", LIT_SEARCHING_SQL, ")
      || '|' || (SELECT COUNT(*) FROM entry_attachments)
      || '|' || (SELECT COUNT(*) FROM entry_history)
      || '|' || (SELECT COUNT(*) FROM extraction_history)")

feed_signature <- function(db = DB_PATH) {
  if (!file.exists(db)) return(NULL)
  tryCatch({
    con <- dbConnect(SQLite(), db)
    on.exit(dbDisconnect(con))
    dbGetQuery(con, FEED_SIGNATURE_SQL)[[1]]
  }, error = function(e) {
    fi <- file.info(db)               # fall back to the old behaviour rather than freeze
    paste(fi$mtime, fi$size)
  })
}

# --- ASSET MANAGEMENT ---
UPLOAD_DIR <- "www/uploads"
if (!dir.exists(UPLOAD_DIR)) dir.create(UPLOAD_DIR, recursive = TRUE)

# Shiny only serves www/ by itself when an app is loaded from its folder; this one
# is started with Rscript app.R and runApp(shinyApp(...)), so nothing in www/ is
# served unless it's registered here. Attachment thumbnails link to uploads/ and
# the stylesheet loads its fonts from fonts/.
addResourcePath("uploads", normalizePath(UPLOAD_DIR))
if (dir.exists("www/fonts")) addResourcePath("fonts", normalizePath("www/fonts"))

# --- DATABASE MIGRATION (AUTO-RUN) ---
con <- dbConnect(SQLite(), DB_PATH)
tryCatch({
  dbExecute(con, "CREATE TABLE IF NOT EXISTS entry_history (history_id INTEGER PRIMARY KEY AUTOINCREMENT, parent_id INTEGER, old_transcript TEXT, archived_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY(parent_id) REFERENCES lab_notes(id))")
  dbExecute(con, "CREATE TABLE IF NOT EXISTS entry_attachments (attach_id INTEGER PRIMARY KEY AUTOINCREMENT, parent_id INTEGER, filename TEXT, uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY(parent_id) REFERENCES lab_notes(id))")
  # --- Forward-compatible schema migration (v11+: capture provenance) ---
  # recorded_at = when the audio was captured on the phone (file mtime, local tz);
  # audio_file  = the original m4a filename so entries can be played back. Legacy
  # v10 rows predate these columns and stay NULL - the UI degrades gracefully.
  tryCatch({ dbGetQuery(con, "SELECT recorded_at FROM lab_notes LIMIT 1") }, error = function(e) { dbExecute(con, "ALTER TABLE lab_notes ADD COLUMN recorded_at TEXT DEFAULT NULL") })
  tryCatch({ dbGetQuery(con, "SELECT audio_file FROM lab_notes LIMIT 1") }, error = function(e) { dbExecute(con, "ALTER TABLE lab_notes ADD COLUMN audio_file TEXT DEFAULT NULL") })
  # manual_note = user-applied tags/notes (free text, semicolon-separated).
  # The pipeline never writes it, so a fresh DB lacks the column - add it.
  tryCatch({ dbGetQuery(con, "SELECT manual_note FROM lab_notes LIMIT 1") }, error = function(e) { dbExecute(con, "ALTER TABLE lab_notes ADD COLUMN manual_note TEXT DEFAULT NULL") })
  # Literature flags (written by scribe) and Redo requests (written here, served by
  # lit_worker.py). Created here too, so the queries below work on any database.
  for (col in c("needs_lit_search INTEGER DEFAULT 0", "lit_query TEXT", "redo_request TEXT", "redo_requested_at TEXT")) {
    if (!(strsplit(col, " ")[[1]][1] %in% dbListFields(con, "lab_notes"))) dbExecute(con, paste("ALTER TABLE lab_notes ADD COLUMN", col))
  }
  tryCatch({ dbGetQuery(con, "SELECT deleted_at FROM lab_notes LIMIT 1") }, error = function(e) { dbExecute(con, "ALTER TABLE lab_notes ADD COLUMN deleted_at TIMESTAMP DEFAULT NULL") })
  # Written by lit_worker.py; created here so the count subquery below is safe
  # on a database that has never had the worker run against it.
  dbExecute(con, "CREATE TABLE IF NOT EXISTS note_literature (lit_id INTEGER PRIMARY KEY AUTOINCREMENT, parent_id INTEGER NOT NULL UNIQUE, category TEXT, query TEXT, response TEXT, agent TEXT, status TEXT, attempts INTEGER DEFAULT 0, ran_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
  # What a Redo replaced (written by lit_worker.py); shown under Versions.
  dbExecute(con, "CREATE TABLE IF NOT EXISTS extraction_history (archive_id INTEGER PRIMARY KEY AUTOINCREMENT, anchor_id INTEGER, redo_request TEXT, note_id INTEGER, category TEXT, content TEXT, lit_query TEXT, lit_response TEXT, lit_agent TEXT, lit_ran_at TEXT, raw_transcript TEXT, archived_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
  # Recordings in progress (written by scribe through jobs.py); shown as cards.
  dbExecute(con, "CREATE TABLE IF NOT EXISTS processing_jobs (job_id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, stage TEXT, received_at TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, detail TEXT)")
}, finally = { dbDisconnect(con) })

# --- UI ---
ui <- tagList(
  # Page title: what the browser tab shows and what gets stored in history, so
  # typing "lab notebook" in the address bar autocompletes to this app.
  tags$head(
    tags$title("Lab Notebook"),
    # Links out of the notebook (paper citations) don't tell the other site where
    # the notebook lives.
    tags$meta(name = "referrer", content = "no-referrer"),
    tags$link(rel = "icon",
              href = "data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><text y='.9em' font-size='90'>🎙</text></svg>")
  ),
  includeCSS("styles.css"),
  useShinyjs(),
  
  # --- CUSTOM JS ---
  tags$script(HTML("
    // Shiny's dialogs (showModal) open and close through Bootstrap's jQuery modal
    // plugin, which this app doesn't load. Without it they render inline at the foot
    // of the page and never go away. This stand-in floats them (see #shiny-modal in
    // the styles) and tells Shiny when one closes, so Cancel and removeModal() work.
    if (!$.fn.modal) {
      $.fn.modal = function(action) {
        return this.each(function() {
          var $m = $(this);
          if (action === 'hide') {
            $m.removeClass('nb-open').off('.nbmodal');
            $m.trigger('hidden.bs.modal');   // Shiny removes the dialog on this
            return;
          }
          var hide = function() { $m.modal('hide'); };
          $m.addClass('nb-open').off('.nbmodal')
            .on('click.nbmodal', '[data-dismiss=modal], [data-bs-dismiss=modal]', hide)
            .on('click.nbmodal', function(e) {      // outside the dialog, unless easyClose = FALSE
              if (e.target === this && $m.attr('data-backdrop') !== 'static') hide();
            })
            .on('keydown.nbmodal', function(e) {    // Esc, unless easyClose = FALSE
              if (e.which === 27 && $m.attr('data-keyboard') !== 'false') hide();
            });
          $m.trigger('shown.bs.modal');
        });
      };
    }
    $(document).on('keyup', function(e) {
      if(e.which == 13 && !e.shiftKey) { 
        var tagInput = $('#quick_note_input').next('.selectize-control').find('.selectize-input');
        if (tagInput.hasClass('focus')) { $('#save_quick_note').click(); }
      }
      if((e.ctrlKey || e.metaKey) && e.which == 13) {
         if ($('#entry_text_input').is(':focus')) { $('#save_entry_inline').click(); }
      }
    });
    $(document).on('keyup', function(e) { if(e.which == 27) { $('#floating_editor').hide(); $('#floating_entry_editor').hide(); $('#lit_panel').hide(); $('#lit_backdrop').hide(); } });
    $(document).on('click', '#lit_backdrop', function() { $('#lit_panel').hide(); $('#lit_backdrop').hide(); });
    $(document).on('click', '#lit_panel', function(e) { e.stopPropagation(); });
    $(document).on('scroll', '.dataTables_scrollBody', function() { $('#floating_editor').hide(); $('#floating_entry_editor').hide(); });

    $(document).on('click', '.btn-edit-note, .btn-append-note, .ghost-pill, .tag-pill', function(e) {
      e.stopPropagation(); $('#floating_entry_editor').hide();
      var target = $(this).closest('.note-cell-wrapper');
      if (target.length === 0) target = $(this).parent(); if (target.length === 0) target = $(this);
      var rect = target[0].getBoundingClientRect();
      var editor = $('#floating_editor');
      // Wide enough to type in whatever the tag cell's width, and kept on screen.
      var width = Math.min(Math.max(rect.width + 15, 320), window.innerWidth - 20);
      var left = Math.max(10, Math.min(rect.left - 5, window.innerWidth - width - 10));
      editor.css({ top: (rect.top - 8) + 'px', left: left + 'px', width: width + 'px', display: 'flex' });
    });
    
    $(document).on('click', '.entry-text-clickable', function(e) {
      e.stopPropagation(); $('#floating_editor').hide();
      var target = $(this);
      var ids = target.attr('data-ids'); 
      var content = target.attr('data-content'); 
      Shiny.setInputValue('trigger_inline_edit', {ids: ids, content: content}, {priority: 'event'});
      var rect = target[0].getBoundingClientRect();
      var editor = $('#floating_entry_editor');
      editor.css({ top: (rect.top - 10) + 'px', left: (rect.left - 10) + 'px', width: (rect.width + 40) + 'px', height: 'auto', minHeight: (rect.height + 20) + 'px', display: 'flex' });
      setTimeout(function() { $('#entry_text_input').focus(); }, 50);
    });
    
    $(document).on('click', '.filter-pill', function(e) {
       var cat = $(this).data('cat');
       Shiny.setInputValue('filter_category', cat, {priority: 'event'});
    });
    
    $(document).on('click', '#cancel_entry_inline', function(e) {
       $('#floating_entry_editor').hide();
    });
    
    $(document).on('click', '#floating_entry_editor, .btn-entry-tool, .attachment-thumb', function(e) { e.stopPropagation(); });

    // Back to top: appears once you have scrolled a screen or so. The same scroll
    // watcher tells the dock it is floating, so it can draw its shadow.
    $(function() {
      var topButton = $('<button id=\"back_to_top\" type=\"button\" title=\"Back to top\" aria-label=\"Back to top\"><i class=\"fa fa-arrow-up\"></i></button>');
      $('#app_container').append(topButton);
      topButton.on('click', function() {
        var calm = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        window.scrollTo({ top: 0, behavior: calm ? 'auto' : 'smooth' });
      });
      var onScroll = function() {
        var y = window.scrollY || document.documentElement.scrollTop;
        topButton.toggleClass('is-visible', y > 600);
        $('.top-dock').toggleClass('is-floating', y > 8);
      };
      $(window).on('scroll', onScroll); onScroll();
    });

    // Processing cards: count up from when the recording arrived. Ticks every second,
    // and at once whenever the cards are redrawn, so the time is never blank.
    function tickJobs() {
      $('.job-elapsed[data-since]').each(function() {
        var since = Date.parse($(this).attr('data-since'));
        if (isNaN(since)) return;
        var s = Math.max(0, Math.round((Date.now() - since) / 1000));
        $(this).text(s < 60 ? s + 's' : Math.floor(s / 60) + 'm ' + (s % 60) + 's');
      });
    }
    setInterval(tickJobs, 1000);
    $(document).on('shiny:value', function(e) {
      if (e.name === 'processing_cards') setTimeout(tickJobs, 0);
    });

    // The audio player is built when Play is pressed, then starts.
    $(document).on('click', '.btn-audio', function(e) {
       e.stopPropagation();
       var player = $('<audio controls autoplay>')
         .attr('src', $(this).data('src'))
         .css({ maxWidth: '280px', height: '32px' });
       $(this).replaceWith(player);
    });

    // Clicking an entry's number -- in Related, or in the sources under an Ask answer
    // -- goes to that entry in the feed. The feed is paged on the server: the browser
    // only ever holds the page on screen. So the click asks the server, which finds the
    // entry's position (jump_to_entry, in the server function) and sends it back as an
    // nb-jump message; this turns to that page and marks the row. A recording that
    // produced several entries is one row carrying all their ids.
    function nbRowNode(api, id) {
      var node = null;
      api.rows({ page: 'current' }).every(function () {
        if (node) return;
        var el = $(this.node()).find('.entry-text-clickable');
        var ids = el.length ? String(el.attr('data-ids')).split(',') : [String(this.data()[0])];
        if ($.inArray(String(id), ids) !== -1) node = this.node();
      });
      return node;
    }
    function nbJumpToEntry(id, pos, tries) {
      var table = $('#table_notes table');
      if (table.length && $.fn.DataTable && $.fn.DataTable.isDataTable(table[0])) {
        var api = table.DataTable();
        var node = nbRowNode(api, id);
        if (node) {
          $(node).find('.entry-container').addClass('nb-jumped');
          node.scrollIntoView({ block: 'center' });
          setTimeout(function () { $(node).find('.entry-container').removeClass('nb-jumped'); }, 3000);
          return;
        }
        // Not on screen: turn to its page, clearing a search or a column sort that
        // would put it somewhere else. Positions are in the feed's own order.
        var page = Math.floor(pos / api.page.len());
        if (api.page.info().page !== page || api.search() !== '' || api.order().length) {
          api.search('').order([]).page(page).draw(false);
        }
      }
      // The page may still be loading, or the feed redrawing after a category filter
      // was cleared: look again shortly, for about four seconds at most.
      if (tries > 0) setTimeout(function () { nbJumpToEntry(id, pos, tries - 1); }, 250);
    }
    // Guarded: if this threw, everything after it in this script would be lost too.
    if (window.Shiny && Shiny.addCustomMessageHandler)
      Shiny.addCustomMessageHandler('nb-jump', function (m) { nbJumpToEntry(m.id, m.pos, 16); });
    $(document).on('click', '.src-id, .related-entry', function (e) {
      var id = $(this).attr('data-id') || $(this).find('[data-id]').attr('data-id');
      if (!id) return;
      e.preventDefault(); e.stopPropagation();
      $('#shiny-modal').modal('hide');                    // Related opens in a dialog
      Shiny.setInputValue('jump_to_entry', id, {priority: 'event'});
    });

    // Enter asks the question, so you don't have to reach for the button.
    // Shiny holds a text box's value back for 250ms before sending it, so clicking
    // Ask straight away would ask the PREVIOUS question (or none, the first time).
    // A change event sends the value with no delay; the click follows it.
    $(document).on('keydown', '#ask_question', function(e) {
       if (e.key === 'Enter') {
         e.preventDefault();
         $(this).trigger('change');
         setTimeout(function() { $('#ask_go').click(); }, 0);
       }
    });
  ")),
  
  div(
    id = "app_container",
    style = "display: flex; flex-direction: column; min-height: 100vh; background-color: #202123; padding: 15px; box-sizing: border-box; gap: 15px;",
    
    # --- CSS OVERRIDES ---
    tags$style(HTML("
      /* VARIABLES */
      :root {
        --dt-row-selected: 32, 33, 35 !important;      
        --dt-row-selected-text: 236, 236, 241 !important; 
        --dt-row-selected-link: 0, 188, 212 !important;   
      }

      /* LAYOUT */
      .hud-bar { 
        background: rgba(30, 30, 30, 0.95); 
        backdrop-filter: blur(15px); 
        border: 1px solid rgba(255, 255, 255, 0.1); 
        border-radius: 20px; 
        padding: 10px 25px; 
        box-shadow: 0 10px 30px rgba(0,0,0,0.5); 
        position: sticky; top: 15px; z-index: 900; 
        min-height: 90px; 
        height: auto;
        display: flex; 
        align-items: center; 
        justify-content: space-between; 
      }
      .stat-pill { background: #1E1E1E; border: 1px solid #333; color: #ECECF1; padding: 5px 15px; border-radius: 20px; font-size: 0.85em; font-weight: 600; display: flex; align-items: center; gap: 8px; box-shadow: inset 0 2px 4px rgba(0,0,0,0.5); white-space: nowrap; }
      .notebook-card { background: rgba(30, 30, 30, 0.4); backdrop-filter: blur(12px); border: 1px solid rgba(255, 255, 255, 0.1); border-radius: 20px; box-shadow: 0 4px 20px rgba(0,0,0,0.5); display: block; position: relative; height: auto; overflow: visible; }
      
      /* FILTER PILLS (MOSAIC STYLE) */
      #category_breakdown { -ms-overflow-style: none; scrollbar-width: none; }
      #category_breakdown::-webkit-scrollbar { display: none; }
      
      .filter-pill { 
        cursor: pointer; transition: all 0.1s ease; opacity: 0.8; 
        white-space: nowrap; font-size: 0.7em !important; padding: 4px 10px !important;
        border-radius: 6px !important; font-weight: 700 !important; margin: 0 !important; 
      }
      .filter-pill:hover { opacity: 1; filter: brightness(1.2); z-index: 2; }
      .filter-pill.active { opacity: 1; box-shadow: 0 0 15px rgba(0,0,0,0.5); border-color: #fff !important; z-index: 2; transform: scale(1.05); }
      
      /* EDITORS */
      #floating_editor { position: fixed; z-index: 9999; background-color: #1a1a1a; border: 1px solid var(--accent-primary); border-radius: 12px; padding: 5px; box-shadow: 0 10px 30px rgba(0,0,0,0.5); display: none; align-items: center; gap: 8px; }
      #floating_editor .selectize-input { background-color: #111 !important; border: none !important; color: #fff !important; min-height: 32px !important; }
      #floating_editor .selectize-input input { color: #fff !important; }
      #floating_editor .selectize-input .item { background-color: var(--accent-primary) !important; color: #111 !important; border-radius: 4px; padding: 2px 6px; font-weight: 600; text-shadow: none; }
      #save_quick_note { width: 32px !important; height: 32px !important; border-radius: 50% !important; padding: 0 !important; background-color: var(--accent-primary) !important; color: #111 !important; border: none !important; display: flex; align-items: center; justify-content: center; }

      #floating_entry_editor { position: fixed; z-index: 10000; background-color: #1a1a1a; border: 2px solid var(--accent-primary); border-radius: 8px; padding: 10px; box-shadow: 0 15px 40px rgba(0,0,0,0.8); display: none; flex-direction: column; gap: 10px; }
      #entry_text_input { background-color: #111; border: 1px solid #333; color: #eee; border-radius: 6px; padding: 10px; font-family: 'Inter', sans-serif; font-size: 1.05em; line-height: 1.5; resize: none; width: 100%; height: 150px; }
      #entry_text_input:focus { outline: none; border-color: #555; }
      .editor-footer { display: flex; justify-content: space-between; align-items: center; }
      .editor-hint { color: #666; font-size: 0.8em; font-style: italic; }

      /* TABLE */
      table.dataTable tbody tr { transition: none !important; transform: none !important; box-shadow: none !important; }
      table.dataTable tbody tr:hover { background-color: #2A2B32 !important; z-index: auto !important; }
      table.dataTable.display tbody > tr.selected, table.dataTable.display tbody > tr.selected:hover, table.dataTable tbody > tr.selected > td { background-color: rgba(0, 188, 212, 0.08) !important; color: inherit !important; box-shadow: inset 3px 0 0 var(--accent-primary) !important; background-image: none !important; }

      /* SEARCH BAR STYLING */
      .dataTables_filter { margin-bottom: 10px; }
      .dataTables_filter input {
        background-color: #111;
        border: 1px solid #444;
        color: #eee;
        border-radius: 20px;
        padding: 5px 15px;
        outline: none;
        margin-left: 10px;
      }
      .dataTables_filter input:focus { border-color: var(--accent-primary); }
      .dataTables_filter label { color: #888; font-weight: normal; font-size: 0.9em; }

      /* PILLS & TEXT */
      .tag-pill { display: inline-block; background: rgba(0, 188, 212, 0.15); border: 1px solid rgba(0, 188, 212, 0.3); color: #00e5ff; padding: 2px 8px; border-radius: 6px; font-size: 0.85em; margin-right: 5px; margin-bottom: 2px; font-weight: 500; cursor: pointer; transition: all 0.2s; }
      .tag-pill:hover { background: rgba(0, 188, 212, 0.3); border-color: #00e5ff; }
      .note-cell-wrapper { display: flex; flex-direction: column; width: 100%; min-height: 40px; justify-content: center; position: relative; z-index: 5; }
      .note-tags-container { display: flex; flex-wrap: wrap; gap: 4px; }
      .note-actions { display: flex; gap: 8px; margin-top: 6px; opacity: 0.6; transition: opacity 0.2s ease; z-index: 10; }
      .note-cell-wrapper:hover .note-actions { opacity: 1; }
      .btn-mini-action { border: none; padding: 2px 10px; border-radius: 12px; font-size: 0.75em; font-weight: bold; cursor: pointer; transition: all 0.2s; }
      .btn-edit-note { background: #333; color: var(--accent-primary); border: 1px solid var(--accent-primary); }
      .ghost-pill:hover { border-color: var(--accent-primary) !important; color: var(--accent-primary) !important; background: rgba(0, 188, 212, 0.1) !important; }
      .entry-text-clickable { font-weight: 500; font-size: 1.05em; color: #fff; margin-bottom: 8px; cursor: text; border-radius: 4px; padding: 2px; transition: background 0.2s; border: 1px solid transparent; }
      .entry-text-clickable:hover { background-color: rgba(255,255,255,0.05); border-color: #444; }
      
      details summary { color: var(--accent-primary); font-size: 0.8em; font-weight: 600; cursor: pointer; list-style: none; opacity: 0.8; transition: opacity 0.2s; }
      details summary:hover { opacity: 1; text-decoration: underline; }
      details summary::-webkit-details-marker { display: none; }
      details summary::before { content: '►'; display: inline-block; margin-right: 5px; font-size: 0.8em; transition: transform 0.2s; }
      details[open] summary::before { transform: rotate(90deg); }
      .entry-container { position: relative; }
      .entry-toolbar { margin-top: 8px; display: flex; flex-wrap: wrap; gap: 10px; opacity: 0.4; transition: opacity 0.2s; align-items: center; }
      .entry-container:hover .entry-toolbar { opacity: 1; }
      .btn-entry-tool { background: transparent; border: 1px solid #444; color: #888; padding: 2px 8px; border-radius: 4px; font-size: 0.75em; cursor: pointer; white-space: nowrap; }
      .btn-entry-tool:hover { border-color: #666; color: #ccc; }
      .btn-entry-tool-delete { border-color: #552222; color: #884444; }
      .btn-entry-tool-delete:hover { border-color: #ff5252; color: #ff5252; background: rgba(255,82,82,0.1); }
      .btn-history-active { border-color: #ffab40 !important; color: #ffab40 !important; }
      .btn-lit-active { border-color: #7c4dff !important; color: #9575ff !important; }
      .btn-redo-pending { border-color: #00bcd4 !important; color: #00bcd4 !important; cursor: default; }

      /* Shiny's dialogs (showModal), floating. This app has no Bootstrap JS; the
         stand-in at the top of the script block opens and closes them. */
      #shiny-modal { display: none; position: fixed; inset: 0; z-index: 10000;
        background: rgba(0,0,0,0.55); align-items: center; justify-content: center;
        padding: 16px; box-sizing: border-box; }
      #shiny-modal.nb-open { display: flex; }
      #shiny-modal .modal-dialog { width: min(560px, 100%); margin: 0; }
      #shiny-modal .modal-sm { width: min(400px, 100%); }
      #shiny-modal .modal-lg, #shiny-modal .modal-xl { width: min(860px, 100%); }
      #shiny-modal .modal-content { border-radius: 14px; box-shadow: 0 20px 60px rgba(0,0,0,0.75);
        max-height: 80vh; overflow-y: auto; }
      #shiny-modal .modal-header, #shiny-modal .modal-body, #shiny-modal .modal-footer { padding: 14px 18px; }
      #shiny-modal .modal-title { margin: 0; font-size: 1.1em; color: var(--accent-primary); }
      #shiny-modal .modal-footer { display: flex; justify-content: flex-end; gap: 8px; }
      #shiny-modal .modal-footer .btn { background: transparent; border: 1px solid #555; color: #ccc;
        padding: 6px 16px; border-radius: 8px; font-size: 0.9em; cursor: pointer; }
      #shiny-modal .modal-footer .btn:hover { border-color: #888; color: #fff; }
      #shiny-modal .modal-footer .btn-primary { border-color: #00bcd4; color: #00bcd4; }
      #shiny-modal .modal-footer .btn-primary:hover { background: rgba(0,188,212,0.12); }
      #shiny-modal .modal-footer .btn-danger { border-color: #ff5252; color: #ff5252; }
      #shiny-modal .modal-footer .btn-danger:hover { background: rgba(255,82,82,0.12); }
      #shiny-modal .control-label { display: block; margin-bottom: 8px; }
      #shiny-modal .input-group { display: flex; gap: 10px; align-items: center; }
      #shiny-modal .btn-file { border: 1px solid #00bcd4; color: #00bcd4; padding: 6px 14px; border-radius: 8px;
        font-size: 0.9em; cursor: pointer; white-space: nowrap; }
      #shiny-modal .btn-file:hover { background: rgba(0,188,212,0.12); }

      /* Hand-rolled overlay for the Literature panel, in the same style. */
      #lit_panel { position: fixed; top: 50%; left: 50%; transform: translate(-50%, -50%);
        width: min(820px, 92vw); max-height: 78vh; background: #1a1a1a;
        border: 1px solid var(--accent-primary); border-radius: 14px;
        box-shadow: 0 20px 60px rgba(0,0,0,0.75); z-index: 10001; display: none;
        flex-direction: column; overflow: hidden; }
      #lit_backdrop { position: fixed; inset: 0; background: rgba(0,0,0,0.55);
        z-index: 10000; display: none; }
      .lit-panel-header { display: flex; justify-content: space-between; align-items: center;
        padding: 14px 18px; border-bottom: 1px solid #333; color: var(--accent-primary);
        font-family: 'Montserrat', sans-serif; font-weight: 600; letter-spacing: 0.5px; flex: 0 0 auto; }
      .lit-panel-body { padding: 4px 18px 18px 18px; overflow-y: auto; flex: 1 1 auto; }
      #close_lit { background: transparent !important; border: none !important; color: #888 !important;
        font-size: 1.5em !important; line-height: 1 !important; padding: 0 6px !important; }
      #close_lit:hover { color: #fff !important; }
      .lit-body { color: #ddd; font-size: 0.95em; line-height: 1.55; }
      .lit-body a { color: var(--accent-primary); text-decoration: none; border-bottom: 1px solid rgba(0,188,212,0.4); }
      .lit-body a:hover { color: #fff; border-bottom-color: #fff; }
      .lit-body p { margin: 0 0 8px 0; }
      .lit-body ol, .lit-body ul { margin: 0 0 8px 18px; padding: 0; }
      .lit-body strong { color: #fff; }
      
      .attachment-grid { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 10px; }
      .attachment-thumb { display: block; border: 1px solid #444; border-radius: 4px; transition: transform 0.2s, border-color 0.2s; }
      .attachment-thumb:hover { transform: scale(1.05); border-color: var(--accent-primary); }
      
      .modal-content { background-color: #1E1E1E !important; border: 1px solid #444; color: #eee; }
      .modal-header { border-bottom: 1px solid #333; }
      .modal-footer { border-top: 1px solid #333; }
      .close { color: #fff; text-shadow: none; opacity: 0.8; }
      .close:hover { opacity: 1; color: var(--accent-primary); }

      /* Ask your notebook */
      /* This app loads no Bootstrap CSS, so border-box has to be said out loud --
         without it the padding and border push these past their container. */
      .ask-card, .ask-card * { box-sizing: border-box; }
      .ask-card { width: 100%; background: #1A1A1A; border: 1px solid #333; border-radius: 8px;
                  padding: 10px 12px; margin-bottom: 12px; }
      .ask-row { display: flex; gap: 8px; align-items: flex-start; flex-wrap: wrap; }
      .ask-row .form-group { margin-bottom: 0; flex: 1 1 260px; min-width: 0; }
      .ask-row input[type=text] { background: #111; border: 1px solid #444; color: #eee;
                                  width: 100%; min-width: 0; }
      /* On a phone the question takes the row and the buttons sit under it. */
      @media (max-width: 560px) {
        .ask-row .form-group { flex-basis: 100%; }
        .ask-row .btn { flex: 1 1 auto; }
      }
      /* No Bootstrap CSS here either, so the buttons are styled by hand. */
      .ask-row .btn { background: #222; border: 1px solid #444; color: #eee; border-radius: 6px;
                      padding: 6px 14px; cursor: pointer; }
      .ask-row .btn:hover { border-color: var(--accent-primary); color: var(--accent-primary); }
      .ask-row .btn-primary { background: var(--accent-primary); border-color: var(--accent-primary);
                              color: #06181b; font-weight: 600; }
      .ask-row .btn-primary:hover { color: #06181b; filter: brightness(1.1); }
      .ask-answer { color: #eee; line-height: 1.55; margin-top: 10px; }
      .ask-answer p { margin: 0 0 8px 0; }
      .ask-note { color: #888; font-size: 0.8em; margin-top: 8px; }
      .ask-sources { margin-top: 10px; border-top: 1px solid #333; padding-top: 8px; }
      .ask-source { display: flex; gap: 8px; align-items: baseline; padding: 3px 0; color: #ccc;
                    font-size: 0.9em; }
      .ask-source .src-id { color: var(--accent-primary); font-family: monospace; cursor: pointer; }
      .ask-source .src-date { color: #888; font-size: 0.85em; font-family: monospace; }
      .ask-clear { float: right; color: #888; font-size: 0.85em; margin: 8px 0 0 12px;
                   cursor: pointer; text-decoration: none; }
      .ask-clear:hover { color: var(--accent-primary); }
      .ask-working { color: var(--accent-primary); font-size: 0.9em; margin-top: 10px; }
      .ask-error { color: #ff8a80; font-size: 0.9em; margin-top: 10px; }
      .lit-searched {
        display: flex; gap: 8px; align-items: baseline; margin-top: 10px;
        font-size: 0.78em; line-height: 1.5;
      }
      .lit-searched-label {
        color: #666; text-transform: none; flex: none;
        border: 1px solid #333; border-radius: 999px; padding: 1px 8px;
      }
      .lit-searched-terms { color: #9aa; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
      .write-note textarea { background: #111 !important; border: 1px solid #444 !important;
        color: #eee !important; border-radius: 6px; font-size: 0.95em; line-height: 1.55;
        padding: 10px 12px; resize: vertical;
        /* Shiny's textarea defaults to monospace; a note is prose. */
        font-family: inherit !important; }
      .write-note textarea:focus { border-color: var(--accent-primary) !important; outline: none; }
      .write-note-row { display: flex; gap: 12px; align-items: flex-end; margin-top: 10px; flex-wrap: wrap; }
      .write-note-row .form-group { margin-bottom: 0; flex: 1 1 180px; min-width: 0; }
      .write-note-row label { color: #888; font-size: 0.78em; font-weight: 500; }
      .write-note-row input[type=text], .write-note-row select {
        background: #111 !important; border: 1px solid #444 !important; color: #eee !important;
        border-radius: 6px; height: 34px; }
      .related-entry { border-bottom: 1px solid #333; padding: 8px 0; cursor: pointer; }
      .related-entry:hover { background: rgba(255,255,255,0.03); }
      .related-score { color: #888; font-size: 0.8em; font-family: monospace; float: right; }

      /* ================================================================
         PAGE DESIGN
         One reading column. The words you said are the page: transcripts
         are set in a serif at reading size, and everything that operates
         the notebook is small, grey and sans until you reach for it.
         No boxes inside boxes -- recordings are separated by a hairline.
         These rules come last and are scoped to #app_container so they
         win over the older ones in styles.css.
         ================================================================ */
      #app_container {
        --ink: #ECE9E2; --soft: #C9CDD3; --muted: #9BA1A9; --faint: #6E747C;
        --line: #2F3339; --page: #1B1D21; --raise: #24272C;
        background: var(--page) !important; padding: 28px 20px 64px !important;
        gap: 0 !important; align-items: center;
      }
      #app_container .top-dock, #app_container .notebook-card {
        width: 100%; max-width: 1040px; box-sizing: border-box;
      }
      #app_container .hud-bar, #app_container .ask-card { width: 100%; box-sizing: border-box; }

      /* --- the dock: header and ask stay in view while the feed scrolls under them --- */
      #app_container .top-dock {
        position: sticky; top: 0; z-index: 900; background: var(--page);
        padding: 14px 0 12px; margin: -14px 0 14px; border-bottom: 1px solid transparent;
        transition: box-shadow 0.2s, border-color 0.2s;
      }
      #app_container .top-dock.is-floating {
        border-bottom-color: var(--line); box-shadow: 0 14px 18px -14px rgba(0, 0, 0, 0.65);
      }
      #app_container .top-dock #ask_result { max-height: 46vh; overflow-y: auto; }
      #app_container button:focus-visible, #app_container input:focus-visible,
      #app_container .filter-pill:focus-visible, #app_container summary:focus-visible {
        outline: 2px solid var(--accent-primary); outline-offset: 2px;
      }

      /* --- header: title, two quiet facts, one row of filters --- */
      #app_container .hud-bar {
        display: flex; flex-wrap: wrap; align-items: baseline; gap: 12px 18px;
        background: none !important; border: 0 !important; box-shadow: none !important;
        border-radius: 0 !important; padding: 0 !important; margin: 0 0 12px !important;
        height: auto !important; min-height: 0 !important; backdrop-filter: none !important;
        position: static !important; top: auto !important; z-index: auto !important;
      }
      #app_container .hud-title {
        font-family: 'Bitter', Georgia, serif !important; font-weight: 700 !important;
        font-size: 1.75rem !important; letter-spacing: -0.01em !important; line-height: 1.1;
        color: var(--ink) !important; margin: 0 auto 0 0 !important; text-transform: none !important;
      }
      #app_container .hud-stats { display: flex; gap: 16px; }
      #app_container .hud-stats .stat-pill {
        display: inline-flex; align-items: center; gap: 6px; background: none !important;
        border: 0 !important; box-shadow: none !important; padding: 0 !important;
        color: var(--muted) !important; font-size: 0.82rem !important; font-weight: 400 !important;
      }
      #app_container .hud-filters { flex-basis: 100%; min-width: 0; }
      #app_container .filter-row { display: flex; flex-wrap: wrap; gap: 6px; }
      #app_container .filter-pill {
        display: inline-flex; align-items: center; gap: 7px; padding: 5px 12px !important;
        border: 1px solid var(--line) !important; border-radius: 999px !important;
        background: none !important; color: var(--soft) !important; font-size: 0.82rem !important;
        font-weight: 400 !important; cursor: pointer; white-space: nowrap; width: auto !important;
        margin: 0 !important; box-shadow: none !important; transform: none !important;
      }
      #app_container .filter-pill:hover { border-color: var(--faint) !important; }
      #app_container .filter-pill.active {
        background: var(--ink) !important; border-color: var(--ink) !important; color: var(--page) !important;
      }
      #app_container .cat-dot { width: 7px; height: 7px; border-radius: 50%; flex: none; }
      #app_container .cat-count { color: var(--faint); font-variant-numeric: tabular-nums; }
      #app_container .filter-pill.active .cat-count { color: #555B63; }

      /* --- ask: the one framed thing on the page --- */
      #app_container .ask-card {
        background: var(--raise) !important; border: 1px solid var(--line) !important;
        border-radius: 12px !important; padding: 6px !important; margin: 0 !important;
      }
      #app_container .ask-row { flex-wrap: nowrap; align-items: stretch; gap: 6px; }
      #app_container .ask-row .form-group { flex: 1 1 0 !important; min-width: 0; }
      #app_container .ask-row label { display: none; }
      #app_container .ask-row input[type=text] {
        height: 44px; border: 0 !important; background: transparent !important; box-shadow: none !important;
        border-radius: 8px !important; padding: 0 12px !important; font-size: 1rem !important;
        color: var(--ink) !important;
      }
      #app_container .ask-row input[type=text]::placeholder { color: var(--faint); }
      #app_container .ask-row .btn { flex: 0 0 auto !important; height: 44px; padding: 0 18px; border-radius: 8px; }
      #app_container #ask_result > * { margin-left: 12px; margin-right: 12px; }
      #app_container #ask_result > *:last-child { margin-bottom: 10px; }
      #app_container .ask-answer {
        font-family: 'Bitter', Georgia, serif; font-size: 1.02rem; line-height: 1.6;
        color: var(--ink); max-width: 68ch;
      }

      /* --- the feed: a table underneath, a column of recordings on screen --- */
      #app_container .notebook-card {
        background: none !important; border: 0 !important; box-shadow: none !important;
        border-radius: 0 !important; padding: 0 !important; overflow: visible !important;
      }
      #app_container .dataTables_wrapper .dataTables_filter {
        float: none !important; text-align: left !important; margin: 0 0 8px !important;
      }
      #app_container .dataTables_filter label { display: block; margin: 0; }
      #app_container .dataTables_filter input {
        width: 260px !important; max-width: 100%; height: 36px !important; min-height: 36px !important;
        line-height: 34px !important; margin: 0 !important; box-sizing: border-box !important;
        background: transparent !important; border: 1px solid var(--line) !important;
        border-radius: 8px !important; padding: 0 12px !important; color: var(--ink) !important;
        font-size: 0.86rem !important; box-shadow: none !important;
      }
      #app_container .dataTables_filter input::placeholder { color: var(--faint); }
      /* Three columns, as a table has -- when, what was said, tags -- but each
         recording is its own card and the middle column gets the room. The header
         row uses the same grid, so its labels sit over their columns and still sort. */
      #app_container table.dataTable, #app_container table.dataTable thead, #app_container table.dataTable tbody {
        display: block; width: 100% !important; border: 0 !important; margin: 0 !important;
        background: none !important;
      }
      #app_container table.dataTable thead tr, #app_container table.dataTable tbody tr {
        display: grid !important; grid-template-columns: 124px minmax(0, 1fr) 190px; column-gap: 22px;
      }
      #app_container table.dataTable thead tr { padding: 0 20px 8px; border: 0 !important; background: none !important; }
      #app_container table.dataTable thead th {
        display: block; width: auto !important; padding: 0 !important; border: 0 !important;
        background: none !important; color: var(--faint) !important; font-family: inherit !important;
        font-size: 0.76rem !important; font-weight: 500 !important; letter-spacing: 0.02em !important;
        text-transform: none !important; text-align: left !important; cursor: pointer; box-shadow: none !important;
      }
      #app_container table.dataTable thead th:hover { color: var(--soft) !important; }
      #app_container table.dataTable thead th::before, #app_container table.dataTable thead th::after { display: none !important; }
      #app_container table.dataTable thead th.sorting_asc, #app_container table.dataTable thead th.sorting_desc { color: var(--accent-primary) !important; }
      #app_container table.dataTable tbody tr {
        padding: 18px 20px 14px !important; margin: 0 0 10px !important;
        background: var(--raise) !important; border: 1px solid var(--line) !important;
        border-radius: 10px !important; box-shadow: none !important; transform: none !important;
        transition: border-color 0.15s;
      }
      #app_container table.dataTable tbody tr:hover { border-color: #454B54 !important; background: var(--raise) !important; }
      #app_container table.dataTable tbody td {
        display: block; padding: 0 !important; border: 0 !important; background: none !important;
        width: auto !important; box-shadow: none !important; vertical-align: top; min-width: 0;
      }
      #app_container table.dataTable tbody td:nth-child(1) {
        color: var(--muted) !important; font-size: 0.8rem !important; line-height: 1.5;
        font-variant-numeric: tabular-nums; padding-top: 4px !important;
      }
      #app_container table.dataTable tbody td.dataTables_empty { grid-column: 1 / -1; color: var(--muted) !important; }

      #app_container .entry-container { padding: 0 !important; margin: 0 !important; background: none !important; border: 0 !important; }
      #app_container .entry-text-clickable {
        font-family: 'Bitter', Georgia, serif !important; font-size: 1.07rem !important;
        font-weight: 400 !important; line-height: 1.62 !important; color: var(--ink) !important;
        max-width: 68ch; padding: 0 !important; margin: 0 !important; background: none !important;
        border: 0 !important; cursor: text;
      }
      #app_container .entry-audio { margin: 12px 0 0; }
      #app_container details.entry-notes { margin: 10px 0 0; }
      #app_container details.entry-notes summary {
        color: var(--muted) !important; font-size: 0.82rem !important; font-weight: 400 !important;
        cursor: pointer; width: fit-content;
      }
      #app_container details.entry-notes summary:hover { color: var(--ink) !important; }
      #app_container .insight-list { display: grid; gap: 7px; margin: 10px 0 2px; padding: 0; border: 0; }
      #app_container .insight {
        display: grid; grid-template-columns: 112px minmax(0, 1fr); gap: 10px;
        font-size: 0.93rem; line-height: 1.5; color: var(--soft);
      }
      #app_container .cat-badge {
        display: inline-flex; align-items: center; gap: 8px; align-self: start; padding-top: 1px;
        font-size: 0.8rem; color: var(--muted); background: none; border: 0;
      }
      #app_container .cat-badge::before {
        content: ''; width: 7px; height: 7px; border-radius: 50%; background: #888; flex: none;
      }
      #app_container .cat-idea::before { background: #ffab40; }
      #app_container .cat-observation::before { background: #00bcd4; }
      #app_container .cat-todo::before { background: #ff5252; }
      #app_container .cat-protocol::before { background: #00e676; }
      #app_container .cat-data::before { background: #7c4dff; }
      #app_container .cat-maintenance::before { background: #ff4081; }
      #app_container .cat-discussion::before { background: #2979ff; }

      /* --- actions: text until hovered, colour only where there is something to see --- */
      #app_container .entry-toolbar {
        display: flex; flex-wrap: wrap; align-items: center; gap: 6px 8px;
        margin-top: 14px !important; opacity: 1 !important;
      }
      #app_container .btn-entry-tool {
        display: inline-flex; align-items: center; gap: 6px; background: none !important;
        border: 1px solid var(--line) !important; box-shadow: none !important; border-radius: 999px !important;
        padding: 3px 11px !important; color: var(--muted) !important; font-size: 0.78rem !important;
        font-weight: 400 !important; cursor: pointer; transition: color 0.15s, border-color 0.15s;
      }
      #app_container .btn-entry-tool:hover { color: var(--ink) !important; border-color: var(--faint) !important; }
      #app_container .entry-toolbar .btn-entry-tool.btn-lit-active {
        color: #B9A6FF !important; border-color: rgba(149, 117, 255, 0.55) !important;
        background: rgba(149, 117, 255, 0.10) !important;
      }
      #app_container .entry-toolbar .btn-entry-tool.btn-history-active {
        color: #F0B25E !important; border-color: rgba(255, 171, 64, 0.5) !important;
        background: rgba(255, 171, 64, 0.08) !important;
      }
      #app_container .entry-toolbar .btn-entry-tool.btn-redo-pending {
        color: var(--accent-primary) !important; border-color: rgba(0, 188, 212, 0.5) !important;
        background: rgba(0, 188, 212, 0.08) !important; cursor: default;
      }
      #app_container .entry-toolbar .btn-entry-tool.btn-lit-searching {
        color: #B9A6FF !important; border-color: rgba(149, 117, 255, 0.4) !important; border-style: dashed !important;
        background: rgba(149, 117, 255, 0.05) !important; cursor: default;
      }
      #app_container .entry-toolbar .btn-entry-tool.btn-attach {
        color: #7FDCA4 !important; border-color: rgba(0, 230, 118, 0.4) !important;
        background: rgba(0, 230, 118, 0.06) !important;
      }
      #app_container .entry-toolbar .btn-entry-tool.btn-related {
        color: #8DB4FF !important; border-color: rgba(41, 121, 255, 0.5) !important;
        background: rgba(41, 121, 255, 0.08) !important;
      }
      #app_container .entry-toolbar .btn-entry-tool.btn-redo {
        color: #6FD6E3 !important; border-color: rgba(0, 188, 212, 0.45) !important;
        background: rgba(0, 188, 212, 0.06) !important;
      }
      #app_container .btn-entry-tool:not(.btn-lit-searching):not(.btn-redo-pending):hover { filter: brightness(1.3); }
      #app_container .entry-toolbar .btn-entry-tool.btn-entry-tool-delete { border-color: transparent !important; padding: 3px 4px !important; color: #b35c5c !important; }
      #app_container .entry-toolbar .btn-entry-tool.btn-entry-tool-delete:hover { color: #ff5252 !important; }
      #app_container .btn-entry-tool.btn-audio {
        color: #F49AC1 !important; border-color: rgba(255, 64, 129, 0.45) !important;
        background: rgba(255, 64, 129, 0.06) !important; padding: 4px 13px !important;
      }

      /* --- tags --- */
      #app_container .note-cell-wrapper {
        display: flex !important; flex-direction: row !important; flex-wrap: wrap; align-items: center;
        justify-content: flex-start; gap: 6px; min-height: 0 !important; padding: 2px 0 0 !important;
      }
      #app_container .note-tags-container { display: flex; flex-wrap: wrap; gap: 6px; justify-content: flex-start; }
      #app_container .tag-pill {
        background: rgba(0, 188, 212, 0.12) !important; color: var(--accent-primary) !important;
        border: 0 !important; border-radius: 999px !important; padding: 2px 10px !important;
        font-size: 0.78rem !important; font-weight: 500 !important; margin: 0 !important; cursor: pointer;
      }
      #app_container .note-actions {
        display: inline-flex !important; flex: none; gap: 2px; opacity: 0; transition: opacity 0.15s;
        margin: 0 !important; padding: 0 !important; position: static !important; order: 2;
      }
      #app_container tr:hover .note-actions, #app_container .note-actions:focus-within { opacity: 1; }
      #app_container .btn-mini-action {
        background: none !important; border: 0 !important; color: var(--faint) !important;
        font-size: 0.75rem !important; padding: 0 4px !important; cursor: pointer; box-shadow: none !important;
        min-width: 0 !important; width: auto !important; height: auto !important; border-radius: 4px !important;
      }
      #app_container .btn-mini-action:hover { color: var(--ink) !important; }
      #app_container .ghost-pill { border-color: var(--line) !important; color: var(--faint) !important; }
      #app_container .ghost-pill:hover { border-color: var(--faint) !important; color: var(--soft) !important; }

      /* --- pager --- */
      #app_container .dataTables_wrapper .dataTables_paginate {
        float: none !important; text-align: center !important; padding: 14px 0 0 !important;
      }

      /* --- demo mode --- */
      #app_container .demo-controls { display: inline-flex; align-items: center; gap: 10px; }
      #app_container .demo-badge {
        align-self: center; padding: 3px 10px; border-radius: 999px; font-size: 0.72rem;
        letter-spacing: 0.04em; color: #06181b; background: var(--accent-primary); font-weight: 700;
      }
      #app_container .demo-btn {
        align-self: center; background: none; border: 1px solid var(--line); color: var(--soft);
        border-radius: 999px; padding: 5px 14px; font-size: 0.82rem; cursor: pointer;
      }
      #app_container .demo-btn:hover { border-color: var(--accent-primary); color: var(--accent-primary); }

      /* --- recordings in progress: the same card shape as an entry --- */
      #app_container .processing-area { width: 100%; max-width: 1040px; box-sizing: border-box; }
      #app_container .job-card {
        display: grid; grid-template-columns: 124px minmax(0, 1fr) 190px; column-gap: 22px;
        padding: 18px 20px 16px; margin: 0 0 10px; border-radius: 10px; box-sizing: border-box;
        background: var(--raise); border: 1px solid rgba(0, 188, 212, 0.45);
        animation: job-breathe 2.4s ease-in-out infinite;
      }
      #app_container .job-card.failed { border-color: rgba(255, 82, 82, 0.45); animation: none; }
      @keyframes job-breathe {
        0%, 100% { box-shadow: 0 0 0 0 rgba(0, 188, 212, 0); }
        50% { box-shadow: 0 0 0 3px rgba(0, 188, 212, 0.12); }
      }
      #app_container .job-when { color: var(--muted); font-size: 0.8rem; line-height: 1.5;
                                 font-variant-numeric: tabular-nums; padding-top: 4px; }
      #app_container .job-elapsed { color: var(--accent-primary); }
      #app_container .job-title { font-family: 'Bitter', Georgia, serif; font-size: 1.07rem; color: var(--ink); }
      #app_container .job-card.failed .job-title { color: #ff8a80; }
      #app_container .job-steps { display: flex; flex-wrap: wrap; gap: 6px 18px; margin: 10px 0 8px; }
      #app_container .job-step { display: inline-flex; align-items: center; gap: 7px;
                                 font-size: 0.8rem; color: var(--faint); }
      #app_container .job-dot { width: 8px; height: 8px; border-radius: 50%; border: 1px solid #4A5058; }
      #app_container .job-step.done { color: var(--soft); }
      #app_container .job-step.done .job-dot { background: var(--accent-primary); border-color: var(--accent-primary); }
      #app_container .job-step.active { color: var(--ink); }
      #app_container .job-step.active .job-dot {
        border-color: var(--accent-primary); background: rgba(0, 188, 212, 0.35);
        animation: job-pulse 1.1s ease-in-out infinite;
      }
      @keyframes job-pulse { 50% { background: var(--accent-primary); transform: scale(1.25); } }
      #app_container .job-status { font-size: 0.86rem; color: var(--soft); }
      #app_container .job-ellipsis::after { content: '\\2026'; }
      #app_container .job-source { color: var(--faint); font-size: 0.76rem; padding-top: 4px;
                                   overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
      #app_container tr:has(.nb-jumped) { animation: just-arrived 3s ease-out 1; }
      #app_container tr:has(.just-arrived) { animation: just-arrived 4s ease-out 1; }
      @keyframes just-arrived {
        0%, 30% { border-color: var(--accent-primary); box-shadow: 0 0 0 3px rgba(0, 188, 212, 0.18); }
        100% { border-color: var(--line); box-shadow: none; }
      }
      @media (max-width: 640px) {
        #app_container .job-card { grid-template-columns: minmax(0, 1fr); row-gap: 8px; padding: 14px; }
      }
      @media (prefers-reduced-motion: reduce) {
        #app_container .job-card, #app_container .job-step.active .job-dot,
        #app_container tr:has(.just-arrived), #app_container tr:has(.nb-jumped) { animation: none !important; }
      }

      /* --- back to top --- */
      #back_to_top {
        position: fixed; right: 22px; bottom: 22px; z-index: 950; width: 44px; height: 44px;
        border-radius: 50%; border: 1px solid #454B54; background: #2B2F35; color: #ECE9E2;
        cursor: pointer; box-shadow: 0 8px 22px rgba(0, 0, 0, 0.45);
        opacity: 0; transform: translateY(8px); pointer-events: none;
        transition: opacity 0.2s, transform 0.2s, border-color 0.15s;
      }
      #back_to_top.is-visible { opacity: 1; transform: none; pointer-events: auto; }
      #back_to_top:hover { border-color: var(--accent-primary); color: var(--accent-primary); }

      /* --- the tag editor floats over the page, so it sets its own minimum width --- */
      #floating_editor { min-width: 300px; box-sizing: border-box; }
      #floating_editor .selectize-control { min-width: 0; }

      /* --- phone: the same column, tags drop under the entry, filters scroll sideways --- */
      @media (max-width: 640px) {
        #app_container { padding: 18px 12px 72px !important; }
        #app_container .hud-title { font-size: 1.45rem !important; }
        #app_container .filter-row { flex-wrap: nowrap; overflow-x: auto; padding-bottom: 4px; scrollbar-width: none; }
        #app_container .filter-row::-webkit-scrollbar { display: none; }
        #app_container table.dataTable thead { display: none; }
        #app_container table.dataTable tbody tr {
          grid-template-columns: minmax(0, 1fr); row-gap: 8px; padding: 14px 14px 12px !important;
        }
        #app_container table.dataTable tbody td:nth-child(1) { padding-top: 0 !important; }
        #app_container .top-dock { padding: 10px 0 10px; margin: -10px 0 10px; }
        #app_container .top-dock.is-floating .hud-stats { display: none; }
        #back_to_top { right: 14px; bottom: 14px; }
        #app_container .note-cell-wrapper, #app_container .note-tags-container { justify-content: flex-start; }
        #app_container .note-actions { opacity: 1; order: 2; }
        #app_container .insight { grid-template-columns: minmax(0, 1fr); gap: 2px; }
        #app_container .entry-text-clickable { font-size: 1.02rem !important; }
        #app_container .dataTables_filter input { width: 100% !important; }
      }
      @media (prefers-reduced-motion: reduce) {
        #app_container * { transition: none !important; }
      }
    ")),
    
    div(class = "top-dock",
    div(class = "hud-bar",
        h4("Lab notebook", class = "hud-title"),
        # Drawn per browser tab by the server: whether this tab is showing the demo is
        # only known once the tab connects, and this page layout is built before that.
        uiOutput("demo_controls", inline = TRUE, class = "demo-controls"),
        div(class = "hud-stats",
            div(class = "stat-pill", bsicons::bs_icon("journal-text"), textOutput("stat_total", inline = TRUE)),
            div(class = "stat-pill", bsicons::bs_icon("clock-history"), textOutput("stat_last", inline = TRUE))),
        div(class = "hud-filters", uiOutput("category_breakdown"))
    ),

    div(class = "ask-card",
        div(class = "ask-row",
            textInput("ask_question", label = NULL, width = "100%",
                      placeholder = "Ask your notebook\u2026"),
            actionButton("ask_go", "Ask", icon = icon("search"), class = "btn-primary"),
            actionButton("write_note", "Write", icon = icon("pen"),
                         title = "Add a note by typing it instead of recording it")),
        uiOutput("ask_result")
    )
    ),

    uiOutput("processing_cards", class = "processing-area"),

    div(class = "notebook-card", style = "width: 100%;",
        DTOutput("table_notes")
    ),
    
    div(id = "floating_editor",
        div(style = "flex-grow: 1;", selectizeInput("quick_note_input", label = NULL, choices = NULL, multiple = TRUE, options = list(create = TRUE, placeholder = "+ Tag", plugins = list('restore_on_backspace', 'remove_button')), width = "100%")),
        actionButton("save_quick_note", icon("check"))
    ),
    
    div(id = "lit_backdrop"),
    div(id = "lit_panel",
        div(class = "lit-panel-header",
            span("LITERATURE"),
            actionButton("close_lit", HTML("&times;"))),
        div(class = "lit-panel-body", uiOutput("lit_content"))),
    
    div(id = "floating_entry_editor",
        textAreaInput("entry_text_input", label = NULL, value = "", placeholder = "Edit entry text..."),
        div(class="editor-footer", 
            span(class="editor-hint", "Ctrl+Enter to save"),
            div(style="display: flex; gap: 5px;",
                actionButton("cancel_entry_inline", "Cancel", icon = icon("times"), class = "btn-secondary btn-sm"),
                actionButton("save_entry_inline", "Save", icon = icon("check"), class = "btn-primary btn-sm")
            )
        )
    )
  )
)

# --- SERVER ---
server <- function(input, output, session) {
  # Which notebook this tab shows: yours, or the demo. Decided once, from the URL, so
  # every query below is a plain value rather than something that can change mid-flight.
  SESSION_DB <- session_db(isolate(session$clientData$url_search))
  IN_DEMO <- identical(normalizePath(SESSION_DB, mustWork = FALSE),
                       normalizePath(DEMO_DB, mustWork = FALSE))
  
  active_filter <- reactiveVal("All")
  observeEvent(input$filter_category, { active_filter(input$filter_category) })
  # Going to an entry from Related or from an Ask answer. The feed is paged here on
  # the server, so the browser can't search it: find the entry's position in the
  # feed's own order and send it back (nb-jump, in the page's script), which turns to
  # that page. A category filter could hide the entry, so it is cleared first; the
  # position is counted over the whole feed for the same reason.
  observeEvent(input$jump_to_entry, {
    target <- suppressWarnings(as.integer(input$jump_to_entry))
    df <- poll_data()
    if (is.na(target) || is.null(df$grouped_ids) || nrow(df) == 0) return()
    if (active_filter() != "All") active_filter("All")
    pos <- which(vapply(strsplit(as.character(df$grouped_ids), ","),
                        function(ids) target %in% as.integer(ids), logical(1)))[1]
    if (is.na(pos)) {
      showNotification("That entry isn't in the notebook any more.", type = "warning", duration = 4)
      return()
    }
    session$sendCustomMessage("nb-jump", list(id = target, pos = pos - 1L))
  })
  
  poll_data <- reactivePoll(4000, session,
                            checkFunc = function() feed_signature(SESSION_DB),
                            valueFunc = function() {
                              con <- dbConnect(SQLite(), SESSION_DB)
                              on.exit(dbDisconnect(con))
                              tryCatch({
                                query <- paste0("
          SELECT l.id, l.timestamp, l.category, l.content, l.raw_transcript, l.manual_note,
                 l.recorded_at, l.audio_file,
                 COALESCE(l.redo_request IS NOT NULL AND l.redo_requested_at > datetime('now', '-30 minutes'), 0) AS redo_pending,
                 (SELECT COUNT(*) FROM entry_history h WHERE h.parent_id = l.id)
                   + (SELECT COUNT(*) FROM extraction_history x WHERE x.anchor_id = l.id) as version_count,
                 (SELECT COUNT(*) FROM note_literature nl WHERE nl.parent_id = l.id AND nl.status = 'ok') as lit_count,
                 ", LIT_SEARCHING_SQL, " as lit_searching,
                 (SELECT GROUP_CONCAT(filename, '|') FROM entry_attachments a WHERE a.parent_id = l.id) as attach_files
          FROM lab_notes l
          WHERE l.deleted_at IS NULL
          ORDER BY l.timestamp DESC, l.id
        ")
                                raw <- dbGetQuery(con, query) %>% as_tibble()
                                raw$timestamp <- as.POSIXct(raw$timestamp, tz = "UTC")
                                # recorded_at is ISO-8601 with an explicit UTC offset from the phone
                                # (e.g. '2026-10-12T02:02:52-05:00'). as.POSIXct's %z CANNOT parse the
                                # 'T' + numeric-offset combo (glibc strptime quirk -> all NA), so use
                                # lubridate::ymd_hms. tz="UTC" honors the offset; if_else (not ifelse)
                                # preserves POSIXct class so DT's formatDate renders a real datetime.
                                raw$recorded_at <- lubridate::ymd_hms(raw$recorded_at, tz = "UTC")
                                raw$effective_time <- dplyr::if_else(is.na(raw$recorded_at), raw$timestamp, raw$recorded_at)
                                if(nrow(raw) == 0) return(tibble(id=integer(), timestamp=POSIXct(), effective_time=POSIXct(), display=character(), manual_note=character()))
                                
                                step1 <- raw %>% 
                                  mutate(
                                    raw_transcript = ifelse(is.na(raw_transcript) | raw_transcript == "", content, raw_transcript),
                                    category = stringr::str_to_title(category) 
                                  )
                                
                                cat_counts <- step1 %>% count(category) %>% arrange(desc(n))
                                
                                agg <- step1 %>%
                                  group_by(timestamp, effective_time, raw_transcript) %>%
                                  summarise(
                                    # grouped_ids MUST come before id is reduced: summarise()
                                    # evaluates in order, so after `id = ...` the name id means
                                    # the single anchor id, and every edit, delete and literature
                                    # lookup would touch only one of the recording's entries.
                                    grouped_ids = paste(sort(id), collapse = ","),
                                    id = min(id),
                                    effective_time = first(effective_time),
                                    audio_file = paste(unique(na.omit(audio_file)), collapse="|"),
                                    categories_str = paste(unique(category), collapse = ","),
                                    insights_html = paste0("<div class='insight'><span class='cat-badge cat-", tolower(category), "'>", category, "</span><span class='insight-text'>", content, "</span></div>", collapse=""),
                                    manual_note = paste(unique(na.omit(manual_note[manual_note != ""])), collapse="; "),
                                    version_count = max(version_count),
                                    lit_count = sum(lit_count),
                                    lit_searching = max(lit_searching),
                                    redo_pending = max(redo_pending),
                                    attach_files = paste(unique(na.omit(attach_files)), collapse="|"), 
                                    .groups = "drop"
                                  )
                                
                                attr(agg, "cat_counts") <- cat_counts
                                
                                agg$attach_html <- map_chr(agg$attach_files, function(f_str) {
                                  if (is.na(f_str) || f_str == "") return("")
                                  files <- unique(unlist(strsplit(as.character(f_str), "\\|")))
                                  files <- files[files != ""]
                                  if(length(files) == 0) return("")
                                  imgs <- lapply(files, function(f) {
                                    path <- paste0("uploads/", f)
                                    paste0("<a href='", path, "' target='_blank'><img src='", path, "' class='attachment-thumb' height='60' width='60' style='object-fit: cover;' title='Click to enlarge'></a>")
                                  })
                                  paste0("<div class='attachment-grid'>", paste(imgs, collapse=""), "</div>")
                                })
                                
                                agg$audio_html <- map_chr(agg$audio_file, function(af) {
                                  if (is.na(af) || af == "") return("")
                                  file <- strsplit(af, "\\|")[[1]]
                                  file <- file[file != ""]
                                  if (length(file) == 0) return("")
                                  file <- file[1]
                                  url <- paste0("audio/", utils::URLencode(file, reserved = TRUE))
                                  # A button, not a player: a page of built-in audio players is
                                  # heavy for the browser. The player is made on the first click.
                                  paste0("<div class='entry-audio'><button class='btn-entry-tool btn-audio' ",
                                         "data-src='", url, "'><i class='fa fa-play'></i> Play</button></div>")
                                })
                                
                                agg$display <- paste0(
                                  "<div class='entry-container'>",
                                  "<div class='entry-text-clickable' data-ids='", agg$grouped_ids, "' data-content='", gsub("'", "&#39;", agg$raw_transcript), "'>", agg$raw_transcript, "</div>",
                                  agg$attach_html,
                                  agg$audio_html,
                                  "<details class='entry-notes'>",
                                  "<summary>Notes</summary>",
                                  "<div class='insight-list'>", agg$insights_html, "</div>",
                                  "</details>",
                                  "<div class='entry-toolbar'>",
                                  "<button class='btn-entry-tool btn-attach' onclick='Shiny.setInputValue(\"action_add_attachment\", ", agg$id, ", {priority: \"event\"})'><i class='fa fa-paperclip'></i> Attach</button>",
                                  ifelse(agg$version_count > 0, paste0("<button class='btn-entry-tool btn-history-active' onclick='Shiny.setInputValue(\"action_view_history\", ", agg$id, ", {priority: \"event\"})'><i class='fa fa-clock-o'></i> Versions</button>"), ""),
                                  ifelse(agg$lit_searching > 0,
                                         "<span class='btn-entry-tool btn-lit-searching' title='The literature search for this entry is running'><i class='fa fa-circle-o-notch fa-spin'></i> Searching\u2026</span>", ""),
                                  ifelse(agg$lit_count > 0, paste0("<button class='btn-entry-tool btn-lit-active' onclick='Shiny.setInputValue(\"action_view_lit\", \"", agg$grouped_ids, "\", {priority: \"event\"})'><i class='fa fa-book'></i> Literature</button>"), ""),
                                  "<button class='btn-entry-tool btn-related' title='Other times you said something like this' onclick='Shiny.setInputValue(\"action_related\", ", agg$id, ", {priority: \"event\"})'><i class='fa fa-link'></i> Related</button>",
                                  # Redo: spinner while a request is fresh (under 30 min), so a worker that
                                  # died never leaves the button stuck.
                                  ifelse(agg$redo_pending > 0,
                                         "<span class='btn-entry-tool btn-redo-pending' title='Rebuilding from the transcript'><i class='fa fa-refresh fa-spin'></i> Redoing\u2026</span>",
                                         paste0("<button class='btn-entry-tool btn-redo' title='Rebuild the notes and literature from the transcript as it reads now' onclick='Shiny.setInputValue(\"action_redo\", \"", agg$grouped_ids, "\", {priority: \"event\"})'><i class='fa fa-refresh'></i> Redo</button>")),
                                  "<button class='btn-entry-tool btn-entry-tool-delete' onclick='Shiny.setInputValue(\"action_delete_entry\", \"", agg$grouped_ids, "\", {priority: \"event\"})' style='margin-left:auto;'><i class='fa fa-trash'></i></button>",
                                  "</div>",
                                  "</div>"
                                )
                                agg %>% arrange(desc(effective_time))
                              }, error = function(e) { print(e); tibble() })
                            }
  )
  
  output$demo_controls <- renderUI({
    if (IN_DEMO) tagList(
      span(class = "demo-badge", "Demo"),
      actionButton("demo_record", "Simulate a recording", class = "btn demo-btn"),
      actionButton("demo_leave", "Back to my notebook", class = "btn demo-btn"))
    else actionButton("demo_enter", "Demo", class = "btn demo-btn",
                      title = "A notebook of invented entries, for showing someone")
  })

  observeEvent(input$demo_enter, {
    problem <- build_demo()
    if (nzchar(problem)) { showNotification(problem, type = "error", duration = 10); return() }
    updateQueryString("?demo=1", mode = "push")
    session$reload()
  })

  observeEvent(input$demo_leave, {
    updateQueryString("?", mode = "push")
    session$reload()
  })

  observeEvent(input$demo_record, {
    problem <- start_demo_recording(SESSION_DB)
    if (nzchar(problem)) showNotification(problem, type = "error", duration = 10)
    else showNotification("A recording is coming in\u2026", duration = 4)
  })

  # --- RECORDINGS IN PROGRESS --------------------------------------------------------
  # A small table, polled on its own every 1.5 s, so a card moving from one stage to
  # the next redraws only the cards -- never the feed, your scroll or your search.
  # Failed cards stay 15 minutes, matching jobs.py, then drop out by themselves.
  JOBS_VISIBLE <- "stage != 'failed' OR updated_at > datetime('now', '-15 minutes')"
  jobs_data <- reactivePoll(1500, session,
    checkFunc = function() {
      tryCatch({
        con <- dbConnect(SQLite(), SESSION_DB); on.exit(dbDisconnect(con))
        dbGetQuery(con, paste("SELECT COUNT(*) || ':' || COALESCE(GROUP_CONCAT(job_id || stage), '')",
                              "FROM processing_jobs WHERE", JOBS_VISIBLE))[[1]]
      }, error = function(e) "")
    },
    valueFunc = function() {
      tryCatch({
        con <- dbConnect(SQLite(), SESSION_DB); on.exit(dbDisconnect(con))
        dbGetQuery(con, paste("SELECT job_id, source, stage, received_at, detail FROM processing_jobs",
                              "WHERE", JOBS_VISIBLE, "ORDER BY job_id DESC"))
      }, error = function(e) data.frame())
    })

  JOB_STEPS <- c(receiving = "Receive", transcribing = "Transcribe", extracting = "Extract", saving = "Save")
  JOB_STATUS <- c(receiving = "Receiving the audio", transcribing = "Transcribing",
                  extracting = "Pulling out the notes", saving = "Saving")

  output$processing_cards <- renderUI({
    jobs <- jobs_data()
    if (is.null(jobs) || nrow(jobs) == 0) return(NULL)
    lapply(seq_len(nrow(jobs)), function(i) {
      stage <- jobs$stage[i]
      failed <- identical(stage, "failed")
      at <- match(stage, names(JOB_STEPS))
      steps <- lapply(seq_along(JOB_STEPS), function(k) {
        state <- if (failed) "todo" else if (k < at) "done" else if (k == at) "active" else "todo"
        span(class = paste("job-step", state), span(class = "job-dot"), JOB_STEPS[[k]])
      })
      div(class = paste("job-card", if (failed) "failed"),
          div(class = "job-when",
              div(substr(sub("T", " ", jobs$received_at[i]), 12, 16)),
              if (!failed) div(class = "job-elapsed", `data-since` = jobs$received_at[i], "")),
          div(class = "job-main",
              div(class = "job-title", if (failed) "Couldn't process a recording" else "New recording"),
              if (failed) div(class = "job-status", jobs$detail[i])
              else tagList(div(class = "job-steps", steps),
                           div(class = "job-status", JOB_STATUS[[stage]], span(class = "job-ellipsis")))),
          div(class = "job-source", jobs$source[i]))
    })
  })

  # New entries get a brief highlight the first time they're drawn, so a card
  # turning into an entry reads as one thing. Nothing is highlighted on first load.
  seen_max_id <- reactiveVal(NA_integer_)

  output$stat_total <- renderText({ nrow(poll_data()) })
  output$stat_last <- renderText({ df <- poll_data(); if(nrow(df) > 0) paste0(round(difftime(Sys.time(), df$effective_time[1], units="hours"), 1), "h ago") else "N/A" })
  
  # --- CATEGORY PILLS (MOSAIC GRID WITH SMALLER ALL) ---
  output$category_breakdown <- renderUI({
    df <- poll_data()
    if(nrow(df) == 0) return(NULL)
    counts <- attr(df, "cat_counts")
    if(is.null(counts)) return(NULL)
    
    cat_colors <- list("Idea"="#ffab40", "Observation"="#00bcd4", "Todo"="#ff5252", "Protocol"="#00e676", "Data"="#7c4dff", "Maintenance"="#ff4081", "Discussion"="#2979ff", "General"="#888888")
    current_filter <- active_filter()
    
    # "All" Singleton - Smaller and Aligned
    all_active <- if(current_filter == "All") "active" else ""
    all_pill <- div(class = paste("filter-pill", all_active), "data-cat" = "All", "All")

    pills <- lapply(1:nrow(counts), function(i) {
      cat_name <- counts$category[i]
      count <- counts$n[i]
      color <- ifelse(!is.null(cat_colors[[cat_name]]), cat_colors[[cat_name]], "#888")
      is_active <- if(current_filter == cat_name) "active" else ""
      div(class = paste("filter-pill", is_active), "data-cat" = cat_name,
          span(class = "cat-dot", style = paste0("background-color: ", color, ";")),
          span(cat_name), span(class = "cat-count", count))
    })

    div(class = "filter-row", all_pill, pills)
  })
  
  output$table_notes <- renderDT({
    df <- poll_data()
    if(nrow(df) == 0) return(NULL)
    filter_val <- active_filter()
    if (filter_val != "All") { df <- df %>% filter(grepl(filter_val, categories_str)) }
    # Plain vectors, not df[i, ]: slicing a tibble one row at a time was the slowest
    # thing on the page, and it ran on every redraw and every filter click.
    last_seen <- isolate(seen_max_id())
    if (!is.na(last_seen)) {
      fresh <- df$id > last_seen
      df$display[fresh] <- sub("<div class='entry-container'>", "<div class='entry-container just-arrived'>",
                               df$display[fresh], fixed = TRUE)
    }
    if (nrow(df) > 0) isolate(seen_max_id(max(c(last_seen, df$id), na.rm = TRUE)))
    note_ids <- df$id; note_tags <- df$manual_note
    df$note_render <- map_chr(seq_len(nrow(df)), function(i) {
      row <- list(id = note_ids[i], manual_note = note_tags[i])
      if (is.na(row$manual_note) || row$manual_note == "") {
        paste0("<span class='ghost-pill' onclick='Shiny.setInputValue(\"note_action_new\", {id: \"ghost_new\", row: 0, db_id: ", row$id, "}, {priority: \"event\"})' style='border: 1px dashed #555; color: #666; padding: 2px 10px; border-radius: 12px; font-size: 0.8em; cursor: pointer; display: inline-block;'>+ Tag</span>")
      } else {
        tags_vec <- strsplit(row$manual_note, ";")[[1]]
        tags_vec <- trimws(tags_vec)
        tags_html <- paste0("<span class='tag-pill' onclick='Shiny.setInputValue(\"note_action_edit\", ", row$id, ", {priority: \"event\"})'>", tags_vec, "</span>", collapse = "")
        paste0("<div class='note-cell-wrapper'><div class='note-tags-container'>", tags_html, "</div><div class='note-actions'><button class='btn-mini-action btn-edit-note' onclick='Shiny.setInputValue(\"note_action_edit\", ", row$id, ", {priority: \"event\"})'>Edit</button><button class='btn-mini-action btn-append-note' onclick='Shiny.setInputValue(\"note_action_append\", ", row$id, ", {priority: \"event\"})'>+</button></div></div>")
      }
    })
    
    # --- DOM: 'ft' RESTORES SEARCH BAR ---
    # Date column shows the phone-side capture time (recorded_at) when present,
    # falling back to transcription time for legacy v10 rows.
    datatable(df %>% select(ID = id, Date = effective_time, Entry = display, `My Notes` = note_render), escape = FALSE, selection = "single", rownames = FALSE, editable = FALSE, 
              options = list(pageLength = 50, dom = 'ftp', autoWidth = FALSE, columnDefs = list(list(visible = FALSE, targets = 0), list(width = '130px', targets = 1), list(width = '35%', targets = 3)), language = list(search = "", searchPlaceholder = "Filter entries\u2026")), 
              callback = JS("// No blocking callback")) %>%
      formatDate(2, method = "toLocaleString",
                 params = list("en-US", list(weekday = "short", month = "short", day = "numeric",
                                             year = "numeric", hour = "numeric", minute = "2-digit")))
  })
  
  observeEvent(input$action_add_attachment, { session$userData$attach_parent_id <- input$action_add_attachment; showModal(modalDialog(title = "Attach Image", fileInput("upload_file", "Choose Image/PDF", accept = c("image/*", ".pdf")), footer = modalButton("Close"), size = "m", easyClose = TRUE)) })
  observeEvent(input$upload_file, { req(input$upload_file, session$userData$attach_parent_id); ext <- tools::file_ext(input$upload_file$name); new_filename <- paste0("img_", format(Sys.time(), "%Y%m%d_%H%M%S_"), UUIDgenerate(TRUE), ".", ext); target_path <- file.path(UPLOAD_DIR, new_filename); file.copy(input$upload_file$datapath, target_path); con <- dbConnect(SQLite(), SESSION_DB); dbExecute(con, "INSERT INTO entry_attachments (parent_id, filename) VALUES (?, ?)", list(session$userData$attach_parent_id, new_filename)); dbDisconnect(con); removeModal(); showNotification("Attachment Added", type = "message") })
  observeEvent(input$trigger_inline_edit, { data <- input$trigger_inline_edit; session$userData$editing_entry_ids <- data$ids; updateTextAreaInput(session, "entry_text_input", value = data$content) })
  
  observeEvent(input$save_entry_inline, { req(session$userData$editing_entry_ids); new_text <- trimws(input$entry_text_input); ids_str <- as.character(session$userData$editing_entry_ids); ids_vec <- strsplit(ids_str, ",")[[1]]; anchor_id <- as.integer(ids_vec[1]); ids_sql <- paste(as.integer(ids_vec), collapse = ","); con <- dbConnect(SQLite(), SESSION_DB); tryCatch({ sig_row <- dbGetQuery(con, paste0("SELECT raw_transcript FROM lab_notes WHERE id = ", anchor_id)); old_text <- if(nrow(sig_row) > 0) sig_row$raw_transcript[1] else ""; if(new_text == old_text) { shinyjs::runjs("$('#floating_entry_editor').hide();"); showNotification("No changes made", type = "warning", duration = 2) } else { dbBegin(con); if(nrow(sig_row) > 0) { dbExecute(con, "INSERT INTO entry_history (parent_id, old_transcript) VALUES (?, ?)", list(anchor_id, old_text)); dbExecute(con, sprintf("UPDATE lab_notes SET raw_transcript = ? WHERE id IN (%s)", ids_sql), list(new_text)); dbCommit(con); showNotification("Transcript saved. Press Redo to rebuild its notes and literature from it.", type = "message", duration = 4); shinyjs::runjs("$('#floating_entry_editor').hide();") } } }, error = function(e) { dbRollback(con); print(e) }, finally = { dbDisconnect(con) }) })
  observeEvent(input$action_redo, {
    session$userData$redo_ids <- input$action_redo
    showModal(modalDialog(
      title = "Redo this entry?",
      "Rebuilds the extracted notes from the transcript as it reads now, then re-runs the literature search. Fix any misheard words in the transcript first. Earlier literature results for this entry are replaced.",
      footer = tagList(modalButton("Cancel"), actionButton("confirm_redo", "Redo", class = "btn-primary")),
      size = "s", easyClose = TRUE))
  })
  observeEvent(input$confirm_redo, {
    req(session$userData$redo_ids)
    ids_sql <- paste(as.integer(strsplit(as.character(session$userData$redo_ids), ",")[[1]]), collapse = ",")
    con <- dbConnect(SQLite(), SESSION_DB)
    tryCatch(dbExecute(con, sprintf("UPDATE lab_notes SET redo_request = ?, redo_requested_at = CURRENT_TIMESTAMP WHERE id IN (%s) AND deleted_at IS NULL", ids_sql), list(UUIDgenerate())),
             finally = dbDisconnect(con))
    removeModal()
    if (start_lit_worker(SESSION_DB)) {
      showNotification("Redo started. The entry updates when it's done, usually within a few minutes.", type = "message", duration = 5)
    } else {
      showNotification("Redo queued, but lit_worker.py wasn't found next to app.R. It will run with the next literature pass.", type = "warning", duration = 8)
    }
  })
  # --- WRITING A NOTE BY HAND ----------------------------------------------------
  # For the times talking isn't an option: a quiet room, a long number, someone
  # else's bench. What is typed is saved as both the entry and its transcript, so
  # it behaves like any other entry afterwards.
  observeEvent(input$write_note, {
    showModal(modalDialog(
      title = "Write a note", easyClose = TRUE, size = "m",
      div(class = "write-note",
          textAreaInput("note_text", label = NULL, width = "100%", height = "150px",
                        placeholder = "What happened, or what you're thinking…"),
          div(class = "write-note-row",
              selectInput("note_category", "Category",
                          choices = c(NOTE_AUTO, NOTE_CATEGORIES),
                          selected = NOTE_AUTO, width = "180px"),
              textInput("note_lit_query", "Look it up", width = "100%",
                        placeholder = "search terms, or leave blank and the model decides")),
          div(class = "write-note-hint",
              "Left as they are, the same model that reads your recordings decides the",
              "category and whether this is worth looking up. The note itself is saved",
              "as you typed it either way.")),
      footer = tagList(modalButton("Cancel"),
                       actionButton("save_note", "Save note", class = "btn-primary"))
    ))
  })

  observeEvent(input$save_note, {
    chosen <- input$note_category %||% NOTE_AUTO
    typed_query <- trimws(input$note_lit_query %||% "")
    # Whatever was left alone in the dialog is handed to the model afterwards.
    fill <- c(if (identical(chosen, NOTE_AUTO)) "category",
              if (!nzchar(typed_query)) "lit")

    con <- dbConnect(SQLite(), SESSION_DB)
    new_id <- tryCatch(
      insert_typed_note(con, input$note_text,
                        if (identical(chosen, NOTE_AUTO)) "General" else chosen,
                        typed_query),
      finally = dbDisconnect(con))
    if (is.null(new_id)) {
      showNotification("Nothing to save — the note is empty.", type = "warning", duration = 4)
      return()
    }
    removeModal()
    updateTextAreaInput(session, "note_text", value = "")
    updateTextInput(session, "note_lit_query", value = "")

    if (length(fill)) {
      # The model reads it, then starts the literature worker itself.
      started <- classify_typed_note(SESSION_DB, new_id, fill)
      showNotification(
        if (started) "Note saved. Reading it now — its category and any literature search follow in a moment."
        else "Note saved. classify_note.py wasn't found next to app.R, so it keeps the category you gave it.",
        type = "message", duration = 5)
    } else {
      # Nothing to decide: embed it, and search it since a query was given.
      started <- start_lit_worker(SESSION_DB)
      showNotification(
        if (started) "Note saved. The literature agent is looking it up."
        else "Note saved. It will be looked up with the next literature pass.",
        type = "message", duration = 4)
    }
  })

  # --- ASK YOUR NOTEBOOK ---------------------------------------------------------
  # One state value: NULL, or a list with status "running", "done" or "error".
  ask_state <- reactiveVal(NULL)

  observeEvent(input$ask_go, {
    question <- trimws(if (is.null(input$ask_question)) "" else input$ask_question)
    if (!nzchar(question)) return()
    path <- start_query(c("--mode ask", "--question", shQuote(question), "-k 8"), db = SESSION_DB)
    if (is.null(path)) {
      ask_state(list(status = "error", question = question,
                     error = "notebook_query.py isn't next to app.R, so the notebook can't ask anything."))
      return()
    }
    ask_state(list(status = "running", path = path, started = Sys.time(), question = question))
  })

  observeEvent(input$ask_clear, {
    ask_state(NULL)
    updateTextInput(session, "ask_question", value = "")
  })

  # Watch for the answer the background process will write.
  observe({
    state <- ask_state()
    if (is.null(state) || !identical(state$status, "running")) return()
    invalidateLater(800)
    if (file.exists(state$path)) {
      result <- read_query_result(state$path)
      unlink(state$path)
      if (!is.null(result)) {
        ask_state(list(status = "done", question = state$question, result = result,
                       waited = round(as.numeric(difftime(Sys.time(), state$started, units = "secs")))))
        return()
      }
    }
    if (as.numeric(difftime(Sys.time(), state$started, units = "secs")) > 240) {
      ask_state(list(status = "error", question = state$question,
                     error = "No answer after four minutes. Check that Ollama is running: ollama ps"))
    }
  })

  source_line <- function(src) {
    div(class = "ask-source",
        span(class = "src-id", title = "go to this entry", `data-id` = src$id, paste0("#", src$id)),
        span(class = "src-date", src$date),
        span(class = "badge", style = "background: #333; border: 1px solid #555;", src$category),
        span(style = "color: #bbb;", src$content))
  }

  output$ask_result <- renderUI({
    state <- ask_state()
    if (is.null(state)) return(NULL)
    if (identical(state$status, "running"))
      return(div(class = "ask-working", icon("refresh", class = "fa-spin"),
                 " Reading your notebook… a local model is writing the answer, which takes up to a minute."))
    # Anything that stays on screen gets a way to dismiss it.
    clear_link <- actionLink("ask_clear", "\u00d7 clear", class = "ask-clear")
    if (identical(state$status, "error"))
      return(div(class = "ask-error", clear_link, icon("exclamation-triangle"), " ", state$error))

    result <- state$result
    if (!isTRUE(result$ok))
      return(div(class = "ask-error", clear_link, icon("exclamation-triangle"), " ",
                 if (is.null(result$error)) "The search failed." else result$error))
    sources <- if (is.null(result$sources)) list() else result$sources
    tagList(
      clear_link,
      div(class = "ask-answer",
          safe_markdown(result$answer)),
      if (length(sources))
        div(class = "ask-sources",
            div(style = "color: #888; font-size: 0.8em; margin-bottom: 4px;",
                paste0("Answered from these entries in ", state$waited, "s — check the ids before you trust it")),
            lapply(sources, source_line)),
      div(class = "ask-note",
          "Written by your local model from the entries above, and nothing else. It can still read more into them than they say.")
    )
  })

  # --- RELATED ENTRIES -----------------------------------------------------------
  observeEvent(input$action_related, {
    anchor <- as.integer(input$action_related)
    result <- run_query(c("--mode related", "--id", anchor, "-k 6"), db = SESSION_DB)
    body <- if (!isTRUE(result$ok)) {
      div(class = "ask-error", if (is.null(result$error)) "The search failed." else result$error)
    } else if (!length(result$sources)) {
      div(style = "color: #888;",
          "Nothing else in the notebook is close enough to this entry.",
          div(class = "ask-note", paste0("Similarity has to reach ", result$threshold,
                                         "; lower it with NOTEINATOR_RELATED_MIN if that feels strict.")))
    } else {
      tagList(lapply(result$sources, function(src)
        div(class = "related-entry", `data-id` = src$id, title = "go to this entry",
            span(class = "related-score", sprintf("%.2f", src$score)),
            div(span(class = "src-id", style = "color: var(--accent-primary); font-family: monospace;",
                     `data-id` = src$id, paste0("#", src$id)),
                span(class = "src-date", style = "color: #888; margin: 0 6px; font-family: monospace;", src$date),
                span(class = "badge", style = "background: #333; border: 1px solid #555;", src$category)),
            div(style = "color: #ccc; margin-top: 4px;", src$content))))
    }
    showModal(modalDialog(title = "Related entries",
      div(style = "max-height: 60vh; overflow-y: auto;", body),
      size = "l", easyClose = TRUE, footer = modalButton("Close")))
  })

  observeEvent(input$action_delete_entry, { session$userData$delete_ids <- input$action_delete_entry; showModal(modalDialog(title = "Confirm Deletion", "Are you sure you want to delete this entry? This acts as a soft delete.", footer = tagList(modalButton("Cancel"), actionButton("confirm_delete", "Delete", class = "btn-danger")), size = "s")) })
  observeEvent(input$confirm_delete, { req(session$userData$delete_ids); ids_str <- as.character(session$userData$delete_ids); ids_sql <- paste(as.integer(strsplit(ids_str, ",")[[1]]), collapse = ","); con <- dbConnect(SQLite(), SESSION_DB); tryCatch({ dbExecute(con, sprintf("UPDATE lab_notes SET deleted_at = CURRENT_TIMESTAMP WHERE id IN (%s)", ids_sql)); showNotification("Entry Deleted", type = "warning") }, finally = { dbDisconnect(con) }); removeModal() })
  # Versions: earlier transcripts (from edits), then what each Redo replaced.
  observeEvent(input$action_view_history, {
    target_id <- as.integer(input$action_view_history)
    con <- dbConnect(SQLite(), SESSION_DB)
    tryCatch({
      transcripts <- dbGetQuery(con, "SELECT archived_at, old_transcript FROM entry_history WHERE parent_id = ? ORDER BY archived_at DESC", list(target_id))
      extractions <- dbGetQuery(con, "SELECT redo_request, archived_at, category, content, lit_query, lit_response FROM extraction_history WHERE anchor_id = ? ORDER BY archived_at DESC, archive_id", list(target_id))
    }, finally = dbDisconnect(con))
    if (nrow(transcripts) + nrow(extractions) == 0) return()
    stamp <- function(...) div(style = "color: #ffab40; font-size: 0.85em; font-weight: bold; margin-bottom: 5px;", icon("clock-o"), ...)
    transcript_html <- lapply(seq_len(nrow(transcripts)), function(i)
      div(style = "border-bottom: 1px solid #444; padding: 10px 0;",
          stamp(transcripts$archived_at[i]),
          div(style = "color: #ccc; white-space: pre-wrap; font-family: monospace; background: #111; padding: 10px; border-radius: 5px;",
              transcripts$old_transcript[i])))
    extraction_html <- lapply(unique(extractions$redo_request), function(req) {
      rows <- extractions[extractions$redo_request == req, ]
      div(style = "border-bottom: 1px solid #444; padding: 10px 0;",
          stamp("Replaced by Redo, ", rows$archived_at[1]),
          lapply(seq_len(nrow(rows)), function(i) {
            lit <- rows$lit_response[i]
            div(style = "margin: 6px 0 10px 0;",
                div(span(class = "badge", style = "background: #333; border: 1px solid #555; margin-right: 8px;", rows$category[i]),
                    span(style = "color: #ccc;", rows$content[i])),
                if (!is.na(lit) && nzchar(lit))
                  tags$details(style = "margin: 6px 0 0 4px;",
                    tags$summary(style = "color: #9575ff; cursor: pointer; font-size: 0.9em;",
                                 paste0("Literature", if (!is.na(rows$lit_query[i])) paste0("  \u00b7  ", rows$lit_query[i]) else "")),
                    div(class = "lit-body", style = "margin-top: 6px;",
                        safe_markdown(lit))))
          }))
    })
    showModal(modalDialog(title = "Version History",
      div(style = "max-height: 60vh; overflow-y: auto;",
          if (length(transcript_html)) tagList(h5(style = "color: #888; margin: 4px 0;", "Earlier transcripts"), transcript_html),
          if (length(extraction_html)) tagList(h5(style = "color: #888; margin: 14px 0 4px 0;", "Earlier notes and literature"), extraction_html)),
      size = "l", easyClose = TRUE, footer = modalButton("Close")))
  })
  observeEvent(input$action_view_lit, {
    ids_sql <- paste(as.integer(strsplit(as.character(input$action_view_lit), ",")[[1]]), collapse = ",")
    con <- dbConnect(SQLite(), SESSION_DB)
    lit <- tryCatch(
      dbGetQuery(con, sprintf("SELECT category, query, response, agent, ran_at FROM note_literature WHERE parent_id IN (%s) AND status = 'ok' ORDER BY lit_id", ids_sql)),
      error = function(e) data.frame())
    dbDisconnect(con)
    if (nrow(lit) == 0) { showNotification("No literature stored for this entry", type = "warning"); return() }
    blocks <- lapply(seq_len(nrow(lit)), function(i) {
      # Agent replies are markdown with inline citation links. safe_markdown()
      # strips anything that could run or load by itself, and opens links away
      # from the notebook so a click never loses the page.
      parts <- split_searched(lit$response[i])
      html <- safe_markdown(parts$body)
      div(style = "border-bottom: 1px solid #333; padding: 14px 0;",
          div(style = "color: var(--accent-primary); font-size: 0.8em; font-weight: 600; margin-bottom: 8px;",
              paste0(lit$category[i], "  \u00b7  ", lit$query[i])),
          div(class = "lit-body", html),
          # What the agent actually searched, which is not always what it was asked
          # to search. Briefings written before the agent was asked for this have
          # no such line, and the row is left out.
          if (!is.null(parts$searched))
            div(class = "lit-searched",
                span(class = "lit-searched-label", "Searched"),
                span(class = "lit-searched-terms", parts$searched)),
          div(style = "color: #666; font-size: 0.75em; margin-top: 8px;",
              paste0(lit$agent[i], "  \u00b7  ", lit$ran_at[i])))
    })
    output$lit_content <- renderUI(tagList(blocks))
    shinyjs::show("lit_backdrop")
    shinyjs::show("lit_panel")
    shinyjs::runjs("$('#lit_panel').css('display','flex');")
  })
  
  observeEvent(input$close_lit, {
    shinyjs::hide("lit_panel"); shinyjs::hide("lit_backdrop")
  })
  
  get_all_tags <- function(df) { all_notes <- df$manual_note[!is.na(df$manual_note) & df$manual_note != ""]; unique(trimws(unlist(strsplit(all_notes, ";")))) }
  observeEvent(input$note_action_new, { target_id <- input$note_action_new$db_id; df <- poll_data(); session$userData$edit_id <- target_id; history <- get_all_tags(df); updateSelectizeInput(session, "quick_note_input", choices = history, selected = NULL, server = TRUE); runjs("$('#quick_note_input').selectize()[0].selectize.focus();") })
  observeEvent(input$note_action_edit, { target_id <- input$note_action_edit; df <- poll_data(); target_row <- df %>% filter(id == target_id) %>% slice(1); session$userData$edit_id <- target_id; history <- get_all_tags(df); current_tags <- trimws(strsplit(target_row$manual_note, ";")[[1]]); updateSelectizeInput(session, "quick_note_input", choices = history, selected = current_tags, server = TRUE); runjs("$('#quick_note_input').selectize()[0].selectize.focus();") })
  observeEvent(input$note_action_append, { target_id <- input$note_action_append; df <- poll_data(); target_row <- df %>% filter(id == target_id) %>% slice(1); session$userData$edit_id <- target_id; history <- get_all_tags(df); current_tags <- trimws(strsplit(target_row$manual_note, ";")[[1]]); updateSelectizeInput(session, "quick_note_input", choices = history, selected = current_tags, server = TRUE); runjs("$('#quick_note_input').selectize()[0].selectize.focus();") })
  observeEvent(input$save_quick_note, { req(session$userData$edit_id); new_tags_vec <- input$quick_note_input; new_text <- paste(new_tags_vec, collapse = ";"); con <- dbConnect(SQLite(), SESSION_DB); dbExecute(con, "UPDATE lab_notes SET manual_note = ? WHERE id = ?", list(new_text, session$userData$edit_id)); dbDisconnect(con); shinyjs::hide("floating_editor"); showNotification("Tags Updated", type = "message", duration = 1) })
}

# --- LAUNCH ---
# Audio is served by this app at /audio/ (see addResourcePath above), so there is no
# second service and no second port to forward.
#
#   local only (default):     Rscript app.R
#   reachable over Tailscale: NOTEINATOR_UI_HOST=$(tailscale ip -4) Rscript app.R
UI_HOST <- Sys.getenv("NOTEINATOR_UI_HOST")
if (!nzchar(UI_HOST)) UI_HOST <- "127.0.0.1"
UI_PORT <- Sys.getenv("NOTEINATOR_UI_PORT")
UI_PORT <- if (nzchar(UI_PORT)) as.integer(UI_PORT) else 3848L

app <- shinyApp(ui, server)
runApp(app, host = UI_HOST, port = UI_PORT)