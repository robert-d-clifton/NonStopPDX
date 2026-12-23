# NonStopPDX

A personal PDX appreciation site covering every nonstop destination from Portland International Airport.
Django and PostgreSQL in one Compose project, with an FAA SWIM collector for real flight data.

Start here:

* `docs/status.md`: what was built lately, route facts worth remembering, and what's open next.
* The planning doc, a Claude Doc: https://claude.ai/artifact/54oY5rXcEMoEkLycceGBqp (plan, decisions,
  roadmap, where we left off). Read it with the Claude Docs tools, not a web fetch.
* `README.md`: commands, data files and how verification works. `docs/exceptions.md`: where our route
  list differs from FlyPDX and why.

Working with Robert:

* Design and product decisions are his: offer options with a recommendation, don't pick for him.
* In anything written for him (chat, docs, commit messages), avoid dashes and hyphenated words.
* Work on a branch; commit, push and merge to `main` only when he asks.
* The repo is public: keep secrets, raw data pulls, home network details and his reference photos out of it.
* Pages that use flight tracking data say "from flight tracking data" and never call it FAA data.
