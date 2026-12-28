"""The watch's `next:` line for a run whose upload or download failed (watchview.transfer_next), and
the retry timing the GlobusIRI backend puts in the view for it (backends.globusiri.transfer_retry).

Seen 2026-12-28: under `ferret status --all --watch` (GlobusIRI's daemon) a finished job whose
download failed waited for the daemon's retry interval and then ended final_download_failed, which
the daemon never retries; naming the run retried it at once. The watch only said "not retried"."""
import io
from types import SimpleNamespace

from ferret import watchview
from ferret.backends.globusiri import transfer_retry

RUN = "nested_el9_probe-20261228-022708"


def _display(tmp_path, automatic):
    stream = io.StringIO()
    out = watchview.Output(tmp_path / "w.log", stream=stream)
    return watchview.WatchDisplay(out, 60, "test", automatic=automatic), stream


def _view(status, **kw):
    return {"run_id": RUN, "site": "NERSC_Perlmutter", "status": status, "plugin_status": "finished",
            "transfer_error": "HTTP 401", **kw}


# ---------------------------------------------------------------- transfer_next

def test_final_download_failure_names_retry_in_either_watch():
    for automatic in (True, False):
        todo = watchview.transfer_next(RUN, _view("final_download_failed"), automatic)
        assert f"`ferret retry {RUN}`" in todo and f"`ferret status {RUN} --watch`" in todo


def test_final_upload_failure_names_retry_too():
    assert "ferret retry" in watchview.transfer_next(RUN, _view("final_upload_failed"), False)


def test_retrying_download_in_the_daemon_watch_says_when_and_how_to_retry_now():
    retry = {"done": 1, "max": 3, "due_at": "2026-12-28T02:39:00+00:00"}
    todo = watchview.transfer_next(RUN, _view("download_failed", transfer_retry=retry), True)
    assert todo == f"automatic retry 2/3 due 02:39 UTC; `ferret status {RUN}` retries it now"


def test_retrying_download_without_timing_still_says_how_to_retry_now():
    todo = watchview.transfer_next(RUN, _view("download_failed"), True)
    assert todo == f"automatic retry after a wait; `ferret status {RUN}` retries it now"


def test_named_run_watch_needs_no_hint_while_retrying():
    assert watchview.transfer_next(RUN, _view("download_failed"), False) is None


def test_no_hint_for_runs_without_a_transfer_failure():
    for status in ("active", "finished", "failed", "cancelled", None):
        assert watchview.transfer_next(RUN, _view(status), True) is None


# ---------------------------------------------------------------- the display

def test_display_puts_next_after_the_ending_lines(tmp_path):
    d, stream = _display(tmp_path, automatic=True)
    d.on_pass({RUN: _view("active", plugin_status="running")})
    d.on_pass({RUN: _view("final_download_failed")})
    lines = stream.getvalue().splitlines()
    i = next(n for n, line in enumerate(lines) if "-> final_download_failed" in line)
    assert any("why: HTTP 401" in line for line in lines[i + 1:])
    assert lines[-1].strip() == (f"next: no automatic retries left: `ferret retry {RUN}` reopens it, "
                                 f"then `ferret status {RUN} --watch`")


def test_display_shows_no_next_line_for_a_named_run_that_is_retrying(tmp_path):
    d, stream = _display(tmp_path, automatic=False)
    d.on_pass({RUN: _view("active", plugin_status="running")})
    d.on_pass({RUN: _view("download_failed")})
    assert "-> download_failed (retrying)" in stream.getvalue()
    assert "next:" not in stream.getvalue()


# ---------------------------------------------------------------- transfer_retry (backend view)

def _g(retries=3, interval=600):
    return SimpleNamespace(config=SimpleNamespace(transfer_retries=retries, transfer_retry_interval=interval))


def test_transfer_retry_due_time_is_end_plus_interval():
    res = {"transfer_retries": 1, "finished_at": "2026-12-28T02:29:00Z"}
    assert transfer_retry(_g(), res) == {"done": 1, "max": 3, "due_at": "2026-12-28T02:39:00+00:00"}


def test_transfer_retry_uses_updated_at_and_utc_when_no_zone():
    res = {"updated_at": "2026-12-28T02:29:00"}
    assert transfer_retry(_g(interval=60), res)["due_at"] == "2026-12-28T02:30:00+00:00"


def test_transfer_retry_without_globusiri_config_keeps_the_count_only():
    assert transfer_retry(object(), {"transfer_retries": 2}) == {"done": 2}


def test_transfer_retry_without_an_end_time_has_no_due_time():
    assert transfer_retry(_g(), {}) == {"done": 0, "max": 3}
