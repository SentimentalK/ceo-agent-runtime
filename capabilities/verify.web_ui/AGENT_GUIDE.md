# verify.web_ui

Open a web page in headless Chrome. Capture screenshots at desktop and mobile sizes. Check DOM selectors and visible text. Collect console errors and page errors.

The tool uses the Chrome DevTools Protocol (CDP) over a WebSocket. It uses the Python standard library only. It starts Chrome with a temporary user data directory. It stops Chrome and removes the directory at the end of every run.

## Requirements

- Python 3.8 or newer.
- Google Chrome or Chromium on this host.
- Network access to `--url`. Network access to `--login-url` when you use login.

The tool finds Chrome in this order: `google-chrome`, `chromium`, `chromium-browser`. Set `VERIFY_WEB_UI_CHROME` to use another Chrome binary.

## Run

```bash
capabilities/verify.web_ui/run \
  --url https://example.com/ \
  --out-dir /path/to/output \
  [--viewport 1440x900] \
  [--viewport 390x844] \
  [--wait-ms 1500] \
  [--wait-selector "main"] \
  [--assert-selector "table tbody tr"] \
  [--assert-text "expected text"] \
  [--assert-no-console-errors] \
  [--ignore-console-pattern "cloudflareinsights"] \
  [--login-url https://example.com/auth/login] \
  [--login-token-env UI_TOKEN_ENV_VAR] \
  [--timeout 30] \
  [--dry-run] \
  [--json]
```

## Options

- `--url`: Page URL to open. Use `http` or `https`. This option is required.
- `--out-dir`: Directory for the screenshots. The tool creates the directory. This option is required.
- `--viewport`: Viewport size as `WIDTHxHEIGHT`. Repeat the option for more sizes. Default: `1440x900`. The tool ignores a repeated size. The first occurrence wins. The tool sets mobile mode when the width is less than 600 pixels.
- `--wait-ms`: Wait time after each page load. Default: `0`.
- `--wait-selector`: Wait until this selector exists. Default: no selector wait.
- `--assert-selector`: Require at least one matching element. Repeat the option for more selectors.
- `--assert-text`: Require this text in the visible body text. Repeat the option for more texts.
- `--assert-no-console-errors`: Require no kept console errors and no kept page errors after filtering.
- `--ignore-console-pattern`: Python regex. Remove matching console errors and page errors. The tool matches the regex against the source, the text, and the resource URL. Repeat the option for more patterns.
- `--login-url`: Login endpoint. Use it together with `--login-token-env`.
- `--login-token-env`: Name of the environment variable that holds the login token. Use it together with `--login-url`.
- `--timeout`: Time limit in seconds for the whole run. Default: `30`.
- `--dry-run`: Validate the options and print the plan. Do not start Chrome.
- `--json`: Print one JSON object on stdout. Send progress to stderr.

## Steps

1. Validate the options. Stop with exit code 2 on a bad option.
2. Find Chrome. Stop with exit code 1 when Chrome is not available.
3. Start Chrome with `--headless=new` and a temporary user data directory. Read the debugging port from `DevToolsActivePort`.
4. Read the page target from the CDP HTTP endpoint `/json/list`. Open one WebSocket to the target.
5. Enable the `Page`, `Runtime`, and `Log` domains.
6. When login is configured, open `--login-url`. Run an async `fetch` POST with the JSON token and `credentials: "include"`. Accept a status from 200 to 399. Stop with exit code 1 on another status or a fetch error. Set `login` to `true` only after the POST succeeds.
7. For each viewport, set the device metrics. Open `--url` one time for each viewport. Apply the waits. Write `viewport-<WIDTH>x<HEIGHT>.png` into `--out-dir`. Clear the device metrics.
8. Evaluate the assertions on the page after the last viewport.
9. Filter the console errors and page errors. Apply every `--ignore-console-pattern` regex to both lists. Remove duplicate entries.
10. Stop Chrome with `SIGTERM`, then `SIGKILL`. Remove the temporary user data directory. Do this on success, error, and timeout.

## Output

`--json` prints these keys:

