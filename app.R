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
start_lit_worker <- function() {
  if (!file.exists(LIT_WORKER)) return(FALSE)
  db_path  <- normalizePath(DB_PATH)
  log_path <- file.path(dirname(db_path), "lit_worker.log")
  cmd <- paste("python3", shQuote(LIT_WORKER), "--db", shQuote(db_path), "--limit 3",
               ">>", shQuote(log_path), "2>&1")
  system2("/bin/bash", c("-lc", shQuote(cmd)), wait = FALSE, stdout = FALSE, stderr = FALSE)
  TRUE
}

# --- MEMORY: ask a question, or find related entries ---
# notebook_query.py does the work (embeddings and the local model) and writes one
# JSON file, so this app holds no secrets and never blocks on a model. "related" is
# arithmetic over stored vectors and returns in about a second, so it's waited for;
# "ask" calls the LLM and can take a minute, so it's started and polled.
NOTEBOOK_QUERY <- normalizePath("notebook_query.py", mustWork = FALSE)

query_cmd <- function(args, out) {
  paste("python3", shQuote(NOTEBOOK_QUERY), "--db", shQuote(normalizePath(DB_PATH)),
        paste(args, collapse = " "), "--out", shQuote(out))
}

read_query_result <- function(path) {
  tryCatch(jsonlite::fromJSON(path, simplifyDataFrame = FALSE),
           error = function(e) NULL)
}

# Start one in the background; returns the file to watch for, or NULL.
start_query <- function(args) {
  if (!file.exists(NOTEBOOK_QUERY)) return(NULL)
  out <- tempfile("noteinator-query-", fileext = ".json")
  system2("/bin/bash", c("-lc", shQuote(query_cmd(args, out))),
          wait = FALSE, stdout = FALSE, stderr = FALSE)
  out
}

# Run one and wait. For "related" only -- never for anything that calls the LLM.
run_query <- function(args, timeout = 45) {
  if (!file.exists(NOTEBOOK_QUERY))
    return(list(ok = FALSE, error = "notebook_query.py isn't next to app.R"))
  out <- tempfile("noteinator-query-", fileext = ".json")
  on.exit(unlink(out), add = TRUE)
  system2("/bin/bash", c("-lc", shQuote(query_cmd(args, out))),
          wait = TRUE, stdout = FALSE, stderr = FALSE, timeout = timeout)
  if (!file.exists(out)) return(list(ok = FALSE, error = "the search didn't finish"))
  res <- read_query_result(out)
  if (is.null(res)) list(ok = FALSE, error = "couldn't read the result") else res
}

# --- DAY SIGN-OFF ---
# signoff.py holds the hashing and the chain; this app only asks it for a day's
# state, tells it to sign, or asks it to verify. All quick, so all waited for.
SIGNOFF <- normalizePath("signoff.py", mustWork = FALSE)

run_signoff <- function(args, timeout = 30) {
  if (!file.exists(SIGNOFF))
    return(list(ok = FALSE, error = "signoff.py isn't next to app.R"))
  out <- tempfile("noteinator-signoff-", fileext = ".json")
  on.exit(unlink(out), add = TRUE)
  cmd <- paste("python3", shQuote(SIGNOFF), "--db", shQuote(normalizePath(DB_PATH)),
               paste(args, collapse = " "), "--out", shQuote(out))
  system2("/bin/bash", c("-lc", shQuote(cmd)), wait = TRUE, stdout = FALSE, stderr = FALSE,
          timeout = timeout)
  if (!file.exists(out)) return(list(ok = FALSE, error = "the sign-off didn't finish"))
  res <- tryCatch(jsonlite::fromJSON(out, simplifyDataFrame = FALSE), error = function(e) NULL)
  if (is.null(res)) list(ok = FALSE, error = "couldn't read the result") else res
}

# --- ASSET MANAGEMENT ---
UPLOAD_DIR <- "www/uploads"
if (!dir.exists(UPLOAD_DIR)) dir.create(UPLOAD_DIR, recursive = TRUE)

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
}, finally = { dbDisconnect(con) })

