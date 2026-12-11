# Checks the function that lifts the agent's "Searched:" line out of a briefing,
# so the literature card can show the terms it actually searched.
# Run from the repo:  Rscript tests/check_lit_card.R
# No notebook data is read; every briefing here is written for this file.
# Pull a definition out of app.R by name: take lines from the one that starts it
# and keep adding until the result parses, so inserting code above it can't make
# this grab the wrong block.
src <- readLines("app.R", warn = FALSE)
take <- function(pattern) {
  start <- grep(pattern, src)[1]
  if (is.na(start)) stop("app.R has no line matching ", pattern)
  for (end in start:length(src)) {
    txt <- paste(src[start:end], collapse = "\n")
    if (!inherits(try(parse(text = txt), silent = TRUE), "try-error")) return(txt)
  }
  stop("could not find the end of ", pattern)
}
eval(parse(text = take("^LIT_SEARCHED_PAT <- ")))
eval(parse(text = take("^split_searched <- function")))

failures <- 0
check <- function(name, ok) {
  cat(if (isTRUE(ok)) "PASS " else "FAIL ", name, "\n", sep = "")
  if (!isTRUE(ok)) failures <<- failures + 1
}
terms <- function(md) split_searched(md)$searched
body  <- function(md) split_searched(md)$body

plain <- "**Known already?** Mostly.\n\nSearched: pump cavitation; low head"
check("the closing line becomes the terms", identical(terms(plain), "pump cavitation; low head"))
check("and leaves the briefing itself", identical(body(plain), "**Known already?** Mostly.\n"))
check("bold around it is dropped", identical(terms("x\n\n**Searched:** a; b"), "a; b"))
check("italics around it are dropped", identical(terms("x\n\n*Searched: a (grants)*"), "a (grants)"))
check("lower case still counts", identical(terms("x\n\nsearched: one"), "one"))
check("a briefing from before this existed is left alone",
      is.null(terms("Just a briefing, no closing line.")) &&
        identical(body("Just a briefing, no closing line."), "Just a briefing, no closing line."))
check("an empty line gives nothing rather than an empty row", is.null(terms("x\n\nSearched:")))
check("the last line wins, so a mention inside the prose doesn't",
      identical(terms("I searched: nothing useful\n\nSearched: the real ones"), "the real ones"))
check("a briefing that is only that line still works", identical(terms("Searched: only"), "only"))
check("empty and missing briefings don't error",
      is.null(terms("")) && is.null(terms(NA_character_)) && is.null(terms(NULL)))
check("the terms never stay in the body", !grepl("Searched:", body(plain), fixed = TRUE))

cat("\n", if (failures == 0) "all checks passed\n" else paste(failures, "FAILED\n"), sep = "")
quit(status = if (failures == 0) 0 else 1)
