# The log of one Claude Code server, from the terminal interface it prints on stdout.
#
#   mawk -W interactive -v name=<repository> -f log-filter.awk
#
# The interface is a block of rows that each update erases and prints again: the connection state, then the sessions with
# their titles. Lines that happen once (an error, a kept folder) are printed above it. So this keeps what a terminal would
# keep: an erase of N rows says those rows were never an event. Of an erased block only the first row's state (such as
# "Connected") is printed, when it changes. No wording of Claude Code's is assumed.

# The line without links, escape sequences and carriage returns.
function clean(s) {
    gsub(/\033\]8;;[^\007\033]*(\007|\033\\)/, "", s)
    gsub(/\033\[[0-9;?]*[A-Za-z]/, "", s)
    gsub(/\r/, "", s)
    return s
}

# The terminal rows a line takes at 80 columns, what Claude Code assumes without a terminal. UTF-8 continuation bytes take
# no column of their own.
function rows(s) {
    gsub(/[\200-\277]/, "", s)
    return length(s) ? int((length(s) + 79) / 80) : 1
}

# The state in a block's first row: without the symbol before it, and what follows the middle dot after it.
function state_of(s) {
    sub(/^[^A-Za-z]+/, "", s)
    sub(/[ ]*(\302\267).*/, "", s)
    return s
}

# One string with its line break is one write. mawk writes each argument, conversion and separator on its own, and between two
# writes another writer's line can land.
function show(s) {
    if (s ~ /[^ \t]/) {
        printf "%s", name ": " s "\n"
        fflush()
    }
}

# The terminal erases the last n rows: the lines above them are final.
function erase(n,    first, seen, now, i) {
    redrawn = 1
    for (first = count + 1; first > 1 && seen < n; first--) seen += rows(line[first - 1])
    for (i = 1; i < first; i++) show(line[i])
    now = first <= count ? state_of(line[first]) : ""
    if (now != "") {
        mark = substr(line[first], 1, 2)
        if (now != state) show(state = now)
    }
    count = 0
}

{
    rest = $0
    while (match(rest, /\033\[[0-9]+A\033\[J/)) {
        before = substr(rest, 1, RSTART - 1)
        up = substr(rest, RSTART + 2) + 0
        rest = substr(rest, RSTART + RLENGTH)
        if (before != "") line[++count] = clean(before)
        erase(up)
    }
    line[++count] = clean(rest)
}

# The last block is never erased. Print the lines above it, and nothing of it but a new state: it holds the sessions'
# titles. Its first row is the one that has the state of the block before, or starts with the same symbol.
END {
    for (i = 1; i <= count; i++) {
        now = state_of(line[i])
        if (redrawn && (now == state || substr(line[i], 1, 2) == mark)) {
            if (now != state) show(now)
            break
        }
        show(line[i])
    }
}
