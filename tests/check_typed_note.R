# Checks the function behind the notebook's "Write" button, which saves a note
# someone typed instead of recorded.
# Run from the repo:  Rscript tests/check_typed_note.R
# Works on a temporary database; your notebook is never opened.
suppressPackageStartupMessages({ library(DBI); library(RSQLite) })

src <- readLines("app.R", warn = FALSE)
start <- grep("^NOTE_CATEGORIES <- ", src); stopifnot(length(start) == 1)
end <- start + which(src[start:length(src)] == "}")[1] - 1
eval(parse(text = src[start:end]))

failures <- 0
check <- function(name, ok) {
  cat(if (isTRUE(ok)) "PASS " else "FAIL ", name, "\n", sep = "")
  if (!isTRUE(ok)) failures <<- failures + 1
}

db <- tempfile(fileext = ".db")
con <- dbConnect(SQLite(), db)
dbExecute(con, "CREATE TABLE lab_notes (id INTEGER PRIMARY KEY AUTOINCREMENT,
  timestamp DATETIME, category TEXT, content TEXT NOT NULL, raw_transcript TEXT,
  recorded_at TEXT, audio_file TEXT, needs_lit_search INTEGER DEFAULT 0,
  lit_query TEXT, manual_note TEXT, deleted_at TIMESTAMP)")
row <- function(id) dbGetQuery(con, "SELECT * FROM lab_notes WHERE id = ?", params = list(id))

id <- insert_typed_note(con, "The washer streaked the outer wells again.", "Observation")
r <- row(id)
check("a typed note is saved", nrow(r) == 1 && r$content == "The washer streaked the outer wells again.")
check("the typed text is kept as the transcript too, so Redo and editing work",
      identical(r$raw_transcript, r$content))
check("it carries the category it was filed under", identical(r$category, "Observation"))
check("it claims no audio, so no Play button appears", is.na(r$audio_file))
check("nothing is queued for the literature agent unless asked",
      r$needs_lit_search == 0 && is.na(r$lit_query))
check("it is timestamped", nzchar(r$timestamp) && nzchar(r$recorded_at))

id2 <- insert_typed_note(con, "Could the manifold height explain it?", "Idea",
                         "plate washer manifold height streaking")
r2 <- row(id2)
check("a note can ask for a literature search",
      r2$needs_lit_search == 1 && identical(r2$lit_query, "plate washer manifold height streaking"))

check("an empty note saves nothing", is.null(insert_typed_note(con, "   ", "Idea")))
check("so does a missing one", is.null(insert_typed_note(con, NULL, "Idea")))
check("and neither leaves a row behind",
      dbGetQuery(con, "SELECT COUNT(*) AS n FROM lab_notes")$n == 2)

id3 <- insert_typed_note(con, "note", "NotACategory")
check("an unknown category falls back to General rather than inventing one",
      identical(row(id3)$category, "General"))

id4 <- insert_typed_note(con, "  spaces around it  ", "Data", "   ")
r4 <- row(id4)
check("the text is trimmed", identical(r4$content, "spaces around it"))
check("a blank search box is not a request to search",
      r4$needs_lit_search == 0 && is.na(r4$lit_query))

id5 <- insert_typed_note(con, "Robert'); DROP TABLE lab_notes;--", "Data")
check("text that looks like SQL is text, not SQL",
      identical(row(id5)$content, "Robert'); DROP TABLE lab_notes;--") &&
        dbGetQuery(con, "SELECT COUNT(*) AS n FROM lab_notes")$n == 5)

check("every category offered is one the extraction pass also uses",
      all(c("Observation", "Data", "Idea", "Protocol", "ToDo", "Maintenance") %in% NOTE_CATEGORIES))

dbDisconnect(con); unlink(db)
cat("\n", if (failures == 0) "all checks passed\n" else paste(failures, "FAILED\n"), sep = "")
quit(status = if (failures == 0) 0 else 1)