- `ok`: `true` when all assertions pass.
- `url`: The requested URL.
- `final_url`: The URL of the page after the last navigation. `null` in a dry run.
- `title`: The document title. `null` in a dry run.
- `viewports`: The viewport list. Each item has `width`, `height`, and `mobile`.
- `screenshots`: Absolute paths of the screenshot files. Empty in a dry run.
- `assertions`: One record for each check. A selector record has `type`, `selector`, `count`, and `ok`. A text record has `type`, `text`, and `ok`. The console check has `type`, `count`, and `ok`.
- `console_errors`: Console errors that remain after filtering. Each item has `source`, `text`, and `url`. The `url` is `null` when Chrome does not give one.
- `page_errors`: Page exceptions that remain after filtering. Each item has `source`, `text`, and `url`. The `url` is `null` when Chrome does not give one.
- `duration_ms`: Run time in milliseconds. `0` in a dry run.
- `dry_run`: `true` for a dry run.
- `login`: `null` when login is not configured. `true` only after the login POST succeeds. `false` when login is configured but did not complete. A dry run reports `false` for a configured login because no login runs.
- `ignored_console_errors`: Number of entries removed from `console_errors` and `page_errors` by the ignore patterns.

A failure adds `error`. A login failure adds `login_error` too.

A dry run prints the JSON object also without `--json`. It has `ok: true`, `dry_run: true`, no screenshots, and `duration_ms: 0`.

## Exit codes

- `0`: All assertions pass and all error checks pass.
- `1`: An assertion failed, or a runtime failure occurred. Examples: Chrome is missing, the page did not load, the login failed, the timeout expired.
- `2`: The command line is not valid. Examples: a missing option, a bad viewport, a bad regex, a login option without its pair, a missing token variable.
- `3`: `python3` is not in `PATH`. The `run` launcher returns this code.

## Login token rules

1. Put the token in an environment variable. Pass the variable name with `--login-token-env`.
2. Do not pass the token as a command line value. The tool has no such option.
3. The tool reads the token from the environment only. It does not read a file.
4. The tool sends the token in the page `fetch` body only. It does not put the token in a URL, a filename, a log line, or the JSON output.
5. The tool does not pass the token variable to the Chrome child process. It removes the variable from the Chrome environment copy.
6. The tool masks the token in error text, console error text, page error text, and error URLs.
7. An empty or missing token variable stops the run with exit code 2 before Chrome starts.
8. The cookie from the login response stays in the same Chrome context. The tool opens `--url` in that context.

## Examples

Check a page at desktop and mobile sizes:

```bash
capabilities/verify.web_ui/run \
  --url https://example.com/ \
  --out-dir .runtime/temp/verify-web-ui/out \
  --viewport 1440x900 \
  --viewport 390x844 \
  --wait-selector main \
  --assert-selector "table tbody tr" \
  --assert-text "Example Domain" \
  --json
```

Check a logged-in page and fail on console errors:

```bash
infisical run -- env UI_TOKEN="$UI_TOKEN" \
  capabilities/verify.web_ui/run \
  --url https://example.com/app \
  --out-dir .runtime/temp/verify-web-ui/out \
  --login-url https://example.com/auth/login \
  --login-token-env UI_TOKEN \
  --assert-no-console-errors \
  --ignore-console-pattern "cloudflareinsights" \
  --json
```

Preview the plan without Chrome:

```bash
capabilities/verify.web_ui/run \
  --url https://example.com/ \
  --out-dir .runtime/temp/verify-web-ui/out \
  --dry-run --json
```

## Cleanup

1. The tool stops the Chrome process group at the end of every run. It sends `SIGTERM`, waits 5 seconds, then sends `SIGKILL`.
2. The tool removes the temporary user data directory in the same cleanup step.
3. The tool closes the WebSocket and the CDP HTTP connection.
4. Cleanup is idempotent. A second call does nothing.
5. Keep screenshots only when you need them. Delete the output directory after the task.

## Tests

Run the unit tests:

```bash
python3 -m unittest discover -s capabilities/verify.web_ui/tests -v
```

The tests use fake page and browser seams. They do not open a real page. The cleanup tests run a stub Chrome script through the real subprocess path. The tests need no network access.