# --- UI ---
ui <- tagList(
  # Page title: what the browser tab shows and what gets stored in history, so
  # typing "lab notebook" in the address bar autocompletes to this app.
  tags$head(
    tags$title("Lab Notebook"),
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
      editor.css({ top: (rect.top - 8) + 'px', left: (rect.left - 5) + 'px', width: (rect.width + 15) + 'px', display: 'flex' });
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

    // Enter asks the question, so you don't have to reach for the button.
    $(document).on('keydown', '#ask_question', function(e) {
       if (e.key === 'Enter') { e.preventDefault(); $('#ask_go').click(); }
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

      /* The day bar */
      .day-bar, .day-bar * { box-sizing: border-box; }
      .day-bar { display: flex; align-items: center; gap: 12px; flex-wrap: wrap;
                 width: 100%; background: #1A1A1A; border: 1px solid #333; border-radius: 8px;
                 padding: 8px 12px; margin-bottom: 12px; }
      .day-bar .day-name { font-family: 'Montserrat', sans-serif; font-weight: 700;
                           color: var(--accent-primary); letter-spacing: -0.5px; }
      .day-bar .day-count { color: #bbb; }
      .day-bar .day-state { font-size: 0.85em; padding: 2px 8px; border-radius: 10px;
                            border: 1px solid #444; color: #aaa; }
      .day-bar .day-state.signed { border-color: #26c281; color: #26c281; }
      .day-bar .day-state.changed { border-color: #ffab40; color: #ffab40; }
      .day-bar .day-chain { font-family: monospace; font-size: 0.8em; color: #666; }
      .day-bar .day-actions { margin-left: auto; display: flex; gap: 8px; }
      .day-bar .btn { background: #222; border: 1px solid #444; color: #eee; border-radius: 6px;
                      padding: 5px 12px; cursor: pointer; font-size: 0.9em; }
      .day-bar .btn:hover { border-color: var(--accent-primary); color: var(--accent-primary); }
      .day-bar .btn-primary { background: var(--accent-primary); border-color: var(--accent-primary);
                              color: #06181b; font-weight: 600; }
      .verify-row { padding: 6px 0; border-bottom: 1px solid #333; color: #ccc; }
      .verify-row .vday { font-family: monospace; color: #ffab40; margin-right: 10px; }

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
      .ask-working { color: var(--accent-primary); font-size: 0.9em; margin-top: 10px; }
      .ask-error { color: #ff8a80; font-size: 0.9em; margin-top: 10px; }
      .related-entry { border-bottom: 1px solid #333; padding: 8px 0; }
      .related-score { color: #888; font-size: 0.8em; font-family: monospace; float: right; }
    ")),
    
    div(class = "hud-bar",
        # --- LEFT: TITLE ---
        h4("LAB NOTEBOOK", 
           style = "font-family: 'Montserrat', sans-serif; font-weight: 700; color: var(--accent-primary); margin: 0; letter-spacing: -1px; font-size: 1.6rem; margin-right: auto;"),
        
        # --- RIGHT: CLUSTER ---
        # Using align-items: center here ensures vertically aligned children (pills & grid)
        div(style = "display: flex; align-items: center; gap: 15px;",
            
            # FILTERS: MOSAIC CLUSTER
            uiOutput("category_breakdown", style = "width: auto;"),
            
            # DIVIDER
            div(style = "width: 1px; height: 40px; background: rgba(255, 255, 255, 0.15);"),
            
            # STATS
            div(style = "display: flex; gap: 10px;",
                div(class = "stat-pill", bsicons::bs_icon("journal-text"), textOutput("stat_total", inline = TRUE)),
                div(class = "stat-pill", bsicons::bs_icon("clock-history"), textOutput("stat_last", inline = TRUE))
            )
        )
    ),
    
    uiOutput("day_bar"),

    div(class = "ask-card",
        div(class = "ask-row",
            textInput("ask_question", label = NULL, width = "100%",
                      placeholder = "Ask your notebook — e.g. what did I decide about the wash buffer?"),
            actionButton("ask_go", "Ask", icon = icon("search"), class = "btn-primary"),
            actionButton("ask_clear", "Clear", class = "btn-secondary")),
        uiOutput("ask_result")
    ),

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
  
  active_filter <- reactiveVal("All")
  observeEvent(input$filter_category, { active_filter(input$filter_category) })
  
  poll_data <- reactivePoll(4000, session,
                            checkFunc = function() { if (file.exists(DB_PATH)) { fi <- file.info(DB_PATH); paste(fi$mtime, fi$size) } else NULL },
                            valueFunc = function() {
                              con <- dbConnect(SQLite(), DB_PATH)
                              on.exit(dbDisconnect(con))
                              tryCatch({
                                query <- "
          SELECT l.id, l.timestamp, l.category, l.content, l.raw_transcript, l.manual_note,
                 l.recorded_at, l.audio_file,
                 COALESCE(l.redo_request IS NOT NULL AND l.redo_requested_at > datetime('now', '-30 minutes'), 0) AS redo_pending,
                 (SELECT COUNT(*) FROM entry_history h WHERE h.parent_id = l.id)
                   + (SELECT COUNT(*) FROM extraction_history x WHERE x.anchor_id = l.id) as version_count,
                 (SELECT COUNT(*) FROM note_literature nl WHERE nl.parent_id = l.id AND nl.status = 'ok') as lit_count,
                 (SELECT GROUP_CONCAT(filename, '|') FROM entry_attachments a WHERE a.parent_id = l.id) as attach_files
          FROM lab_notes l
          WHERE l.deleted_at IS NULL
          ORDER BY l.timestamp DESC, l.id
        "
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
                                    insights_html = paste0("<div style='margin-top:4px; font-size:0.9em; color:#bbb; display:flex; align-items:flex-start;'><span class='badge' style='background:#333; border:1px solid #555; margin-right:8px; min-width:80px;'>", category, "</span><span>", content, "</span></div>", collapse=""),
                                    manual_note = paste(unique(na.omit(manual_note[manual_note != ""])), collapse="; "),
                                    version_count = max(version_count),
                                    lit_count = sum(lit_count),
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
                                  paste0("<div style='margin-top:6px;'><audio controls preload='none' ",
                                         "style='max-width:280px;height:32px;' src='", url, "'>",
                                         "<a href='", url, "'>", file, "</a></audio></div>")
                                })
                                
                                agg$display <- paste0(
                                  "<div class='entry-container'>",
                                  "<div class='entry-text-clickable' data-ids='", agg$grouped_ids, "' data-content='", gsub("'", "&#39;", agg$raw_transcript), "'>", agg$raw_transcript, "</div>",
                                  agg$attach_html,
                                  agg$audio_html,
                                  "<details style='margin-bottom: 5px; margin-top: 5px;'>",
                                  "<summary>Show Extraction</summary>",
                                  "<div style='margin-left: 5px; padding-left: 10px; border-left: 2px solid #444; margin-top: 5px;'>", agg$insights_html, "</div>",
                                  "</details>",
                                  "<div class='entry-toolbar'>",
                                  "<button class='btn-entry-tool' onclick='Shiny.setInputValue(\"action_add_attachment\", ", agg$id, ", {priority: \"event\"})'><i class='fa fa-paperclip'></i> Attach</button>",
                                  ifelse(agg$version_count > 0, paste0("<button class='btn-entry-tool btn-history-active' onclick='Shiny.setInputValue(\"action_view_history\", ", agg$id, ", {priority: \"event\"})'><i class='fa fa-clock-o'></i> Versions</button>"), ""),
                                  ifelse(agg$lit_count > 0, paste0("<button class='btn-entry-tool btn-lit-active' onclick='Shiny.setInputValue(\"action_view_lit\", \"", agg$grouped_ids, "\", {priority: \"event\"})'><i class='fa fa-book'></i> Literature</button>"), ""),
                                  "<button class='btn-entry-tool' title='Other times you said something like this' onclick='Shiny.setInputValue(\"action_related\", ", agg$id, ", {priority: \"event\"})'><i class='fa fa-link'></i> Related</button>",
                                  # Redo: spinner while a request is fresh (under 30 min), so a worker that
                                  # died never leaves the button stuck.
                                  ifelse(agg$redo_pending > 0,
                                         "<span class='btn-entry-tool btn-redo-pending' title='Rebuilding from the transcript'><i class='fa fa-refresh fa-spin'></i> Redoing\u2026</span>",
                                         paste0("<button class='btn-entry-tool' title='Rebuild the notes and literature from the transcript as it reads now' onclick='Shiny.setInputValue(\"action_redo\", \"", agg$grouped_ids, "\", {priority: \"event\"})'><i class='fa fa-refresh'></i> Redo</button>")),
                                  "<button class='btn-entry-tool btn-entry-tool-delete' onclick='Shiny.setInputValue(\"action_delete_entry\", \"", agg$grouped_ids, "\", {priority: \"event\"})' style='margin-left:auto;'><i class='fa fa-trash'></i></button>",
                                  "</div>",
                                  "</div>"
                                )
                                agg %>% arrange(desc(effective_time))
                              }, error = function(e) { print(e); tibble() })
                            }
  )
  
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
    all_pill <- div(
      class = paste("filter-pill", all_active), 
      "data-cat" = "All", 
      style = "border: 1px solid #666; color: #eee; border-radius: 8px; padding: 6px 14px; font-size: 0.85em; font-weight: 700; margin-right: 15px; background: rgba(255,255,255,0.05); align-self: center; width: 15px;", 
      "All"
    )
    
    pills <- lapply(1:nrow(counts), function(i) {
      cat_name <- counts$category[i]
      count <- counts$n[i]
      color <- ifelse(!is.null(cat_colors[[cat_name]]), cat_colors[[cat_name]], "#888")
      is_active <- if(current_filter == cat_name) "active" else ""
      div(class = paste("filter-pill", is_active), "data-cat" = cat_name, style = paste0("border: 1px solid ", color, "; color: ", color, "; display: flex; align-items: center; gap: 5px; direction: ltr; background: rgba(0,0,0,0.2);"), span(style = paste0("background-color: ", color, "; width: 6px; height: 6px; border-radius: 50%; display: inline-block;")), paste(count, cat_name))
    })
    
    # PARENT CONTAINER: display:flex; align-items:center handles vertical centering of 'All' pill
    tagList(all_pill, div(style = "display: flex; flex-direction: column; flex-wrap: wrap; height: 85px; gap: 3px; direction: rtl; align-content: flex-start;", pills))
  })
  
  output$table_notes <- renderDT({
    df <- poll_data()
    if(nrow(df) == 0) return(NULL)
    filter_val <- active_filter()
    if (filter_val != "All") { df <- df %>% filter(grepl(filter_val, categories_str)) }
    df$note_render <- map_chr(1:nrow(df), function(i) {
      row <- df[i,]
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
              options = list(pageLength = 200, dom = 'ft', autoWidth = FALSE, columnDefs = list(list(visible = FALSE, targets = 0), list(width = '130px', targets = 1), list(width = '35%', targets = 3)), language = list(search = "Search:")), 
              callback = JS("// No blocking callback")) %>% formatDate(2, method = "toLocaleString")
  })
  
  observeEvent(input$action_add_attachment, { session$userData$attach_parent_id <- input$action_add_attachment; showModal(modalDialog(title = "Attach Image", fileInput("upload_file", "Choose Image/PDF", accept = c("image/*", ".pdf")), footer = modalButton("Close"), size = "m", easyClose = TRUE)) })
  observeEvent(input$upload_file, { req(input$upload_file, session$userData$attach_parent_id); ext <- tools::file_ext(input$upload_file$name); new_filename <- paste0("img_", format(Sys.time(), "%Y%m%d_%H%M%S_"), UUIDgenerate(TRUE), ".", ext); target_path <- file.path(UPLOAD_DIR, new_filename); file.copy(input$upload_file$datapath, target_path); con <- dbConnect(SQLite(), DB_PATH); dbExecute(con, "INSERT INTO entry_attachments (parent_id, filename) VALUES (?, ?)", list(session$userData$attach_parent_id, new_filename)); dbDisconnect(con); removeModal(); showNotification("Attachment Added", type = "message") })
  observeEvent(input$trigger_inline_edit, { data <- input$trigger_inline_edit; session$userData$editing_entry_ids <- data$ids; updateTextAreaInput(session, "entry_text_input", value = data$content) })
  
  observeEvent(input$save_entry_inline, { req(session$userData$editing_entry_ids); new_text <- trimws(input$entry_text_input); ids_str <- as.character(session$userData$editing_entry_ids); ids_vec <- strsplit(ids_str, ",")[[1]]; anchor_id <- as.integer(ids_vec[1]); ids_sql <- paste(as.integer(ids_vec), collapse = ","); con <- dbConnect(SQLite(), DB_PATH); tryCatch({ sig_row <- dbGetQuery(con, paste0("SELECT raw_transcript FROM lab_notes WHERE id = ", anchor_id)); old_text <- if(nrow(sig_row) > 0) sig_row$raw_transcript[1] else ""; if(new_text == old_text) { shinyjs::runjs("$('#floating_entry_editor').hide();"); showNotification("No changes made", type = "warning", duration = 2) } else { dbBegin(con); if(nrow(sig_row) > 0) { dbExecute(con, "INSERT INTO entry_history (parent_id, old_transcript) VALUES (?, ?)", list(anchor_id, old_text)); dbExecute(con, sprintf("UPDATE lab_notes SET raw_transcript = ? WHERE id IN (%s)", ids_sql), list(new_text)); dbCommit(con); showNotification("Transcript saved. Press Redo to rebuild its notes and literature from it.", type = "message", duration = 4); shinyjs::runjs("$('#floating_entry_editor').hide();") } } }, error = function(e) { dbRollback(con); print(e) }, finally = { dbDisconnect(con) }) })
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
    con <- dbConnect(SQLite(), DB_PATH)
    tryCatch(dbExecute(con, sprintf("UPDATE lab_notes SET redo_request = ?, redo_requested_at = CURRENT_TIMESTAMP WHERE id IN (%s) AND deleted_at IS NULL", ids_sql), list(UUIDgenerate())),
             finally = dbDisconnect(con))
    removeModal()
    if (start_lit_worker()) {
      showNotification("Redo started. The entry updates when it's done, usually within a few minutes.", type = "message", duration = 5)
    } else {
      showNotification("Redo queued, but lit_worker.py wasn't found next to app.R. It will run with the next literature pass.", type = "warning", duration = 8)
    }
  })
  # --- THE DAY BAR AND SIGN-OFF -------------------------------------------------
  # Re-read whenever the feed polls, so a note arriving mid-afternoon moves the count
  # and a signed day turns amber the moment something it covered is edited.
  day_state <- reactiveVal(NULL)
  refresh_day <- function() day_state(run_signoff(c("--day", format(Sys.Date(), "%Y-%m-%d"))))

  observe({
    poll_data()            # same heartbeat as the feed
    refresh_day()
  })

  output$day_bar <- renderUI({
    st <- day_state()
    if (is.null(st)) return(NULL)
    if (!isTRUE(st$ok))
      return(div(class = "day-bar",
                 span(class = "day-state changed",
                      if (is.null(st$error)) "sign-off unavailable" else st$error)))
    count <- st$entry_count
    state <- if (!isTRUE(st$signed)) {
      span(class = "day-state", "not signed")
    } else if (isTRUE(st$unchanged)) {
      span(class = "day-state signed", paste("signed", substr(st$signed_at, 12, 16)))
    } else {
      span(class = "day-state changed", "changed since signing")
    }
    div(class = "day-bar",
        span(class = "day-name", format(Sys.Date(), "%A %d %B")),
        span(class = "day-count",
             paste(count, if (count == 1) "entry" else "entries")),
        state,
        if (isTRUE(st$signed)) span(class = "day-chain", substr(st$chain_hash, 1, 12)),
        if (isTRUE(st$signed) && !is.null(st$note) && nzchar(st$note))
          span(style = "color: #999; font-style: italic;", st$note),
        div(class = "day-actions",
            actionButton("verify_chain", "Verify", class = "btn"),
            actionButton("open_signoff", if (isTRUE(st$signed)) "Sign again" else "Sign off",
                         class = if (isTRUE(st$signed)) "btn" else "btn btn-primary")))
  })

  observeEvent(input$open_signoff, {
    st <- day_state()
    already <- isTRUE(st$signed)
    showModal(modalDialog(
      title = if (already) "Sign this day again" else "Sign off on today",
      div(
        p(style = "color: #ccc;",
          sprintf("This records a fingerprint of today's %d entr%s, chained to the last signed day. If any of them change afterwards, the day stops matching and says so.",
                  st$entry_count, if (st$entry_count == 1) "y" else "ies")),
        if (already) p(style = "color: #ffab40;",
                       "Today is already signed. Signing again replaces that signature; any day signed after today would need re-signing too."),
        textAreaInput("signoff_note", "A line about the day (optional)", width = "100%", rows = 2)),
      footer = tagList(modalButton("Cancel"),
                       actionButton("confirm_signoff", if (already) "Sign again" else "Sign",
                                    class = "btn-primary")),
      size = "m", easyClose = TRUE))
  })

  observeEvent(input$confirm_signoff, {
    note <- trimws(if (is.null(input$signoff_note)) "" else input$signoff_note)
    args <- c("--day", format(Sys.Date(), "%Y-%m-%d"), "--sign", "--force")
    if (nzchar(note)) args <- c(args, "--note", shQuote(note))
    res <- run_signoff(args)
    removeModal()
    if (isTRUE(res$ok)) {
      day_state(res)
      showNotification(paste("Day signed:", substr(res$chain_hash, 1, 12)), type = "message")
    } else {
      showNotification(paste("Not signed --", if (is.null(res$error)) "it failed" else res$error),
                       type = "error", duration = 8)
    }
  })

  observeEvent(input$verify_chain, {
    res <- run_signoff("--verify")
    body <- if (!isTRUE(res$ok)) {
      div(class = "ask-error", if (is.null(res$error)) "The check failed." else res$error)
    } else if (length(res$problems) == 0) {
      div(span(style = "color: #26c281; font-size: 1.1em;", icon("check"), " Chain intact"),
          div(style = "color: #999; margin-top: 6px;",
              sprintf("%d signed day%s, each one matching its entries and the day before it.",
                      res$days, if (res$days == 1) "" else "s")))
    } else {
      tagList(
        div(style = "color: #ffab40; margin-bottom: 8px;",
            sprintf("%d of %d signed day(s) don't match:", length(res$problems), res$days)),
        lapply(res$problems, function(p)
          div(class = "verify-row", span(class = "vday", p$day), span(p$what))),
        div(class = "ask-note",
            "\"Entries changed since signing\" means notes covered by that day were edited or deleted afterwards. \"Chain broken\" means an earlier signature itself was replaced."))
    }
    showModal(modalDialog(title = "Sign-off chain",
      div(style = "max-height: 60vh; overflow-y: auto;", body),
      size = "l", easyClose = TRUE, footer = modalButton("Close")))
  })

  # --- ASK YOUR NOTEBOOK ---------------------------------------------------------
  # One state value: NULL, or a list with status "running", "done" or "error".
  ask_state <- reactiveVal(NULL)

  observeEvent(input$ask_go, {
    question <- trimws(if (is.null(input$ask_question)) "" else input$ask_question)
    if (!nzchar(question)) return()
    path <- start_query(c("--mode ask", "--question", shQuote(question), "-k 8"))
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
        span(class = "src-id", title = "find this entry", paste0("#", src$id)),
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
    if (identical(state$status, "error"))
      return(div(class = "ask-error", icon("exclamation-triangle"), " ", state$error))

    result <- state$result
    if (!isTRUE(result$ok))
      return(div(class = "ask-error", icon("exclamation-triangle"), " ",
                 if (is.null(result$error)) "The search failed." else result$error))
    sources <- if (is.null(result$sources)) list() else result$sources
    tagList(
      div(class = "ask-answer",
          HTML(gsub("<a href=", "<a target='_blank' rel='noopener' href=",
                    as.character(shiny::markdown(result$answer)), fixed = TRUE))),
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
    result <- run_query(c("--mode related", "--id", anchor, "-k 6"))
    body <- if (!isTRUE(result$ok)) {
      div(class = "ask-error", if (is.null(result$error)) "The search failed." else result$error)
    } else if (!length(result$sources)) {
      div(style = "color: #888;",
          "Nothing else in the notebook is close enough to this entry.",
          div(class = "ask-note", paste0("Similarity has to reach ", result$threshold,
                                         "; lower it with NOTEINATOR_RELATED_MIN if that feels strict.")))
    } else {
      tagList(lapply(result$sources, function(src)
        div(class = "related-entry",
            span(class = "related-score", sprintf("%.2f", src$score)),
            div(span(class = "src-id", style = "color: var(--accent-primary); font-family: monospace;",
                     paste0("#", src$id)),
                span(class = "src-date", style = "color: #888; margin: 0 6px; font-family: monospace;", src$date),
                span(class = "badge", style = "background: #333; border: 1px solid #555;", src$category)),
            div(style = "color: #ccc; margin-top: 4px;", src$content))))
    }
    showModal(modalDialog(title = "Related entries",
      div(style = "max-height: 60vh; overflow-y: auto;", body),
      size = "l", easyClose = TRUE, footer = modalButton("Close")))
  })

  observeEvent(input$action_delete_entry, { session$userData$delete_ids <- input$action_delete_entry; showModal(modalDialog(title = "Confirm Deletion", "Are you sure you want to delete this entry? This acts as a soft delete.", footer = tagList(modalButton("Cancel"), actionButton("confirm_delete", "Delete", class = "btn-danger")), size = "s")) })
  observeEvent(input$confirm_delete, { req(session$userData$delete_ids); ids_str <- as.character(session$userData$delete_ids); ids_sql <- paste(as.integer(strsplit(ids_str, ",")[[1]]), collapse = ","); con <- dbConnect(SQLite(), DB_PATH); tryCatch({ dbExecute(con, sprintf("UPDATE lab_notes SET deleted_at = CURRENT_TIMESTAMP WHERE id IN (%s)", ids_sql)); showNotification("Entry Deleted", type = "warning") }, finally = { dbDisconnect(con) }); removeModal() })
  # Versions: earlier transcripts (from edits), then what each Redo replaced.
  observeEvent(input$action_view_history, {
    target_id <- as.integer(input$action_view_history)
    con <- dbConnect(SQLite(), DB_PATH)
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
                        HTML(gsub("<a href=", "<a target='_blank' rel='noopener' href=", as.character(shiny::markdown(lit)), fixed = TRUE)))))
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
    con <- dbConnect(SQLite(), DB_PATH)
    lit <- tryCatch(
      dbGetQuery(con, sprintf("SELECT category, query, response, agent, ran_at FROM note_literature WHERE parent_id IN (%s) AND status = 'ok' ORDER BY lit_id", ids_sql)),
      error = function(e) data.frame())
    dbDisconnect(con)
    if (nrow(lit) == 0) { showNotification("No literature stored for this entry", type = "warning"); return() }
    blocks <- lapply(seq_len(nrow(lit)), function(i) {
      # Agent replies are markdown with inline citation links; open them away
      # from the notebook so a click never loses the page.
      html <- as.character(shiny::markdown(lit$response[i]))
      html <- gsub("<a href=", "<a target='_blank' rel='noopener' href=", html, fixed = TRUE)
      div(style = "border-bottom: 1px solid #333; padding: 14px 0;",
          div(style = "color: var(--accent-primary); font-size: 0.8em; font-weight: 600; margin-bottom: 8px;",
              paste0(lit$category[i], "  \u00b7  ", lit$query[i])),
          div(class = "lit-body", HTML(html)),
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
  observeEvent(input$save_quick_note, { req(session$userData$edit_id); new_tags_vec <- input$quick_note_input; new_text <- paste(new_tags_vec, collapse = ";"); con <- dbConnect(SQLite(), DB_PATH); dbExecute(con, "UPDATE lab_notes SET manual_note = ? WHERE id = ?", list(new_text, session$userData$edit_id)); dbDisconnect(con); shinyjs::hide("floating_editor"); showNotification("Tags Updated", type = "message", duration = 1) })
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