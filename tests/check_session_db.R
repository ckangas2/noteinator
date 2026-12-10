# Checks the one function that decides which notebook a browser tab is looking at.
# Run from the repo:  Rscript tests/check_session_db.R
# No notebook data is read; it works on temporary files.
src <- readLines("app.R", warn = FALSE)
start <- grep("^session_db <- function", src); stopifnot(length(start) == 1)
end <- start + which(src[start:length(src)] == "}")[1] - 1
eval(parse(text = src[start:end]))
`%||%` <- function(a, b) if (is.null(a)) b else a

real <- tempfile("real"); demo <- tempfile("demo")
writeLines("x", real); writeLines("x", demo)
missing_demo <- tempfile("nodemo")

failures <- 0
check <- function(name, ok) {
  cat(if (isTRUE(ok)) "PASS " else "FAIL ", name, "\n", sep = "")
  if (!isTRUE(ok)) failures <<- failures + 1
}
check("no query string means your own notebook", session_db("", demo, real) == real)
check("NULL query string means your own notebook", session_db(NULL, demo, real) == real)
check("?demo=1 opens the demo", session_db("?demo=1", demo, real) == demo)
check("demo=1 among other parameters still opens it", session_db("?x=2&demo=1", demo, real) == demo)
check("demo=1 followed by others still opens it", session_db("?demo=1&x=2", demo, real) == demo)
check("demo=0 does not", session_db("?demo=0", demo, real) == real)
check("something merely containing demo=1 does not", session_db("?notdemo=10", demo, real) == real)
check("?demo=11 does not", session_db("?demo=11", demo, real) == real)
check("asking for a demo that hasn't been built falls back to your notebook",
      session_db("?demo=1", missing_demo, real) == real)
if (failures > 0) { cat(failures, "check(s) failed\n"); quit(status = 1) }
cat("all session_db checks passed\n")
