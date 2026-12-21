# Changelog

## Unreleased

### Added

- The shortlist lowers the score of a posting written in a language you did not list, and says so in the reason. Those rows are removed only when you hide poor fits, or when `allowed_languages` is set. The same role at the same company in one city is kept once when the city is spelled two ways.
- A shortlist runs at the end of a normal search. Open `output/shortlist.xlsx` and the Top-N sheet. Senior titles, internships, and postings that ask for 3 or more years are left out by default. The full search stays in `output/jobs.xlsx`. Rules can be changed under `shortlist:` in `config.yaml`. `python scrape.py --shortlist` rebuilds it from a saved file. `langdetect` runs on your computer. No API key is required.
- LinkedIn and Indeed searches that fail with a proxy error, a timeout, or HTTP 429 are tried again after a pause. A block is not retried.
- An offline CV generator tailors one saved job from facts in `profile/cv_profile.yaml`. It does not invent employers, dates, or skills. See [docs/cv-generator-design.md](docs/cv-generator-design.md). `python-docx` is the dependency that writes the document.
- A guided interview (`python scrape.py --cv-interview`, and the launcher line "I don't have a CV yet - help me make one") writes `profile/cv_profile.yaml` from answers you type. Every section can be skipped, including paid work.
- CV formats are discovered from `cv_templates/presets/*.yaml`. New formats: `nl_cv`, `es_cv`, `pl_cv`, and `ca_resume`. The job location suggests a format. `--format` overrides that suggestion.
- GitHub Actions runs the tests on Ubuntu, Windows, and macOS, for Python 3.10, 3.12, and 3.13.
- `requirements-dev.txt` and `pyproject.toml` for the test tools. The double-click launchers still install `requirements.txt`.
- Example searches for a nurse in the Netherlands, a warehouse worker in Poland, a graduate marketing role in Spain, remote customer support, and an accountant in Toronto.
- `docs/scheduling.md` explains a daily run with Task Scheduler, Calendar, launchd, and cron.
- `tools/make_sample.py` rebuilds the sample spreadsheet from local fixtures.
- Level words now treat staff, principal, and the same idea in the starter languages as Senior.
- The Excel About sheet credits Remote OK.

### Changed

- The beginner path, double-click launchers, and README now cover the job search and shortlist only. The CV generator stays available from the command line (`--cv`, `--cv-interview`, `--menu`).
- Career-page setup notes treat every employer the same way. One hiring system still needs no token.
- Beginner copy-paste commands in the README, examples, generated `config.yaml` header, and script help use `.venv/bin/python`, or `.venv\Scripts\python.exe` on Windows.
- The setup wizard says that no account or API key is needed, and if you skip the search it names both the launcher and the venv Python command.
- The normal command no longer offers `--daily`. A search does not commit or push.
- Publishing the seen-jobs file is a separate script, `examples/automation/daily_git_commit.py`. It refuses to push unless `config.yaml` opts in with `daily_git.enabled` and `daily_git.i_understand_this_is_public_if_repo_is_public`.
- The sample spreadsheet is made up, and it includes salary, job type, remote, level, languages, and visa.

### Fixed

- Excel column widths now cover every Jobs column, including Visa fit and Language fit. Shortlist sheets keep an explicit width on every header column.
- The README output table and the Excel About sheet list the same Jobs columns as the workbook, including Visa fit, Language fit, job board, and Mid-Senior.
- README screenshot captions no longer call the real pictures placeholders, and the setup-wizard description matches the questions the wizard asks.
- A city search drops an Indeed, LinkedIn, or company-page posting that names a different city in the same country. Local spellings such as Milano and Milan still match. A posting that only names the country, and a remote posting, stay.
- Russia and US locations are recognised from local names, `ru`, and US state abbreviations. `exclude_countries` uses the same rules.
- LinkedIn description fetches wait longer after HTTP 429 and do not open a page the search already saved in full. A block is still not retried.
- A total download failure counts the company pages that were actually selected. `http_get` tries a transient network error again after a pause.
- Clear sentences such as "We sponsor work visas." are read as sponsorship offered. A refusal is still not read as an offer.
- A remote Indeed or LinkedIn search drops a posting that names another country. A posting that says Remote, or an allowed region such as Europe or Worldwide, is kept.
- A job board outranks Indeed and LinkedIn when the same role is listed on both. The source type is `job board`.
- LinkedIn description fetches send the project's User-Agent. They do not impersonate a browser. `curl_cffi` is not required.
- A timeout such as "4031 ms" is retried. HTTP 401 and 403 are still not retried.
- Job snippets decode HTML entities and keep comparisons such as `5 < 10`.
- `output/last_run.json` records how many searches failed for each source.
- Two different links on the same site stay as two rows. The same role on Indeed and LinkedIn is still one row. Entries in `data/seen_jobs.json` older than 90 days are forgotten.
- GitHub Actions can import the project modules when it runs `pytest -q`. `pythonpath = ["."]` in `pyproject.toml` puts the repo root on the import path.
- The setup wizard names the launcher for this computer: `start.bat` on Windows, `start.command` on macOS, and `start.sh` on Linux. Tests read the executable bit of `start.sh` and `start.command` from the mode git recorded, so that check works on Windows too.

### Removed

- The unused `daily.py` stub. Daily publishing stays in `examples/automation/daily_git_commit.py`.
- Committed `benchmarks/results/after_prompt*` tuning runs. Those folders are gitignored.

### Security

- Job-search history is no longer force-added and pushed by the default command. That history stays on your computer unless you opt in, and the opt-in is meant for a private repository only.
